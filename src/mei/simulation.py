# SPDX-License-Identifier: Apache-2.0
"""以显式给出的归档为基线，只读计算一次变更后的完整包组合。"""

import operator
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from packaging.markers import UndefinedComparison, UndefinedEnvironmentName
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

from mei.errors import MeiError
from mei.index import Index
from mei.native_artifact import host_target, target_parts
from mei.package import inspect_package
from mei.package_metadata import version_terms
from mei.profiles import interface_digest

_COMPARE = {
    "=": operator.eq,
    ">": operator.gt,
    ">=": operator.ge,
    "<": operator.lt,
    "<=": operator.le,
}


def _semver(version: str) -> tuple:
    """输入已由组件 Schema 验证。忽略构建元数据，数字按长度和字面值比较。"""
    core, _, pre = version.partition("+")[0].partition("-")
    numbers = tuple((len(part), part) for part in core.split("."))
    identifiers = tuple(
        (0, len(part), part) if part.isdigit() else (1, 0, part) for part in pre.split(".") if part
    )
    return numbers, not pre, identifiers


def _matches(relation: dict, selected: dict, *, conflict: bool) -> bool:
    value = _semver(selected["version"])
    terms = version_terms(relation["version"], relation["id"])
    allow_pre = conflict or value[1]
    for op, version in terms:
        bound = _semver(version)
        if not _COMPARE[op](value, bound):
            return False
        if not bound[1] and value[0] == bound[0]:
            allow_pre = True
    return allow_pre and selected["revision"] >= relation.get("revision", 1)


@dataclass(frozen=True)
class _Package:
    meta: dict
    sha256: str
    services: list[str]
    wheels: dict
    path: Path | None = None
    selection: dict = field(default_factory=dict)
    interface: str = ""

    def summary(self) -> dict:
        return {
            **{key: self.meta[key] for key in ("id", "version", "revision", "target")},
            "sha256": self.sha256,
            "services": self.services,
            "hooks": sorted(self.meta["hooks"]),
        }

    def order(self) -> tuple:
        return _semver(self.meta["version"]), self.meta["revision"]

    def label(self) -> str:
        return "{id} {version} 修订 {revision}".format_map(self.meta)


def _package(result: dict) -> _Package:
    meta = result["package"]
    return _Package(
        meta,
        result["sha256"],
        sorted(service["id"] for service in result["services"].values()),
        result["wheels"],
        Path(result["path"]),
        selection=result.get("selection", {}),
        interface=interface_digest(result),
    )


def read_set(
    paths: Iterable[Path], label: str, *, expected: dict[Path, str] | None = None
) -> dict[str, _Package]:
    selected = {}
    for path in paths:
        try:
            result = inspect_package(path, expected[path] if expected else None)
        except (MeiError, OSError, ValueError) as exc:
            raise MeiError(f"{label} {path} 校验失败，{exc}") from exc
        package = _package(result)
        key = package.meta["id"]
        previous = selected.get(key)
        if previous and previous.sha256 != package.sha256:
            raise MeiError(
                f"{label} 中同一组件有多个归档，{previous.label()} ({previous.sha256[:12]}) "
                f"与 {package.label()} ({package.sha256[:12]})"
            )
        selected[key] = package
    return selected


def validate_selection(packages: list[dict]) -> None:
    """供装配端从已复核的归档再次核对最终选择。"""
    selected = {info["package"]["id"]: _package(info) for info in packages}
    if len(selected) != len(packages):
        raise MeiError("组合包与成员身份重复")
    errors = _check_relations(selected, host_target())
    errors.extend(_check_wheels({}, selected)[0])
    if errors:
        raise MeiError("；".join(errors))


def _indexed(index: Index, action: str, before: dict, requests: Sequence[str]) -> tuple[dict, list]:
    """按稳定 ID 选取当前平台最高版本。显式文件始终保留指定的版本。"""
    available = {}
    for entry in index.entries:
        meta = entry["package"]
        if not entry["yanked"] and target_parts(meta["target"]) == target_parts(host_target()):
            available.setdefault(meta["id"], []).append(entry)
    for choices in available.values():
        choices.sort(
            key=lambda e: (_semver(e["package"]["version"]), e["package"]["revision"]), reverse=True
        )

    def choose(key, requirements, *, optional=False):
        matches = [
            entry
            for entry in available.get(key, ())
            if all(
                _matches(req, entry["package"], conflict=False)
                and entry["sha256"] == req.get("pin", entry["sha256"])
                for req in requirements
            )
        ]
        if not matches and optional:
            return None
        if not matches:
            ranges = ", ".join(req["version"] for req in requirements)
            raise MeiError(f"unstable 没有匹配的候选 {key} {ranges}".rstrip())
        best = matches[0]["package"]
        if len(matches) > 1:
            other = matches[1]["package"]
            if (_semver(best["version"]), best["revision"]) == (
                _semver(other["version"]),
                other["revision"],
            ):
                raise MeiError(f"索引中 {key} 的候选优先级相同，请指定归档")
        return matches[0]

    verified = {}

    def inspect(entry):
        digest = entry["sha256"]
        if digest not in verified:
            verified[digest] = _package(index.inspect(entry))
        return verified[digest]

    def requirements(package):
        for req in package.meta["requires"]:
            lock = package.selection.get(req["id"])
            if lock and "interface_sha256" not in lock:
                yield {**req, "pin": lock["sha256"]}
            else:
                yield req

    names = set()
    paths = []
    for request in requests:
        if (
            isinstance(request, Path)
            or "/" in request
            or "\\" in request
            or request.endswith(".ghpkg")
        ):
            paths.append(Path(request))
        else:
            names.add(request)
    candidates = read_set(paths, "候选包")
    skipped = []
    for key in sorted(names if requests else before):
        if key in candidates:
            raise MeiError(f"{key} 同时指定了归档与索引名称")
        if not requests and key not in available:
            skipped.append(key)
            continue
        if action == "add" and key in before:
            continue
        candidate = inspect(choose(key, []))
        if key in before and candidate.order() < before[key].order():
            skipped.append(key)
            continue
        candidates[key] = candidate
    if action == "update":
        # 先选组合包本身，再按最终的范围选成员，避免全量更新误选锁定成员的新版本。
        limits = {}
        for pkg in (before | candidates).values():
            if pkg.selection:
                for req in requirements(pkg):
                    limits.setdefault(req["id"], []).append(req)
        for key in sorted(limits.keys() & candidates.keys() & before.keys()):
            if requests and key not in names:
                continue
            best = choose(key, limits[key], optional=True)
            if best is None or best["sha256"] == before[key].sha256:
                # 点名请求保留真实候选以报告约束冲突。全量更新保留锁定成员。
                if not requests:
                    candidates.pop(key)
                continue
            candidate = inspect(best)
            if candidate.order() > before[key].order():
                candidates[key] = candidate
            elif not requests:
                candidates.pop(key)
    if action == "add":
        # 从显式候选重新计算依赖，较深层的要求也可能收窄已选依赖的范围。
        automatic = {}
        seen = set()
        while True:
            constraints = {}
            metas = [list(requirements(p)) for p in candidates.values()]
            while metas:
                for relation in metas.pop():
                    key = relation["id"]
                    if key in candidates or key in before:
                        continue
                    if key not in constraints and key in automatic:
                        metas.append(list(requirements(inspect(automatic[key]))))
                    constraints.setdefault(key, []).append(relation)
            resolved = {key: choose(key, constraints[key]) for key in sorted(constraints)}
            if resolved == automatic:
                break
            state = tuple(entry["sha256"] for entry in resolved.values())
            if state in seen or len(seen) >= 256:
                raise MeiError("自动选择依赖无法收敛，请显式指定兼容的归档")
            seen.add(state)
            automatic = resolved
        for key, entry in automatic.items():
            candidates[key] = inspect(entry)
    return candidates, skipped


def _propose(
    action: str, before: dict[str, _Package], requests: Sequence[str], candidates: dict
) -> dict[str, _Package]:
    after = before.copy()
    if action == "remove":
        for key in sorted(set(requests)):
            if key not in before:
                raise MeiError(f"无法移除 {key}，当前组合中没有该组件")
            del after[key]
        return after
    if action not in {"add", "update"}:
        raise MeiError(f"未知包操作 {action}")
    for key, package in candidates.items():
        prior = before.get(key)
        if prior is None:
            if action == "update":
                raise MeiError(f"无法更新 {key}，当前组合中没有该组件，请使用 add")
        elif prior.sha256 == package.sha256:
            continue
        elif package.order() == prior.order():
            raise MeiError(f"{prior.label()} 与 {package.label()} 版本优先级和修订相同但摘要不同")
        elif action == "add":
            raise MeiError(f"{prior.label()} 已存在，请使用 update")
        elif prior.selection and not package.selection:
            raise MeiError(f"{prior.label()} 不能直接替换为普通包，否则会丢失组合约束")
        elif package.order() < prior.order():
            raise MeiError(f"不支持降级 {prior.label()} → {package.label()}")
        after[key] = package
    return after


def _check_selection(profile: _Package, selected: dict[str, _Package]) -> list[str]:
    errors = []
    for name, rule in profile.selection.items():
        member = selected.get(name)
        if member is None or member.sha256 == rule["sha256"]:
            continue
        if "interface_sha256" not in rule:
            errors.append(f"{profile.label()} 固定了 {name} 的归档摘要，不能单独替换")
        elif member.order() <= (_semver(rule["version"]), rule["revision"]):
            errors.append(f"{name} 替代归档必须高于 {profile.label()} 的基线版本与修订")
        elif member.interface != rule["interface_sha256"]:
            errors.append(
                f"{name} 的交付接口与 {profile.label()} 不兼容，请检查服务定义、制品布局和依赖"
            )
    return errors


def _check_relations(selected: dict[str, _Package], target: str) -> list[str]:
    errors = []
    for key in sorted(selected):
        package = selected[key]
        errors.extend(_check_selection(package, selected))
        if target_parts(package.meta["target"]) != target_parts(target):
            errors.append(
                f"{package.label()} 的目标 {package.meta['target']} 与本机 {target} 不兼容"
            )
        for relation_type in ("requires", "conflicts"):
            conflict = relation_type == "conflicts"
            for relation in package.meta[relation_type]:
                other = selected.get(relation["id"])
                wanted = "{id} {version}".format_map(relation)
                if "revision" in relation:
                    wanted += f" 修订 ≥ {relation['revision']}"
                if other is None:
                    if not conflict:
                        errors.append(f"{package.label()} 缺少依赖 {wanted}")
                    continue
                matched = _matches(relation, other.meta, conflict=conflict)
                if conflict and matched:
                    errors.append(f"{package.label()} 声明冲突 {wanted}，已选 {other.label()}")
                if not conflict and not matched:
                    errors.append(f"{package.label()} 要求 {wanted}，已选 {other.label()}")
    return errors


def _check_wheels(before: dict[str, _Package], selected: dict[str, _Package]) -> tuple[list, list]:
    """按当前共享 Python 环境核对组合内的 wheel，外部依赖留给发行版锁定。"""
    prior = {wheel["name"] for pkg in before.values() for wheel in pkg.wheels.values()}
    providers = {}
    errors = []
    pending = set()
    for key in sorted(selected):
        for wheel in selected[key].wheels.values():
            name = wheel["name"]
            if name in providers:
                errors.append(f"Python 包 {name} 由 {providers[name][0]} 和 {key} 重复提供")
            else:
                providers[name] = key, wheel["version"]
    for key in sorted(selected):
        for wheel in selected[key].wheels.values():
            for raw in wheel["requires_dist"]:
                try:
                    req = Requirement(raw)
                    if req.marker and not req.marker.evaluate():
                        continue
                except (ValueError, UndefinedComparison, UndefinedEnvironmentName) as exc:
                    errors.append(f"{key} 的 Requires-Dist 无效 {raw!r}，{exc}")
                    continue
                name = canonicalize_name(req.name)
                if name in providers:
                    provider, version = providers[name]
                    if not req.specifier.contains(version, prereleases=True):
                        errors.append(
                            f"{key} 要求 Python 包 {req}，{provider} 提供 {name} {version}"
                        )
                    if req.url or req.extras:
                        pending.add(f"{key} → {req}")
                elif name in prior:
                    errors.append(f"{key} 仍依赖已移除的 Python 包 {req}")
                else:
                    pending.add(f"{key} → {req}")
    return errors, sorted(pending)


def simulate(
    action: str, installed: Sequence[Path], requests: Sequence[str], *, index: Index | None = None
) -> dict:
    """保留被阻止的提案供调用者审查，不修改基线，不执行脚本或装配环境。"""
    before = read_set(installed, "模拟基线")
    return plan_change(action, before, requests, index=index)[0]


def plan_change(
    action: str, before: dict[str, _Package], requests: Sequence[str], *, index: Index | None = None
) -> tuple[dict, dict]:
    """对同一份已验证的基线计算模拟结果和实际写入需要的候选引用。"""
    source = {}
    if action == "remove":
        candidates = {}
    elif index is not None:
        candidates, skipped = _indexed(index, action, before, requests)
        source = {"index": index.summary(), "skipped": skipped}
    elif not requests:
        raise MeiError("更新全部组件需要 --index 或 MEI_INDEX")
    else:
        candidates = read_set(map(Path, requests), "候选包")
    after = _propose(action, before, requests, candidates)
    target = host_target()
    errors = _check_relations(after, target)
    wheel_errors, pending = _check_wheels(before, after)
    errors.extend(wheel_errors)
    changes = []
    unchanged = []
    for key in sorted(before.keys() | after.keys()):
        old, new = before.get(key), after.get(key)
        if old is new:
            unchanged.append(old.summary())
        else:
            changes.append(
                {
                    "id": key,
                    "action": action,
                    "before": old.summary() if old else None,
                    "after": new.summary() if new else None,
                }
            )
    return {
        **source,
        "simulate": True,
        "action": action,
        "target": target,
        "compatible": not errors,
        "changes": changes,
        "unchanged": unchanged,
        "pending_python_requirements": pending,
        "diagnostics": errors,
    }, after
