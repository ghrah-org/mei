# SPDX-License-Identifier: Apache-2.0
"""在独立安装根验证精确提交、进程中断、读者持有和对象回收。"""

import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event

import pytest
from packaging_samples import BACKEND, WEB, archive, sections
from test_binary_archive import digest, encode, repack

import mei
from mei import installation, package_objects
from mei.application.offline import apply, preview, query_status
from mei.errors import MeiError
from mei.index import build_index
from mei.native_artifact import execution_target

THEME = "ghrah-theme"


def sample(tmp, key, *, part=None, **overrides):
    control, data = sections(archive(key))
    target = "-".join(execution_target().split("-")[:2])
    meta = json.loads(control["package.json"]) | dict(target=target) | overrides
    if part:
        prefix = f"web/{part}/"
        data = {name: item for name, item in data.items() if name.startswith(prefix)}
        table = [f for f in json.loads(control["files.json"]) if f["path"] in data]
        control["files.json"] = encode(table)
        meta["files_sha256"] = digest(control["files.json"])
        meta["artifacts"] = [a for a in meta["artifacts"] if a["path"] == prefix]
    control["package.json"] = encode(meta)
    path = tmp / f"pkg-{len(list(tmp.iterdir()))}.ghpkg"
    path.write_bytes(repack(control, data))
    return path


@pytest.fixture
def system(tmp_path):
    repo = tmp_path / "source"
    build_index(repo, [sample(tmp_path, key) for key in (WEB, BACKEND)])
    return dict(root=tmp_path / "desktop", index=repo, root_id="desktop")


def change(system, op, action="add", names=(WEB,), **kwargs):
    report = preview(action, names, **system, **kwargs)
    assert report["compatible"], report
    return apply(action, names, **system, **kwargs, operation=op, plan=encode(report["plan"]))


def test_held_snapshot_survives_upgrade_remove_and_reinstall(system, tmp_path):
    root = system["root"]
    first = change(system, "first")
    assert [r["id"] for r in first["receipts"]] == [BACKEND, WEB]
    assert not first["activated"]
    (root / "notes").write_bytes(b"user")
    initial = query_status(root)
    web = Path(initial["installed"][0]["path"])
    with installation.open_snapshot(root, 1) as held:
        style = held.resource(WEB, "style", "web-assets")
        files = held.files(WEB)
        files.clear()
        assert len(held.files(WEB)) == 6
        assert held.definition(BACKEND, "observer")
        build_index(system["index"], [sample(tmp_path, WEB, revision=3)])
        second = change(system, "upgrade", "update")
        assert second["revision"] == 2
        assert second["receipts"][0]["action"] == "upgrade"
        assert second["snapshot"]["packages"][0]["revision"] == 3
        assert held.document() == first["snapshot"]
        with installation.open_snapshot(root, 1) as previous:
            assert previous.document() == held.document()
        assert not preview("remove", [BACKEND], root=root)["compatible"]
        third = change(dict(root=root), "remove", "remove", [WEB, BACKEND])
        assert third["withdraw"] == [WEB, BACKEND]
        assert not query_status(root)["installed"]
        assert web.exists() and held.resource(WEB, "style", "web-assets") == style
        assert installation.recover(root)["cleanup_pending"]
        with pytest.raises(MeiError, match="未保留"):
            installation.open_snapshot(root, 1)
    with pytest.raises(MeiError, match="已关闭"):
        held.document()
    assert not installation.recover(root)["cleanup_pending"]
    assert not web.exists()
    assert change(system, "again")["revision"] == 4
    assert (root / "notes").read_bytes() == b"user"


def test_split_then_merge_theme_with_atomic_ownership(system, tmp_path):
    change(system, "initial")
    original = json.loads(sections(archive(WEB))[0]["package.json"])
    requires = original["requires"] + [dict(id=THEME, version="=0.3.0-alpha.0")]
    build_index(
        system["index"],
        [
            sample(tmp_path, WEB, part="theme", id=THEME, requires=[]),
            sample(tmp_path, WEB, part="shell", revision=3, requires=requires),
        ],
    )
    split = change(system, "split", "update", [WEB])
    assert [(r["id"], r["action"]) for r in split["receipts"]] == [
        (THEME, "install"),
        (WEB, "upgrade"),
    ]
    assert split["snapshot"]["requests"] == [WEB]
    with installation.open_snapshot(system["root"]) as reader:
        assert len(reader.files(WEB)) == 4
        style = reader.resource(THEME, "style", "web-assets")
        build_index(system["index"], [sample(tmp_path, WEB, revision=4)])
        merged = change(system, "merge", "update", [WEB], also_remove=[THEME])
        assert merged["revision"] == 3 and merged["withdraw"] == [WEB, THEME]
        with installation.open_snapshot(system["root"]) as current:
            assert current.resource(WEB, "style", "web-assets") == style
            assert THEME not in current.pins() and len(current.files(WEB)) == 6


def test_seven_packages_and_two_direct_requests(system, tmp_path):
    extras = [
        sample(tmp_path, "meta", id=f"extra-{i}", requires=[dict(id=WEB, version="=0.3.0-alpha.0")])
        for i in range(4)
    ]
    extras.append(
        sample(
            tmp_path,
            "meta",
            id="bundle",
            requires=[dict(id=f"extra-{i}", version="=1.0.0") for i in range(4)],
        )
    )
    build_index(system["index"], extras)
    result = change(system, "seven", names=[WEB, "bundle"])
    assert len(result["snapshot"]["packages"]) == 7
    assert result["snapshot"]["requests"] == ["bundle", WEB]
    assert not preview("remove", [WEB], root=system["root"])["compatible"]
    assert change(system, "promote", names=[BACKEND])["revision"] == 2
    assert not change(system, "unchanged", names=[BACKEND])["applied"]
    assert query_status(system["root"])["revision"] == 2


@pytest.mark.parametrize("point", ["before", "after"])
def test_process_exit_rolls_back_or_returns_original_receipt(system, tmp_path, point):
    plan = preview("add", [WEB], **system)["plan"]
    root = system["root"]
    assert not root.exists()
    file = tmp_path / "plan.json"
    file.write_bytes(encode(plan))
    code = """
import sys,os
from pathlib import Path
sys.path.insert(0,sys.argv[1])
from mei.application import package_transaction as tx
from mei.application.offline import apply
point=sys.argv[5]
publish=tx._publish
def crash(*args):
    publish(*args)
    if point=="before":
        os._exit(27)
tx._publish=crash
run=tx._run
def lose(*args):
    run(*args)
    os._exit(27)
tx._run=lose
apply("add",["ghrah-observer"],root=Path(sys.argv[2]),index=Path(sys.argv[3]),
      operation="crash",plan=Path(sys.argv[4]).read_bytes())
"""
    result = subprocess.run(
        [
            sys.executable,
            "-IB",
            "-c",
            code,
            Path(mei.__file__).parents[1],
            root,
            system["index"],
            file,
            point,
        ],
        timeout=45,
    )
    assert result.returncode == 27
    expected = int(point == "after")
    assert installation.recover(root)["revision"] == expected
    state = installation.operation_status(root, "crash")
    if expected:
        system["index"].rename(tmp_path / "offline")
        assert state["state"] == "committed"
    else:
        assert state["state"] == "interrupted"
        assert not list((root / "packages").iterdir())
    retry = apply("add", [WEB], operation="crash", plan=json.dumps(plan).encode(), **system)
    assert retry["revision"] == 1 and retry["attempt"] == 2 - expected
    assert retry == installation.operation_status(root, "crash")["result"]
    if expected:
        assert retry == state["result"]
    with pytest.raises(MeiError, match="操作号"):
        apply("add", [WEB], operation="crash", plan=encode(plan | dict(revision=1)), **system)


def test_concurrent_writer_and_stale_plan(system, monkeypatch):
    raw = encode(preview("add", [WEB], **system)["plan"])
    entered, release = Event(), Event()
    prepare = package_objects.prepare

    def wait(*args):
        entered.set()
        assert release.wait(15)
        prepare(*args)

    monkeypatch.setattr(package_objects, "prepare", wait)

    def write(op):
        return apply("add", [WEB], plan=raw, operation=op, **system)

    with ThreadPoolExecutor(1) as pool:
        first = pool.submit(write, "one")
        try:
            assert entered.wait(15)
            assert query_status(system["root"])["revision"] == 0
            with pytest.raises(MeiError, match="写操作"):
                write("two")
        finally:
            release.set()
        assert first.result()["revision"] == 1
    with pytest.raises(MeiError, match="基线"):
        write("stale")
    assert installation.operation_status(system["root"], "stale")["state"] == "failed"


@pytest.mark.parametrize("fault", ["prepare", "source", "file", "host"])
def test_whole_batch_aborted_on_late_failure(system, monkeypatch, tmp_path, fault):
    change(system, "first")
    root = system["root"]
    before = query_status(root)["snapshot"]
    build_index(
        system["index"], [sample(tmp_path, WEB, revision=3), sample(tmp_path, BACKEND, revision=4)]
    )
    prepare = package_objects.prepare
    count = 0

    def fail(path, src, sha):
        nonlocal count
        prepare(path, src, sha)
        count += 1
        if count != 2:
            return
        if fault == "prepare":
            raise OSError("write failed")
        if fault == "source":
            with (system["index"] / "index.json").open("ab") as stream:
                stream.write(b" ")
        if fault == "file":
            (path / "data/web/theme/theme.css").write_bytes(b"broken")
        if fault == "host":
            monkeypatch.setattr(
                "mei.application.package_transaction.execution_target", lambda: "unknown-cpu"
            )

    monkeypatch.setattr(package_objects, "prepare", fail)
    with pytest.raises((MeiError, OSError)):
        change(system, "failure", "update", [])
    assert count == 2
    assert query_status(root)["snapshot"] == before
    failed = installation.operation_status(root, "failure")
    assert failed["state"] == "failed" and failed["baseline"] == 1
    assert failed["stage"] == ("prepare" if fault == "prepare" else "commit")
    assert not installation.recover(root)["cleanup_pending"]


def test_cleanup_retries_only_owned_objects(system, tmp_path, monkeypatch):
    root = system["root"]
    change(system, "first")
    old = Path(query_status(root)["installed"][0]["path"])
    stranger = root / "packages" / ("a" * 32)
    stranger.mkdir()
    (stranger / "intent.json").write_bytes(b"untrusted")
    build_index(system["index"], [sample(tmp_path, WEB, revision=3)])
    change(system, "upgrade", "update")
    with monkeypatch.context() as m:

        def busy(*args):
            raise PermissionError("occupied")

        m.setattr(package_objects, "discard", busy)
        assert change(system, "remove", "remove", [WEB])["revision"] == 3
        retry = installation.recover(root)
        assert retry["cleanup_pending"][0]["retries"] == 2 and old.exists()
    assert installation.recover(root) == dict(
        revision=3, unrecognized=[stranger.name], cleanup_pending=[]
    )
    assert not old.exists() and (stranger / "intent.json").exists()


def test_history_after_uninstall_and_disallowed_hooks(system, tmp_path):
    build_index(system["index"], [sample(tmp_path, "hook")])
    with pytest.raises(MeiError, match="postinst"):
        change(system, "hook", names=["observer-cache"])
    assert query_status(system["root"])["revision"] == 0
    change(system, "real")
    change(system, "remove", "remove", [WEB, BACKEND])
    other = build_index(tmp_path / "alternative", [sample(tmp_path, BACKEND, summary="replaced")])
    with pytest.raises(MeiError, match="历史身份"):
        change(system | dict(index=other.root), "different", names=[BACKEND])
    assert query_status(system["root"])["revision"] == 2


def test_mix_three_actions_and_protect_old_user_data(system, tmp_path):
    build_index(system["index"], [sample(tmp_path, "other")])
    change(system, "initial", names=[WEB, "other-observer"])
    requires = json.loads(sections(archive(WEB))[0]["package.json"])["requires"]
    requires.append(dict(id=THEME, version="=0.3.0-alpha.0"))
    build_index(
        system["index"],
        [
            sample(tmp_path, WEB, part="theme", id=THEME, requires=[]),
            sample(tmp_path, WEB, part="shell", revision=3, requires=requires),
        ],
    )
    result = change(system, "three", "update", [WEB], also_remove=["other-observer"])
    assert [(r["id"], r["action"]) for r in result["receipts"]] == [
        (THEME, "install"),
        (WEB, "upgrade"),
        ("other-observer", "remove"),
    ]
    assert result["revision"] == 2 and result["snapshot"]["requests"] == [WEB]
    with installation.open_snapshot(system["root"], 1) as old:
        assert "other-observer" in old.pins() and THEME not in old.pins()


@pytest.mark.parametrize("fault", ["package.ghpkg", "data/web/theme/theme.css", "data/unowned"])
def test_tamper_blocks_snapshot_and_reuse(system, fault):
    change(system, "first")
    root = system["root"]
    path = Path(query_status(root)["installed"][0]["path"]) / fault
    path.write_bytes(b"changed")
    with pytest.raises(MeiError):
        installation.open_snapshot(root)
    with pytest.raises(MeiError):
        preview("update", [], **system)
    assert installation.recover(root)["revision"] == 1
    assert path.read_bytes() == b"changed"


def test_recovery_policy_rechecked_and_recorded(system):
    repo = system["index"]
    doc = preview("add", [WEB], **system)["plan"]
    sha = doc["changes"][0]["after"]
    current = build_index(repo, [], yank=(sha,))
    doc["source_sha256"] = current.digest
    with pytest.raises(MeiError, match="撤回"):
        apply("add", [WEB], operation="restore", plan=encode(doc), **system)
    state = installation.operation_status(system["root"], "restore")
    assert state["stage"] == "preflight" and state["state"] == "failed"
    receipt = apply("add", [WEB], operation="restore", plan=encode(doc), recover=[sha], **system)
    assert receipt["attempt"] == 2
    assert receipt["recovered"] == [dict(id=WEB, sha256=sha, source_sha256=current.digest)]
