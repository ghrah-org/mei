# SPDX-License-Identifier: Apache-2.0
"""把离线求解结果或外部精确计划交给相同的只读预检。"""

from collections.abc import Sequence

from mei import postinst
from mei.entity.resolution import Candidates, ResolutionError, check_selection
from mei.entity.revision import identity_fields
from mei.errors import MeiError, MissingArchiveError
from mei.native_artifact import execution_target, incompatibility, target_parts
from mei.package_contract import check_structure, read_document
from mei.package_snapshot import InstalledSnapshot, changes, check_installed
from mei.sources import PackageSources


def _replay(plan, base, old, sources, removed, recover):
    for field, value in base.items():
        if plan[field] != value:
            raise MeiError(f"package-plan.{field} 与当前请求、目标、基线或源快照不符")
    selected = old.copy()
    for change in plan["changes"]:
        key, sha = change["id"], change["after"]
        if sha is None:
            if key not in removed:
                raise MeiError(f"禁止移除未请求删除的包 {key}")
            selected.pop(key, None)
            continue
        row = sources.by_hash.get(sha)
        if not row or row["id"] != key:
            raise MissingArchiveError(key, sha, sources.digest, base["target"])
        if row["yanked"] and sha not in recover:
            raise MeiError(f"{key} 已撤回，设备未批准恢复 {sha}")
        selected[key] = row
    return selected


def _closure(selected, roots):
    reachable = set()
    pending = list(roots)
    while pending:
        key = pending.pop()
        if key not in reachable:
            reachable.add(key)
            pending.extend(rule["id"] for rule in selected[key]["requires"])
    return reachable


def package_plan(
    action: str,
    requests: Sequence[str],
    sources: PackageSources,
    *,
    snapshot: InstalledSnapshot | None,
    root_id: str | None,
    target: str | None,
    installation_root=None,
    exact: bytes | None = None,
    recover: Sequence[str] = (),
    also_remove: Sequence[str] = (),
    provider_pins: dict[str, str] | None = None,
) -> dict:
    """旧选择取自已核验快照。无快照只模拟空根，禁止将预检当成安装回执。"""
    root, revision, platform = snapshot.identity() if snapshot else (root_id or "preview", 0, None)
    target = "-".join(target_parts(target or platform or execution_target()))
    if snapshot and ((root_id and root_id != root) or target != platform):
        raise MeiError("安装根或目标与基线不符")
    for index in sources.indexes:
        if index.provenance and incompatibility(index.provenance["target"], target):
            raise MeiError("计划与已核验渠道的执行目标不符")
    old = snapshot.entries() if snapshot else {}
    direct = set(snapshot.requests()) if snapshot else set()
    check_installed(sources.by_hash.values(), old)
    names = set(requests)
    for name in names:
        check_structure("id", name)
    if action != "add" and (missing := names - old.keys()):
        raise MeiError(f"基线未安装 {sorted(missing)}")
    removed = names if action == "remove" else set(also_remove)
    if also_remove and (action == "remove" or names & removed or not removed <= old.keys()):
        raise MeiError("额外移除必须指定已安装且未同时请求变更的包")
    updates = (names or (set(old) - removed)) if action == "update" else set()
    if action == "add":
        direct.update(names)
    direct -= removed
    base = dict(
        kind="package-plan",
        schema=1,
        root=root,
        revision=revision,
        source_sha256=sources.digest,
        target=target,
        requests=sorted(direct),
    )
    check_structure("package-plan", {**base, "changes": []})
    report = dict(
        action=action,
        simulate=True,
        applied=False,
        root=root,
        revision=revision,
        target=target,
        sources=[i.summary() for i in sources.indexes],
        excluded=[],
        diagnostics=[],
        unconfirmed=["安装根修订与保留引用", "实际执行环境与资源预算", "维护动作隔离与授权"],
    )
    roots = (old.keys() | direct) - removed
    supplied = read_document("package-plan", exact) if exact is not None else None
    if provider_pins and (supplied or action != "add" or not provider_pins.keys() <= names):
        raise MeiError("提供方约束仅用于已明确请求提供包的新增预览")
    if supplied:
        selected = _replay(supplied, base, old, sources, removed, set(recover))
    elif action == "remove":
        selected = {key: old[key] for key in sorted(roots)}
    else:
        try:
            selected, report["excluded"] = Candidates(sources.by_hash.values()).solve(
                roots, target, installed=old, updates=updates, removed=removed, pins=provider_pins
            )
        except ResolutionError as exc:
            return {
                **report,
                "compatible": False,
                "plan": None,
                "excluded": exc.excluded,
                "diagnostics": [str(exc)],
            }

    if not roots <= selected.keys() or removed & selected.keys():
        raise MeiError("计划违反直接请求或移除约束")
    try:
        check_selection(selected, target)
    except MeiError as exc:
        if supplied:
            raise
        return {**report, "compatible": False, "plan": None, "diagnostics": [str(exc)]}

    allowed = _closure(selected, updates if action == "update" else names - removed)
    pending = {}
    hooks = {}
    recovered = []
    locks = {}

    def inspect(key):
        if key not in allowed:
            raise MeiError(f"计划包含与请求无关的变更 {key}")
        row = selected[key]
        sha = row["sha256"]
        verified = sources.inspect(sha)
        meta = verified["package"]
        if "distribution_lock" in verified:
            locks[key] = verified["distribution_lock"]
        if row["yanked"]:
            recovered.append(dict(id=key, sha256=sha, source_sha256=sources.digest))
        if meta["hooks"]:
            pending[key] = sha
            hooks[key] = meta["hooks"]["postinst"]
        return bool(meta["hooks"])

    delta = changes(old, selected, inspect)
    if set(recover) != {r["sha256"] for r in recovered}:
        raise MeiError("恢复授权与计划实际需要的撤回摘要不一致")
    plan = {**base, "changes": delta}
    if supplied and plan != supplied:
        raise MeiError("package-plan.changes 顺序、摘要或执行条件不符")
    check_structure("package-plan", plan)

    def pin(row):
        return {**identity_fields(row), "sha256": row["sha256"]} if row else None

    # 新组合来自刚验过的私有归档。保留的组合只读安装快照，不依赖来源仍然在线。
    if snapshot:
        for key in old.keys() & selected.keys():
            if old[key]["sha256"] != selected[key]["sha256"]:
                continue
            if any(a["format"] == "distribution-lock" for a in snapshot.metadata(key)["artifacts"]):
                raw, _ = snapshot.distribution(key)
                locks[key] = read_document("distribution-lock", raw)
    try:
        for profile, lock in sorted(locks.items()):
            members = {}
            for expected in lock["members"]:
                key = expected["id"]
                if pin(selected.get(key)) != expected:
                    raise MeiError(
                        f"distribution-lock: {profile} 要求成员 {key} 精确匹配 {expected['sha256']}"
                    )
                members[key] = selected[key]
            check_selection(members, target)
    except MeiError as exc:
        if supplied:
            raise
        return {**report, "compatible": False, "plan": None, "diagnostics": [str(exc)]}

    reasons = {key: dict(direct=key in direct, required_by=[]) for key in sorted(selected)}
    for name in sorted(selected):
        for rule in selected[name]["requires"]:
            reasons[rule["id"]]["required_by"].append(name)
    report = {
        **report,
        "compatible": True,
        "plan": plan,
        "replayed": bool(supplied),
        "recovered": recovered,
        "pending_trust": pending,
        "reasons": reasons,
        "selected": [pin(selected[k]) for k in sorted(selected)],
        "changes": [
            dict(
                id=d["id"],
                before=pin(old.get(d["id"])),
                after=pin(selected.get(d["id"])),
                postinst=d["postinst"],
            )
            for d in delta
        ],
    }
    report["postinst"] = {
        item["id"]: postinst.describe(
            plan,
            item,
            hooks[item["id"]],
            [i.summary() for i in sources.origins[item["after"]["sha256"]]],
            installation_root,
        )
        for item in report["changes"]
        if item["postinst"]
    }
    return report
