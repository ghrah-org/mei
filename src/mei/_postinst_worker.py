# SPDX-License-Identifier: Apache-2.0
"""仅由 mei 以隔离 Python 启动。在私有挂载内监督执行，不导入软件包。"""

import base64
import ctypes
import json
import os
import selectors
import signal
import stat
import subprocess
import sys
import sysconfig
from pathlib import Path

UNSHARE = "/usr/bin/unshare"
BWRAP = "/usr/bin/bwrap"
LIMITS = dict(entries=128, total=8 << 20, file=1 << 20, stream=4096, memory=256 << 20, processes=1)
LIBS = (
    "libpthread.so.0",
    "libdl.so.2",
    "libutil.so.1",
    "libm.so.6",
    "librt.so.1",
    "libgcc_s.so.1",
    "libc.so.6",
    "libffi.so.8",
    "libseccomp.so.2",
)


def libraries():
    for name in LIBS:
        for directory in ("/lib/x86_64-linux-gnu", "/usr/lib"):
            path = Path(directory, name)
            if path.is_file():
                yield str(path), str(path)
                break
        else:
            raise FileNotFoundError(name)
    loader = "/lib64/ld-linux-x86-64.so.2"
    yield loader, loader


# 在装载用户代码之前收紧硬限制。默认终止未列出的系统调用，含进程、
# 线程、再次执行、网络、IPC、链接、设备、命名空间和挂载操作。
_DRIVER = """
import ctypes as c, os, resource as r, signal, sys
signal.signal(signal.SIGXFSZ, signal.SIG_DFL)
if os.geteuid() != 65534 or os.getegid() != 65534:
    raise SystemExit(1)
os.umask(0o077)
for key, value in [(r.RLIMIT_AS, int(sys.argv[1])), (r.RLIMIT_FSIZE, int(sys.argv[2])),
                   (r.RLIMIT_NOFILE, 64), (r.RLIMIT_CORE, 0), (r.RLIMIT_NPROC, 0)]:
    r.setrlimit(key, (value, value))
lib = c.CDLL("libseccomp.so.2")
lib.seccomp_init.restype = c.c_void_p
ctx = c.c_void_p(lib.seccomp_init(c.c_uint(0x80000000)))
if not ctx or c.CDLL(None).prctl(38, 1, 0, 0, 0):
    raise SystemExit(1)
for name in b'''
read write readv writev pread64 pwrite64 lseek getdents64 newfstatat statx fstat stat lstat
fcntl ioctl access faccessat faccessat2 openat close getcwd readlink readlinkat mkdir mkdirat
unlink unlinkat rmdir rename renameat renameat2 truncate ftruncate fsync fdatasync fstatfs statfs
brk mmap munmap mprotect mremap madvise futex getrandom getpid getppid gettid getuid geteuid
getgid getegid getgroups rt_sigaction rt_sigprocmask rt_sigreturn sigaltstack exit_group exit
uname clock_gettime clock_nanosleep nanosleep gettimeofday sched_yield getrusage times
'''.split():
    nr = lib.seccomp_syscall_resolve_name(name)
    if nr < 0 or lib.seccomp_rule_add(ctx, 0x7fff0000, nr, 0):
        raise SystemExit(1)
if lib.seccomp_load(ctx):
    raise SystemExit(1)
sys.argv = ["/hook.py"]
with open("/hook.py", "rb") as stream:
    code = compile(stream.read(), "/hook.py", "exec")
exec(code, {"__name__": "__main__", "__file__": "/hook.py"})
"""


def _mount(work):
    libc = ctypes.CDLL(None)
    parent = int(sys.argv[2])
    if libc.prctl(1, signal.SIGKILL, 0, 0, 0) or os.getppid() != parent:
        raise RuntimeError
    mapping = Path("/proc/self/uid_map").read_text().split()
    if (
        len(mapping) != 3
        or mapping[0] != "0"
        or int(mapping[1]) == 0
        or mapping[2] != "1"
        or os.stat("/proc/self/ns/mnt").st_ino == int(sys.argv[3])
    ):
        raise RuntimeError
    options = f"size={LIMITS['total']},nr_inodes={LIMITS['entries'] + 1},mode=0700"
    # MS_NOSUID | MS_NODEV | MS_NOEXEC。安装根所在的挂载命名空间看不到临时输出。
    if libc.mount(b"tmpfs", os.fsencode(work), b"tmpfs", 14, options.encode()):
        raise RuntimeError
    info = os.statvfs(work)
    if info.f_blocks * info.f_frsize != LIMITS["total"] or info.f_ffree != LIMITS["entries"]:
        raise RuntimeError


def _command(path, fd):
    args = [
        BWRAP,
        "--unshare-all",
        "--unshare-user",
        "--uid",
        "65534",
        "--gid",
        "65534",
        "--disable-userns",
        "--die-with-parent",
        "--clearenv",
        "--cap-drop",
        "ALL",
    ]
    for source, dest in libraries():
        args.extend(["--ro-bind", source, dest])
    python = "/runtime/bin/python3.15"
    stdlib = "/runtime/lib/python3.15"
    args.extend(["--ro-bind", sys.executable, python])
    for node in Path(sysconfig.get_path("stdlib")).iterdir():
        if node.name in {"site-packages", "dist-packages", "__pycache__"} or node.is_symlink():
            continue
        if node.is_dir() or node.suffix == ".py":
            args.extend(["--ro-bind", str(node), f"{stdlib}/{node.name}"])
    return args + [
        "--ro-bind-data",
        str(fd),
        "/hook.py",
        "--ro-bind",
        str(path / "data"),
        "/input",
        "--bind",
        str(path / "derived"),
        "/staging",
        "--chdir",
        "/staging",
        "--remount-ro",
        "/",
        python,
        "-ISB",
        "-c",
        _DRIVER,
        str(LIMITS["memory"]),
        str(LIMITS["file"]),
    ]


def _run(path, script, context):
    with os.fdopen(os.memfd_create("postinst"), "w+b") as stream:
        stream.write(script)
        stream.seek(0)
        fd = stream.fileno()
        with (
            subprocess.Popen(
                _command(path, fd),
                pass_fds=(fd,),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env={},
            ) as child,
            selectors.DefaultSelector() as selector,
        ):
            try:
                child.stdin.write(context)
                child.stdin.close()
                for pipe in (child.stdout, child.stderr):
                    selector.register(pipe, selectors.EVENT_READ, bytearray())
                while selector.get_map():
                    for key, _ in selector.select():
                        block = os.read(key.fd, LIMITS["stream"] + 1)
                        if not block:
                            selector.unregister(key.fd)
                            if key.fileobj == child.stdout:
                                receipt = bytes(key.data)
                        key.data.extend(block)
                        if len(key.data) > LIMITS["stream"]:
                            raise OverflowError
                if child.wait():
                    raise RuntimeError
                return receipt
            finally:
                if child.poll() is None:
                    child.kill()


def _raise(exc):
    raise exc


def _outputs(work):
    result = {}
    total = 0
    for folder, _, names in work.walk(on_error=_raise):
        for name in names:
            node = folder / name
            info = node.lstat()
            total += info.st_size
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_nlink != 1
                or info.st_mode & 0o7111
                or info.st_size > LIMITS["file"]
                or total > LIMITS["total"]
            ):
                raise ValueError
            result[node.relative_to(work).as_posix()] = base64.b64encode(node.read_bytes()).decode()
    return result


def main():
    path = Path(sys.argv[1])
    work = path / "derived"
    _mount(work)
    request = json.load(sys.stdin)
    try:
        raw = _run(path, base64.b64decode(request["script"]), request["context"].encode())
    except OverflowError:
        raise SystemExit(21) from None
    except RuntimeError:
        raise SystemExit(22) from None
    try:
        files = _outputs(work)
    except ValueError, OSError:
        raise SystemExit(23) from None
    json.dump(dict(stdout=base64.b64encode(raw).decode(), files=files), sys.stdout)


if __name__ == "__main__":
    main()
