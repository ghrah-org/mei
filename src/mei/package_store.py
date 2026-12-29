# SPDX-License-Identifier: Apache-2.0
"""新格式安装根。数据库提交选择，归档及其私有文件在提交前已完整写入。"""

import json
import os
import sqlite3
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path

from mei import package_objects
from mei.entity.revision import identity_key
from mei.errors import MeiError
from mei.package_snapshot import InstalledSnapshot
from mei.staging import _ordinary

_DB = "packages.sqlite3"
_APPLICATION = 0x4D454932
_SCHEMA = (
    """CREATE TABLE revisions(
        revision INTEGER PRIMARY KEY, snapshot TEXT NOT NULL, slots TEXT NOT NULL,
        reasons TEXT NOT NULL)""",
    """CREATE TABLE operations(
        id TEXT PRIMARY KEY, intent TEXT NOT NULL, attempt INTEGER NOT NULL,
        state TEXT NOT NULL, stage TEXT NOT NULL, root TEXT NOT NULL,
        baseline INTEGER NOT NULL, plan_sha256 TEXT NOT NULL, result TEXT, error TEXT)""",
    """CREATE TABLE identities(
        id TEXT,version TEXT,revision INTEGER,target TEXT,sha TEXT NOT NULL,
        PRIMARY KEY(id,version,revision,target))""",
    """CREATE TABLE objects(
        token TEXT PRIMARY KEY, operation TEXT NOT NULL, sha TEXT NOT NULL,
        files TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'candidate'
        CHECK(state IN ('candidate','live','garbage')),
        retries INTEGER NOT NULL DEFAULT 0, error TEXT, derived TEXT)""",
    f"PRAGMA application_id={_APPLICATION}",
    "PRAGMA user_version=2",
)


def exists(root: Path) -> bool:
    db = root.expanduser() / _DB
    return db.exists() or db.is_symlink()


def check_independent_root(root: Path):
    """即使父目录经别名进入，也不能在另一安装根的私有目录中建库。"""
    for parent in root.resolve().parents:
        for name in (_DB, "mei.sqlite3"):
            marker = parent / name
            if marker.exists() or marker.is_symlink():
                raise MeiError("安装根必须独立，禁止嵌套在已有安装根内")


def location(root: Path):
    root = root.expanduser().absolute()
    if root.exists() and not _ordinary(root):
        raise MeiError("安装根必须是独立目录")
    check_independent_root(root)
    legacy = root / "mei.sqlite3"
    if root.is_symlink() or root.is_junction() or legacy.exists() or legacy.is_symlink():
        raise MeiError("拒绝链接或接管旧安装根")
    if not exists(root) and root.exists() and any(root.iterdir()):
        raise MeiError("新安装根必须为空")
    return root.resolve()


@contextmanager
def atomic(db):
    db.execute("BEGIN IMMEDIATE")
    try:
        yield
        db.execute("COMMIT")
    except BaseException:
        if db.in_transaction:
            db.execute("ROLLBACK")
        raise


@contextmanager
def _writer(root):
    # 写锁跨越意图、文件准备和选择提交。异常退出时由内核释放。
    path = root / "packages.lock"
    if path.is_symlink() or (path.exists() and (_ordinary(path) or path.stat().st_nlink != 1)):
        raise MeiError("安装写锁无效")
    with path.open("a+b") as handle:
        try:
            if os.name == "nt":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise MeiError("安装根有其他写操作") from exc
        yield


@contextmanager
def database(root, *, write=False, create=False):
    root = location(root)
    path = root / _DB
    if not path.exists() and not create:
        raise MeiError("尚未初始化新格式安装根")
    if path.is_symlink() or (path.exists() and (_ordinary(path) or path.stat().st_nlink != 1)):
        raise MeiError("安装数据库无效")
    if create:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
    mode = "rwc" if create else "rw" if write else "ro"
    try:
        with (
            closing(
                sqlite3.connect(path.as_uri() + "?mode=" + mode, uri=True, autocommit=True)
            ) as db,
            ExitStack() as scope,
        ):
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA trusted_schema=OFF")
            if write:
                scope.enter_context(_writer(root))
                db.execute("PRAGMA synchronous=FULL")
                if create and not db.execute("SELECT 1 FROM sqlite_schema").fetchone():
                    with atomic(db):
                        for statement in _SCHEMA:
                            db.execute(statement)
            else:
                db.execute("BEGIN")
            if db.execute("PRAGMA application_id").fetchone()[0] != _APPLICATION or (
                version := db.execute("PRAGMA user_version").fetchone()[0]
            ) not in (1, 2, 3):
                raise MeiError("不支持的系统包安装库")
            if write and version == 1:
                with atomic(db):
                    db.execute("ALTER TABLE objects ADD COLUMN derived TEXT")
                    db.execute("PRAGMA user_version=2")
            yield db
    except sqlite3.Error as exc:
        raise MeiError(f"系统包安装库错误 {exc}") from exc


def check_identities(db, rows):
    """复核全部历史身份，包括已退出快照保留窗口的包。预检不迁移数据库。"""
    has_development = db.execute("PRAGMA user_version").fetchone()[0] >= 3
    for row in rows:
        if "development_revision" in row:
            if not has_development:
                continue
            prior = db.execute(
                """SELECT sha FROM development_identities WHERE id=:id AND version=:version
                   AND revision=:revision AND development_revision=:development_revision
                   AND target=:target""",
                row,
            ).fetchone()
        else:
            prior = db.execute(
                """SELECT sha FROM identities WHERE id=:id AND version=:version
                   AND revision=:revision AND target=:target""",
                row,
            ).fetchone()
        if prior and prior[0] != row["sha256"]:
            raise MeiError(f"禁止与历史身份同号重发 {identity_key(row)}")


def remember_identities(db, pins):
    """在首次提交开发包的同一事务中增设历史表，旧客户端将拒绝打开第 3 版库。"""
    if (
        any("development_revision" in pin for pin in pins)
        and db.execute("PRAGMA user_version").fetchone()[0] == 2
    ):
        db.execute("""CREATE TABLE development_identities(
            id TEXT,version TEXT,revision INTEGER,development_revision INTEGER,
            target TEXT,sha TEXT NOT NULL,
            PRIMARY KEY(id,version,revision,development_revision,target))""")
        db.execute("PRAGMA user_version=3")
    for pin in pins:
        if "development_revision" in pin:
            db.execute(
                """INSERT OR IGNORE INTO development_identities VALUES(
                   :id,:version,:revision,:development_revision,:target,:sha256)""",
                pin,
            )
        else:
            db.execute(
                "INSERT OR IGNORE INTO identities VALUES(:id,:version,:revision,:target,:sha256)",
                pin,
            )


def latest(db):
    return db.execute("SELECT coalesce(max(revision),0) FROM revisions").fetchone()[0]


def empty(root_id, target):
    return dict(
        kind="installed-snapshot",
        schema=1,
        root=root_id,
        revision=0,
        target=target,
        requests=[],
        packages=[],
    )


def load_objects(root, db, document, slots):
    """读锁内取得所有对象的持有句柄，随后不再持有数据库读事务。"""
    with ExitStack() as handles:
        records = []
        if set(slots) != {p["id"] for p in document["packages"]}:
            raise MeiError("安装选择与对象引用不符")
        for pin in document["packages"]:
            token = slots[pin["id"]]
            obj = db.execute("SELECT * FROM objects WHERE token=?", (token,)).fetchone()
            if not obj or obj["sha"] != pin["sha256"]:
                raise MeiError("安装对象引用缺失或摘要不符")
            records.append(
                package_objects.read_object(
                    package_objects.directory(root, token),
                    obj["sha"],
                    json.loads(obj["files"]),
                    handles,
                    json.loads(obj["derived"])
                    if "derived" in obj.keys() and obj["derived"]
                    else None,
                )
            )
        # 只有快照构造成功才把句柄移交给调用者。
        leases = ExitStack()
        snapshot = InstalledSnapshot(json.dumps(document).encode(), records, release=leases.close)
        leases.callback(handles.pop_all().close)
        return snapshot


def baseline(root, db, revision=None):
    rev = latest(db) if revision is None else revision
    row = db.execute("SELECT * FROM revisions WHERE revision=?", (rev,)).fetchone()
    if not row:
        raise MeiError(f"未保留安装修订 {rev}")
    slots = json.loads(row["slots"])
    doc = json.loads(row["snapshot"])
    if doc["revision"] != rev:
        raise MeiError("安装修订与快照不一致")
    return load_objects(root, db, doc, slots), slots


def open_snapshot(root: Path, revision: int | None = None) -> InstalledSnapshot:
    """按修订打开快照。调用者用 with 或 close 释放持有。"""
    with database(root) as db:
        return baseline(location(root), db, revision)[0]


def preview_snapshot(root: Path):
    if not exists(location(root)):
        return None
    with database(root) as db:
        if latest(db):
            return baseline(location(root), db)[0]


def _references(db):
    return {
        token
        for row in db.execute("SELECT slots FROM revisions")
        for token in json.loads(row[0]).values()
    }


def commit_objects(db, operation):
    """私有对象与修订同事务发布。只有已退出全部保留修订的对象进入清理队列。"""
    db.execute(
        "UPDATE objects SET state='live' WHERE operation=? AND state='candidate'", (operation,)
    )
    referenced = _references(db)
    stale = [
        (r[0],)
        for r in db.execute("SELECT token FROM objects WHERE state='live'")
        if r[0] not in referenced
    ]
    db.executemany("UPDATE objects SET state='garbage' WHERE token=?", stale)


def _pending(root, db):
    active = _references(db)
    objects = {r["token"]: r for r in db.execute("SELECT * FROM objects")}
    if active != {token for token, row in objects.items() if row["state"] == "live"}:
        raise MeiError("保留修订的对象记录缺失")
    parent = package_objects.container(root)
    unknown = (
        sorted(p.name for p in parent.iterdir() if p.name not in objects) if parent.exists() else []
    )
    pending = [dict(row) for row in objects.values() if row["state"] == "garbage"]
    return pending, unknown


def recover_locked(root, db):
    """仅在取得写锁后调用。未被任何保留修订引用的已知对象才可回收。"""
    with atomic(db):
        db.execute("""UPDATE operations SET state='interrupted',error='上次准备中断，未提交'
                      WHERE state='preparing'""")
        db.execute("UPDATE objects SET state='garbage' WHERE state='candidate'")
    pending, _ = _pending(root, db)
    for row in pending:
        token = row["token"]
        try:
            package_objects.discard(
                package_objects.directory(root, token),
                json.loads(row["files"]),
                json.loads(row["derived"]) if row["derived"] else None,
            )
        except (OSError, MeiError) as exc:
            db.execute(
                "UPDATE objects SET retries=retries+1,error=? WHERE token=?",
                (str(exc)[:512], token),
            )
        else:
            db.execute("DELETE FROM objects WHERE token=?", (token,))
    return _cleanup_status(root, db)


def _cleanup_status(root, db):
    pending, unknown = _pending(root, db)
    return dict(
        cleanup_pending=[
            {k: v for k, v in row.items() if k not in ("files", "derived")} for row in pending
        ],
        unrecognized=unknown,
    )


def recover(root: Path):
    with database(root, write=True) as db:
        return dict(revision=latest(db), **recover_locked(location(root), db))


def operation_status(root: Path, operation: str):
    with database(root) as db:
        row = db.execute("SELECT * FROM operations WHERE id=?", (operation,)).fetchone()
        if row is None:
            raise MeiError(f"无此操作号 {operation}")
        return dict(
            operation=operation,
            state=row["state"],
            stage=row["stage"],
            root=row["root"],
            baseline=row["baseline"],
            plan_sha256=row["plan_sha256"],
            attempt=row["attempt"],
            error=row["error"],
            result=json.loads(row["result"]) if row["result"] else None,
        )


def status(root: Path):
    root = location(root)
    with database(root) as db:
        rev = latest(db)
        info = dict(
            root=str(root), revision=rev, installed=[], retained=[], **_cleanup_status(root, db)
        )
        if rev:
            snapshot, slots = baseline(root, db)
            with snapshot:
                info.update(
                    snapshot=snapshot.document(),
                    requests=snapshot.requests(),
                    reasons=json.loads(
                        db.execute(
                            "SELECT reasons FROM revisions WHERE revision=?", (rev,)
                        ).fetchone()[0]
                    ),
                    installed=[
                        dict(pin, path=str(package_objects.directory(root, slots[key])))
                        for key, pin in snapshot.pins().items()
                    ],
                )
            if rev > 1:
                previous, _ = baseline(root, db, rev - 1)
                with previous:
                    info["retained_revision"] = rev - 1
                    current = {pin["sha256"] for pin in info["installed"]}
                    info["retained"] = [
                        pin for pin in previous.pins().values() if pin["sha256"] not in current
                    ]
        return info
