# SPDX-License-Identifier: Apache-2.0
"""验证静态索引、按 ID 选包和离线事务之间的边界。"""

import json
from pathlib import Path

import pytest
from packaging_samples import BACKEND, ROOT, WEB, read

from mei.cli import main
from mei.errors import MeiError
from mei.index import Index, build_index
from mei.native_artifact import host_target


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "unstable"
    monkeypatch.setenv("MEI_INDEX", str(root))
    monkeypatch.setenv("MEI_ROOT", str(tmp_path / "system"))
    return root


def invoke(capsys, *args, ok=True):
    code = main([*map(str, args), "--json"])
    output = capsys.readouterr()
    assert not output.err
    result = json.loads(output.out)
    assert (code == 0) == ok, result
    assert bool(result["diagnostics"]) != ok
    return result["data"] if ok else str(result["diagnostics"])


def modify(repo, change):
    path = repo / "index.json"
    data = json.loads(path.read_bytes())
    change(data)
    path.write_text(json.dumps(data))


def test_stable_names_and_update_all(make, repo, capsys):
    kernel = make("kernel", "0.1.0-alpha.0")
    manager = make("manager", options='requires=[{id="kernel",version="=0.1.0-alpha.0"}]')
    first = invoke(capsys, "index", "build", "--out", repo, manager, kernel)
    assert first == invoke(capsys, "index", "list", "--index", repo)
    assert first == invoke(capsys, "index", "verify")
    assert first["suite"] == "unstable"
    kernel.unlink()
    manager.unlink()
    preview = invoke(capsys, "add", "manager", "-s")
    assert not Path("system").exists()
    assert preview["index"]["sha256"] == first["sha256"]
    assert [item["id"] for item in preview["changes"]] == ["kernel", "manager"]
    assert invoke(capsys, "add", "manager")["changes"] == preview["changes"]
    assert invoke(capsys, "update", "-s")["changes"] == []

    k2 = make("kernel", "0.1.0-alpha.0", revision=2)
    m2 = make(
        "manager",
        revision=2,
        options='requires=[{id="kernel",version="=0.1.0-alpha.0",revision=2}]',
    )
    second = invoke(capsys, "index", "build", "--out", repo, k2, m2)
    assert len(second["packages"]) == 4
    assert second == invoke(capsys, "index", "build", "--out", repo, m2, k2)
    assert "修订" in invoke(capsys, "update", "-s", "manager", ok=False)
    partial = invoke(capsys, "update", "-s", "kernel")
    assert [item["id"] for item in partial["changes"]] == ["kernel"]
    preview = invoke(capsys, "update", "-s", "kernel", "manager")
    assert preview == invoke(capsys, "update", "-s")
    assert [item["after"]["revision"] for item in preview["changes"]] == [2, 2]
    assert invoke(capsys, "update")["changes"] == preview["changes"]
    assert invoke(capsys, "update")["changes"] == []
    assert "缺少依赖" in invoke(capsys, "remove", "kernel", ok=False)


def test_selected_version_and_no_silent_local_fallback(make, repo, capsys):
    local = make("local")
    local.rename("local.ghpkg")
    build_index(
        repo,
        [
            make("lib", "1.2.0"),
            make("lib", "1.10.0"),
            make("lib", "2.0.0"),
            make("client", options='requires=[{id="lib",version=">=1.0.0,<2.0.0"}]'),
        ],
    )
    assert "候选" in invoke(capsys, "add", "local", ok=False)
    assert invoke(capsys, "add", "./local.ghpkg")["applied"]
    changes = invoke(capsys, "add", "client")["changes"]
    assert changes[1]["after"]["version"] == "1.10.0"
    assert "要求" in invoke(capsys, "update", "lib", ok=False)
    assert invoke(capsys, "update", "local.ghpkg")["changes"] == []


def test_deeper_dependency_narrows_range(make, repo, capsys):
    app = make(
        "app", options='requires=[{id="lib",version=">=1.0.0"},{id="helper",version="=1.0.0"}]'
    )
    helper = make("helper", options='requires=[{id="lib",version="<2.0.0"}]')
    build_index(repo, [app, helper, make("lib"), make("lib", "2.0.0")])
    selected = invoke(capsys, "add", "-s", "app")["changes"]
    assert {item["id"]: item["after"]["version"] for item in selected} == {
        "app": "1.0.0",
        "helper": "1.0.0",
        "lib": "1.0.0",
    }


def test_platform_withdrawal_and_no_downgrade(make, repo, capsys):
    old = make("demo")
    new = make("demo", "2.0.0")
    build_index(repo, [new, old])
    installed = invoke(capsys, "add", "demo")["changes"][0]
    assert installed["after"]["version"] == "2.0.0"
    modify(repo, lambda d: d["packages"][1].update(yanked=True))
    assert invoke(capsys, "update")["skipped"] == ["demo"]
    assert invoke(capsys, "index", "verify")
    assert (
        invoke(capsys, "add", "-s", "--root", "new", "demo")["changes"][0]["after"]["version"]
        == "1.0.0"
    )
    modify(repo, lambda d: d["packages"][0]["package"].update(target="other-target"))
    assert host_target() != "other-target"
    assert "候选" in invoke(capsys, "add", "--root", "new", "demo", "-s", ok=False)


def test_digest_collision_keeps_index(make, repo):
    first = build_index(repo, [make("demo")])
    other = make("demo", options='conflicts=[{id="other",version="=1.0.0"}]')
    with pytest.raises(MeiError, match="同号"):
        build_index(repo, [make("new"), other])
    assert len(list((repo / "pool").iterdir())) == 1
    assert Index.load(repo).digest == first.digest


@pytest.mark.parametrize(
    "case", ["size", "sha", "metadata", "link", "escape", "duplicate", "schema", "suite"]
)
def test_reject_invalid_index_and_blobs(make, repo, capsys, case):
    entry = build_index(repo, [make("probe")]).entries[0]
    blob = repo / entry["file"]
    if case == "size":
        blob.write_bytes(b"broken")
    elif case == "sha":
        blob.write_bytes(b"x" * blob.stat().st_size)
    elif case == "metadata":
        modify(repo, lambda d: d["packages"][0]["package"].update(revision=3))
    elif case == "link":
        target = blob.rename(repo / "copy")
        blob.symlink_to(target)
    elif case == "escape":
        modify(repo, lambda d: d["packages"][0].update(file="../demo.ghpkg"))
    elif case == "duplicate":
        modify(repo, lambda d: d["packages"].append(entry))
    elif case == "schema":
        modify(repo, lambda d: d.update(schema=True))
    else:
        modify(repo, lambda d: d.update(suite="other"))
    invoke(capsys, "index", "verify", ok=False)
    invoke(capsys, "add", "-s", "probe", ok=False)
    assert not Path("system").exists()


def test_index_does_not_authorize_hooks(make, repo, capsys):
    package = make(
        "demo",
        options="""
[hooks.postinst]
runner = "python3.15"
timeout_seconds = 5
path = "scripts/check.py"
writes = ["staging"]
""",
    )
    build_index(repo, [package])
    assert "demo" in invoke(capsys, "add", "demo", "-s")["pending_trust"]
    assert "--trust-sha256" in invoke(capsys, "add", "demo", ok=False)
    assert not Path("ran").exists()


def test_empty_update_without_index_fails(monkeypatch, capsys):
    monkeypatch.delenv("MEI_INDEX", raising=False)
    assert "--index" in invoke(capsys, "update", "-s", ok=False)


def test_package_source_batch_and_atomic_withdrawal(repo, capsys):
    web, backend = [ROOT / f"{name}.ghpkg" for name in (WEB, BACKEND)]
    with pytest.raises(MeiError, match=BACKEND):
        build_index(repo, [web])
    assert not (repo / "index.json").exists() and not list((repo / "pool").iterdir())
    data = invoke(capsys, "index", "build", "--out", repo, web, backend)
    assert data == invoke(capsys, "index", "verify")
    assert (repo / "index.json").read_bytes() == read("index.json")
    assert build_index(repo, [backend, web]).digest == data["sha256"]
    a, b = [item["sha256"] for item in data["packages"]]
    with pytest.raises(MeiError, match="撤回"):
        build_index(repo, [], yank=(b,))
    assert Index.load(repo).digest == data["sha256"]
    invoke(capsys, "index", "build", "--out", repo, "--yank", a, "--yank", b)
    assert all(e["yanked"] for e in build_index(repo, [web, backend]).entries)
    with pytest.raises(MeiError, match="混写"):
        build_index(repo, [ROOT / "legacy.ghpkg"])


@pytest.mark.parametrize("field", ["size", "metadata", "sha256", "link", "alias", "path"])
def test_package_index_verify_never_trusts_projection(repo, field):
    idx = build_index(repo, [ROOT / f"{BACKEND}.ghpkg"])
    path = idx.archive(idx.entries[0])
    if field == "link":
        path.symlink_to(path.rename(repo / "blob"))
    elif field == "sha256":
        path.write_bytes(bytes(path.stat().st_size))
    else:
        update = {
            "size": {"size": 1},
            "metadata": {"summary": "新说明"},
            "alias": {"target": "linux-x64"},
            "path": {"file": "../other.ghpkg"},
        }[field]
        modify(repo, lambda doc: doc["packages"][0].update(update))
    with pytest.raises(MeiError):
        Index.load(repo).verify()


def test_legacy_index_does_not_split_aliases(make, repo):
    build_index(repo, [make("alias")])

    def alias(doc):
        import copy

        row = copy.deepcopy(doc["packages"][0])
        row["package"]["target"] = "linux-amd64-gnu"
        doc["packages"][0]["package"]["target"] = "linux-x86_64-gnu"
        doc["packages"].append(row)

    modify(repo, alias)
    with pytest.raises(MeiError, match="重复身份"):
        Index.load(repo)
