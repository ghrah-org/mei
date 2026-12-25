# SPDX-License-Identifier: Apache-2.0
"""单组件包的静态关系、维护脚本和交付记录。写包和读包共用同一套检查。"""

import hashlib
import json
import re
from importlib.resources import files
from pathlib import Path, PurePosixPath

from mei.component import delivery_path
from mei.errors import MeiError
from mei.manifest import validate_toml

_TYPES = json.loads(files("mei").joinpath("schemas/toml-types-v1.json").read_text())["$defs"]
_ID = re.compile(_TYPES["id"]["pattern"])
_VERSION = re.compile(_TYPES["version"]["pattern"])
SHA256 = re.compile("[0-9a-f]{64}")
_WRITES = {"preinst": [], "postinst": ["staging"], "prerm": [], "postrm": ["derived"]}
_DEFAULTS = {"revision": 1, "requires": [], "conflicts": [], "hooks": {}}


def _require(ok, message: str):
    if not ok:
        raise MeiError(message)


def _fields(value, required, label, optional=()):
    _require(isinstance(value, dict), f"{label} 必须是对象")
    missing = set(required) - value.keys()
    extra = value.keys() - set(required) - set(optional)
    _require(not missing, f"{label} 缺少字段 {sorted(missing)}")
    _require(not extra, f"{label} 含未知字段 {sorted(extra)}")


def _positive(value) -> bool:
    return type(value) is int and value > 0


def _matches(pattern, value) -> bool:
    return isinstance(value, str) and bool(pattern.fullmatch(value))


def canonical_path(name: str) -> PurePosixPath:
    _require(isinstance(name, str), "文件路径必须是字符串")
    path = delivery_path(name, "软件包")
    _require(name == path.as_posix(), f"非规范路径 {name!r}")
    return path


def version_terms(expression: str, label: str) -> list[tuple[str, str]]:
    """拆开已声明的交集，禁止按 Python 包版本解释组件版本。"""
    _require(isinstance(expression, str), f"{label} 版本表达式必须是字符串")
    terms = []
    for term in expression.split(","):
        match = re.fullmatch(r"(>=|<=|=|>|<)[ \t]*(\S+)", term.strip(" \t"))
        _require(match and _VERSION.fullmatch(match[2]), f"{label} 版本表达式无效 {expression!r}")
        terms.append((match[1], match[2]))
    return terms


def _relation(item, label):
    _fields(item, {"id", "version"}, label, {"revision"})
    _require(_matches(_ID, item["id"]), f"{label} 组件 ID 无效")
    terms = version_terms(item["version"], label)
    if "revision" in item:
        _require(
            len(terms) == 1 and terms[0][0] == "=" and _positive(item["revision"]),
            f"{label} 仅精确版本可指定正整数 revision",
        )


def check_options(options: dict, *, packaged: bool) -> dict:
    """源 TOML 可省略默认项，归档必须完整声明，并额外绑定每个脚本的摘要。"""
    if not packaged:
        options = {**_DEFAULTS, **options}
    _fields(options, _DEFAULTS, "软件包")
    _require(_positive(options["revision"]), "revision 必须是正整数")
    for key in ("requires", "conflicts"):
        _require(isinstance(options[key], list), f"{key} 必须是数组")
        for index, item in enumerate(options[key]):
            _relation(item, f"{key}[{index}]")
    hooks = options["hooks"]
    _fields(hooks, (), "hooks", _WRITES)
    for name, hook in hooks.items():
        label = f"hooks.{name}"
        required = {"path", "runner", "timeout_seconds", "writes"}
        if packaged:
            required.add("sha256")
        _fields(hook, required, label)
        path = canonical_path(hook["path"])
        _require(path.parts[0] == "scripts" and path.suffix == ".py", f"{label} 需要 scripts/*.py")
        _require(hook["runner"] == "python3.15", f"{label} 不支持此 runner")
        _require(_positive(hook["timeout_seconds"]), f"{label} timeout_seconds 必须是正整数")
        _require(hook["writes"] in ([], _WRITES[name]), f"{label} 写入范围 writes 无效")
        if packaged:
            _require(_matches(SHA256, hook["sha256"]), f"{label} sha256 无效")
    return options


def package_record(record: dict, raw: bytes, options: dict) -> dict:
    return {
        "kind": "component-package",
        "schema": 1,
        **{key: record[key] for key in ("id", "version", "target")},
        "manifest_sha256": hashlib.sha256(raw).hexdigest(),
        **options,
    }


def check_identity(record: dict):
    _require(
        _matches(_ID, record["id"]) and _matches(_VERSION, record["version"]),
        "组件 ID 或 SemVer 版本无效",
    )
    _require(
        _matches(re.compile("[a-z][a-z0-9_]*-[a-z0-9_-]+"), record["target"]), "组件 target 无效"
    )


def check_package(meta: dict, record: dict, raw: bytes):
    expected = package_record(record, raw, {})
    _fields(meta, expected.keys() | _DEFAULTS.keys(), "package.json")
    _require(type(meta["schema"]) is int, "包 schema 必须是整数")
    for key, value in expected.items():
        _require(meta[key] == value, f"package.json 的 {key} 不匹配")
    check_options({key: meta[key] for key in _DEFAULTS}, packaged=True)


def payload_files(record: dict) -> dict[str, dict]:
    """先验证不可信的文件表，任何交付路径都要在访问文件前检查。"""
    _fields(
        record,
        {
            "kind",
            "schema",
            "component_schema",
            "id",
            "version",
            "target",
            "artifacts",
            "commit",
            "manifest_sha256",
            "dependency_manifests",
            "tasks",
            "providers",
        },
        "manifest.json",
        {"license"},
    )
    _require(
        record["kind"] == "component" and _positive(record["schema"]) and record["schema"] == 1,
        "需要组件交付记录 Schema 1",
    )
    check_identity(record)
    _require(_matches(SHA256, record["manifest_sha256"]), "组件清单摘要无效")
    _require(
        _matches(re.compile("[0-9a-f]{40}(?:[0-9a-f]{24})?"), record["commit"]), "组件提交编号无效"
    )
    deps = record["dependency_manifests"]
    _require(
        isinstance(deps, dict)
        and all(_matches(_ID, k) and _matches(SHA256, v) for k, v in deps.items()),
        "构建依赖摘要无效",
    )
    _require(
        isinstance(record["tasks"], dict) and record["providers"] == {},
        "组件 Schema 3 或 4 需要任务记录且 providers 必须为空",
    )
    for name, task in record["tasks"].items():
        _fields(task, {"executed_as", "tools"}, f"tasks.{name}")
        _require(
            _matches(_ID, name)
            and task["executed_as"] == name
            and isinstance(task["tools"], dict)
            and all(v is None or isinstance(v, str) for v in task["tools"].values()),
            f"tasks.{name} 构建任务记录无效",
        )
    artifacts = record["artifacts"]
    _require(isinstance(artifacts, dict), "artifacts 必须是对象")
    specs = {}
    payload = {}
    for name, artifact in artifacts.items():
        label = f"artifacts.{name}"
        _require(isinstance(artifact, dict) and "path" in artifact, f"{label} 缺少制品路径")
        base = canonical_path(artifact["path"])
        canonical_path(artifact.get("source"))
        if "task" in artifact:
            _require(
                _matches(_ID, artifact["task"]) and artifact["task"] in record["tasks"],
                f"{label} 对应的构建任务不存在",
            )
        if "destination" in artifact:
            _require(canonical_path(artifact["destination"]) == base, f"{label} 交付路径不匹配")
        specs[name] = {k: v for k, v in artifact.items() if k not in {"source", "files", "version"}}
        entries = artifact.get("files")
        _require(isinstance(entries, list) and entries, f"{label} 需要非空文件表")
        for entry in entries:
            if isinstance(entry, dict) and "link" in entry:
                raise MeiError(f"{label} 暂不支持符号链接")
            _fields(entry, {"mode", "path", "sha256"}, label)
            path = canonical_path(entry["path"])
            _require(
                path.is_relative_to(base) and path.as_posix() not in payload,
                f"{label} 文件重复或越界 {path}",
            )
            mode = entry["mode"]
            _require(type(mode) is int and 0 <= mode <= 0o777, f"{path} 权限无效")
            _require(_matches(SHA256, entry["sha256"]), f"{path} 摘要无效")
            payload[entry["path"]] = entry
    # 交付记录把原制品规范和构建结果存放在同一对象内，只将规范部分送回组件校验器。
    validate_toml(
        {
            "kind": "component",
            "schema": record["component_schema"],
            "id": record["id"],
            "version": record["version"],
            "artifacts": specs,
        },
        "component",
        Path("manifest.json"),
        4 if record["component_schema"] == 4 else 3,
    )
    return payload
