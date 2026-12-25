# SPDX-License-Identifier: Apache-2.0
"""读取独立组件清单，检查引用并生成静态构建计划。"""

from __future__ import annotations

import ntpath
from dataclasses import dataclass
from graphlib import CycleError, TopologicalSorter
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

from packaging.licenses import InvalidLicenseExpression, canonicalize_license_expression
from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.version import InvalidVersion, Version

from mei.manifest import (
    ManifestError,
    _load,
    _reference,
    _validate,
    _within,
    validate_toml,
)

PHASES = ("prepare", "build", "check")


def component_license(value: object, path: Path) -> str:
    """校验并规范化组件显式声明的 SPDX 表达式，不推断缺失的授权。"""
    if not isinstance(value, str):
        raise ManifestError(f"{path}:license: 需要 SPDX 许可证表达式字符串")
    try:
        return canonicalize_license_expression(value)
    except InvalidLicenseExpression as exc:
        raise ManifestError(f"{path}:license: 无效的 SPDX 许可证表达式: {exc}") from exc


def source_root(path: Path) -> Path:
    """按清单所在 Git 仓定位源码根，独立目录使用清单父目录。"""
    return next(
        (
            parent
            for parent in path.parents
            if (parent / ".git").is_file() or (parent / ".git" / "HEAD").is_file()
        ),
        path.parent,
    )


def relative_path(
    value: str, label: str, *, allow_dot: bool = False, allow_parent: bool = False
) -> PurePosixPath:
    """校验两种平台都能按相同方式解释的相对路径。"""
    path = PurePosixPath(value)
    if (
        path.is_absolute()
        or PureWindowsPath(value).drive
        or "\\" in value
        or (".." in path.parts and not allow_parent)
        or any(ord(char) < 32 for char in value)
        or (path == PurePosixPath(".") and not allow_dot)
    ):
        raise ManifestError(f"{label}: 无效相对路径 {value!r}")
    return path


def delivery_path(value: str, label: str) -> PurePosixPath:
    """交付路径是普通相对路径，并须可在 Windows 上创建。"""
    path = relative_path(value, label)
    if any(ntpath.isreserved(part) for part in path.parts):
        raise ManifestError(f"{label}: Windows 不支持交付路径 {value!r}")
    return path


def check_delivery_spelling(path: PurePosixPath, spellings: dict[PureWindowsPath, PurePosixPath]):
    """同一 Windows 路径的所有引用须使用一致的大小写。"""
    for entry in (path, *path.parents):
        key = PureWindowsPath(entry)
        previous = spellings.setdefault(key, entry)
        if previous != entry:
            raise ManifestError(f"Windows 交付路径冲突: {previous} 与 {entry}")


@dataclass(frozen=True)
class Component:
    path: Path
    root: Path
    data: dict[str, Any]
    order: tuple[str, ...]

    def metadata(self) -> dict[str, Any]:
        return {**self.data, "task_order": list(self.order)}

    @property
    def build_tasks(self) -> dict[str, dict]:
        """返回适配后的执行参数，保留原声明供元数据导出与摘要计算。"""
        return _build_tasks(self.data)

    @property
    def constraints(self) -> set[str]:
        """列出参与源文件选区的全部约束文件。"""
        if self.data["schema"] == 3:
            legacy = self.data.get("build", {}).get("uv_constraints")
            return {legacy} if legacy else set()
        return {t["constraints"] for t in self.build_tasks.values() if "constraints" in t}

    @property
    def cacheable(self) -> bool:
        """所有 uv 构建都必须锁定构建依赖才能复用制品。"""
        return all(
            t["backend"] != "uv" or t["phase"] != "build" or "constraints" in t
            for t in self.build_tasks.values()
        )


def _build_tasks(data: dict) -> dict[str, dict]:
    result = {}
    for name, task in data.get("tasks", {}).items():
        if data["schema"] == 4:
            backend = task["backend"]
            result[name] = {**task, "backend": backend["id"], **backend.get("options", {})}
        else:
            result[name] = dict(task)
            legacy = data.get("build", {}).get("uv_constraints")
            if legacy and task["backend"] == "uv" and task["phase"] == "build":
                result[name]["constraints"] = legacy
    return result


def _task_order(tasks: dict, path: Path, root: Path, *, schema: int) -> tuple[str, ...]:
    graph: dict[str, list[str]] = {}
    for name, task in sorted(tasks.items()):
        label = f"{path}:tasks.{name}"
        cwd = relative_path(task.get("cwd", "."), f"{label}.cwd", allow_dot=True)
        _within(root, str(cwd), directory=True)
        graph[name] = sorted(task.get("depends_on", []))
        for dep in graph[name]:
            dependency = _reference(tasks, dep, f"{label}.depends_on")
            if PHASES.index(dependency["phase"]) > PHASES.index(task["phase"]):
                raise ManifestError(f"{label}.depends_on: 前置任务 {dep!r} 位于后置阶段")
        for tool, constraint in task.get("tools", {}).items():
            try:
                SpecifierSet(constraint)
            except InvalidSpecifier as exc:
                raise ManifestError(f"{label}.tools.{tool}: {exc}") from exc
        options = f"{label}.backend.options" if schema == 4 else label
        if task["backend"] == "command":
            program = task["argv"][0]
            if not program:
                raise ManifestError(f"{options}.argv: 程序名不能为空")
            if schema in (3, 4):
                relative_path(program, f"{options}.argv.0", allow_parent=True)
                if "/" in program and not (root / cwd / program).resolve().is_relative_to(root):
                    raise ManifestError(f"{options}.argv.0: 程序路径越界 {program!r}")
        if task["backend"] != "command" and "member" in task:
            uv = task["backend"] == "uv"
            native = _within(root, str(cwd / ("pyproject.toml" if uv else "package.json")))
            project = _load(native, json_document=not uv)
            metadata = project.get("project", {}) if uv else project
            if not isinstance(metadata, dict) or metadata.get("name") != task["member"]:
                raise ManifestError(f"{options}.member: 与 {native} 中的原生包名称不一致")
    try:
        tasks_in_order = tuple(TopologicalSorter(graph).static_order())
    except CycleError as exc:
        raise ManifestError(f"{path}:tasks: 依赖成环 {' → '.join(exc.args[1])}") from exc
    return tuple(sorted(tasks_in_order, key=lambda name: PHASES.index(tasks[name]["phase"])))


def _check_artifacts(
    artifacts: dict, tasks: dict, path: Path, root: Path, *, isolated: bool
) -> None:
    destinations = [PureWindowsPath("manifest.json")]
    spellings: dict[PureWindowsPath, PurePosixPath] = {}
    for name, artifact in artifacts.items():
        label = f"{path}:artifacts.{name}"
        pattern = relative_path(artifact["path"], f"{label}.path")
        if "destination" in artifact:
            field = f"{label}.destination"
            value = artifact["destination"]
            if isolated:
                destination = delivery_path(value, field)
                key = PureWindowsPath(destination)
                check_delivery_spelling(destination, spellings)
                if any(
                    key.is_relative_to(other) or other.is_relative_to(key) for other in destinations
                ):
                    raise ManifestError(f"{field}: 交付路径重叠 {destination}")
                destinations.append(key)
            else:
                relative_path(value, field)
        if "task" in artifact:
            task = _reference(tasks, artifact["task"], f"{label}.task")
            if task["phase"] == "check":
                raise ManifestError(f"{label}.task: 验证任务不能作为制品来源")
        elif isolated:
            for match in root.glob(pattern.as_posix()):
                if not match.resolve().is_relative_to(root):
                    raise ManifestError(f"{label}.path: 源码制品路径越界 {match}")


def _check_providers(providers: dict, artifacts: dict, path: Path) -> None:
    for name, provider in providers.items():
        label = f"{path}:providers.{name}"
        entry = provider["entry"]
        artifact = _reference(artifacts, entry["artifact"], f"{label}.entry.artifact")
        expected = "package" if "module" in entry else "executable"
        if artifact["kind"] != expected:
            raise ManifestError(f"{label}.entry.artifact: 需要 {expected} 制品")
        if "config" in provider:
            configuration = _reference(artifacts, provider["config"], f"{label}.config")
            if configuration["kind"] != "assets":
                raise ManifestError(f"{label}.config: 需要 assets 制品")
        for binding, value in provider.get("bindings", {}).items():
            _reference(provider["schemes"], value["scheme"], f"{label}.bindings.{binding}.scheme")


def load_component(path: Path, *, root: Path | None = None) -> Component:
    """读取独立组件声明，旧格式按原版规则单独校验。"""
    path = path.expanduser().absolute()
    root = (root or source_root(path)).resolve()
    path = path.resolve()
    if not path.is_relative_to(root):
        raise ManifestError(f"{path}: 组件清单路径越界")
    data = _load(path)
    if "kind" in data or data.get("schema") in (3, 4):
        validate_toml(data, "component", path, 4 if data.get("schema") == 4 else 3)
        if data["id"] in data.get("build", {}).get("depends_on", []):
            raise ManifestError(f"{path}:build.depends_on: 组件不能依赖自身")
    else:
        _validate(data, "component", path, version=2)
        try:
            Version(data["version"])
        except InvalidVersion as exc:
            raise ManifestError(f"{path}:version: {exc}") from exc
    if "license" in data:
        data["license"] = component_license(data["license"], path)
    tasks, artifacts = _build_tasks(data), data["artifacts"]
    isolated = data["schema"] in (3, 4)
    build = data.get("build", {})
    for value in build.get("source_inputs", []):
        relative_path(value, f"{path}:build.source_inputs")
    if constraints := build.get("uv_constraints"):
        relative_path(constraints, f"{path}:build.uv_constraints")
        _within(root, constraints)
    if data["schema"] == 4:
        for name, task in tasks.items():
            if constraints := task.get("constraints"):
                label = f"{path}:tasks.{name}.backend.options.constraints"
                if not build.get("source_inputs"):
                    raise ManifestError(f"{label}: 需要 build.source_inputs")
                relative_path(constraints, label)
                _within(root, constraints)
    order = _task_order(tasks, path, root, schema=data["schema"])
    _check_artifacts(artifacts, tasks, path, root, isolated=isolated)
    _check_providers(data.get("providers", {}), artifacts, path)
    return Component(path, root, data, order)
