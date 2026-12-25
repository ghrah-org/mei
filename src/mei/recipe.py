# SPDX-License-Identifier: Apache-2.0
"""解析打包工程。选择目标和动作顺序时不取源、不运行命令。"""

import hashlib
from dataclasses import dataclass
from graphlib import CycleError, TopologicalSorter
from heapq import heappop, heappush
from pathlib import Path

from mei.errors import MeiError
from mei.manifest import ManifestError, read_document_bytes, validate_toml
from mei.native_artifact import target_parts
from mei.package_contract import check_format, check_path, check_relations, check_structure

_PHASE = {"prepare": 0, "build": 1, "check": 2}


@dataclass(frozen=True)
class Recipe:
    """一次明确目标的生效配方，保留原始暂存规则下标用于诊断。"""

    path: Path
    target: str
    sources: dict[str, dict]
    tools: list[str]
    actions: dict[str, dict]
    stage: dict[int, dict]
    packages: dict[str, dict]
    sha256: str

    @property
    def root(self) -> Path:
        return self.path.parent.parent


def _target(value: str) -> str:
    result = "-".join(target_parts(value))
    check_structure("target", result)
    return result


def _targets(values: list[str], label: str) -> set[str]:
    normalized = {_target(v) for v in values}
    if len(values) != len(normalized):
        raise ManifestError(f"{label}: 目标规范化后重复")
    return normalized


def _select(items, targets: set[str], target: str, label: str) -> dict:
    selected = {}
    for key, item in items:
        allowed = targets
        if "targets" in item:
            field = f"{label}.{key}.targets"
            allowed = _targets(item["targets"], field)
            if not allowed <= targets:
                raise ManifestError(f"{field}: 超出工程目标 {sorted(allowed - targets)}")
        if target in allowed:
            selected[key] = {k: v for k, v in item.items() if k != "targets"}
    return selected


def _path(value: str, label: str, *, pattern: bool = False, directory: bool = False) -> None:
    name = value.removesuffix("/") if directory else value
    if "*" in name:
        if (
            not pattern
            or value.endswith("/")
            or name.count("*") != 1
            or "*" in name.rpartition("/")[0]
        ):
            raise ManifestError(f"{label}: 只允许文件名中的单个 *，收到 {value!r}")
        name = name.replace("*", "__match__")
    try:
        check_path(name)
    except MeiError as exc:
        raise ManifestError(f"{label}: {exc}") from exc


def _source_path(value: str, sources: dict, label: str) -> None:
    root = value.partition("/")[0]
    if root != "recipe" and root not in sources:
        raise ManifestError(f"{label}: 未声明来源 {root!r}")


def _actions(actions: dict, sources: dict, tools: list[str]) -> dict:
    graph = TopologicalSorter()
    for name, action in actions.items():
        label = f"actions.{name}"
        _path(action["cwd"], label + ".cwd")
        _source_path(action["cwd"], sources, label + ".cwd")
        if action["argv"][0] not in tools:
            raise ManifestError(f"{label}.argv: 未声明工具 {action['argv'][0]!r}")
        needs = action.get("needs", [])
        for dep in needs:
            if dep not in actions:
                raise ManifestError(f"{label}.needs: 依赖不存在或被目标筛掉 {dep}")
            if _PHASE[actions[dep]["phase"]] > _PHASE[action["phase"]]:
                raise ManifestError(f"{label}.needs: 依赖后续阶段 {dep}")
        graph.add(name, *needs)
    try:
        graph.prepare()
    except CycleError as exc:
        raise ManifestError(f"actions: 依赖成环 {' → '.join(exc.args[1])}") from exc
    ready = []
    ordered = {}
    while graph.is_active():
        for key in graph.get_ready():
            heappush(ready, (_PHASE[actions[key]["phase"]], key))
        _, key = heappop(ready)
        ordered[key] = actions[key]
        graph.done(key)
    return ordered


def _check_stage(stage: dict, sources: dict) -> None:
    for i, rule in stage.items():
        label = f"stage[{i}]"
        source, dest = rule["from"], rule["to"]
        _path(source, label + ".from", pattern=True, directory=True)
        _source_path(source, sources, label + ".from")
        _path(dest, label + ".to", directory=True)
        if "/" not in source or dest.endswith("/") != (source.endswith("/") or "*" in source):
            raise ManifestError(f"{label}: 来源与目标类型不匹配 {source!r} → {dest!r}")
        if source.endswith("/") and rule.get("executable"):
            raise ManifestError(f"{label}.executable: 禁止对整目录赋予执行位")


def _package(name: str, pkg: dict) -> None:
    label = f"packages.{name}"
    for field in ("requires", "conflicts"):
        pkg.setdefault(field, []).sort(key=lambda r: r["id"])
    check_relations({"id": name, **pkg})
    hooks = pkg.setdefault("hooks", {})
    if hooks:
        script = hooks["postinst"]["path"]
        _path(script, label + ".hooks.postinst.path")
        if not script.startswith("scripts/"):
            raise ManifestError(f"{label}.hooks.postinst.path: 须位于 scripts/ 下")
        if ".git" in script.casefold().split("/"):
            raise ManifestError(f"{label}.hooks.postinst.path: 不能读取仓库内部状态")
    if not pkg["files"] and (not pkg["requires"] or hooks):
        raise ManifestError(f"{label}.files: 仅无脚本且有依赖的元包可为空")
    keys = {}
    for i, rule in enumerate(pkg["files"]):
        field = f"{label}.files[{i}]"
        path = rule["path"]
        _path(path, field + ".path", pattern=True, directory=True)
        directory = path.endswith("/")
        if "members" in rule and not directory:
            raise ManifestError(f"{field}: members 仅适用于目录")
        if directory and "export" in rule and "members" not in rule:
            raise ManifestError(f"{field}: 公开目录须声明完整 members")
        for member in rule.get("members", []):
            _path(member, field + ".members")
        key = rule.get("name") or rule.get("export")
        if "format" in rule:
            check_format(rule["format"], directory, key, field)
        if key:
            if key in keys:
                raise ManifestError(f"{field}: 包内键 {key} 与 {keys[key]} 重复")
            keys[key] = field


def _parse(path: Path, target: str | None) -> Recipe:
    data, raw = read_document_bytes(path)
    validate_toml(data, "packaging", path, 3)
    targets = _targets(data["targets"], "targets")
    if target is None:
        if len(targets) != 1:
            raise ManifestError("多目标工程须指定 --target")
        target = next(iter(targets))
    target = _target(target)
    if target not in targets:
        raise ManifestError(f"目标 {target} 未在 targets 声明")
    sources = data.get("sources", {})
    for name, source in sources.items():
        label = f"sources.{name}"
        if "path" in source and not (source["kind"] == "local" and source["path"] == "."):
            _path(source["path"], label + ".path")
        for entry in source.get("include", []):
            _path(entry, label + ".include", directory=True)
    tools = data.get("build", {}).get("tools", [])
    actions = _select(data.get("actions", {}).items(), targets, target, "actions")
    stage = _select(enumerate(data.get("stage", [])), targets, target, "stage")
    packages = _select(sorted(data["packages"].items()), targets, target, "packages")
    if not packages:
        raise ManifestError(f"{target}: 没有生效输出包")
    _check_stage(stage, sources)
    for name, pkg in packages.items():
        _package(name, pkg)
        if pkg["files"] and not stage:
            raise ManifestError(f"packages.{name}: 缺少生效的 stage")
    return Recipe(
        path,
        target,
        sources,
        tools,
        _actions(actions, sources, tools),
        stage,
        packages,
        hashlib.sha256(raw).hexdigest(),
    )


def load_recipe(entry: Path, *, target: str | None = None) -> Recipe:
    """只读工程根下的 ghrah/recipe.toml 或显式指定的 ghrah 目录内配方。"""
    path = entry.expanduser().absolute()
    if path.is_dir():
        path = path / "ghrah" / "recipe.toml"
    if (
        path.parent.name != "ghrah"
        or not path.is_file()
        or any(p.is_symlink() or p.is_junction() for p in (path, path.parent))
    ):
        raise ManifestError(f"{path}: 需要 ghrah/ 下的普通配方文件")
    try:
        return _parse(path, target)
    except (MeiError, RecursionError) as exc:
        raise ManifestError(f"{path} ({target or '配方目标'}): {exc}") from exc
