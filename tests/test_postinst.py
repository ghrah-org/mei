# SPDX-License-Identifier: Apache-2.0
"""用 Observer 两包和依赖它们的私有缓存包验证隔离及整组回滚。"""

import json
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path

import pytest
from packaging_samples import BACKEND, WEB, archive, sections
from test_binary_archive import digest, encode, repack
from test_package_recovery import change, sample

import mei
from mei import installation, package_objects, postinst
from mei.application.offline import apply, preview, query_status
from mei.cli import main
from mei.errors import MeiError
from mei.index import build_index
from mei.native_artifact import execution_target
from mei.postinst import Approval

CACHE = "observer-cache"
SUCCESS = """
import os, sys, json
from pathlib import Path
ctx = json.load(sys.stdin)
assert ctx["schema"] == 1 and ctx["phase"] == "postinst"
assert ctx["package"] == "observer-cache" and ctx["new"]["id"] == ctx["package"]
assert (ctx["old"] is None) == (ctx["action"] == "install")
assert os.getuid() == os.getgid() == 65534
assert not os.isatty(0) and not os.isatty(1) and not os.isatty(2)
assert not os.getenv("DEVICE_SECRET") and not os.getenv("HOME")
assert not any(Path(p).exists() for p in ("/proc", "/dev", "/etc", "/home", "/sys"))
assert list(Path("/input").iterdir()) == [Path("/input/data.txt")]
assert os.getcwd() == "/staging" and not list(Path(".").iterdir())
for path in ["/input/data.txt", "/input/new", "/host", "/hook.py"]:
    try:
        Path(path).write_bytes(b"no")
    except OSError:
        pass
    else:
        raise AssertionError
Path("local").mkdir()
Path("local/cache").write_bytes(Path("/input/data.txt").read_bytes())
Path("context").write_text(json.dumps(ctx))
print(json.dumps({"changed": False}))
"""
LINUX = pytest.mark.skipif(sys.platform != "linux", reason="只在 Linux 验收隔离")


def package(tmp, script=SUCCESS, revision=1, timeout=5, runner="python3.15"):
    control, data = sections(archive("hook"))
    meta = json.loads(control["package.json"])
    meta.update(revision=revision, target="-".join(execution_target().split("-")[:2]))
    hook = meta["hooks"]["postinst"]
    control[hook["path"]] = script.encode()
    hook.update(sha256=digest(script.encode()), timeout_seconds=timeout, runner=runner)
    control["package.json"] = encode(meta)
    path = tmp / f"cache-{revision}.ghpkg"
    path.write_bytes(repack(control, data))
    return path


@pytest.fixture
def system(tmp_path):
    repo = tmp_path / "source"
    build_index(repo, [sample(tmp_path, key) for key in (WEB, BACKEND)])
    return dict(root=tmp_path / "desktop", index=repo, root_id="desktop")


def request_hook(system, tmp, script=SUCCESS, revision=1, **opts):
    build_index(system["index"], [package(tmp, script, revision, **opts)])
    action = "add" if revision == 1 else "update"
    report = preview(action, [CACHE], **system)
    scope = report["postinst"][CACHE]
    params = dict(
        system,
        action=action,
        requests=[CACHE],
        plan=encode(report["plan"]),
        operation=f"op-{revision}",
    )
    return params, Approval(scope["approval_sha256"], time.time() + 120)


def derived(root):
    return next(
        Path(row["path"]) / "derived"
        for row in query_status(root)["installed"]
        if row["id"] == CACHE
    )


def test_preview_unknown_runner_and_static_install(system, tmp_path, monkeypatch):
    monkeypatch.setattr(postinst, "_invoke", lambda *a: pytest.fail("禁止执行"))
    args, approval = request_hook(system, tmp_path, runner="unknown")
    assert approval.sha256 is None and not system["root"].exists()
    with pytest.raises(MeiError, match="执行器"):
        apply(**args, approvals=[approval])
    monkeypatch.setattr(postinst, "_runner", lambda: pytest.fail("静态安装不得探测隔离"))
    assert change(system, "static")["revision"] == 1


def test_approval_bound_to_location_archive_and_policy(system, tmp_path, monkeypatch):
    monkeypatch.setattr(postinst, "_runner", lambda: {"version": "a"})
    monkeypatch.setattr(postinst, "_invoke", lambda *a: pytest.fail("禁止执行"))
    args, approval = request_hook(system, tmp_path)
    bare = preview("add", [CACHE], index=system["index"])
    assert bare["postinst"][CACHE]["approval_sha256"] is None
    report = apply(**{**args, "operation": None})
    scope = report["postinst"][CACHE]
    assert scope["approval_sha256"] == approval.sha256
    assert not system["root"].exists()
    for wrong in (scope["new"]["sha256"], scope["hook"]["sha256"], scope["plan_sha256"]):
        with pytest.raises(MeiError, match="独立授权"):
            apply(**args, approvals=[Approval(wrong, time.time() + 60)])
    with pytest.raises(MeiError, match="过期"):
        apply(**args, approvals=[Approval(approval.sha256, 0)])
    with pytest.raises(MeiError, match="独立授权"):
        apply(**{**args, "root": tmp_path / "other"}, approvals=[approval])
    checks = iter([True, False])
    with pytest.raises(MeiError, match="撤回"):
        apply(
            **args, approvals=[Approval(approval.sha256, approval.expires_at, lambda: next(checks))]
        )
    monkeypatch.setattr(postinst, "_runner", lambda: {"version": "b"})
    with pytest.raises(MeiError, match="独立授权"):
        apply(**args, approvals=[approval])
    assert not list((system["root"] / "packages").iterdir())


@pytest.mark.integration
@LINUX
def test_cli_isolated_upgrade_lease_and_removal(system, tmp_path, monkeypatch, capsys):
    root = system["root"]
    monkeypatch.setenv("DEVICE_SECRET", "not-exported")
    args, approval = request_hook(system, tmp_path)
    path = tmp_path / "plan.json"
    path.write_bytes(args["plan"])
    command = [
        "add",
        CACHE,
        "--index",
        str(system["index"]),
        "--root",
        str(root),
        "--root-id",
        "desktop",
        "--json",
    ]
    assert main([*command, "--check-plan", str(path)]) == 0
    scope = json.loads(capsys.readouterr().out)["data"]["postinst"][CACHE]
    assert scope["approval_sha256"] == approval.sha256 and approval.sha256
    assert (
        main(
            [
                *command,
                "--apply-plan",
                str(path),
                "--operation",
                "op-1",
                "--approve-postinst",
                approval.sha256,
            ]
        )
        == 0
    )
    first = json.loads(capsys.readouterr().out)["data"]
    assert first == apply(**args)
    evidence = first["receipts"][-1]["postinst"]
    assert evidence["approval_sha256"] == approval.sha256 and not evidence["changed"]
    old = derived(root)
    assert (old / "local/cache").read_bytes() == b"cache\n"
    assert evidence["files"][1] == dict(
        path="local/cache", size=6, mode=0o600, sha256=digest(b"cache\n")
    )
    ctx = json.loads((old / "context").read_bytes())
    assert ctx["operation_id"] == "op-1" and ctx["attempt"] == 1 and ctx["old"] is None
    assert evidence["input_sha256"] == digest(encode(ctx))
    assert not change(system, "same", names=[CACHE])["receipts"]
    with installation.open_snapshot(root) as held:
        assert [row["path"] for row in held.files(CACHE)] == ["data.txt"]
        update, approved = request_hook(system, tmp_path, revision=2)
        with pytest.raises(MeiError, match="独立授权"):
            apply(**update, approvals=[approval])
        second = apply(**update, approvals=[approved])
        new = derived(root)
        assert new != old and second["revision"] == 2
        assert json.loads((new / "context").read_bytes())["old"] == ctx["new"]
        monkeypatch.setattr(postinst, "_runner", lambda: None)
        assert change(dict(root=root), "remove", "remove", [CACHE, WEB, BACKEND])["revision"] == 3
        assert installation.recover(root)["cleanup_pending"] and old.exists()
    assert not installation.recover(root)["cleanup_pending"] and not old.exists()
    assert new.exists()
    assert change(system, "static")["revision"] == 4 and not new.exists()


@pytest.mark.integration
@LINUX
@pytest.mark.parametrize(
    "script",
    [
        "raise SystemExit(5)",
        'print("bad")',
        'print(\'{"changed":true,"changed":false}\')',
        "import sys;sys.stdout.buffer.write(bytes([255]))",
        "print('{\"changed\":true}');print(1)",
        "print('{\"changed\":1}')",
        'print("x"*4097)',
        'import sys;print("secret"*900,file=sys.stderr)',
        "import os;os.fork()",
        "import socket;socket.socket()",
        'import os;os.symlink("/input/data.txt","link")',
        'import os;os.open("exe",os.O_CREAT|os.O_WRONLY,0o700)',
        'open("bad:name","w")',
        'open("x","wb").write(b"x"*(2**20+1))',
        'for i in range(129): open(str(i),"wb").close()',
        'for i in range(9): open(str(i),"wb").write(b"x"*2**20)',
        "a=bytearray(300*2**20)",
        "while True: pass",
    ],
)
def test_invalid_script_aborts_group(system, tmp_path, script):
    if not script.startswith(("print", "import sys;sys.stdout")):
        script += """\nprint('{"changed":true}')"""
    args, approval = request_hook(system, tmp_path, script, timeout=1 if "while" in script else 5)
    with pytest.raises(MeiError, match="超时" if "while" in script else "postinst"):
        apply(**args, approvals=[approval])
    root = system["root"]
    state = installation.operation_status(root, args["operation"])
    assert state["state"] == "failed" and state["stage"] == "postinst"
    assert "secret" not in state["error"] and not list((root / "packages").iterdir())
    assert query_status(root)["revision"] == 0


def test_previous_install_db_read_only_then_upgrade(system):
    root = system["root"]
    first = change(system, "installed")
    with closing(sqlite3.connect(root / "packages.sqlite3", autocommit=True)) as db:
        db.execute("ALTER TABLE objects DROP COLUMN derived")
        db.execute("PRAGMA user_version=1")
        assert query_status(root)["snapshot"] == first["snapshot"]
        assert db.execute("PRAGMA user_version").fetchone()[0] == 1
        assert not change(system, "unchanged")["applied"]
        assert db.execute("PRAGMA user_version").fetchone()[0] == 2
        assert installation.operation_status(root, "installed")["result"] == first


@pytest.mark.integration
@LINUX
def test_upgrade_revoked_at_commit_then_retry_and_tamper(system, tmp_path):
    root = system["root"]
    args, approval = request_hook(system, tmp_path)
    first = apply(**args, approvals=[approval])
    old = derived(root)
    (root / "notes").write_bytes(b"user")
    next_args, next_approval = request_hook(system, tmp_path, revision=2)

    def approved():
        return len(list(root.glob("packages/*/derived/local/cache"))) == 1

    revocable = Approval(next_approval.sha256, next_approval.expires_at, approved)
    with pytest.raises(MeiError, match="撤回"):
        apply(**next_args, approvals=[revocable])
    assert installation.operation_status(root, "op-2")["stage"] == "commit"
    assert query_status(root)["snapshot"] == first["snapshot"]
    assert list(root.glob("packages/*/derived")) == [old]
    assert (old / "local/cache").read_bytes() == b"cache\n"
    result = apply(**next_args, approvals=[next_approval])
    assert result["attempt"] == 2
    new = derived(root)
    assert new != old and json.loads((new / "context").read_bytes())["attempt"] == 2
    assert (root / "notes").read_bytes() == b"user"
    (new / "local/cache").write_bytes(b"changed")
    with pytest.raises(MeiError, match="内容"):
        installation.open_snapshot(root)


@pytest.mark.integration
@LINUX
def test_unknown_derived_file_prevents_cleanup(system, tmp_path, monkeypatch):
    args, approval = request_hook(system, tmp_path)
    root = system["root"]

    def partial(path, contents):
        (path / "derived/context").write_bytes(b"incomplete")
        (path / "derived/unknown").write_bytes(b"keep")
        raise OSError("injected")

    monkeypatch.setattr(package_objects, "save_derived", partial)
    with pytest.raises(OSError, match="injected"):
        apply(**args, approvals=[approval])
    pending = installation.recover(root)["cleanup_pending"]
    assert len(pending) == 1 and pending[0]["retries"] == 2
    directory = root / "packages" / pending[0]["token"] / "derived"
    assert (directory / "unknown").read_bytes() == b"keep"
    (directory / "unknown").unlink()
    assert not installation.recover(root)["cleanup_pending"] and not directory.exists()


@pytest.mark.integration
@LINUX
@pytest.mark.parametrize("point", ["partial", "before", "after"])
def test_real_process_death(system, tmp_path, point):
    args, approval = request_hook(system, tmp_path)
    root = system["root"]
    script = """
import os,sys,time
from pathlib import Path
sys.path.insert(0,sys.argv[1])
from mei import package_objects
from mei.application import package_transaction as tx
from mei.application.offline import apply
from mei.postinst import Approval
point=sys.argv[2]
def crash_after(fn):
    def crash(*args,**kwargs):
        result=fn(*args,**kwargs)
        if point!="partial" or "derived" in args[0].parts:
            os._exit(27)
        return result
    return crash
if point=="partial":
    package_objects._write=crash_after(package_objects._write)
elif point=="before":
    tx._publish=crash_after(tx._publish)
else:
    tx._run=crash_after(tx._run)
apply("add", ["observer-cache"], operation="op-1",root=Path(sys.argv[3]),
      index=Path(sys.argv[4]),plan=sys.argv[5].encode(),
      approvals=[Approval(sys.argv[6],time.time()+60)])
"""
    proc = subprocess.run(
        [
            sys.executable,
            "-IB",
            "-c",
            script,
            Path(mei.__file__).parents[1],
            point,
            root,
            system["index"],
            args["plan"].decode(),
            approval.sha256,
        ],
        timeout=30,
    )
    assert proc.returncode == 27
    prior = next(root.glob("packages/*/derived"))
    assert (prior / "context").exists()
    committed = point == "after"
    recovery = installation.recover(root)
    assert recovery["revision"] == int(committed) and not recovery["cleanup_pending"]
    assert prior.exists() == committed
    state = installation.operation_status(root, "op-1")
    if committed:
        system["index"].rename(tmp_path / "offline")
        assert state["state"] == "committed" and apply(**args) == state["result"]
        assert derived(root) == prior
    else:
        assert state["state"] == "interrupted"
        retry = apply(**args, approvals=[approval])
        assert retry["attempt"] == 2 and derived(root) != prior
        assert json.loads((derived(root) / "context").read_bytes())["attempt"] == 2


@pytest.mark.integration
@LINUX
def test_all_approvals_required_before_dependency_runs(system, tmp_path, monkeypatch):
    cache = package(tmp_path)
    control, data = sections(cache.read_bytes())
    meta = json.loads(control["package.json"])
    meta.update(id="another-cache", requires=[dict(id=CACHE, version="=1.0.0")])
    script = meta["hooks"]["postinst"]
    control[script["path"]] = b"raise SystemExit(2)"
    script["sha256"] = digest(control[script["path"]])
    control["package.json"] = encode(meta)
    dependent = tmp_path / "second.ghpkg"
    dependent.write_bytes(repack(control, data))
    build_index(system["index"], [cache, dependent])
    report = preview("add", ["another-cache"], **system)
    args = dict(
        system,
        action="add",
        requests=["another-cache"],
        operation="group",
        plan=encode(report["plan"]),
    )
    approvals = [
        Approval(report["postinst"][key]["approval_sha256"], time.time() + 120)
        for key in (CACHE, "another-cache")
    ]
    invoke = postinst._invoke
    seen = []

    def run(*args):
        seen.append(json.loads(args[2])["package"])
        return invoke(*args)

    monkeypatch.setattr(postinst, "_invoke", run)
    with pytest.raises(MeiError, match="独立授权"):
        apply(**args, approvals=approvals[:1])
    assert seen == []
    with pytest.raises(MeiError, match="隔离执行失败"):
        apply(**args, approvals=approvals)
    assert seen == [CACHE, "another-cache"]
    assert not list((system["root"] / "packages").iterdir())
    assert query_status(system["root"])["revision"] == 0


def test_cancelled_preparation_discards_group(system, tmp_path, monkeypatch):
    monkeypatch.setattr(postinst, "_runner", lambda: {"version": "test"})
    args, approval = request_hook(system, tmp_path)

    def cancel(*args):
        raise KeyboardInterrupt

    monkeypatch.setattr(postinst, "_invoke", cancel)
    with pytest.raises(KeyboardInterrupt):
        apply(**args, approvals=[approval])
    root = system["root"]
    assert installation.operation_status(root, "op-1")["state"] == "failed"
    assert not list((root / "packages").iterdir())
