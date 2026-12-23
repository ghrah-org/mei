# SPDX-License-Identifier: Apache-2.0
"""离线安装数据库、选择提交和脚本执行边界。"""

import hashlib
import json
import shutil
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from mei import installation
from mei.cli import main
from mei.errors import MeiError

HOOK = """
[hooks.postinst]
runner = "python3.15"
timeout_seconds = 5
path = "scripts/check.py"
writes = ["staging"]
"""


def invoke(capsys, *args, ok=True):
    returncode = main([*map(str, args), "--json"])
    captured = capsys.readouterr()
    assert not captured.err
    result = json.loads(captured.out)
    assert (returncode == 0) == ok, result
    assert bool(result["diagnostics"]) != ok
    return result


def snapshot(root):
    return {
        p: (p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else None) for p in root.rglob("*")
    }


def test_root_status_and_live_simulation(make, capsys, monkeypatch, tmp_path):
    kernel = make("kernel")
    manager = make("manager", options='requires=[{id="kernel",version="=1.0.0"}]')
    root = tmp_path / "offline 1"
    monkeypatch.setenv("MEI_ROOT", str(root))
    assert invoke(capsys, "status")["data"]["revision"] == 0
    sim = invoke(capsys, "add", "-s", kernel, manager)["data"]
    assert not root.exists()
    result = invoke(capsys, "add", kernel.with_suffix(""), manager)["data"]
    assert result["applied"] and result["revision"] == 1
    assert result["changes"] == sim["changes"]
    kernel.unlink()
    manager.unlink()
    old = snapshot(root)
    current = invoke(capsys, "status")["data"]
    assert len(current["installed"]) == 2
    for package in current["installed"]:
        path = Path(package["path"])
        assert (path / "delivery/artifacts/content/data").read_text() == "sample"
        assert (
            hashlib.sha256((path / "package.ghpkg").read_bytes()).hexdigest() == package["sha256"]
        )
    blocked = invoke(capsys, "-s", "remove", "kernel", ok=False)
    assert blocked["data"]["revision"] == 1 and "manager" in blocked["diagnostics"][0]
    assert invoke(capsys, "remove", "kernel", ok=False)["diagnostics"] == blocked["diagnostics"]
    assert snapshot(root) == old
    assert invoke(capsys, "--root", tmp_path / "other", "status")["data"]["installed"] == []
    (root / "user-data").write_text("keep")
    invoke(capsys, "remove", "manager", "kernel")
    assert invoke(capsys, "status")["data"]["installed"] == []
    assert not list((root / "objects").iterdir())
    assert (root / "user-data").read_text() == "keep"


def test_version_lookup_and_reuse(make, tmp_path, capsys):
    archive = make("probe")
    first = archive.rename("probe-1.0.0-1-linux-x86_64.ghpkg")
    assert invoke(capsys, "inspect", "probe")["data"]["package"]["id"] == "probe"
    second = make("probe", revision=2).rename("probe-1.0.0-2-linux-x86_64.ghpkg")
    root = tmp_path / "instance"
    assert "多个版本" in invoke(capsys, "add", "--root", root, "probe", ok=False)["diagnostics"][0]
    for cmd, path in [("add", first), ("update", second)]:
        args = [cmd, "--root", root, path.with_suffix("")]
        assert invoke(capsys, *args)["data"]["applied"]
        assert not invoke(capsys, *args)["data"]["applied"]
    state = installation.status(root)
    assert state["revision"] == 2 and len(state["retained"]) == 1
    assert state["installed"][0]["revision"] == 2
    assert (Path(state["retained"][0]["path"]) / "delivery/manifest.json").is_file()
    invoke(capsys, "remove", "--root", root, "probe")
    assert not list((root / "objects").iterdir())
    assert not installation.status(root)["retained"]


def test_refuse_mixed_sources_and_existing_directory(make, capsys, tmp_path):
    p = make("demo")
    root = tmp_path / "existing"
    root.mkdir()
    (root / "files").touch()
    assert "空目录" in invoke(capsys, "add", "--root", root, p, ok=False)["diagnostics"][0]
    for mode in ([], ["-s"]):
        assert (
            "--installed"
            in invoke(capsys, "add", *mode, "--root", root, "--installed", p, p, ok=False)[
                "diagnostics"
            ][0]
        )
    assert not (root / "mei.sqlite3").exists()


def test_rollback_on_failed_update(make, monkeypatch, tmp_path):
    root = tmp_path / "offline"
    installation.change(root, "add", [make("a"), make("b")], simulate=False)
    before = installation.status(root)

    def fail(*args):
        raise OSError("test interruption")

    monkeypatch.setattr(installation, "_sync_stage", fail)
    with pytest.raises(OSError, match="test interruption"):
        installation.change(
            root, "update", [make("a", "2.0.0"), make("b", "2.0.0")], simulate=False
        )
    assert installation.status(root) == before
    assert len(list((root / "objects").iterdir())) == 1


def test_historical_digest_is_checked_even_after_remove(make, tmp_path):
    root = tmp_path / "offline"
    installation.change(root, "add", [make("probe")], simulate=False)
    installation.change(root, "remove", ["probe"], simulate=False)
    replacement = make("probe", options='conflicts=[{id="a",version="=1.0.0"}]')
    for simulate in (True, False):
        result = installation.change(root, "add", [replacement], simulate=simulate)
        assert "历史归档摘要不同" in result["diagnostics"][0]
    assert installation.status(root)["revision"] == 2


@pytest.mark.parametrize(
    "target", ["package.ghpkg", "delivery/manifest.json", "delivery/artifacts/content/data"]
)
def test_tampering_cannot_be_used_as_baseline(make, tmp_path, target):
    root = tmp_path / "offline"
    installation.change(root, "add", [make("demo")], simulate=False)
    slot = Path(installation.status(root)["installed"][0]["path"])
    (slot / target).write_bytes(b"broken")
    for simulate in (True, False):
        with pytest.raises(MeiError):
            installation.change(root, "remove", ["demo"], simulate=simulate)
    assert slot.is_dir()


def test_parallel_writers_use_latest_committed_state(make, tmp_path):
    root = tmp_path / "offline"
    installation.change(root, "add", [make("core")], simulate=False)
    candidate = make("plugin")
    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [
            pool.submit(installation.change, root, "add", [candidate], simulate=False)
            for _ in range(2)
        ]
    assert sum(job.result()["applied"] for job in jobs) == 1
    assert installation.status(root)["revision"] == 2


@pytest.mark.parametrize("committed", [False, True])
def test_interrupted_writer_reconciled_on_next_write(make, tmp_path, committed):
    root = tmp_path / "offline"
    archive = make("demo")
    crash = """
import os,sys
from pathlib import Path
from mei import installation as db
if int(sys.argv[3]):
    original = db._recover
    def stop(root, conn):
        if conn.execute('select count(*) from operations').fetchone()[0]:
            os._exit(23)
        original(root,conn)
    db._recover=stop
else:
    db._sync_stage=lambda stage:os._exit(23)
db.change(Path(sys.argv[1]),'add',[sys.argv[2]],simulate=False)
"""
    process = subprocess.run([sys.executable, "-c", crash, root, archive, str(int(committed))])
    assert process.returncode == 23
    assert list((root / "objects").glob("*/intent.json"))
    result = installation.change(root, "add", [archive], simulate=False)
    assert result["applied"] is not committed
    assert len(list((root / "objects").iterdir())) == 1
    assert not list((root / "objects").glob("*/intent.json"))
    assert installation.status(root)["revision"] == 1


def test_untrusted_hook_and_unsupported_phase_never_run(make, capsys, tmp_path):
    archive = make("hook", options=HOOK)
    root = tmp_path / "offline"
    args = ["add", "--root", root, archive]
    assert "hook" in invoke(capsys, *args, "-s")["data"]["pending_trust"]
    assert "trust-sha256" in invoke(capsys, *args, ok=False)["diagnostics"][0]
    assert not (tmp_path / "ran").exists()
    bad = make("post", options=HOOK.replace("postinst", "postrm").replace("staging", "derived"))
    assert "postrm" in invoke(capsys, "add", "-s", "--root", root, bad, ok=False)["diagnostics"][0]


@pytest.mark.integration
@pytest.mark.skipif(
    not sys.platform.startswith("linux") or not shutil.which("bwrap"),
    reason="需要 Linux Bubblewrap",
)
def test_isolated_hook_receipt_and_failure(make, tmp_path, monkeypatch):
    root = tmp_path / "offline"
    monkeypatch.setenv("MEI_PRIVATE", "secret")
    script = """
import os, json,sys
from pathlib import Path
assert "MEI_PRIVATE" not in os.environ
assert not Path('/home').exists()
ctx=json.load(sys.stdin)
assert ctx['action']=='install'
Path('result').write_text(ctx['package'])
print(json.dumps({'changed': True}))
"""

    def submit(action, path):
        return installation.change(
            root,
            action,
            [path],
            simulate=False,
            trusted=[hashlib.sha256(path.read_bytes()).hexdigest()],
        )

    first = make("hook", options=HOOK, script=script)
    result = submit("add", first)
    assert result["receipts"][0]["changed"]
    state = installation.status(root)
    slot = Path(state["installed"][0]["path"])
    assert (slot / "derived/result").read_text() == "hook"
    assert not submit("add", first)["applied"]
    failed = make("hook", revision=2, options=HOOK, script='print("invalid")')
    with pytest.raises(MeiError, match="回执"):
        submit("update", failed)
    assert installation.status(root) == state
    with sqlite3.connect(root / "mei.sqlite3") as db:
        assert (
            json.loads(db.execute("select receipts from operations").fetchone()[0])
            == result["receipts"]
        )
    installation.change(root, "remove", ["hook"], simulate=False)
    assert not slot.exists()
