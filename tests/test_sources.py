# SPDX-License-Identifier: Apache-2.0
"""使用真实 Git 仓库和包归档验证同步边界。"""

import json
import subprocess

import pytest
from packaging_samples import BACKEND, ROOT, WEB, read

from mei.application.offline import preview
from mei.cli import main
from mei.errors import MeiError
from mei.index import build_index
from mei.sources import configure, selected_index


def git(repo, *args):
    return subprocess.check_output(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "-c",
            "commit.gpgsign=false",
            *args,
        ],
        cwd=repo,
        text=True,
    ).strip()


def commit(repo):
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "snapshot")
    return git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path, make):
    repo = tmp_path / "unstable"
    build_index(repo, [make("probe")])
    git(repo, "init", "-q", "-b", "unstable")
    commit(repo)
    return repo


def test_sync_add_and_update(repo, make, tmp_path, capsys):
    root = tmp_path / "offline"
    assert main(["source", "add", "local", str(repo)]) == 0
    assert main(["add", "-s", "probe"]) == 1
    assert "尚未同步" in capsys.readouterr().err
    assert main(["sync", "--json"]) == 0
    sha = json.loads(capsys.readouterr().out)["data"]["sources"]["local"]["commit"]
    assert sha == git(repo, "rev-parse", "HEAD")
    build_index(repo, [make("probe", revision=2)])
    assert main(["sync"]) == 0
    capsys.readouterr()
    assert main(["add", "--root", str(root), "-s", "probe", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["data"]["index"]["commit"] == sha
    assert not root.exists()
    assert main(["add", "--root", str(root), "probe"]) == 0
    assert len(selected_index(None).entries) == 1
    commit(repo)
    assert main(["sync", "local"]) == 0
    assert len(selected_index(None).entries) == 2
    repo.rename(tmp_path / "unavailable")
    assert main(["update", "--root", str(root)]) == 0
    assert main(["source", "remove", "local"]) == 0
    assert selected_index(None) is None
    assert main(["remove", "--root", str(root), "probe"]) == 0


def test_failure_preserves_snapshot(repo, tmp_path):
    configure("add", "local", repo)
    current = configure("sync")
    archive = next((repo / "pool").iterdir())
    original = archive.read_bytes()
    archive.write_bytes(b"corrupt")
    commit(repo)
    with pytest.raises(MeiError):
        configure("sync")
    assert configure("list") == current
    selected_index(None).verify()
    index = selected_index(None).root / "index.json"
    index.write_bytes(index.read_bytes() + b" ")
    with pytest.raises(MeiError, match="摘要"):
        selected_index(None)
    archive.write_bytes(original)
    commit(repo)
    configure("sync")
    selected_index(None).verify()
    cached = selected_index(None).root / "index.json"
    cached.write_bytes(b"broken")
    configure("sync")
    selected_index(None).verify()


def test_select_and_reject_deletion(repo):
    configure("add", "first", repo)
    configure("add", "other", repo)
    configure("sync", "other")
    assert configure("list")["active"] == "first"
    assert selected_index(repo).commit is None
    configure("use", "other")
    path = repo / "index.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), "packages": []}))
    commit(repo)
    with pytest.raises(MeiError, match="删除"):
        configure("sync")
    assert len(selected_index(None).entries) == 1
    with pytest.raises(MeiError):
        configure("add", "../escape", repo)


def test_package_source_offline_and_yank_evidence(tmp_path):
    source = tmp_path / "remote"
    idx = build_index(source, [ROOT / f"{key}.ghpkg" for key in (WEB, BACKEND)])
    git(source, "init", "-q", "-b", "unstable")
    commit(source)
    configure("add", "observer", source)
    configure("sync")
    build_index(source, [], yank=(idx.entries[0]["sha256"],))
    commit(source)
    old = configure("sync")
    (source / "index.json").write_bytes(read("index.json"))
    commit(source)
    with pytest.raises(MeiError, match="撤回"):
        configure("sync")
    assert configure("list") == old
    source.rename(tmp_path / "unavailable")
    assert not preview("add", [WEB], target="linux-x86_64")["compatible"]
    assert preview("add", [BACKEND], target="linux-x86_64")["compatible"]
    assert not (tmp_path / "system").exists()
