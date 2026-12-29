# SPDX-License-Identifier: Apache-2.0
"""组件、服务和发行版清单的离线校验与依赖检查。"""

from __future__ import annotations

import json
import tomllib
from importlib.resources import files
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator, validators
from referencing import Registry, Resource

from mei.errors import MeiError

_MAX_BYTES = 1024 * 1024
StrictIntegerValidator = validators.extend(
    Draft202012Validator,
    type_checker=Draft202012Validator.TYPE_CHECKER.redefine(
        "integer", lambda _checker, value: type(value) is int
    ),
)


class ManifestError(MeiError):
    """清单格式、路径或引用不合法。"""

    exit_code = 3


def load_document(path: Path, *, json_document: bool = False) -> dict[str, Any]:
    """读取一个受大小限制的清单。"""
    return read_document_bytes(path, json_document=json_document)[0]


def read_document_bytes(path: Path, *, json_document: bool = False) -> tuple[dict[str, Any], bytes]:
    """读取受大小限制的清单对象。"""
    try:
        if path.stat().st_size > _MAX_BYTES:
            raise ManifestError(f"{path}: 文件超过 {_MAX_BYTES} 字节")
        content = path.read_bytes()
        raw = content.decode("utf-8")
        data = json.loads(raw) if json_document else tomllib.loads(raw)
    except (OSError, ValueError) as exc:
        raise ManifestError(f"{path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ManifestError(f"{path}: 顶层必须是对象")
    return data, content


def _within(root: Path, value: str, *, directory: bool = False) -> Path:
    path = (root / value).resolve()
    if not path.is_relative_to(root):
        raise ManifestError(f"{root}: 路径越界: {value}")
    if not (path.is_dir() if directory else path.is_file()):
        raise ManifestError(f"{root}: 路径不存在或类型不符: {value}")
    return path


def _validate(
    data: dict[str, Any], kind: str, path: Path, *, version: int, bound: bool = False
) -> None:
    if kind == "service" and version in (1, 2):
        from mei.service import validate_schema

        validate_schema(data, path)
        return
    resource = files("mei").joinpath("schemas", f"{kind}-v{version}.json")
    schema = json.loads(resource.read_text(encoding="utf-8"))
    if bound and kind == "distribution" and version == 4:
        # 已绑定的包图只复用装配字段规则，来源由 distribution-lock 单独核验。
        schema["properties"]["components"] = {"type": "object"}
    registry = Registry()
    validator_type = Draft202012Validator
    if kind == "packaging" and version == 3:
        validator_type = StrictIntegerValidator
        shared = json.loads(files("mei").joinpath("schemas/package-contracts-v1.json").read_bytes())
        registry = registry.with_resource(shared["$id"], Resource.from_contents(shared))
    elif kind in ("component", "distribution") and version in (3, 4):
        validator_type = StrictIntegerValidator
        dependencies = ("toml-types-v1.json",)
        if version == 4:
            dependencies += (f"{kind}-v3.json",)
        elif kind == "component":
            dependencies += ("component-v2.json",)
        for name in dependencies:
            local = json.loads(files("mei").joinpath("schemas", name).read_text())
            registry = registry.with_resource(
                f"https://schemas.ghrah.invalid/{name}", Resource.from_contents(local)
            )
    validator = validator_type(schema, registry=registry)
    errors = sorted(validator.iter_errors(data), key=lambda e: str(e.path))
    if errors:
        error = errors[0]
        field = ".".join(str(part) for part in error.absolute_path) or "<root>"
        raise ManifestError(f"{path}:{field}: {error.message}")


def validate_toml(data: dict[str, Any], kind: str, path: Path, version: int) -> None:
    """离线核对显式选中的新 TOML 契约。"""
    if data.get("kind") != kind:
        raise ManifestError(f"{path}:kind: 需要 {kind!r}，实际为 {data.get('kind')!r}")
    actual = data.get("schema")
    if type(actual) is not int or actual != version:
        raise ManifestError(f"{path}:schema: 需要整数 {version}，实际为 {actual!r}")
    _validate(data, kind, path, version=version)


def resolve_reference(mapping: dict, key: str, label: str) -> Any:
    """按名称解析引用，缺失时报告字段位置。"""
    if key not in mapping:
        raise ManifestError(f"{label}: 未定义引用 {key!r}")
    return mapping[key]


def check_acyclic(graph: dict[str, set[str]], label: str) -> None:
    """检查已解析的本地依赖图是否有环。"""
    active: set[str] = set()
    done: set[str] = set()

    def visit(node: str) -> None:
        if node in active:
            raise ManifestError(f"{label}: 依赖成环，涉及 {node}")
        if node in done:
            return
        active.add(node)
        for dep in sorted(graph[node]):
            visit(dep)
        active.remove(node)
        done.add(node)

    for node in sorted(graph):
        visit(node)


_load = load_document
_reference = resolve_reference
_acyclic = check_acyclic
