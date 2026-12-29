# SPDX-License-Identifier: Apache-2.0
"""将配方的实际工作目录和读写策略直接交给官方 MXC 执行器。"""

import hashlib
import json
import os
import platform
import shlex
import shutil
import stat
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile

from mei.errors import BuildError
from mei.process import run_bounded

# Microsoft MXC v1.3.0 的 mxc-release-binaries.zip 中的 x64/lxc-exec。
_CONTAINMENT = "process"
_SHA256 = "58f9477814526f002e99da1c3b6a4acd0b76305532c7ae4d8354fdcda9ad8ac8"
# Linux 专用。先订阅父进程退出，再检查启动窗口内是否已经失去调用方。
# exec 保留退出信号，关闭二进制描述符。配方命令和环境均不参与启动代码。
_START = """\
import ctypes, os, signal, sys
parent, fd = map(int, sys.argv[1:3])
PR_SET_PDEATHSIG = 1
if ctypes.CDLL(None).prctl(PR_SET_PDEATHSIG, signal.SIGKILL, 0, 0, 0) != 0:
    sys.exit("无法绑定 lxc-exec 的父进程退出信号")
if os.getppid() != parent:
    sys.exit(125)
os.set_inheritable(fd, False)
os.execve(fd, ["lxc-exec", "--config", sys.argv[3]], os.environ)
"""


def executor_receipt() -> dict[str, str]:
    """记录实际选用的执行器，不写入宿主配置路径或环境。"""
    return {"name": "lxc-exec", "version": "1.3.0", "sha256": _SHA256, "containment": _CONTAINMENT}


def prepare_mxc(
    base: Path, programs: dict[str, Path], caches: dict[str, Path]
) -> tuple[dict[str, list[str]], dict[str, str]]:
    """保留配方的相对路径，按真实目录授权。可写范围限于来源副本、HOME 和工具缓存。"""
    if sys.platform != "linux" or platform.machine() != "x86_64":
        raise BuildError("当前 lxc-exec 仅支持 Linux x86_64")
    inputs, work, home = base / "inputs", base / "work", base / "home"
    home.mkdir()
    writable = [home, *sorted(work.iterdir()), *caches.values()]
    # 只读副本的文件与快照共享 inode，且从 recipe 返回上级仍是工作目录。
    shutil.copytree(inputs / "recipe", work / "recipe", copy_function=os.link)
    readonly = [inputs, work]
    for program in programs.values():
        if program.is_relative_to("/usr/bin") or program.is_relative_to("/bin"):
            continue
        binary = program.resolve(strict=True)
        if binary.name.startswith("python") and binary.parent.name == "bin":
            readonly.append(binary.parent.parent)
        readonly.append(program)
    paths = {
        "HOME": str(home),
        "MEI_INPUTS": str(inputs),
        "MEI_WORK": str(work),
        "pnpm_config_store_dir": str(
            caches.get(".local/share/pnpm/store", home / ".local/share/pnpm/store")
        ),
    }
    if ".cache/uv" in caches:
        paths["UV_CACHE_DIR"] = str(caches[".cache/uv"])
    if ".cache/pnpm" in caches:
        paths["XDG_CACHE_HOME"] = str(caches[".cache/pnpm"].parent)
    if ".local/share/pnpm/package-manager-store" in caches:
        paths["PNPM_HOME"] = str(caches[".local/share/pnpm/package-manager-store"].parent)
    return {
        "readonlyPaths": list(dict.fromkeys(map(str, readonly))),
        "readwritePaths": list(map(str, writable)),
        "deniedPaths": ["/etc"],
    }, paths


def run_lxc(
    executable: Path,
    base: Path,
    filesystem: dict[str, list[str]],
    argv: list[str],
    *,
    cwd: str,
    env: dict[str, str],
    timeout: int,
    label: str,
    limit: int,
) -> str:
    """只用已核验的 Linux x64 执行器，启动或校验失败即终止本次构建。"""
    if (
        not executable.is_absolute()
        or not executable.is_file()
        or not os.access(executable, os.X_OK)
    ):
        raise BuildError("lxc-exec 需要可执行普通文件的绝对路径")
    request = {
        "version": "0.9.0-alpha",
        "containment": _CONTAINMENT,
        "process": {
            "commandLine": "exec " + shlex.join(argv),
            "cwd": cwd,
            "env": [f"{k}={v}" for k, v in env.items()],
            "inheritDefaultEnv": False,
            "timeout": (timeout + 2) * 1000,
        },
        "filesystem": filesystem,
        "network": {
            "egress": {"default": "deny"},
            "ingress": {"default": "deny", "hostLoopback": "deny"},
        },
        "telemetry": {"enabled": False},
    }
    # 请求放在授权目录之外，避免配置描述符传给工作负载。
    with executable.open("rb") as binary, NamedTemporaryFile(dir=base) as config:
        if not stat.S_ISREG(os.fstat(binary.fileno()).st_mode) or (
            hashlib.file_digest(binary, "sha256").hexdigest() != _SHA256
        ):
            raise BuildError("lxc-exec 与官方 1.3.0 Linux x64 制品摘要不符")
        config.write(json.dumps(request, ensure_ascii=False).encode())
        config.flush()
        cmd = [
            sys.executable,
            "-ISB",
            "-c",
            _START,
            str(os.getpid()),
            str(binary.fileno()),
            config.name,
        ]
        return run_bounded(
            cmd,
            env={"PATH": "/usr/bin:/bin", "HOME": "/tmp", "LANG": "C.UTF-8"},
            timeout=timeout,
            label=label,
            limit=limit,
            pass_fds=(binary.fileno(),),
        )
