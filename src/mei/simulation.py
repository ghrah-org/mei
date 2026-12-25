# SPDX-License-Identifier: Apache-2.0
"""以显式给出的归档为基线，只读计算一次变更后的完整包组合。"""

from collections.abc import Iterable, Sequence
from pathlib import Path

from mei.entity.selection import Package, check_relations, check_wheels, preference, propose
from mei.entity.selection import matches as matches_relation
from mei.errors import MeiError
from mei.index import Index
from mei.native_artifact import execution_target as host_target
from mei.native_artifact import incompatibility, target_parts
from mei.package import inspect_package
from mei.profiles import interface_digest


def _package(result: dict) -> Package:
    meta = result["package"]
    return Package(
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
) -> dict[str, Package]:
    """核验每份归档，并拒绝同一身份对应多个不同摘要。"""
    selected = {}
    for path in paths:
        try:
            result = inspect_package(path, expected[path] if expected else None, legacy_only=True)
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
    errors = check_relations(selected, host_target())
    errors.extend(check_wheels({}, selected)[0])
    if errors:
        raise MeiError("；".join(errors))


def _indexed(
    index: Index, action: str, before: dict, requests: Sequence[str], target: str
) -> tuple[dict, list]:
    """按稳定 ID 选取当前平台最高版本。显式文件始终保留指定的版本。"""
    if index.binary:
        raise MeiError("新格式归档需要 package-plan 预检")
    available = {}
    for entry in index.entries:
        meta = entry["package"]
        if not entry["yanked"] and not incompatibility(meta["target"], target):
            available.setdefault(meta["id"], []).append(entry)

    def priority(entry):
        meta = entry["package"]
        prior = before.get(meta["id"])
        return preference(meta, prior.sha256 if prior else None, entry["sha256"])

    for choices in available.values():
        choices.sort(key=priority, reverse=True)

    def choose(key, requirements, *, optional=False):
        matches = [
            entry
            for entry in available.get(key, ())
            if all(
                matches_relation(req, entry["package"], conflict=False)
                and entry["sha256"] == req.get("pin", entry["sha256"])
                for req in requirements
            )
        ]
        if not matches and optional:
            return None
        if not matches:
            ranges = ", ".join(req["version"] for req in requirements)
            raise MeiError(f"unstable 没有匹配的候选 {key} {ranges}".rstrip())
        if len(matches) > 1 and priority(matches[0]) == priority(matches[1]):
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
        if key in before and (
            candidate.order() < before[key].order()
            or (
                candidate.order() == before[key].order()
                and target_parts(candidate.meta["target"])
                != target_parts(before[key].meta["target"])
                and not incompatibility(before[key].meta["target"], target)
            )
        ):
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


def simulate(
    action: str, installed: Sequence[Path], requests: Sequence[str], *, index: Index | None = None
) -> dict:
    """保留被阻止的提案供调用者审查，不修改基线，不执行脚本或装配环境。"""
    before = read_set(installed, "模拟基线")
    return plan_change(action, before, requests, index=index)[0]


def plan_change(
    action: str,
    before: dict[str, Package],
    requests: Sequence[str],
    *,
    index: Index | None = None,
    target: str | None = None,
) -> tuple[dict, dict]:
    """对同一份已验证的基线计算模拟结果和实际写入需要的候选引用。"""
    target = target or host_target()
    source = {}
    if action == "remove":
        candidates = {}
    elif index is not None:
        candidates, skipped = _indexed(index, action, before, requests, target)
        source = {"index": index.summary(), "skipped": skipped}
    elif not requests:
        raise MeiError("更新全部组件需要 --index 或 MEI_INDEX")
    else:
        candidates = read_set(map(Path, requests), "候选包")
    after = propose(action, before, requests, candidates)
    errors = check_relations(after, target)
    wheel_errors, pending = check_wheels(before, after)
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
    # 新旧两份归档可以同名，不能让新版的授权覆盖旧版撤下动作。
    pending, prerm = {}, {}
    for change in changes:
        key = change["id"]
        old, new = before.get(key), after.get(key)
        if old and "prerm" in old.meta["hooks"]:
            prerm[key] = dict(archive_sha256=old.sha256, hook=old.meta["hooks"]["prerm"])
        if new and new.meta["hooks"]:
            pending[key] = new.sha256
        if any(pkg and "postrm" in pkg.meta["hooks"] for pkg in (old, new)):
            errors.append(f"{key} 需要尚未支持的 postrm，拒绝变更")
    return {
        **source,
        "pending_trust": pending,
        "prerm": prerm,
        "pending_prerm": {k: v["archive_sha256"] for k, v in prerm.items()},
        "simulate": True,
        "action": action,
        "target": target,
        "compatible": not errors,
        "changes": changes,
        "unchanged": unchanged,
        "pending_python_requirements": pending,
        "diagnostics": errors,
    }, after
