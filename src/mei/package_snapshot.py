# SPDX-License-Identifier: Apache-2.0
"""核对只读索引、计划和安装快照，不访问用户安装根或启动服务。"""

from collections.abc import Callable, Iterable
from copy import deepcopy
from pathlib import Path

from mei.entity.resolution import check_selection
from mei.entity.revision import identity_key
from mei.entity.selection import release
from mei.errors import MeiError
from mei.package_contract import (
    PackageRecord,
    check_order,
    check_relations,
    digest,
    read_document,
)


def read_index(raw: bytes) -> dict:
    index = read_document("package-index", raw)
    entries = index["packages"]
    check_order([identity_key(row) for row in entries], "package-index.packages")
    if len({row["sha256"] for row in entries}) != len(entries):
        raise MeiError("package-index: 不同身份引用同一归档")
    for row in entries:
        check_relations(row)
    return index


def merge_indexes(indexes: Iterable[tuple[str, list[dict]]]) -> tuple[str, dict]:
    """同时绑定所有索引原文。同一份归档的任一撤回记录均阻止新选择。"""
    hashes = set()
    identities = {}
    by_hash = {}
    for source, entries in indexes:
        hashes.add(source)
        for row in entries:
            key = identity_key(row)
            sha = row["sha256"]
            prior = identities.setdefault(key, sha)
            if prior != sha:
                raise MeiError(f"同身份异摘要 {key} {sorted((sha, prior))}")
            existing = by_hash.get(sha)
            if existing and {**existing, "yanked": row["yanked"]} != row:
                raise MeiError(f"跨源同一归档的投影不一致 {sha}")
            if not existing or row["yanked"]:
                by_hash[sha] = row
    if not hashes:
        raise MeiError("需要软件源快照")
    if len(hashes) == 1:
        return hashes.pop(), by_hash
    return digest(("package-index/2\n" + "\n".join(sorted(hashes))).encode("ascii")), by_hash


def check_installed(rows: Iterable[dict], installed: dict) -> None:
    """安装的同号内容同样参与冲突检查，即使它当前不再可选。"""
    for row in rows:
        prior = installed.get(row["id"])
        if prior and identity_key(row) == identity_key(prior) and row["sha256"] != prior["sha256"]:
            raise MeiError(f"{row['id']} 与已装包同身份异摘要")


def verify_index(raw: bytes, records: Iterable[PackageRecord]) -> dict:
    """将索引与完整回读的归档逐项比对，返回可查询的源记录。"""
    index = read_index(raw)
    by_digest = {p.pin()["sha256"]: p for p in records}
    for row in index["packages"]:
        package = by_digest.get(row["sha256"])
        if not package or row != package.index_entry(yanked=row["yanked"]):
            raise MeiError(f"package-index: {row['id']} 与归档不符")
    return index


def _check_selection(records: dict[str, PackageRecord], target: str) -> None:
    selected = {key: record.metadata() for key, record in records.items()}
    check_selection(selected, target)


class InstalledSnapshot:
    """装配只使用给定提交的精确选择。持有期内记录和已读文件不受输入列表变化影响。"""

    def __init__(
        self,
        raw: bytes,
        records: Iterable[PackageRecord],
        *,
        release: Callable[[], None] | None = None,
    ):
        meta = read_document("installed-snapshot", raw)
        pins = meta["packages"]
        check_order([p["id"] for p in pins], "installed-snapshot.packages")
        check_order(meta["requests"], "installed-snapshot.requests")
        by_digest = {p.pin()["sha256"]: p for p in records}
        self._selected = {}
        for pin in pins:
            record = by_digest.get(pin["sha256"])
            if record is None or record.pin() != pin:
                raise MeiError(f"installed-snapshot: {pin['id']} 缺少精确归档")
            self._selected[pin["id"]] = record
        if not set(meta["requests"]) <= self._selected.keys():
            raise MeiError("installed-snapshot.requests: 直接请求缺失")
        _check_selection(self._selected, meta["target"])
        self._meta = meta
        self._closed = False
        self._release = release

    def _ensure_open(self) -> None:
        if self._closed:
            raise MeiError("安装快照已关闭")

    def __enter__(self) -> InstalledSnapshot:
        self._ensure_open()
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def close(self) -> None:
        """释放本次读取引用，后续查询必须重新打开。"""
        self._closed = True
        self._selected.clear()
        if self._release:
            self._release()
            self._release = None

    def _get(self, name: str) -> PackageRecord:
        self._ensure_open()
        if name not in self._selected:
            raise MeiError(f"快照未选中 {name}")
        return self._selected[name]

    def identity(self) -> tuple[str, int, str]:
        """返回安装根 ID、安装库修订和执行目标。"""
        self._ensure_open()
        return self._meta["root"], self._meta["revision"], self._meta["target"]

    def document(self) -> dict:
        """返回 installed-snapshot/1 的独立副本。"""
        self._ensure_open()
        return deepcopy(self._meta)

    def files(self, package: str) -> list[dict]:
        return self._get(package).files()

    def requests(self) -> list[str]:
        """查询本次安装中保留的直接请求。"""
        self._ensure_open()
        return list(self._meta["requests"])

    def entries(self) -> dict[str, dict]:
        """从本机持有的归档读取选择，软件源撤回不改写安装事实。"""
        self._ensure_open()
        return {name: record.index_entry(yanked=False) for name, record in self._selected.items()}

    def pins(self) -> dict[str, dict]:
        """返回按包名查找的精确锁副本。"""
        self._ensure_open()
        return {key: record.pin() for key, record in self._selected.items()}

    def metadata(self, package: str) -> dict:
        """查询选中归档的包记录。"""
        return self._get(package).metadata()

    def definition(self, package: str, definition: str) -> dict:
        """查询显式给出的来源和服务定义 ID。"""
        return self._get(package).definition(definition)

    def distribution(self, package: str) -> tuple[bytes, bytes]:
        """按组合包身份读取锁与装配输入，不允许外部指定包内路径。"""
        return self._get(package).distribution()

    def resource(self, package: str, key: str, format_name: str) -> dict[str, bytes]:
        """按公开键读取本快照的资源副本。"""
        return self._get(package).resource(key, format_name)

    def materialize(self, pins: list[dict], directory: Path) -> None:
        """只在独立暂存目录中展开同一份锁选中的成员。"""
        self.check_members(pins)
        directory.mkdir()
        for pin in pins:
            name = pin["id"]
            self._get(name).materialize(directory / name)

    def check_members(self, pins: list[dict]) -> None:
        """核对发行版锁定的精确成员及其包依赖闭包。"""
        self._ensure_open()
        check_order([p["id"] for p in pins], "distribution-lock.members")
        members = {}
        for pin in pins:
            record = self._get(pin["id"])
            if record.pin() != pin:
                raise MeiError(f"distribution-lock: {pin['id']} 锁与快照不符")
            members[pin["id"]] = record
        _check_selection(members, self._meta["target"])


def changes(old: dict, new: dict, needs_postinst) -> list[dict]:
    """计划与回执均按包名比较精确选择，执行顺序由安装事务决定。"""
    result = []
    for name in sorted(old.keys() | new.keys()):
        prev = old.get(name, {}).get("sha256")
        next_digest = new.get(name, {}).get("sha256")
        if prev == next_digest:
            continue
        if prev and next_digest and release(new[name]) <= release(old[name]):
            raise MeiError(f"package-plan: {name} 禁止同级替换或降级")
        result.append(
            dict(
                id=name,
                before=prev,
                after=next_digest,
                postinst=name in new and needs_postinst(name),
            )
        )
    return result


def check_transition(
    plan_raw: bytes,
    index_raw: bytes | Iterable[bytes],
    before: InstalledSnapshot,
    after: InstalledSnapshot,
    *,
    recover: Iterable[str] = (),
) -> None:
    """核对相邻安装修订的计划回执，授权执行和宿主探测由事务层完成。"""
    plan = read_document("package-plan", plan_raw)
    root, rev, target = before.identity()
    if (plan["root"], plan["revision"], plan["target"]) != (root, rev, target) or (
        after.identity() != (root, rev + 1, target)
    ):
        raise MeiError("package-plan: 安装根、基线修订或目标不符")
    inputs = [index_raw] if isinstance(index_raw, bytes) else index_raw
    source, available = merge_indexes((digest(raw), read_index(raw)["packages"]) for raw in inputs)
    if plan["source_sha256"] != source:
        raise MeiError("package-plan.source_sha256: 源快照变化")
    check_installed(available.values(), before.pins())
    approved = set(recover)
    if plan["requests"] != after.requests():
        raise MeiError("package-plan.requests: 直接请求发生变化")
    old, new = before.pins(), after.pins()

    def needs_postinst(name):
        record = after._get(name)
        sha = new[name]["sha256"]
        row = available.get(sha)
        if (
            not row
            or (row["yanked"] and sha not in approved)
            or row != record.index_entry(yanked=row["yanked"])
        ):
            raise MeiError(f"package-plan: {name} 源中缺失、已撤回或内容不符")
        return bool(record.metadata()["hooks"])

    if changes(old, new, needs_postinst) != plan["changes"]:
        raise MeiError("package-plan.changes: 逐包摘要或执行条件不符")
