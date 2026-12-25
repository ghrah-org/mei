# SPDX-License-Identifier: Apache-2.0
"""区分只读查询、预览和显式写入。实例根由调用者选择。"""

from collections.abc import Sequence
from contextlib import ExitStack
from pathlib import Path
from typing import Literal

from mei import installation, package_store, simulation
from mei.application.package_plan import package_plan
from mei.application.package_transaction import commit
from mei.errors import MeiError
from mei.index import Index
from mei.native_artifact import target_parts
from mei.package_contract import read_document
from mei.package_snapshot import InstalledSnapshot
from mei.postinst import Approval
from mei.sources import PackageSources, selected_index

type Action = Literal["add", "remove", "update"]


type IndexInput = Path | Sequence[Path] | None


def _source(
    action: Action, requests: Sequence[str], index: IndexInput, *, binary=False
) -> Index | PackageSources | None:
    if action not in {"add", "remove", "update"}:
        raise MeiError(f"未知包操作 {action}")
    if not requests and action != "update":
        raise MeiError(f"{action} 需要指定组件")
    if action == "remove" and index is None:
        return PackageSources([]) if binary else None
    paths = list(index) if isinstance(index, Sequence) else []
    if len(paths) > 1:
        return PackageSources([Index.load(p) for p in paths])
    source = selected_index(paths[0] if paths else index)
    if binary and not source:
        raise MeiError("需要已同步的软件源或 --index")
    if binary or (source and source.binary):
        return PackageSources([source])
    if not source and not requests:
        raise MeiError("更新全部组件需要已同步的软件源、--index 或 MEI_INDEX")
    return source


def query_status(root: Path | None) -> dict:
    """只读取所选离线实例的安装状态。"""
    if root is None:
        raise MeiError("请用 --root 或 MEI_ROOT 指定离线实例")
    return installation.status(root)


def preview(
    action: Action,
    requests: Sequence[str],
    *,
    root: Path | None = None,
    installed: Sequence[Path] = (),
    index: IndexInput = None,
    snapshot: InstalledSnapshot | None = None,
    target: str | None = None,
    root_id: str | None = None,
    also_remove: Sequence[str] = (),
) -> dict:
    """从实例或显式基线规划变更，不创建安装库或执行脚本。"""
    if root is not None and installed:
        raise MeiError("手工模拟基线不能与实例根目录同时指定")
    binary = bool(
        snapshot or target or root_id or also_remove or (root and package_store.exists(root))
    )
    source = _source(action, requests, index, binary=binary)
    if isinstance(source, PackageSources):
        if installed or (snapshot and root):
            raise MeiError("新格式预览不能混用手工基线和实例根")
        with ExitStack() as scope:
            if root is not None and (current := package_store.preview_snapshot(root)):
                snapshot = scope.enter_context(current)
            return package_plan(
                action,
                requests,
                source,
                snapshot=snapshot,
                target=target,
                root_id=root_id,
                installation_root=root,
                also_remove=also_remove,
            )
    if root is None:
        return simulation.simulate(action, installed, requests, index=source)
    return installation.change(root, action, list(requests), simulate=True, index=source)


def apply(
    action: Action,
    requests: Sequence[str],
    *,
    root: Path | None = None,
    trusted: Sequence[str] = (),
    index: IndexInput = None,
    snapshot: InstalledSnapshot | None = None,
    target: str | None = None,
    root_id: str | None = None,
    plan: bytes | None = None,
    recover: Sequence[str] = (),
    operation: str | None = None,
    approvals: Sequence[Approval] = (),
    also_remove: Sequence[str] = (),
) -> dict:
    """新格式仅凭显式操作号和精确计划提交。无写入参数时只重放检查。"""
    binary = (
        bool(
            snapshot
            or target
            or root_id
            or recover
            or also_remove
            or (root and package_store.exists(root))
        )
        or plan is not None
        or operation is not None
    )

    def load():
        return _source(action, requests, index, binary=binary)

    if approvals and operation is None:
        raise MeiError("postinst 授权仅用于提交精确计划")
    if operation is not None:
        if root is None or snapshot or trusted or plan is None:
            raise MeiError("新格式写入需要实例根、精确计划和操作号，禁止手工基线或旧归档授权")
        doc = read_document("package-plan", plan)
        if (root_id and root_id != doc["root"]) or (
            target and target_parts(target) != target_parts(doc["target"])
        ):
            raise MeiError("根标识或目标与计划不符")
        return commit(
            root,
            operation,
            plan,
            action,
            requests,
            load,
            approvals=tuple(approvals),
            also_remove=also_remove,
            recover=recover,
        )
    source = load()
    if isinstance(source, PackageSources):
        if plan is None or trusted or (root and snapshot):
            raise MeiError("新格式写入需要精确计划和操作号，未开放旧归档授权")
        with ExitStack() as scope:
            if root and (current := package_store.preview_snapshot(root)):
                snapshot = scope.enter_context(current)
            return package_plan(
                action,
                requests,
                source,
                snapshot=snapshot,
                target=target,
                root_id=root_id,
                installation_root=root,
                exact=plan,
                recover=recover,
                also_remove=also_remove,
            )
    if root is None:
        raise MeiError("请指定离线实例")
    return installation.change(
        root, action, list(requests), simulate=False, trusted=trusted, index=source
    )
