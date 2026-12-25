# SPDX-License-Identifier: Apache-2.0
"""核定构建输入，生成组件及制品指纹。"""

import hashlib
import json
import os
import platform
import shutil
import stat
import sys
import sysconfig
from pathlib import Path

from mei.build import _sha256_file
from mei.component import Component, load_component, relative_path
from mei.component_build import SOURCE_EPOCH
from mei.errors import BuildError
from mei.native_artifact import host_target

_FINGERPRINT_VERSION = 2


def input_digest(value: object) -> str:
    """对可排序的 JSON 输入计算稳定指纹。"""
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _tree_files(path: Path) -> list[Path]:
    if path.is_symlink() or not path.is_dir():
        return [path]
    result = [path]
    for base, directories, files in path.walk():
        result.extend(base / name for name in (*directories, *files))
    return result


def _file_identity(path: Path, root: Path) -> tuple:
    mode = stat.S_IMODE(path.lstat().st_mode)
    name = path.relative_to(root).as_posix()
    if path.is_symlink():
        return name, "link", os.readlink(path)
    if path.is_dir():
        return name, "dir", mode
    if path.is_file():
        return name, "file", mode, _sha256_file(path)
    raise BuildError(f"不支持的构建输入文件类型: {name}")


def _selected_source(component: Component) -> set[Path]:
    root = component.root
    build = component.data["build"]
    files = {component.path}
    files.update(root / path for path in component.constraints)
    for pattern in build["source_inputs"]:
        relative_path(pattern, f"{component.path}:build.source_inputs")
        matches = list(root.glob(pattern))
        if not matches:
            raise BuildError(f"{component.path}:build.source_inputs: 没有匹配的输入 {pattern!r}")
        for match in matches:
            files.update(_tree_files(match))
    files.discard(root)
    for path in tuple(files):
        for parent in path.parents:
            if parent == root:
                break
            if parent.is_symlink():
                raise BuildError(
                    f"{component.path}: 源码选区经过链接目录 {parent.relative_to(root)}"
                )
            files.add(parent)
    for path in files:
        if path.is_symlink():
            target = path.resolve()
            if Path(os.readlink(path)).is_absolute() or target not in files:
                raise BuildError(
                    f"{component.path}: 源码链接目标须在选区内 {path.relative_to(root)}"
                )
    return files


def scope_snapshot(component: Component, root: Path) -> tuple[Component, str]:
    """复制输入选区，按实际执行快照计算源码指纹。"""
    files = sorted(_selected_source(component))
    root.mkdir()
    for path in files:
        dest = root / path.relative_to(component.root)
        if path.is_dir() and not path.is_symlink():
            dest.mkdir()
        else:
            shutil.copy2(path, dest, follow_symlinks=False)
    for path in reversed(files):
        dest = root / path.relative_to(component.root)
        if dest.is_dir() and not dest.is_symlink():
            shutil.copymode(path, dest)
        if not dest.is_symlink():
            os.utime(dest, (SOURCE_EPOCH, SOURCE_EPOCH))
    os.utime(root, (SOURCE_EPOCH, SOURCE_EPOCH))
    manifest = root / component.path.relative_to(component.root)
    result = load_component(manifest, root=root)
    identities = [_file_identity(root / path.relative_to(component.root), root) for path in files]
    return result, input_digest(identities)


def artifact_digest(directory: Path, record: dict) -> str:
    """识别使用者实际可见的制品，同步覆盖路径、原生属性和目录内容。"""
    results = {}
    for name, artifact in sorted(record["artifacts"].items()):
        root = directory / artifact["path"]
        directories = [
            (path.relative_to(directory).as_posix(), stat.S_IMODE(path.stat().st_mode))
            for path in sorted(_tree_files(root))
            if path.is_dir() and not path.is_symlink()
        ]
        results[name] = {
            **{
                key: artifact[key]
                for key in ("kind", "path", "format", "target", "abi", "version", "files")
                if key in artifact
            },
            "directories": directories,
        }
    return input_digest({"target": record["target"], "artifacts": results})


def build_environment(component: Component) -> dict[str, str]:
    """向声明选区的组件转发已知工具设置和显式环境输入。"""
    names = set(component.data["build"].get("env_inputs", []))
    names.update(
        {
            "PATH",
            "HOME",
            "USERPROFILE",
            "SYSTEMROOT",
            "WINDIR",
            "COMSPEC",
            "PATHEXT",
            "XDG_CACHE_HOME",
            "XDG_CONFIG_HOME",
            "XDG_DATA_HOME",
            "XDG_RUNTIME_DIR",
            "SSL_CERT_FILE",
            "SSL_CERT_DIR",
            "HTTP_PROXY",
            "HTTPS_PROXY",
            "NO_PROXY",
            "http_proxy",
            "https_proxy",
            "no_proxy",
            "CC",
            "CXX",
            "AR",
            "CFLAGS",
            "CXXFLAGS",
            "CPPFLAGS",
            "LDFLAGS",
            "PKG_CONFIG_PATH",
            "LD_LIBRARY_PATH",
            "MACOSX_DEPLOYMENT_TARGET",
        }
    )
    prefixes = ("UV_", "PNPM_", "NPM_CONFIG_", "npm_config_", "NODE_", "PIP_", "CARGO_", "RUST")
    return {
        **{k: v for k, v in os.environ.items() if k in names or k.startswith(prefixes)},
        "SOURCE_DATE_EPOCH": str(SOURCE_EPOCH),
        "TZ": "UTC",
        "PYTHONHASHSEED": "0",
    }


def build_fingerprint(
    component: Component,
    source_digest: str,
    records: dict,
    dependencies: dict,
    environment: dict,
    binaries: dict[Path, str],
) -> str:
    """生成版本化缓存键，仅记录环境摘要。"""
    tools = {}
    for record in records.values():
        for name in record["tools"]:
            path = Path(shutil.which(name) or name).resolve(strict=True)
            if path not in binaries:
                binaries[path] = _sha256_file(path)
            tools[name] = binaries[path]
    return input_digest(
        {
            "schema": _FINGERPRINT_VERSION,
            "id": component.data["id"],
            "target": host_target(),
            "platform": [platform.libc_ver(), sysconfig.get_platform()],
            "python": [
                platform.python_version(),
                sys.implementation.name,
                sysconfig.get_config_var("SOABI"),
            ],
            "source": source_digest,
            "tools": tools,
            "tasks": records,
            "environment": input_digest(environment),
            "dependencies": dependencies,
        }
    )
