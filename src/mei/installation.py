# SPDX-License-Identifier: Apache-2.0
"""独立离线实例。SQLite 的当前选择是唯一发布点，制品在提交前完整落盘。"""

import hashlib
import json
import os
import re
import shutil
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path
from uuid import uuid4

from mei import package_store
from mei.component_build import verify_component_artifacts
from mei.errors import MeiError
from mei.index import Index
from mei.maintenance import run_hook
from mei.native_artifact import target_parts
from mei.package import inspect_package
from mei.package_metadata import SHA256
from mei.package_store import open_snapshot as open_snapshot
from mei.package_store import operation_status as operation_status
from mei.package_store import recover as recover
from mei.simulation import plan_change, read_set

_SCHEMA = (
    """CREATE TABLE operations(
        revision INTEGER PRIMARY KEY, operation TEXT UNIQUE NOT NULL,
        committed_at TEXT DEFAULT CURRENT_TIMESTAMP, plan TEXT NOT NULL, receipts TEXT NOT NULL)""",
    """CREATE TABLE identities(
        id TEXT, version TEXT, revision TEXT, target TEXT, digest TEXT NOT NULL,
        PRIMARY KEY(id,version,revision,target))""",
    """CREATE TABLE slots(
        id TEXT NOT NULL, operation TEXT NOT NULL, digest TEXT NOT NULL,
        state TEXT NOT NULL CHECK(state IN ('installed','retained','removed')),
        PRIMARY KEY(operation,digest))""",
    "CREATE UNIQUE INDEX active ON slots(id) WHERE state='installed'",
    "PRAGMA application_id = 0x4d454931",
    "PRAGMA user_version = 1",
)


@contextmanager
def _database(root: Path, write: bool):
    package_store.check_independent_root(root)
    if package_store.exists(root):
        raise MeiError("旧组件操作不能写入新格式安装根")
    db = root / "mei.sqlite3"
    if root.exists() and not root.is_dir():
        raise MeiError(f"离线实例根目录无效 {root}")
    if db.is_symlink() or (root / "objects").is_symlink():
        raise MeiError("实例数据库与制品目录不能是符号链接")
    new = not db.exists()
    if new:
        if root.exists() and any(root.iterdir()):
            raise MeiError("新离线实例需要空目录，不能接管已有系统")
        if not write:
            yield None
            return
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
    mode = "rwc" if write else "ro"
    try:
        with closing(
            sqlite3.connect(db.as_uri() + "?mode=" + mode, uri=True, autocommit=True, timeout=5)
        ) as conn:
            conn.execute("PRAGMA trusted_schema=OFF")
            conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            if write and new and not conn.execute("SELECT 1 FROM sqlite_schema").fetchone():
                for statement in _SCHEMA:
                    conn.execute(statement)
                conn.execute("COMMIT")
                conn.execute("BEGIN IMMEDIATE")
            if (
                conn.execute("PRAGMA application_id").fetchone()[0] != 0x4D454931
                or conn.execute("PRAGMA user_version").fetchone()[0] != 1
            ):
                raise MeiError("不支持的 mei 安装数据库")
            yield conn
    except sqlite3.Error as exc:
        raise MeiError(f"安装数据库错误 {exc}") from exc


def _slot(root: Path, operation: str, digest: str) -> Path:
    if not re.fullmatch("[0-9a-f]{32}", operation) or not SHA256.fullmatch(digest):
        raise MeiError("安装数据库中的制品引用无效")
    parent = root / "objects" / operation
    slot = parent / digest
    if parent.is_symlink() or slot.is_symlink():
        raise MeiError("安装制品目录不能是符号链接")
    return slot


def _load(root: Path, conn):
    if conn is None:
        return 0, {}, {}
    revision = conn.execute("SELECT coalesce(max(revision),0) FROM operations").fetchone()[0]
    rows = conn.execute(
        "SELECT id, operation, digest FROM slots WHERE state='installed' ORDER BY id"
    )
    slots = {key: _slot(root, op, digest) for key, op, digest in rows}
    expected = {slot / "package.ghpkg": slot.name for slot in slots.values()}
    if any(path.is_symlink() for path in expected):
        raise MeiError("实例归档不能是符号链接")
    packages = read_set(expected, "已安装包", expected=expected)
    for key, slot in slots.items():
        if key not in packages or packages[key].sha256 != slot.name:
            raise MeiError(f"{key} 安装记录与归档不符")
        delivery = slot / "delivery"
        manifest = delivery / "manifest.json"
        if delivery.is_symlink() or manifest.is_symlink() or not manifest.is_file():
            raise MeiError(f"{key} 安装文件无效")
        if (
            hashlib.sha256(manifest.read_bytes()).hexdigest()
            != packages[key].meta["manifest_sha256"]
        ):
            raise MeiError(f"{key} 交付记录摘要不符")
        verify_component_artifacts(delivery)
    return revision, packages, slots


def status(root: Path) -> dict:
    if package_store.exists(root):
        return package_store.status(root)
    root = root.expanduser().resolve()
    with _database(root, False) as conn:
        revision, packages, slots = _load(root, conn)
        retained = (
            []
            if conn is None
            else [
                {"id": key, "sha256": digest, "path": str(_slot(root, op, digest))}
                for key, op, digest in conn.execute(
                    "SELECT id,operation,digest FROM slots "
                    "WHERE state='retained' ORDER BY id,digest"
                )
            ]
        )
        return {
            "root": str(root),
            "revision": revision,
            "retained": retained,
            "installed": [
                {**pkg.summary(), "path": str(slots[key])} for key, pkg in packages.items()
            ],
        }


def _identity(package):
    meta = package.meta
    return meta["id"], meta["version"], str(meta["revision"]), meta["target"]


def _approved_install(conn, operation, package):
    """旧库只有成功计划。核对当时整包授权通过的记录，仍须本次重新确认。"""
    row = conn.execute(
        "SELECT revision,plan FROM operations WHERE operation=?", (operation,)
    ).fetchone()
    if not row:
        return False
    try:
        plan = json.loads(row[1])
        return (
            plan["operation"] == operation
            and plan["revision"] == row[0]
            and plan["applied"] is True
            and plan["simulate"] is False
            and plan["action"] in ("add", "update")
            and plan["pending_trust"] == {}
            and any(
                item["id"] == package.meta["id"] and item["after"] == package.summary()
                for item in plan["changes"]
            )
        )
    except KeyError, TypeError, ValueError:
        return False


def _preflight(conn, plan, before, after, old_slots, trusted):
    """同一历史身份禁止重发。模拟展示待授权的脚本，写入时必须已获授权。"""
    authorized = {value.lower() for value in trusted}
    if any(not SHA256.fullmatch(value) for value in authorized):
        raise MeiError("--trust-sha256 需要完整的 64 位十六进制归档摘要")
    for pending in (plan["pending_trust"], plan["pending_prerm"]):
        for key in list(pending):
            if pending[key] in authorized:
                del pending[key]
    for key, request in plan["prerm"].items():
        operation = old_slots[key].parent.name
        request["operation"] = operation
        if not _approved_install(conn, operation, before[key]):
            plan["diagnostics"].append(
                f"{key} prerm 缺少原授权证据，保留旧包 {before[key].sha256}，原操作 {operation}"
            )
    for item in plan["changes"]:
        if item["after"] is None:
            continue
        package = after[item["id"]]
        if conn is not None:
            row = conn.execute(
                "SELECT digest,target FROM identities WHERE id=? AND version=? AND revision=?",
                _identity(package)[:3],
            )
            if any(
                digest != package.sha256
                and target_parts(target) == target_parts(package.meta["target"])
                for digest, target in row
            ):
                plan["diagnostics"].append(f"{package.label()} 与历史归档摘要不同")
    plan["compatible"] = not plan["diagnostics"]


def _prepare(conn, slot: Path, package):
    conn.execute(
        "INSERT OR IGNORE INTO identities VALUES(?,?,?,?,?)", (*_identity(package), package.sha256)
    )
    slot.mkdir()
    archive = slot / "package.ghpkg"
    shutil.copyfile(package.path, archive)
    inspect_package(archive, package.sha256, delivery=slot / "delivery")


def _hooks(plan, operation, before, after, old_slots, new_slots):
    receipts = []
    action = {"add": "install", "update": "upgrade", "remove": "remove"}[plan["action"]]
    for phase in ("preinst", "postinst", "prerm"):
        packages, slots = (before, old_slots) if phase == "prerm" else (after, new_slots)
        for change in plan["changes"]:
            key = change["id"]
            if key not in packages or phase not in packages[key].meta["hooks"]:
                continue
            hook = packages[key].meta["hooks"][phase]
            context = {
                "operation_id": operation,
                "phase": phase,
                "action": action,
                "package": key,
                "old": before[key].meta["version"] if key in before else None,
                "new": after[key].meta["version"] if key in after else None,
                "attempt": 1,
            }
            archive = packages[key].sha256
            try:
                receipt = run_hook(slots[key], hook, context, archive)
            except MeiError as exc:
                if phase != "prerm":
                    raise
                raise MeiError(
                    f"{key} prerm 受阻，保留旧包 {archive}，原操作 {slots[key].parent.name}，{exc}"
                ) from exc
            receipts.append(
                {**context, "sha256": hook["sha256"], "archive_sha256": archive, **receipt}
            )
    return receipts


def _sync_stage(stage: Path):
    """在 SQLite 提交选择前刷出制品和目录项。"""
    if os.name != "posix":
        return
    directories = []
    for directory, _, names in stage.walk(top_down=False):
        for name in names:
            with (directory / name).open("rb") as stream:
                os.fsync(stream.fileno())
        directories.append(directory)
    for directory in (*directories, stage.parent, stage.parent.parent):
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _recover(root, conn):
    """持有写锁时根据提交记录区分中断的准备工作和已发布的目录。"""
    for marker in (root / "objects").glob("*/intent.json"):
        stage = marker.parent
        if (
            not re.fullmatch("[0-9a-f]{32}", stage.name)
            or stage.is_symlink()
            or marker.is_symlink()
        ):
            raise MeiError("安装暂存目录无效")
        if not conn.execute("SELECT 1 FROM operations WHERE operation=?", (stage.name,)).fetchone():
            if json.loads(marker.read_bytes()).get("operation") != stage.name:
                raise MeiError("安装意图与暂存目录不一致")
            shutil.rmtree(stage)
        else:
            marker.unlink()
            if not any(stage.iterdir()):
                stage.rmdir()

    rows = conn.execute("SELECT operation,digest FROM slots WHERE state='removed'").fetchall()
    for op, digest in rows:
        path = _slot(root, op, digest)
        if path.exists():
            shutil.rmtree(path)
        if path.parent.is_dir() and not any(path.parent.iterdir()):
            path.parent.rmdir()
        conn.execute("DELETE FROM slots WHERE operation=? AND digest=?", (op, digest))


def change(
    root: Path,
    action: str,
    requests: list[str],
    *,
    simulate: bool,
    trusted=(),
    index: Index | None = None,
) -> dict:
    if index and index.binary:
        raise MeiError("新格式需要 package-plan 预检，禁止写入旧安装库")
    root = root.expanduser().resolve()
    with _database(root, not simulate) as conn:
        revision, before, old_slots = _load(root, conn)
        plan, after = plan_change(action, before, requests, index=index)
        plan.update(root=str(root), revision=revision, simulate=simulate)
        _preflight(conn, plan, before, after, old_slots, trusted)
        if simulate:
            return plan
        for key in plan["pending_trust"]:
            plan["diagnostics"].append(
                f"{key} 含维护脚本，需用 --trust-sha256 提供独立确认的归档摘要"
            )
        for key, sha in plan["pending_prerm"].items():
            plan["diagnostics"].append(
                f"{key} prerm 未获本次 --trust-sha256 授权，保留旧包 {sha}，"
                f"原操作 {plan['prerm'][key]['operation']}"
            )
        plan["applied"] = False
        if plan["diagnostics"]:
            plan["compatible"] = False
            return plan
        _recover(root, conn)
        if not plan["changes"]:
            conn.execute("COMMIT")
            return plan

        operation = uuid4().hex
        stage = root / "objects" / operation
        stage.mkdir(parents=True, mode=0o700)
        new_slots = {}
        try:
            plan["operation"] = operation
            marker = stage / "intent.tmp"
            marker.write_text(json.dumps(plan), encoding="utf-8")
            marker.rename(stage / "intent.json")
            for item in plan["changes"]:
                key = item["id"]
                if key in after:
                    package = after[key]
                    slot = _slot(root, operation, package.sha256)
                    _prepare(conn, slot, package)
                    new_slots[key] = slot
            receipts = _hooks(plan, operation, before, after, old_slots, new_slots)
            for item in plan["changes"]:
                key = item["id"]
                if action == "remove":
                    conn.execute("UPDATE slots SET state='removed' WHERE id=?", (key,))
                else:
                    conn.execute(
                        "UPDATE slots SET state='retained' WHERE id=? AND state='installed'", (key,)
                    )
                    conn.execute(
                        "INSERT INTO slots VALUES (?,?,?,'installed')",
                        (key, operation, after[key].sha256),
                    )
            _sync_stage(stage)
            plan.update(applied=True, revision=revision + 1)
            conn.execute(
                "INSERT INTO operations(revision,operation,plan,receipts) VALUES(?,?,?,?)",
                (revision + 1, operation, json.dumps(plan), json.dumps(receipts)),
            )
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                shutil.rmtree(stage, ignore_errors=True)
                conn.execute("ROLLBACK")
            raise
        plan["receipts"] = receipts
        try:
            conn.execute("BEGIN IMMEDIATE")
            _recover(root, conn)
            conn.execute("COMMIT")
        except (OSError, sqlite3.Error, MeiError) as exc:
            plan["cleanup_pending"] = str(exc)
        return plan
