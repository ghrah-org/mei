# SPDX-License-Identifier: Apache-2.0
"""在新格式安装根内应用一份精确计划。只提交选择，不激活运行代。"""

import json
import re
import sqlite3
from contextlib import ExitStack
from graphlib import TopologicalSorter
from uuid import uuid4

from mei import package_objects, postinst
from mei import package_store as store
from mei.application.package_plan import package_plan
from mei.errors import MeiError
from mei.native_artifact import execution_target, incompatibility
from mei.package_allocation import encode_record
from mei.package_contract import IDENTITY, digest, read_document
from mei.package_snapshot import InstalledSnapshot, check_transition


def _order(rows, *, withdraw=False):
    graph = {name: set() for name in rows}
    for name, row in rows.items():
        for rule in row["requires"]:
            dep = rule["id"]
            if withdraw:
                graph[dep].add(name)
            else:
                graph[name].add(dep)
    sorter = TopologicalSorter(graph)
    sorter.prepare()
    while sorter.is_active():
        ready = sorted(sorter.get_ready())
        yield from ready
        sorter.done(*ready)


def _host(target):
    if reason := incompatibility(target, execution_target()):
        raise MeiError(f"计划与实际宿主不符，{reason}")


def _preflight(db, report, sources):
    _host(report["target"])
    for row in sources.by_hash.values():
        key = tuple(row[k] for k in IDENTITY)
        prior = db.execute(
            "SELECT sha FROM identities WHERE id=? AND version=? AND revision=? AND target=?", key
        ).fetchone()
        if prior and prior[0] != row["sha256"]:
            raise MeiError(f"禁止与历史身份同号重发 {key}")


def _prepare(root, db, operation, report, sources, before, slots):
    pins = {row["id"]: row for row in report["selected"]}
    rows = before.entries()
    changes = {item["id"]: item for item in report["changes"]}
    withdraw = [key for key in _order(rows, withdraw=True) if key in changes]
    new_slots = {name: token for name, token in slots.items() if name not in changes}
    for key in changes:
        if key in pins:
            rows[key] = sources.by_hash[pins[key]["sha256"]]
        else:
            del rows[key]
    receipts = []
    hooks = []
    for key in _order(rows):
        if key not in changes:
            continue
        sha = pins[key]["sha256"]
        files = sources.inspect(sha)["files"]
        token = uuid4().hex
        path = package_objects.directory(root, token)
        if path.exists():
            raise MeiError("候选目录已占用")
        # 写入独占对象的归属后才创建目录。中断时无需从目录名猜测归属。
        db.execute(
            "INSERT INTO objects(token,operation,sha,files) VALUES(?,?,?,?)",
            (token, operation, sha, json.dumps(files)),
        )
        script = package_objects.prepare(path, sources.archive(sha), sha)
        new_slots[key] = token
        receipts.append(dict(id=key, action="upgrade" if key in slots else "install", sha256=sha))
        if key in report["postinst"]:
            hooks.append((token, files, script, receipts[-1]))
    for key in withdraw:
        if key not in pins:
            receipts.append(dict(id=key, action="remove", sha256=changes[key]["before"]["sha256"]))
    return new_slots, receipts, withdraw, hooks


def _hooks(root, db, operation, attempt, report, hooks, approvals):
    if not hooks:
        return
    db.execute("UPDATE operations SET stage='postinst' WHERE id=?", (operation,))
    for token, files, script, receipt in hooks:
        path = package_objects.directory(root, token)
        scope = report["postinst"][receipt["id"]]
        with ExitStack() as handles:
            record = package_objects.read_object(
                path, receipt["sha256"], files, handles, preparing=True
            )
            if record.metadata()["hooks"]["postinst"] != scope["hook"]:
                raise MeiError("postinst 候选与授权不符")
            db.execute("UPDATE objects SET derived='[]' WHERE token=?", (token,))
            evidence, contents = postinst.run(path, scope, approvals, script, operation, attempt)
        # 先登记所有权。进程在任意文件写入中断时，恢复只需清理本次候选。
        db.execute(
            "UPDATE objects SET derived=? WHERE token=?", (json.dumps(evidence["files"]), token)
        )
        package_objects.save_derived(path, contents)
        receipt["postinst"] = evidence


def _publish(db, operation, document, slots, result):
    """唯一发布点。保留上一修订，过期对象在提交后按引用清理。"""
    rev = document["revision"]
    if result["applied"]:
        for pin in document["packages"]:
            db.execute(
                "INSERT OR IGNORE INTO identities VALUES(?,?,?,?,?)",
                (*[pin[k] for k in IDENTITY], pin["sha256"]),
            )
        db.execute(
            "INSERT INTO revisions VALUES(?,?,?,?)",
            (rev, json.dumps(document), json.dumps(slots), json.dumps(result["reasons"])),
        )
        db.execute("DELETE FROM revisions WHERE revision<?", (rev - 1,))
        store.commit_objects(db, operation)
    db.execute(
        "UPDATE operations SET state='committed',stage='done',result=? WHERE id=?",
        (json.dumps(result), operation),
    )


def _run(
    root, db, operation, attempt, plan, action, names, also_remove, source, recover, approvals
):
    rev = store.latest(db)
    if plan["revision"] != rev:
        raise MeiError("安装基线修订已变化，请重新预览")
    raw = encode_record(plan)
    sources = source()
    with ExitStack() as scope:
        if rev:
            before, slots = store.baseline(root, db)
        else:
            before = InstalledSnapshot(encode_record(store.empty(plan["root"], plan["target"])), [])
            slots = {}
        scope.enter_context(before)
        report = package_plan(
            action,
            names,
            sources,
            snapshot=before,
            root_id=plan["root"],
            installation_root=root,
            target=plan["target"],
            exact=raw,
            recover=recover,
            also_remove=also_remove,
        )
        _preflight(db, report, sources)
        for task in report["postinst"].values():
            postinst.check(task, approvals)
        db.execute("UPDATE operations SET stage='prepare' WHERE id=?", (operation,))
        slots, receipts, withdraw, hooks = _prepare(
            root, db, operation, report, sources, before, slots
        )
        _hooks(root, db, operation, attempt, report, hooks, approvals)
        changed = bool(plan["changes"] or plan["requests"] != before.requests())
        doc = before.document() | dict(
            revision=rev + int(changed), requests=plan["requests"], packages=report["selected"]
        )
        result = dict(
            operation=operation,
            attempt=attempt,
            revision=doc["revision"],
            plan=plan,
            plan_sha256=digest(raw),
            applied=changed,
            activated=False,
            sources=report["sources"],
            changes=report["changes"],
            reasons=report["reasons"],
            recovered=report["recovered"],
            receipts=receipts,
            withdraw=withdraw,
            before=before.document(),
            snapshot=doc,
            diagnostics=[],
        )
        db.execute("UPDATE operations SET stage='commit' WHERE id=?", (operation,))
        with store.atomic(db):
            if store.latest(db) != rev:
                raise MeiError("提交前安装基线变化")
            if rev:
                current, _ = store.baseline(root, db)
                scope.enter_context(current)
                if current.document() != before.document():
                    raise MeiError("提交前安装选择发生变化")
            after = scope.enter_context(store.load_objects(root, db, doc, slots))
            final = source()
            if final.digest != sources.digest:
                raise MeiError("提交前源快照变化")
            _preflight(db, report, final)
            if changed:
                check_transition(raw, final.documents(), before, after, recover=recover)
            for task in report["postinst"].values():
                sha = task["new"]["sha256"]
                if [i.summary() for i in final.origins[sha]] != task["sources"]:
                    raise MeiError("postinst 来源变化")
                final.inspect(sha)
            for task in report["postinst"].values():
                postinst.check(task, approvals)
            _publish(db, operation, doc, slots, result)
        return result


def commit(
    root, operation, plan_raw, action, requests, source, *, also_remove=(), recover=(), approvals=()
):
    """同号重试优先返回原提交，不访问已不可用的软件源。"""
    if not re.fullmatch("[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}", operation):
        raise MeiError("无效操作号")
    plan = read_document("package-plan", plan_raw)
    names = sorted(set(requests))
    removed = sorted(set(also_remove))
    intent = digest(
        encode_record(dict(action=action, requests=names, also_remove=removed, plan=plan))
    )
    root = store.location(root)
    with store.database(root, write=True, create=True) as db:
        old = db.execute("SELECT * FROM operations WHERE id=?", (operation,)).fetchone()
        if old and old["intent"] != intent:
            raise MeiError("相同操作号不能换用不同意图或计划")
        if old and old["state"] == "committed":
            return json.loads(old["result"])
        store.recover_locked(root, db)
        attempt = old["attempt"] + 1 if old else 1
        db.execute(
            """INSERT OR REPLACE INTO operations
               (id,intent,attempt,state,stage,root,baseline,plan_sha256)
               VALUES(?,?,?,'preparing','preflight',?,?,?)""",
            (
                operation,
                intent,
                attempt,
                plan["root"],
                plan["revision"],
                digest(encode_record(plan)),
            ),
        )
        try:
            result = _run(
                root,
                db,
                operation,
                attempt,
                plan,
                action,
                names,
                removed,
                source,
                recover,
                approvals,
            )
        except (Exception, KeyboardInterrupt) as exc:
            # 若 COMMIT 已生效，不得把响应失败改写成未提交。
            db.execute(
                """UPDATE operations SET state='failed',error=?
                          WHERE id=? AND state='preparing'""",
                (str(exc)[:512] or type(exc).__name__, operation),
            )
            store.recover_locked(root, db)
            raise
        try:
            store.recover_locked(root, db)
        except (OSError, MeiError, sqlite3.Error) as exc:
            return {**result, "cleanup_error": str(exc)}
        return result
