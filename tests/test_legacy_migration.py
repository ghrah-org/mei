# SPDX-License-Identifier: Apache-2.0
"""旧根只读保留，新根独立提交。旧包撤下与新包安装是两笔不同的操作。"""

import json
import shutil
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

import pytest
from packaging_samples import BACKEND, WEB
from test_binary_archive import digest, encode
from test_installation import HOOK, invoke, snapshot
from test_package_recovery import sample

from mei import installation, package_objects
from mei.application.offline import apply, preview, query_status
from mei.errors import MeiError
from mei.index import build_index

PRERM = HOOK.replace("postinst", "prerm").replace('["staging"]', "[]")


def install_old(root, archive):
    sha = digest(archive.read_bytes())
    result = apply("add", [str(archive)], root=root, trusted=[sha])
    assert result["applied"] and not result["receipts"]
    return sha, result["operation"]


def test_independent_roots_and_retry(make, tmp_path, monkeypatch):
    old, new = tmp_path / "old", tmp_path / "new"
    names = ["ghrah-observer-web", "ghrah-web-style"]
    assert apply("add", [str(make(name)) for name in names], root=old)["applied"]
    (old / "settings").write_bytes(b"private")
    original = snapshot(old)
    repo = tmp_path / "index"
    build_index(repo, [sample(tmp_path, key) for key in (WEB, BACKEND)])
    args = dict(action="add", requests=[WEB], index=repo, root_id="desktop")
    plan = encode(preview(**args, root=new)["plan"])
    commit = dict(args, plan=plan, operation="move")
    for wrong in [old, old / "nested", old / "objects" / "sub"]:
        with pytest.raises(MeiError, match="旧安装根|嵌套"):
            apply(**commit, root=wrong)
    with pytest.raises(MeiError, match="旧安装根"):
        installation.recover(old)
    assert not new.exists() and snapshot(old) == original

    prepare = package_objects.prepare

    def fail(path, source, sha):
        prepare(path, source, sha)
        if len(list(path.parent.iterdir())) == 2:
            raise OSError("second package")

    with monkeypatch.context() as m:
        m.setattr(package_objects, "prepare", fail)
        with pytest.raises(OSError, match="second package"):
            apply(**commit, root=new)
    assert installation.operation_status(new, "move")["state"] == "failed"
    assert installation.recover(new) == dict(revision=0, cleanup_pending=[], unrecognized=[])
    assert not list((new / "packages").iterdir()) and snapshot(old) == original
    result = apply(**commit, root=new)
    assert result["attempt"] == 2 and result["revision"] == 1
    assert result["snapshot"]["requests"] == [WEB]
    assert not (new / "settings").exists()
    with installation.open_snapshot(new) as current:
        assert current.definition(BACKEND, "observer")
        for key in ("shell", "style"):
            assert current.resource(WEB, key, "web-assets")
    with pytest.raises(MeiError, match="嵌套"):
        apply("add", [str(make("example"))], root=new / "child")
    assert [row["id"] for row in query_status(old)["installed"]] == names
    assert snapshot(old) == original and not (new / "child").exists()


def test_old_and_new_authorization_are_separate(make, tmp_path, monkeypatch, capsys):
    root = tmp_path / "old"
    old = make("probe", options=PRERM)
    sha, operation = install_old(root, old)
    updated = make("probe", revision=2, options=HOOK)
    other = digest(updated.read_bytes())
    monkeypatch.setattr(installation, "run_hook", lambda *a: pytest.fail("不可执行"))
    before = snapshot(root)
    plan = invoke(capsys, "update", "-s", "--root", root, updated)["data"]
    assert plan["pending_prerm"] == {"probe": sha} and plan["pending_trust"] == {"probe": other}
    assert plan["prerm"]["probe"]["operation"] == operation
    assert plan["prerm"]["probe"]["hook"]["writes"] == []
    for trusted, needed in [(sha, "pending_trust"), (other, "pending_prerm")]:
        result = apply("update", [str(updated)], root=root, trusted=[trusted])
        assert not result["applied"] and result[needed] and not result["compatible"]
    blocked = invoke(capsys, "remove", "--root", root, "probe", ok=False)
    assert all(s in blocked["diagnostics"][0] for s in ("prerm", operation, sha))
    assert snapshot(root) == before
    manual = preview("remove", ["probe"], installed=[old])
    assert manual["pending_prerm"] == {"probe": sha}
    bad = make(
        "unsupported", options=HOOK.replace("postinst", "postrm").replace("staging", "derived")
    )
    assert not preview("add", [str(bad)])["compatible"]


def test_missing_install_evidence_blocks_even_fresh_confirmation(make, tmp_path, monkeypatch):
    root = tmp_path / "old"
    sha, operation = install_old(root, make("probe", options=PRERM))
    with closing(sqlite3.connect(root / "mei.sqlite3", autocommit=True)) as db:
        plan = json.loads(db.execute("SELECT plan FROM operations").fetchone()[0])
        del plan["pending_trust"]
        db.execute("UPDATE operations SET plan=?", (json.dumps(plan),))
    before = snapshot(root)
    monkeypatch.setattr(installation, "run_hook", lambda *a: pytest.fail("不可执行"))
    result = apply("remove", ["probe"], root=root, trusted=[sha])
    assert not result["applied"] and operation in result["diagnostics"][0]
    assert "原授权证据" in result["diagnostics"][0] and snapshot(root) == before


def test_prerm_rechecks_original_archive_before_execution(make, tmp_path, monkeypatch):
    root = tmp_path / "old"
    sha, _ = install_old(root, make("probe", options=PRERM))
    original = installation.run_hook

    def replace(slot, *args):
        with (slot / "package.ghpkg").open("ab") as out:
            out.write(b"changed")
        return original(slot, *args)

    monkeypatch.setattr(installation, "run_hook", replace)
    with pytest.raises(MeiError, match="归档摘要变化"):
        apply("remove", ["probe"], root=root, trusted=[sha])


@pytest.mark.integration
@pytest.mark.skipif(sys.platform != "linux" or not shutil.which("bwrap"), reason="需要 Linux 隔离")
@pytest.mark.parametrize("action", ["remove", "update"])
@pytest.mark.parametrize("fail", [True, False])
def test_real_prerm_contract_and_rollback(make, tmp_path, action, fail):
    root = tmp_path / "old"
    script = f"""
import json,sys
from pathlib import Path
ctx=json.load(sys.stdin)
assert ctx['phase']=='prerm' and ctx['action']=={("remove" if action == "remove" else "upgrade")!r}
assert ctx['package']=='probe' and ctx['old']=='1.0.0'
assert ctx['new']=={(None if action == "remove" else "1.0.0")!r}
assert ctx['attempt']==1 and 'schema' not in ctx
try:
    Path('forbidden').write_text('no')
except OSError:
    pass
else:
    raise AssertionError
print(json.dumps({{'changed':False}}))
raise SystemExit({9 if fail else 0})
"""
    archive = make("probe", options=PRERM, script=script)
    sha, operation = install_old(root, archive)
    archive.unlink()
    args = ["probe"] if action == "remove" else [str(make("probe", revision=2))]
    original = query_status(root)
    slot = Path(original["installed"][0]["path"])
    before = snapshot(slot)
    if fail:
        with pytest.raises(MeiError, match=operation) as caught:
            apply(action, args, root=root, trusted=[sha])
        assert "prerm 失败 (9)" in str(caught.value)
        assert query_status(root) == original and snapshot(slot) == before
        assert not list((root / "objects").glob("*/intent.json"))
    else:
        result = apply(action, args, root=root, trusted=[sha])
        assert result["revision"] == 2 and result["receipts"][0]["phase"] == "prerm"
        assert result["receipts"][0]["archive_sha256"] == sha
        assert slot.exists() == (action == "update")
