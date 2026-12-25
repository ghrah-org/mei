# SPDX-License-Identifier: Apache-2.0
"""创建原生项目或为现有项目补充独立的组件清单。"""

import json
import re
import shutil
import tempfile
import tomllib
from pathlib import Path

from mei.errors import MeiError
from mei.process import pnpm_command, run_command

TOOLCHAINS = {"uv": "pyproject.toml", "pnpm": "package.json", "cargo": "Cargo.toml"}
_OUTPUT = "${GHRAH_BUILD_OUTPUT}"


def _detect(directory: Path, toolchain: str | None) -> str:
    candidates = [key for key, name in TOOLCHAINS.items() if (directory / name).is_file()]
    if toolchain:
        if toolchain not in candidates:
            raise MeiError(f"{directory} 缺少 {TOOLCHAINS[toolchain]}")
        return toolchain
    if not candidates:
        raise MeiError(f"{directory} 未找到原生项目清单，请先用原生工具初始化项目")
    if len(candidates) != 1:
        raise MeiError(f"发现多个原生项目，请用 --toolchain 选择 {' / '.join(candidates)}")
    return candidates[0]


def _create_native(directory: Path, toolchain: str, name: str) -> None:
    """在临时目录运行原生初始化命令，不修改调用者所在的工作区。"""
    directory.mkdir()
    if toolchain == "uv":
        commands = [
            [
                "uv",
                "init",
                "--package",
                "--build-backend",
                "hatch",
                "--no-workspace",
                "--author-from",
                "none",
                "--vcs",
                "none",
                "--name",
                name,
            ]
        ]
    elif toolchain == "cargo":
        commands = [["cargo", "init", "--bin", "--vcs", "none", "--name", name]]
    else:
        # 普通 pnpm init 会自动填写 ISC。使用精简模板，让作者选择授权。
        commands = [
            [*pnpm_command(), "init", "--bare", "--yes", "--no-init-package-manager"],
            [*pnpm_command(), "pkg", "set", f"name={name}", "version=0.1.0"],
        ]
    for command in commands:
        run_command(command, cwd=directory)


def _metadata(directory: Path, toolchain: str) -> tuple[str, str]:
    from mei.manifest import _load

    path = directory / TOOLCHAINS[toolchain]
    if path.is_symlink() or not path.is_file():
        raise MeiError(f"原生清单必须是普通文件: {path}")
    data = _load(path, json_document=toolchain == "pnpm")
    section = {"uv": "project", "cargo": "package"}.get(toolchain)
    package = data.get(section) if section else data
    if (
        not isinstance(package, dict)
        or not isinstance(name := package.get("name"), str)
        or not name.strip()
    ):
        raise MeiError(f"{path} 缺少原生包名，请选择具体项目而非工作区根目录")
    version = package.get("version")
    return name, version if isinstance(version, str) else "0.1.0"


def _default_id(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")


def component_version(version: str, toolchain: str) -> str:
    """把 Python 预发布版本转换为组件 SemVer，其余原生版本保留原写法。"""
    if toolchain == "uv":
        match = re.fullmatch(r"(\d+\.\d+\.\d+)(a|b|rc)(\d+)", version)
        if match:
            tag = {"a": "alpha", "b": "beta", "rc": "rc"}[match[2]]
            return f"{match[1]}-{tag}.{match[3]}"
    return version


def _recipe(toolchain: str, name: str) -> tuple[dict, dict]:
    if toolchain == "uv":
        return {"backend": "uv", "member": name}, {"format": "wheel", "path": "*.whl"}
    if toolchain == "pnpm":
        argv = ["pnpm", "pack", "--pack-destination", _OUTPUT]
        return {"backend": "command", "argv": argv}, {"format": "npm", "path": "*.tgz"}
    argv = ["cargo", "package", "--no-verify", "--allow-dirty", "--target-dir", _OUTPUT]
    return {"backend": "command", "argv": argv}, {"format": "crate", "path": "package/*.crate"}


def _manifest(
    project: Path,
    destination: Path,
    toolchain: str,
    component_id: str | None,
    version: str | None,
    license_expression: str | None,
) -> tuple[str, dict]:
    from mei.component import component_license, relative_path, source_root
    from mei.manifest import ManifestError, validate_toml

    name, native_version = _metadata(project, toolchain)
    path = destination / "component.toml"
    header = {
        "kind": "component",
        "schema": 4,
        "id": component_id if component_id is not None else _default_id(name),
        "version": version if version is not None else component_version(native_version, toolchain),
    }
    if license_expression is not None:
        header["license"] = component_license(license_expression, path)
    recipe, artifact = _recipe(toolchain, name)
    task = {"backend.id": recipe.pop("backend"), "backend.schema": 1}
    task.update({f"backend.options.{key}": value for key, value in recipe.items()})
    cwd = destination.relative_to(source_root(path)).as_posix()
    relative_path(cwd, "tasks.package.cwd", allow_dot=True)
    if cwd != ".":
        task["cwd"] = cwd

    # 这里只写固定键及字符串、整数和字符串数组，值的转义不能依赖原生包名。
    lines = []
    for heading, fields in [
        ("", header),
        ("tasks.package", {"phase": "build", **task}),
        ("artifacts.package", {"kind": "package", "task": "package", **artifact}),
    ]:
        if heading:
            lines.extend(["", f"[{heading}]"])
        lines.extend(
            f"{key} = {json.dumps(value, ensure_ascii=False)}" for key, value in fields.items()
        )
    content = "\n".join(lines) + "\n"
    try:
        validate_toml(tomllib.loads(content), "component", path, 4)
    except ManifestError as exc:
        raise ManifestError(f"{exc}。可用 --id 和 --version 显式设置组件身份") from exc
    return content, {**header, "toolchain": toolchain, "manifest": str(path)}


def initialize(
    path: Path,
    *,
    create: bool,
    toolchain: str | None = None,
    component_id: str | None = None,
    version: str | None = None,
    license_expression: str | None = None,
) -> dict:
    """新建项目或仅补清单。已有路径、原生清单和组件声明均不覆盖。"""
    path = path.expanduser()
    if path.is_symlink():
        raise MeiError(f"目标目录不能是符号链接: {path}")
    destination = path.resolve()
    if create:
        if destination.exists():
            raise MeiError(f"目标已存在: {destination}，已有项目请使用 mei init")
        toolchain = toolchain or "uv"
        name = component_id if component_id is not None else _default_id(destination.name)
        if not re.fullmatch(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*", name):
            raise MeiError("无法生成有效的组件 ID，请使用 --id 指定小写字母开头的名称")
        with tempfile.TemporaryDirectory(prefix="mei-new-") as scratch:
            staging = Path(scratch) / "project"
            _create_native(staging, toolchain, name)
            content, result = _manifest(
                staging, destination, toolchain, name, version, license_expression
            )
            with (staging / "component.toml").open("x", encoding="utf-8") as output:
                output.write(content)
            shutil.copytree(staging, destination)
        return result

    if not destination.is_dir():
        raise MeiError(f"项目目录不存在: {destination}")
    manifest = destination / "component.toml"
    if manifest.exists() or manifest.is_symlink():
        raise MeiError(f"组件清单已存在: {manifest}")
    toolchain = _detect(destination, toolchain)
    content, result = _manifest(
        destination, destination, toolchain, component_id, version, license_expression
    )
    with manifest.open("x", encoding="utf-8") as output:
        output.write(content)
    return result
