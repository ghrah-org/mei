# SPDX-License-Identifier: Apache-2.0
"""开发修订的包身份、排序、精确锁与历史约束。"""

import json
import sqlite3
from contextlib import closing

import pytest
from packaging_samples import BACKEND, ROOT, WEB, read
from test_binary_archive import encode
from test_package_distribution import layout
from test_package_recovery import change, sample

from mei import package_store
from mei.application.offline import preview
from mei.application.packaging import pack_recipe, plan_recipe, stage_static
from mei.cli import main
from mei.entity.resolution import Candidates
from mei.entity.revision import identity_key, revision_text
from mei.entity.selection import matches, release
from mei.errors import MeiError
from mei.index import Index, build_index
from mei.package_contract import PackageRecord, check_structure, read_document
from mei.package_distribution import distribution_documents
from mei.package_snapshot import InstalledSnapshot, changes, merge_indexes, read_index
from mei.recipe import load_recipe


def test_release_order_within_one_semver():
    sequence = [
        dict(version="1.0.0-alpha.9", revision=900),
        dict(version="1.0.0-alpha.10", revision=1),
        dict(version="1.0.0", revision=5),
        dict(version="1.0.0", revision=5, development_revision=1),
        dict(version="1.0.0", revision=5, development_revision=2),
        dict(version="1.0.0", revision=5, development_revision=10),
        dict(version="1.0.0", revision=5, development_revision=2147483647),
        dict(version="1.0.0", revision=6),
    ]
    assert sorted(reversed(sequence), key=release) == sequence
    assert [revision_text(r) for r in sequence[2:5]] == ["5", "5-dev.1", "5-dev.2"]


@pytest.mark.parametrize("bad", [0, -1, 2147483648, None, "1", True, False, 1.0])
def test_development_revision_requires_a_positive_integer(bad):
    package = json.loads(read(f"{WEB}.package.json"))
    pin = json.loads(read("snapshot.json"))["packages"][0]
    entry = json.loads(read("index.json"))["packages"][0]
    for section, value in [
        ("package", package),
        ("entry", entry),
        ("pin", pin),
        ("relation", package["requires"][0]),
    ]:
        doc = {**value, "development_revision": bad}
        with pytest.raises(MeiError):
            check_structure(section, doc)
        with pytest.raises(MeiError):
            read_document(section, encode(doc))


@pytest.mark.parametrize("field", ["requires", "conflicts"])
def test_development_floor_is_relative_to_an_exact_version(tmp_path, field):
    rule = {"id": BACKEND, "version": "=1.0.0", "development_revision": 2}
    for invalid in [rule, dict(rule, revision=5, version=">=1.0.0")]:
        with pytest.raises(MeiError, match="revision"):
            PackageRecord(sample(tmp_path, WEB, **{field: [invalid]}).read_bytes())
    floor = dict(rule, revision=5)
    record = PackageRecord(sample(tmp_path, WEB, **{field: [floor]}).read_bytes())
    assert record.index_entry(yanked=False)[field] == [floor]
    for revision, dev, accepts in [
        (4, 500, False),
        (5, 0, False),
        (5, 1, False),
        (5, 2, True),
        (5, 10, True),
        (6, 0, True),
    ]:
        candidate = {"version": "1.0.0", "revision": revision}
        if dev:
            candidate["development_revision"] = dev
        assert matches(floor, candidate, conflict=field == "conflicts") == accepts
        ordinary = {"id": BACKEND, "version": "=1.0.0", "revision": 5}
        assert matches(ordinary, candidate, conflict=False) == (revision >= 5)


def test_identity_roundtrip_and_exact_lock(tmp_path, capsys):
    recipe = load_recipe(ROOT / "project")
    recipe.packages[BACKEND]["development_revision"] = 3
    recipe.packages[WEB]["development_revision"] = 1
    recipe.packages[WEB]["requires"][0]["development_revision"] = 3
    assert plan_recipe(recipe)["packages"][BACKEND]["development_revision"] == 3
    stage_static(recipe, tmp_path / "stage")
    out = tmp_path / "archives"
    archived = pack_recipe(tmp_path / "stage", out)["archives"]
    files = [out / archived[key]["file"] for key in (WEB, BACKEND)]
    assert files[0].name.endswith("-2-dev.1-linux-x86_64.ghpkg")
    assert main(["inspect", str(files[0])]) == 0
    text = capsys.readouterr().out
    assert "修订 2-dev.1" in text and "修订 ≥ 3-dev.3" in text
    index = build_index(tmp_path / "source", files)
    index.verify()
    assert main(["index", "list", "--index", str(index.root)]) == 0
    assert "修订 3-dev.3" in capsys.readouterr().out
    result = preview("add", [WEB], index=index.root, target=recipe.target)
    doc = json.loads(read("snapshot.json")) | {"packages": result["selected"]}
    records = [PackageRecord(p.read_bytes()) for p in files]
    with InstalledSnapshot(encode(doc), records) as snapshot:
        lock, _ = distribution_documents(snapshot, "desktop-demo", layout())
        members = json.loads(lock)["members"]
        assert members == result["selected"]
        assert {m["id"]: m["development_revision"] for m in members} == {WEB: 1, BACKEND: 3}
        members[0].pop("development_revision")
        with pytest.raises(MeiError, match="锁与快照不符"):
            snapshot.check_members(members)
    doc["packages"][0]["development_revision"] += 1
    with pytest.raises(MeiError, match="精确归档"):
        InstalledSnapshot(encode(doc), records)


def test_index_identity_yank_and_cross_source_conflict(tmp_path):
    def package(dev, **extra):
        return sample(tmp_path, BACKEND, revision=5, development_revision=dev, **extra)

    base = sample(tmp_path, BACKEND, revision=5)
    first, second, tenth = package(1), package(2), package(10)
    source = tmp_path / "source"
    index = build_index(source, [tenth, base, first, second])
    assert [r.get("development_revision") for r in index.entries] == [None, 1, 2, 10]
    assert len({identity_key(r) for r in index.entries}) == 4
    assert build_index(source, [first]).digest == index.digest
    other = package(1, summary="同一开发修订的其他内容")
    with pytest.raises(MeiError, match="同号重发"):
        build_index(source, [other])
    assert Index.load(source).digest == index.digest
    conflict = build_index(tmp_path / "other", [other])
    with pytest.raises(MeiError, match="同身份异摘要"):
        merge_indexes([(i.digest, i.entries) for i in (index, conflict)])
    current = build_index(source, [], yank=(index.entries[-1]["sha256"],))
    selected, _ = Candidates(current.entries).solve({BACKEND}, index.entries[0]["target"])
    assert selected[BACKEND]["development_revision"] == 2
    doc = json.loads((source / "index.json").read_bytes())
    doc["packages"].reverse()
    with pytest.raises(MeiError, match="顺序"):
        read_index(encode(doc))
    with pytest.raises(MeiError, match="降级"):
        changes(selected, {BACKEND: index.entries[0]}, lambda _: False)


def test_history_tracks_development_revisions_across_upgrades(tmp_path):
    root, source = tmp_path / "system", tmp_path / "repo"
    system = dict(root=root, root_id="desktop", index=source)

    def version():
        with closing(sqlite3.connect(root / "packages.sqlite3")) as db:
            return db.execute("PRAGMA user_version").fetchone()[0]

    for step, (revision, dev) in enumerate([(5, None), (5, 1), (5, 2), (6, None)], 1):
        extra = {"development_revision": dev} if dev else {}
        build_index(source, [sample(tmp_path, BACKEND, revision=revision, **extra)])
        action = "add" if step == 1 else "update"
        result = preview(action, [BACKEND], **system)
        assert result["selected"][0].get("development_revision") == dev
        if step == 2:
            assert version() == 2
        applied = change(system, f"install-{step}", action, names=[BACKEND])
        assert applied["revision"] == step
        assert version() == (2 if step == 1 else 3)
        (pin,) = applied["snapshot"]["packages"]
        assert pin["revision"] == revision
        assert pin.get("development_revision") == dev
        if not dev:
            assert "development_revision" not in pin
    # r5 和 r5-dev.1 的快照均已过期。另一个源也不能以这些身份重新发包。
    for i, extra in enumerate([{}, {"development_revision": 1}]):
        alternate = tmp_path / f"alt-{i}"
        build_index(
            alternate,
            [
                sample(tmp_path, BACKEND, revision=5, summary="同号重发", **extra),
                sample(tmp_path, BACKEND, revision=7),
            ],
        )
        with pytest.raises(MeiError, match="历史身份同号重发"):
            change(dict(system, index=alternate), f"collision-{i}", "update", names=[BACKEND])
    with package_store.open_snapshot(root) as snapshot:
        assert snapshot.pins()[BACKEND] == pin


def test_first_development_install_rollback(tmp_path, monkeypatch):
    source, root = tmp_path / "repo", tmp_path / "system"
    system = dict(index=source, root=root)
    build_index(source, [sample(tmp_path, BACKEND, revision=5)])
    change(system, "baseline", names=[BACKEND])
    build_index(source, [sample(tmp_path, BACKEND, revision=5, development_revision=1)])
    remember = package_store.remember_identities

    def abort(db, pins):
        remember(db, pins)
        assert db.execute("PRAGMA user_version").fetchone()[0] == 3
        raise MeiError("模拟提交中断")

    with monkeypatch.context() as patch:
        patch.setattr(package_store, "remember_identities", abort)
        with pytest.raises(MeiError, match="模拟提交中断"):
            change(system, "dev", "update", names=[BACKEND])
    with package_store.database(root) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 2
        assert package_store.latest(db) == 1
        assert not db.execute(
            "SELECT 1 FROM sqlite_schema WHERE name='development_identities'"
        ).fetchone()
    assert change(system, "dev", "update", names=[BACKEND])["revision"] == 2
