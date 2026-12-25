# SPDX-License-Identifier: Apache-2.0
"""脱离命令行验证离线实例用例的读写边界。"""

import json

import pytest
from packaging_samples import BACKEND, ROOT, WEB, archive, read, records, sections
from test_binary_archive import encode, repack

from mei.application.offline import apply, preview, query_status
from mei.cli import main
from mei.entity.resolution import Candidates
from mei.errors import MeiError
from mei.index import build_index
from mei.package_contract import PackageRecord
from mei.package_snapshot import InstalledSnapshot, check_transition


def test_preview_and_commit_use_explicit_instance(make, tmp_path, monkeypatch, capsys):
    root = tmp_path / "system"
    other = tmp_path / "other"
    monkeypatch.setenv("MEI_ROOT", str(other))
    request = [str(make("demo"))]
    plan = preview("add", request, root=root)
    assert plan["changes"] and not root.exists()
    assert query_status(root)["revision"] == 0 and not root.exists()
    assert apply("add", request, root=root)["changes"] == plan["changes"]
    assert not apply("add", request, root=root)["changes"]
    assert query_status(root)["revision"] == 1
    assert not other.exists()
    assert capsys.readouterr() == ("", "")


def test_refuse_ambiguous_or_invalid_requests_before_writing(make, tmp_path):
    root = tmp_path / "system"
    with pytest.raises(MeiError, match="基线"):
        preview("remove", ["demo"], root=root, installed=[make("demo")])
    with pytest.raises(MeiError, match="未知包操作"):
        apply("unknown", ["demo"], root=root)
    with pytest.raises(MeiError, match="指定组件"):
        apply("remove", [], root=root)
    assert not root.exists()


@pytest.fixture
def source(tmp_path):
    return build_index(tmp_path / "source", [ROOT / f"{key}.ghpkg" for key in (WEB, BACKEND)])


def variant(tmp_path, key=BACKEND, **updates):
    ctrl, data = sections(archive(key))
    ctrl["package.json"] = encode(json.loads(ctrl["package.json"]) | updates)
    path = tmp_path / f"new-{len(list(tmp_path.iterdir()))}.ghpkg"
    path.write_bytes(repack(ctrl, data))
    return path


def test_observer_preview_matches_fixed_plan_and_replay_never_resolves(
    source, monkeypatch, tmp_path
):
    options = dict(index=source.root, target="linux-x64", root_id="desktop")
    backend = preview("add", [BACKEND], **options)
    assert list(backend["reasons"]) == [BACKEND]
    result = preview("add", [WEB], **options)
    assert result["plan"] == json.loads(read("plan.json"))
    assert result["unconfirmed"] and not result["applied"]
    assert result["reasons"][BACKEND] == {"direct": False, "required_by": [WEB]}
    assert result["selected"] == json.loads(read("snapshot.json"))["packages"]
    monkeypatch.setattr(Candidates, "solve", lambda *a, **k: pytest.fail("精确重放不允许再选包"))
    replay = apply("add", [WEB], plan=read("plan.json"), **options)
    assert replay["replayed"] and replay["plan"] == result["plan"]
    with pytest.raises(MeiError, match="未开放"):
        apply("add", [WEB], root=tmp_path / "system", **options)
    assert not (tmp_path / "system").exists() and not (tmp_path / "mei-home").exists()


@pytest.mark.parametrize(
    "field",
    [
        "root",
        "revision",
        "source_sha256",
        "target",
        "requests",
        "before",
        "after",
        "postinst",
        "order",
        "missing",
    ],
)
def test_exact_replay_drift(source, field):
    doc = json.loads(read("plan.json"))
    if field == "source_sha256":
        path = source.root / "index.json"
        path.write_bytes(path.read_bytes() + b" ")
    elif field == "missing":
        source.archive(source.entries[1]).unlink()
    elif field == "order":
        doc["changes"].reverse()
    elif field in {"before", "after", "postinst"}:
        doc["changes"][0][field] = True if field == "postinst" else "0" * 64
    else:
        doc[field] = dict(root="other", revision=3, target="windows-x86_64", requests=[BACKEND])[
            field
        ]
    with pytest.raises(MeiError):
        apply(
            "add",
            [WEB],
            plan=encode(doc),
            index=source.root,
            target="linux-x86_64",
            root_id="desktop",
        )


def test_yanked_policy_is_digest_scoped_and_installed_remains(source):
    sha = source.entries[0]["sha256"]
    idx = build_index(source.root, [], yank=(sha,))
    options = dict(index=source.root, root_id="desktop", target="linux-x86_64")
    excluded = preview("add", [WEB], **options)["excluded"]
    assert excluded[0]["sha256"] == sha and "撤回" in excluded[0]["reason"]
    with InstalledSnapshot(read("snapshot.json"), records()) as installed:
        assert not preview("update", [], snapshot=installed, **options)["changes"]
    approved = json.loads(read("plan.json")) | dict(source_sha256=idx.digest)
    with pytest.raises(MeiError, match="撤回"):
        apply("add", [WEB], plan=encode(approved), recover=["0" * 64], **options)
    recovery = apply("add", [WEB], plan=encode(approved), recover=[sha], **options)
    assert recovery["recovered"] == [dict(id=WEB, sha256=sha, source_sha256=idx.digest)]


def test_explicit_requests_and_reverse_dependency(source):
    with InstalledSnapshot(read("snapshot.json"), records()) as installed:
        options = dict(index=source.root, snapshot=installed)
        plan = preview("add", [BACKEND], **options)["plan"]
        assert plan["requests"] == [WEB, BACKEND] and plan["changes"] == []
        assert not preview("remove", [BACKEND], **options)["compatible"]
        assert preview("update", [BACKEND], **options)["plan"]["requests"] == [WEB]
        plan["requests"] = [BACKEND]
        with pytest.raises(MeiError, match="requests"):
            apply("add", [BACKEND], plan=encode(plan), **options)
    baseline = json.loads(read("snapshot.json")) | dict(requests=[WEB, BACKEND])
    with InstalledSnapshot(encode(baseline), records()) as both:
        result = preview("remove", [WEB], index=source.root, snapshot=both)
        assert result["plan"]["requests"] == [BACKEND]
        assert [x["id"] for x in result["changes"]] == [WEB]


def test_merge_sources_abi_preference_conflicts_and_receipt(source, tmp_path):
    target = "linux-x86_64-gnu"
    extra = tmp_path / "extra"
    native = variant(tmp_path, target=target)
    build_index(extra, [native])
    options = dict(target=target, root_id="desktop")

    def multi(paths):
        return preview("add", [WEB], index=paths, **options)

    paths = [extra, source.root]
    result = multi(paths)
    assert result == multi(paths[::-1])
    assert [item["target"] for item in result["selected"]] == ["linux-x86_64", target]
    assert apply("add", [WEB], plan=encode(result["plan"]), index=paths[::-1], **options)[
        "replayed"
    ]
    with InstalledSnapshot(
        encode(json.loads(read("snapshot.json")) | dict(target=target)), records()
    ) as installed:
        assert not preview("update", [], index=paths, snapshot=installed)["changes"]
    after = json.loads(read("snapshot.json")) | dict(target=target, packages=result["selected"])
    before = after | dict(packages=[], requests=[], revision=0)
    with (
        InstalledSnapshot(encode(before), []) as empty,
        InstalledSnapshot(
            encode(after), [records()[0], PackageRecord(native.read_bytes())]
        ) as installed,
    ):
        check_transition(
            encode(result["plan"]),
            [(p / "index.json").read_bytes() for p in paths],
            empty,
            installed,
        )
    build_index(extra, [variant(tmp_path, summary="内容变化")])
    messages = []
    for order in (paths, paths[::-1]):
        with pytest.raises(MeiError, match="同身份异摘要") as rejected:
            preview("add", [WEB], index=order, target="windows-x86_64")
        messages.append(str(rejected.value))
    assert messages[0] == messages[1]


def test_batch_publication_rejects_incompatible_history(source, tmp_path):
    original = source.root / "index.json"
    for path, reason in [
        (variant(tmp_path, summary="更换"), "同号"),
        (
            variant(
                tmp_path,
                WEB,
                revision=3,
                requires=[dict(id=BACKEND, version="=0.1.0-alpha.0", revision=5)],
            ),
            "修订",
        ),
        (variant(tmp_path, revision=4, requires=[dict(id=WEB, version="=0.3.0-alpha.0")]), "成环"),
        (
            variant(tmp_path, WEB, revision=3, conflicts=[dict(id=BACKEND, version="<1.0.0")]),
            "conflicts",
        ),
    ]:
        with pytest.raises(MeiError, match=reason):
            build_index(source.root, [path])
        assert original.read_bytes() == read("index.json")
    assert len(list((source.root / "pool").iterdir())) == 2


def test_offline_cli_script_and_exact_check(source, capsys, tmp_path, monkeypatch):
    monkeypatch.delenv("MEI_ROOT", raising=False)
    build_index(source.root, [ROOT / "hook.ghpkg"])
    args = [
        "add",
        "observer-cache",
        "--target",
        "linux-x86_64",
        "--index",
        str(source.root),
        "--json",
    ]
    assert main([*args, "-s"]) == 0
    data = json.loads(capsys.readouterr().out)["data"]
    assert data["plan"]["changes"][-1]["postinst"] and "observer-cache" in data["pending_trust"]
    path = tmp_path / "plan.json"
    path.write_bytes(encode(data["plan"]))
    assert main([*args, "--check-plan", str(path)]) == 0
    assert not json.loads(capsys.readouterr().out)["data"]["applied"]


def test_windows_plans_only_use_windows_assets(source, tmp_path):
    build_index(
        source.root, [variant(tmp_path, key=k, target="windows-x86_64") for k in (WEB, BACKEND)]
    )
    options = dict(index=source.root, target="windows-amd64")
    result = preview("add", [WEB], **options)
    assert [p["target"] for p in result["selected"]] == ["windows-x86_64"] * 2
    assert apply("add", [WEB], plan=encode(result["plan"]), **options)["replayed"]
    assert len(result["excluded"]) == 2


def test_upgrade_with_required_backend_and_exact_older_selection(source, tmp_path):
    newer = variant(tmp_path, revision=4)
    web = variant(
        tmp_path, WEB, revision=3, requires=[dict(id=BACKEND, version="=0.1.0-alpha.0", revision=4)]
    )
    idx = build_index(source.root, [web, newer])
    with InstalledSnapshot(read("snapshot.json"), records()) as installed:
        options = dict(index=source.root, snapshot=installed)
        result = preview("update", [WEB], **options)
        assert [item["after"]["revision"] for item in result["changes"]] == [3, 4]
        assert apply("update", [WEB], plan=encode(result["plan"]), **options)["replayed"]
    doc = json.loads(read("plan.json")) | dict(source_sha256=idx.digest)
    replay = apply(
        "add", [WEB], plan=encode(doc), index=idx.root, target=doc["target"], root_id=doc["root"]
    )
    assert replay["selected"] == json.loads(read("snapshot.json"))["packages"]


def test_yanked_mirror_cannot_restore_new_selection(source, tmp_path):
    other = tmp_path / "other"
    build_index(
        other,
        [ROOT / f"{key}.ghpkg" for key in (WEB, BACKEND)],
        yank=(source.entries[0]["sha256"],),
    )
    for order in ([source.root, other], [other, source.root]):
        blocked = preview("add", [WEB], index=order, target="linux-x86_64")
        assert not blocked["compatible"] and "撤回" in blocked["diagnostics"][0]


def test_snapshot_cli_promote_dependency_and_refuse_replay_against_other_baseline(
    source, capsys, tmp_path
):
    args = [
        "add",
        BACKEND,
        "--index",
        str(source.root),
        "--snapshot",
        str(ROOT / "snapshot.json"),
        "--installed",
        str(ROOT / f"{WEB}.ghpkg"),
        "--installed",
        str(ROOT / f"{BACKEND}.ghpkg"),
        "--json",
    ]
    assert main([*args, "-s"]) == 0
    plan = json.loads(capsys.readouterr().out)["data"]["plan"]
    assert plan["requests"] == [WEB, BACKEND] and not plan["changes"]
    path = tmp_path / "plan.json"
    path.write_bytes(encode(plan))
    assert main([*args, "--check-plan", str(path)]) == 0
    assert json.loads(capsys.readouterr().out)["data"]["replayed"]
    assert (
        main(
            [
                *args[:4],
                "--check-plan",
                str(path),
                "--root-id",
                "desktop",
                "--target",
                "linux-x86_64",
                "--json",
            ]
        )
        == 1
    )
    assert "revision" in str(json.loads(capsys.readouterr().out)["diagnostics"])
