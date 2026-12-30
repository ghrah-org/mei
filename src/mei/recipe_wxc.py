# SPDX-License-Identifier: Apache-2.0
"""用官方 Windows ProcessContainer 执行配方。"""

import ctypes
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory

from mei.errors import BuildError

_SHA256 = "99d697f3a29b16432ed6e53b339302acb554cf7750526a9815416e4311bc1bb5"


def executor_receipt() -> dict[str, str]:
    return {
        "name": "wxc-exec",
        "version": "1.3.0",
        "sha256": _SHA256,
        "containment": "processcontainer",
        "ui": "container",
    }


def _drive() -> str:
    mask = ctypes.windll.kernel32.GetLogicalDrives()
    if mask:
        for bit in range(25, 11, -1):
            if not mask & (1 << bit):
                return chr(65 + bit) + ":"
    raise BuildError("没有可用的临时构建盘符")


def prepare_wxc(
    base: Path, programs: dict[str, Path]
) -> tuple[dict[str, list[str]], dict[str, str]]:
    if sys.platform != "win32" or platform.machine().lower() not in ("amd64", "x86_64"):
        raise BuildError("wxc-exec 仅支持 Windows x64")
    session = ctypes.c_ulong()
    if (
        not ctypes.windll.kernel32.ProcessIdToSessionId(os.getpid(), ctypes.byref(session))
        or not session.value
        or ctypes.windll.shell32.IsUserAnAdmin()
    ):
        raise BuildError("wxc-exec 需要非提权交互用户会话")
    root = base.resolve(strict=True)
    if root.drive.startswith("\\\\"):
        raise BuildError("wxc-exec 需要本地构建目录")
    work, home = root / "work", root / "home"
    writable = [home, *sorted(work.iterdir())]
    shutil.copytree(root / "inputs/recipe", work / "recipe")
    for sub in ("tmp", "local", "roaming"):
        (home / sub).mkdir(parents=True)
    # 只授权工具所需的独立运行目录，不能将用户配置目录或整个工程变成工具目录。
    dirs = list(dict.fromkeys(p.resolve(strict=True).parent for p in programs.values()))
    for path in dirs:
        if path == path.parent or Path.home().is_relative_to(path) or root.is_relative_to(path):
            raise BuildError(f"请用独立工具目录运行 wxc-exec，当前目录过宽 {path}")
    if any(p.suffix.lower() != ".exe" for p in programs.values()):
        raise BuildError("wxc-exec 需要原生 .exe 构建工具")
    system = Path(os.environ["SystemRoot"])
    mount = Path(_drive() + "/")
    paths = {
        "SystemRoot": str(system),
        "WINDIR": str(system),
        "COMSPEC": str(system / "System32/cmd.exe"),
        "PATH": os.pathsep.join(map(str, [*dirs, system / "System32", system])),
        "PATHEXT": ".EXE;.CMD;.BAT;.COM",
        "MEI_WORK": str(mount / "work"),
        "MEI_INPUTS": str(mount / "inputs"),
        "HOME": str(home),
        "USERPROFILE": str(home),
        "APPDATA": str(home / "roaming"),
        "LOCALAPPDATA": str(home / "local"),
        "TEMP": str(home / "tmp"),
        "TMP": str(home / "tmp"),
        "TMPDIR": str(home / "tmp"),
        "UV_LINK_MODE": "copy",
        "UV_NO_CONFIG": "1",
        "UV_PYTHON_PREFERENCE": "only-system",
        "pnpm_config_node_linker": "hoisted",
    }
    # 仅挂入构建者明确指定的离线缓存，避免授权整个 LOCALAPPDATA。
    for tool, key in (
        ("uv", "UV_CACHE_DIR"),
        ("pnpm", "pnpm_config_store_dir"),
        ("pnpm", "pnpm_config_cache_dir"),
    ):
        if tool not in programs:
            continue
        if key in os.environ:
            if not Path(os.environ[key]).is_absolute():
                raise BuildError(f"{key} 需要绝对路径")
            cache = Path(os.environ[key]).resolve(strict=True)
            if (
                not cache.is_dir()
                or cache == cache.parent
                or Path.home().is_relative_to(cache)
                or root.is_relative_to(cache)
                or cache.is_relative_to(root)
                or any(p.is_relative_to(cache) for p in dirs)
            ):
                raise BuildError(f"请指定独立的缓存目录 {key}")
            writable.append(cache)
            paths[key] = str(cache)
        else:
            paths[key] = str(home / key)
    return {
        "readonlyPaths": list(map(str, [root, *dirs])),
        "readwritePaths": list(map(str, writable)),
    }, paths


def _request(filesystem, argv, cwd, env, timeout):
    return {
        "version": "0.9.0-alpha",
        "containment": "processcontainer",
        "process": {
            "commandLine": subprocess.list2cmdline(argv),
            "cwd": cwd,
            "env": [f"{key}={value}" for key, value in env.items()],
            "inheritDefaultEnv": False,
            "timeout": (timeout + 2) * 1000,
        },
        "filesystem": filesystem,
        "network": {
            "egress": {"default": "deny"},
            "ingress": {"default": "deny", "hostLoopback": "deny"},
        },
        "ui": {"disable": False, "clipboard": "none", "injection": False},
        "processContainer": {
            "ui": {
                "isolation": "container",
                "systemSettings": "none",
                "desktopSystemControl": False,
                "ime": False,
            }
        },
        "telemetry": {"enabled": False},
    }


class _ExecutorDirectory(TemporaryDirectory):
    """监督进程退出后映像文件仍可能短暂被占用。只重试私有目录清理。"""

    def cleanup(self):
        for attempt in range(7):
            try:
                return super().cleanup()
            except OSError as exc:
                if getattr(exc, "winerror", None) != 32 or attempt == 6:
                    raise
                time.sleep(0.025 * 2**attempt)


def run_wxc(
    executable: Path,
    base: Path,
    filesystem: dict,
    argv: list[str],
    *,
    cwd: str,
    env: dict[str, str],
    timeout: int,
    label: str,
    limit: int,
) -> str:
    if not executable.is_absolute() or not executable.is_file():
        raise BuildError("wxc-exec 需要官方执行器的绝对路径")
    # 复制到授权范围外的本次私有目录，核对实际将执行的字节。配置也留在沙箱外。
    with _ExecutorDirectory(prefix="mei-wxc-") as tmp:
        binary = Path(tmp) / "wxc-exec.exe"
        shutil.copyfile(executable, binary)
        with binary.open("rb") as f:
            if hashlib.file_digest(f, "sha256").hexdigest() != _SHA256:
                raise BuildError("wxc-exec 与官方 1.3.0 Windows x64 制品摘要不符")
        config = Path(tmp) / "request.json"
        config.write_text(
            json.dumps(_request(filesystem, argv, cwd, env, timeout)), encoding="utf-8"
        )
        system = Path(os.environ["SystemRoot"])
        cmd = [
            sys.executable,
            "-ISB",
            str(Path(__file__).with_name("_wxc_guard.py")),
            str(base.resolve()),
            Path(cwd).drive,
            str(binary),
            str(config),
            str(timeout),
        ]
        host = {
            "SystemRoot": str(system),
            "PATH": str(system / "System32"),
            "TEMP": tmp,
            "TMP": tmp,
        }
        # 执行器需要用户会话信息，配方环境严格使用 request 中的显式列表。
        for key in ("USERPROFILE", "LOCALAPPDATA", "APPDATA", "WINDIR"):
            if key in os.environ:
                host[key] = os.environ[key]
        with subprocess.Popen(
            cmd, env=host, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT
        ) as guard:
            try:
                # 监督进程绑定 Job 和盘符以后，确认调用方仍在场才启动执行器。
                marker = guard.stdout.read(1)
                if marker == b"\0":
                    guard.stdin.write(b"1")
                    guard.stdin.flush()
                    marker = b""
                output = marker + guard.stdout.read(limit + 1)
            finally:
                guard.stdin.close()
                try:
                    guard.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    guard.kill()
                    guard.wait()
                    raise BuildError(f"{label} 监督进程未能退出") from None
        if len(output) > limit:
            raise BuildError(f"{label} 输出超过 {limit} 字节")
        text = output.decode("utf-8", errors="replace")
        if guard.returncode == 0x10200:
            raise BuildError(f"{label} 超时 ({timeout}s)\n{text[-2000:]}")
        if guard.returncode:
            raise BuildError(f"{label} 离线执行失败 ({guard.returncode})\n{text[-3000:]}")
        return text
