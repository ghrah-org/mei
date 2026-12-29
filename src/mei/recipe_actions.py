# SPDX-License-Identifier: Apache-2.0
"""按已排定的动作顺序离线运行。只挂载系统工具、缓存和本次构建目录。"""

import os
import shutil
import sys
from functools import partial
from pathlib import Path

from mei.build import sha256_file
from mei.component_build import SOURCE_EPOCH
from mei.errors import BuildError
from mei.inputs import input_digest
from mei.native_artifact import execution_target, incompatibility, target_parts
from mei.process import run_bounded
from mei.recipe import Recipe
from mei.staging import _locate

MAX_SECONDS = 600
_FIXED = {
    "TMPDIR": "/tmp",
    "LANG": "C.UTF-8",
    "TZ": "UTC",
    "SOURCE_DATE_EPOCH": str(SOURCE_EPOCH),
    "PYTHONHASHSEED": "0",
    "CI": "true",
    "UV_OFFLINE": "1",
    "UV_PYTHON_DOWNLOADS": "never",
    "PIP_NO_INDEX": "1",
    "npm_config_offline": "true",
    "pnpm_config_package_import_method": "copy",
    "CARGO_NET_OFFLINE": "true",
    "GIT_TERMINAL_PROMPT": "0",
}


def native_platform(target: str) -> str:
    """限定为当前宿主可执行的原生目标。"""
    host = execution_target()
    if incompatibility(target, host):
        raise BuildError(f"构建平台 {host} 不支持原生目标 {target}")
    return "-".join(target_parts(host)[:2])


def _program(name: str) -> Path:
    result = shutil.which(name)
    if not result:
        raise BuildError(f"离线构建缺少工具 {name}")
    return Path(result).absolute()


def _caches(programs: dict[str, Path]) -> dict[str, Path]:
    # 包管理工具的本地缓存需要加锁。既不转发用户配置，也不挂载原始工程。
    cache = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache"))
    data = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share"))
    mounts = {}
    if "uv" in programs:
        mounts[".cache/uv"] = Path(os.environ.get("UV_CACHE_DIR", cache / "uv"))
    if "pnpm" in programs:
        pnpm = Path(os.environ.get("PNPM_HOME", data / "pnpm"))
        mounts.update(
            {
                ".cache/pnpm": cache / "pnpm",
                ".local/share/pnpm/store": pnpm / "store",
                ".local/share/pnpm/package-manager-store": pnpm / "package-manager-store",
            }
        )
    return {k: p.resolve() for k, p in mounts.items() if p.is_dir()}


def _bubblewrap(base: Path, programs: dict[str, Path], caches: dict[str, Path]) -> list[str]:
    if sys.platform != "linux":
        raise BuildError("旧版 Bubblewrap 后端仅支持 Linux")
    cmd = [
        str(_program("bwrap")),
        "--unshare-net",
        "--unshare-pid",
        "--die-with-parent",
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--tmpfs",
        "/tmp",
    ]
    for path in (
        "/usr",
        "/bin",
        "/sbin",
        "/lib",
        "/lib64",
        "/etc/ld.so.cache",
        "/etc/alternatives",
    ):
        if Path(path).exists():
            cmd.extend(["--ro-bind", path, path])
    for path in dict.fromkeys(programs.values()):
        if path.is_relative_to("/usr") or path.is_relative_to("/bin"):
            continue
        binary = path.resolve(strict=True)
        if binary.name.startswith("python") and binary.parent.name == "bin":
            prefix = str(binary.parent.parent)
            cmd.extend(["--ro-bind", prefix, prefix])
            # 前缀内已有 python3 -> python3.15 等相对链接，不能在只读挂载上重建。
            if not path.is_relative_to(prefix):
                cmd.extend(["--symlink", str(binary), str(path)])
        else:
            cmd.extend(["--ro-bind", str(binary), str(path)])
    home = base / "home"
    home.mkdir()
    cmd.extend(["--bind", str(home), "/home/build"])
    for name, location in caches.items():
        (home / name).mkdir(parents=True, exist_ok=True)
        cmd.extend(["--bind", str(location), "/home/build/" + name])
    cmd.extend(
        ["--ro-bind", str(base / "inputs"), "/inputs", "--ro-bind", str(base / "work"), "/work"]
    )
    for source in sorted((base / "work").iterdir()):
        cmd.extend(["--bind", str(source), "/work/" + source.name])
    (base / "work/recipe").mkdir()
    cmd.extend(["--ro-bind", str(base / "inputs/recipe"), "/work/recipe"])
    return cmd


def _patches(cwd: str, args: list[str], base: Path, work: Path) -> list[dict]:
    """按参数顺序记录准备动作直接引用的配方补丁。"""
    found = []
    for arg in args:
        path = Path(os.path.normpath(work / cwd / arg))
        if path.is_relative_to(work / "recipe/patches"):
            relative = path.relative_to(work / "recipe").as_posix()
            file = base / "inputs/recipe" / relative
            if file.is_file():
                found.append({"path": relative, "sha256": sha256_file(file)})
    return found


def _mxc_path(host: str, lxc_exec: Path | None, wxc_exec: Path | None) -> Path:
    """锁定本次构建的官方执行器路径。每次执行前由对应平台核验二进制。"""
    if host == "linux-x86_64" and wxc_exec is None:
        name, option, explicit = "lxc-exec", "--lxc-exec", lxc_exec
    elif host == "windows-x86_64" and lxc_exec is None:
        name, option, explicit = "wxc-exec.exe", "--wxc-exec", wxc_exec
    else:
        raise BuildError(
            f"当前宿主 {host} 不支持所选 MXC 执行器，需要 Linux x64 或 Windows x64 对应制品"
        )
    if explicit is not None:
        if not explicit.is_absolute():
            raise BuildError(f"{option} 需要绝对路径")
        return explicit
    found = shutil.which(name)
    if not found:
        raise BuildError(
            f"未找到 MXC 1.3.0 官方执行器 {name}，请加入 PATH 或用 {option} 指定绝对路径"
        )
    return Path(found).absolute()


def execute_actions(
    recipe: Recipe,
    base: Path,
    *,
    host: str,
    lxc_exec: Path | None = None,
    wxc_exec: Path | None = None,
    bubblewrap: bool = False,
) -> tuple[dict, list[dict], dict[str, str] | None]:
    """工具探测、全部动作和回执共用一次后端选择，失败不切换后端。"""
    if not recipe.tools and not recipe.actions:
        return {}, [], None
    programs = {name: _program(name) for name in recipe.tools}
    if bubblewrap:
        sandbox = _bubblewrap(base, programs, _caches(programs))
        paths = {
            "HOME": "/home/build",
            "MEI_WORK": "/work",
            "MEI_INPUTS": "/inputs",
            "pnpm_config_store_dir": "/home/build/.local/share/pnpm/store",
        }
        mxc = None
        executor = None
    else:
        executable = _mxc_path(host, lxc_exec, wxc_exec)
        if host == "windows-x86_64":
            from mei.recipe_wxc import executor_receipt, prepare_wxc, run_wxc

            filesystem, paths = prepare_wxc(base, programs)
            mxc = partial(run_wxc, executable, base, filesystem)
        else:
            from mei.recipe_mxc import executor_receipt, prepare_mxc, run_lxc

            filesystem, paths = prepare_mxc(base, programs, _caches(programs))
            mxc = partial(run_lxc, executable, base, filesystem)
        executor = executor_receipt()

    if host.startswith("linux-"):
        directories = dict.fromkeys(
            [*(str(p.parent) for p in programs.values()), "/usr/bin", "/bin"]
        )
        paths["PATH"] = os.pathsep.join(directories)

    env = {**_FIXED, **paths, "MEI_TARGET": recipe.target}
    work = Path(paths["MEI_WORK"])

    windows = host.startswith("windows-")
    protected = {key.upper() for key in env} if windows else env.keys()
    for name, action in recipe.actions.items():
        extra = action.get("env", {})
        names = {key.upper() for key in extra} if windows else extra.keys()
        if forbidden := protected & names:
            raise BuildError(f"actions.{name}.env 覆盖受保护变量 {sorted(forbidden)}")

    def run(
        argv: list[str],
        cwd: str,
        label: str,
        timeout: int,
        extra: dict[str, str],
        limit: int = 1048576,
    ) -> str:
        cwd = str(work / cwd)
        if mxc is not None:
            return mxc(argv, cwd=cwd, env=env | extra, timeout=timeout, label=label, limit=limit)
        overrides = [v for k, value in extra.items() for v in ("--setenv", k, value)]
        cmd = [*sandbox, *overrides, "--chdir", cwd, "--", *argv]
        return run_bounded(cmd, env=env, timeout=timeout, label=label, limit=limit)

    tools = {}
    for name, program in programs.items():
        cwd = next(
            (a["cwd"].split("/")[0] for a in recipe.actions.values() if a["argv"][0] == name), "."
        )
        text = run([str(program), "--version"], cwd, f"工具 {name}", 30, {}, 65536)
        if not text.strip():
            raise BuildError(f"无法确定工具版本 {name}")
        tools[name] = {
            "path": str(program),
            "version": text.strip().splitlines()[-1][:256],
            "sha256": sha256_file(program),
        }
    actions = []
    for name, action in recipe.actions.items():
        cwd = action["cwd"]
        tag, _, relative = cwd.partition("/")
        directory = base / ("inputs" if tag == "recipe" else "work") / tag
        try:
            if not _locate(directory, relative).is_dir():
                raise BuildError("需要目录")
        except (OSError, BuildError) as exc:
            raise BuildError(f"actions.{name}.cwd 无效 {cwd} {exc}") from exc
        tool, *args = action["argv"]
        timeout = min(action.get("timeout_seconds", MAX_SECONDS), MAX_SECONDS)
        run(
            [str(programs[tool]), *args],
            cwd,
            f"actions.{name} ({tool})",
            timeout,
            action.get("env", {}),
        )
        actions.append(
            {
                "name": name,
                "phase": action["phase"],
                "cwd": cwd,
                "tool": tool,
                "argv_sha256": input_digest(action["argv"]),
                "patches": _patches(cwd, args, base, work) if action["phase"] == "prepare" else [],
                "timeout_seconds": timeout,
            }
        )
    return tools, actions, executor
