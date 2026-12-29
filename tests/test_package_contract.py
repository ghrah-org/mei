# SPDX-License-Identifier: Apache-2.0
"""从固定二进制样本读取控制记录，反例只变更待核对的字段。"""

import hashlib
import json
import tomllib

import pytest
from packaging_samples import BACKEND, ROOT, WEB, archive, read, records, sections

from mei.errors import MeiError
from mei.package import inspect_package
from mei.package_contract import PackageRecord, read_document
from mei.package_snapshot import InstalledSnapshot, check_transition, verify_index
from mei.wheel_artifact import _matches_target, verify_wheel


def encode(value):
    return json.dumps(value, ensure_ascii=False).encode()


def modified(key, change):
    """注入已解码的反例，不让容器校验掩盖控制记录本身的错误。"""

    def decode(raw):
        control, payload = sections(raw)
        meta = json.loads(control["package.json"])
        change(meta, control, payload)
        control["package.json"] = encode(meta)
        return control, payload

    return PackageRecord(archive(key), decode)


def test_two_outputs():
    recipe = tomllib.loads(read("project/ghrah/recipe.toml").decode())
    assert (recipe["kind"], recipe["schema"]) == ("packaging", 3)
    assert set(recipe["packages"]) == {WEB, BACKEND}
    assert len(recipe["stage"]) == 4
    wheel = "ghrah_observer_backend-0.1.0a0-py3-none-any.whl"
    inputs = {
        f"lib/observer/{wheel}": f"wheels/{wheel}",
        "services/observer.toml": "ghrah/observer.toml",
        **{
            f"web/shell/{name}": f"shell/{name}"
            for name in ("app.js", "index.html", "style.css", "vue.js")
        },
        **{f"web/theme/{name}": f"theme/{name}" for name in ("theme.css", "tokens.json")},
    }
    verify_wheel(ROOT / "project" / next(iter(inputs.values())), "0.1.0a0")
    actual = {}
    for name in (WEB, BACKEND):
        control, payload = sections(archive(name))
        for key in ("package.json", "files.json"):
            assert control[key] == read(f"{name}.{key}")
        record = PackageRecord(archive(name), sections)
        meta = record.metadata()
        spec = recipe["packages"][name]
        assert meta["id"] == name and meta["target"] == recipe["targets"][0]
        for field in ("version", "revision", "summary", "license", "maintainers"):
            assert meta[field] == spec[field]
        assert meta["requires"] == spec.get("requires", [])
        assert (meta["hooks"], meta["conflicts"]) == ({}, [])
        assert len(meta["artifacts"]) == len(spec["files"]) == 2
        for rule, artifact in zip(spec["files"], meta["artifacts"], strict=True):
            path = artifact["path"]
            assert {k: v for k, v in rule.items() if k not in ("path", "members")} == {
                k: v for k, v in artifact.items() if k != "path"
            }
            if "*" in rule["path"]:
                assert path == next(iter(inputs))
            else:
                assert path == rule["path"]
            if "members" in rule:
                assert sorted(rule["members"]) == sorted(
                    record.resource(rule["export"], rule["format"])
                )
        for path, (raw, mode) in payload.items():
            assert path not in actual and mode == 0o644
            assert read("project/" + inputs[path]) == raw
            actual[path] = name
    assert actual == {p: WEB if p.startswith("web/") else BACKEND for p in inputs}
    assert len(actual) == 8
    assert (
        inspect_package(ROOT / "legacy.ghpkg", hashlib.sha256(archive("legacy")).hexdigest())[
            "package"
        ]["kind"]
        == "component-package"
    )
    assert inspect_package(ROOT / (WEB + ".ghpkg"))["payload_verified"]


@pytest.mark.parametrize(
    "field,value",
    [
        ("kind", "component-package"),
        ("schema", 1),
        ("schema", 2.0),
        ("revision", True),
        ("revision", 2147483648),
        ("revision", 0),
        ("id", "bad_name"),
        ("id", "agent\n"),
        ("version", "1.0.0+rev"),
        ("version", "1.0.0-01"),
        ("target", "darwin-x86_64"),
        ("target", "darwin-aarch64"),
        ("target", "linux-amd64"),
        ("target", "windows-x86_64-gnu"),
        ("license", None),
        ("requires", {}),
        ("files_sha256", "a" * 64),
        ("sample_artifacts", []),
        ("manifest_sha256", "0" * 64),
        ("maintainers", []),
        ("hooks", {"prerm": {}}),
        ("exports", {}),
    ],
)
def test_invalid_package(field, value):
    with pytest.raises(MeiError):
        modified(WEB, lambda m, c, p: m.update({field: value}))


@pytest.mark.parametrize(
    "raw",
    [
        b'{"id":"a","id":"b"}',
        b'{"x":{"a":1,"a":2}}',
        b'{"x":NaN}',
        b'{"x":1.0}',
        b'{"x":"\\udfff"}',
        b"\xef\xbb\xbf{}",
        b"\xff",
    ],
)
def test_strict_json(raw):
    with pytest.raises(MeiError, match="package"):
        read_document("package", raw)


@pytest.mark.parametrize(
    "key,change",
    [
        (WEB, lambda m, c, p: m["artifacts"].reverse()),
        (WEB, lambda m, c, p: m["artifacts"][0].update(name="also-private")),
        (WEB, lambda m, c, p: m["artifacts"][0].update(export="style")),
        (WEB, lambda m, c, p: m["artifacts"][0].update(path="web/")),
        (WEB, lambda m, c, p: m["artifacts"][0].update(path="web/shell/*")),
        (WEB, lambda m, c, p: m["artifacts"][0].update(path="../web/")),
        (WEB, lambda m, c, p: p.pop("web/shell/vue.js")),
        (WEB, lambda m, c, p: p.update({"web/shell/vue.js": (b"changed", 420)})),
        (WEB, lambda m, c, p: p.update({"web/shell/vue.js": (p["web/shell/vue.js"][0], 493)})),
        (WEB, lambda m, c, p: c.update({"files.json": c["files.json"] + b"\n"})),
        (WEB, lambda m, c, p: c.update({"scripts/extra.py": b""})),
        (BACKEND, lambda m, c, p: m["artifacts"][1].update(export="definition")),
        (BACKEND, lambda m, c, p: m["artifacts"][0].update(name="other")),
        (BACKEND, lambda m, c, p: m["artifacts"][0].update(format="node-script")),
        (WEB, lambda m, c, p: m["requires"][0].update(version=">=1.0.0")),
        (WEB, lambda m, c, p: m["requires"][0].update(version="=1.0.0+abc")),
        (WEB, lambda m, c, p: m["requires"][0].update(id=WEB)),
        (WEB, lambda m, c, p: m["requires"].extend(m["requires"])),
        ("meta", lambda m, c, p: m.update(requires=[])),
        ("hook", lambda m, c, p: m["hooks"]["postinst"].update(timeout_seconds=61)),
        ("hook", lambda m, c, p: m["hooks"]["postinst"].update(writes=["derived"])),
        ("hook", lambda m, c, p: c.update({"scripts/cache.py": b"different"})),
        ("hook", lambda m, c, p: c.pop("scripts/cache.py")),
    ],
)
def test_package_inconsistency(key, change):
    with pytest.raises(MeiError):
        modified(key, change)


def test_empty_meta_and_hook():
    assert PackageRecord(archive("meta"), sections).metadata()["artifacts"] == []
    hook = PackageRecord(archive("hook"), sections)
    assert set(hook.metadata()["hooks"]) == {"postinst"}
    with pytest.raises(MeiError, match="未公开"):
        hook.resource("cache", "file")


def test_duplicate_service_id():
    def add(m, c, p):
        dest = "z/observer.toml"
        p[dest] = p["services/observer.toml"]
        table = json.loads(c["files.json"])
        table.append(dict(table[-1], path=dest))
        c["files.json"] = encode(table)
        m.update(files_sha256=hashlib.sha256(c["files.json"]).hexdigest())
        m["artifacts"].append(dict(path=dest, format="ghrah-service"))

    with pytest.raises(MeiError, match="同包定义"):
        modified(BACKEND, add)


@pytest.mark.parametrize(
    "change",
    [
        lambda d: d.update(kind="component-index", schema=1),
        lambda d: d["packages"].append(d["packages"][1]),
        lambda d: d["packages"].reverse(),
        lambda d: d["packages"][0].update(requires=[]),
        lambda d: d["packages"][0].update(size=1024),
        lambda d: d["packages"][0].update(sha256="0" * 64),
        lambda d: d["packages"][0].update(license="MIT"),
        lambda d: d["packages"][0].update(file="../override"),
    ],
)
def test_index_rejected(change):
    index = json.loads(read("index.json"))
    change(index)
    with pytest.raises(MeiError):
        verify_index(encode(index), records())


def empty():
    return InstalledSnapshot(
        encode(
            dict(
                kind="installed-snapshot",
                schema=1,
                root="desktop",
                revision=0,
                target="linux-x86_64",
                requests=[],
                packages=[],
            )
        ),
        [],
    )


def test_plan_to_snapshot():
    pkgs = records()
    assert verify_index(read("index.json"), pkgs)["suite"] == "unstable"
    with empty() as before, InstalledSnapshot(read("snapshot.json"), pkgs) as after:
        check_transition(read("plan.json"), read("index.json"), before, after)
        assert after.identity() == ("desktop", 1, "linux-x86_64")
        assert after.metadata(WEB)["requires"] == [
            {"id": BACKEND, "version": "=0.1.0-alpha.0", "revision": 3}
        ]
        after.metadata(WEB)["requires"].clear()
        after.pins().clear()
        pkgs.clear()
        assert after.metadata(WEB)["requires"] and len(after.pins()) == 2
        assert after.definition(BACKEND, "observer")["entry"]["artifact"] == "wheel"
        with pytest.raises(MeiError, match="未公开"):
            after.resource(BACKEND, "wheel", "wheel")
        with pytest.raises(MeiError, match="未知服务"):
            after.definition(WEB, "observer")
    for call in (
        after.pins,
        after.identity,
        lambda: after.metadata(WEB),
        lambda: after.resource(WEB, "style", "web-assets"),
        lambda: after.__enter__(),
    ):
        with pytest.raises(MeiError, match="已关闭"):
            call()


@pytest.mark.parametrize(
    "change",
    [
        lambda d: d.update(root="other"),
        lambda d: d.update(revision=1),
        lambda d: d.update(requests=[]),
        lambda d: d.update(source_sha256="0" * 64),
        lambda d: d["changes"].reverse(),
        lambda d: d["changes"][0].update(postinst=True),
        lambda d: d["changes"][0].update(before="0" * 64),
    ],
)
def test_plan_drift(change):
    plan = json.loads(read("plan.json"))
    change(plan)
    with empty() as before, InstalledSnapshot(read("snapshot.json"), records()) as after:
        with pytest.raises(MeiError, match="package-plan"):
            check_transition(encode(plan), read("index.json"), before, after)


@pytest.mark.parametrize(
    "change",
    [
        lambda d: d.update(schema=2),
        lambda d: d.update(revision=False),
        lambda d: d.update(target="windows-x86_64"),
        lambda d: d.update(requests=["ghost"]),
        lambda d: d["packages"].pop(),
        lambda d: d["packages"].reverse(),
        lambda d: d["packages"][0].update(revision=3),
        lambda d: d["packages"][0].update(sha256="0" * 64),
    ],
)
def test_snapshot_rejected(change):
    doc = json.loads(read("snapshot.json"))
    change(doc)
    with pytest.raises(MeiError):
        InstalledSnapshot(encode(doc), records())


@pytest.mark.parametrize("revision,accepted", [(2, False), (3, True), (4, True)])
def test_floor(revision, accepted):
    pkgs = [records()[0], modified(BACKEND, lambda m, c, p: m.update(revision=revision))]
    doc = json.loads(read("snapshot.json"))
    doc["packages"][1] = pkgs[1].pin()
    if accepted:
        InstalledSnapshot(encode(doc), pkgs).close()
    else:
        with pytest.raises(MeiError, match="requires"):
            InstalledSnapshot(encode(doc), pkgs)


@pytest.mark.parametrize(
    "change",
    [
        lambda m, c, p: m["artifacts"].pop(),
        lambda m, c, p: m["artifacts"][0].update(format="distribution-lock"),
        lambda m, c, p: m["artifacts"][0].update(export="inputs"),
        lambda m, c, p: m.update(id="wrong-profile"),
    ],
)
def test_invalid_profile(change):
    with pytest.raises(MeiError):
        modified("profile", change)


def test_wrong_container_never_decodes():
    with pytest.raises(MeiError, match="ar"):
        PackageRecord(archive("legacy"), lambda _: pytest.fail("误用新读取器"))


def test_reject_yanked_even_with_updated_source_digest():
    doc = json.loads(read("index.json"))
    doc["packages"][0]["yanked"] = True
    index = encode(doc)
    plan = json.loads(read("plan.json"))
    plan["source_sha256"] = hashlib.sha256(index).hexdigest()
    with empty() as before, InstalledSnapshot(read("snapshot.json"), records()) as after:
        with pytest.raises(MeiError, match="撤回"):
            check_transition(encode(plan), index, before, after)


def test_positive_script_condition_and_removal():
    hook = PackageRecord(archive("hook"), sections)
    pkgs = [*records(), hook]
    index = json.loads(read("index.json"))
    index["packages"].append(hook.index_entry(yanked=False))
    raw = encode(index)
    doc = json.loads(read("snapshot.json"))
    doc["packages"].append(hook.pin())
    doc.update(revision=2, requests=["observer-cache"])
    plan = json.loads(read("plan.json"))
    delta = dict(id="observer-cache", before=None, after=hook.pin()["sha256"], postinst=True)
    plan.update(
        revision=1,
        requests=doc["requests"],
        changes=[delta],
        source_sha256=hashlib.sha256(raw).hexdigest(),
    )
    removed = json.loads(read("snapshot.json"))
    removed["revision"] = 3
    with (
        InstalledSnapshot(read("snapshot.json"), pkgs) as before,
        InstalledSnapshot(encode(doc), pkgs) as installed,
        InstalledSnapshot(encode(removed), pkgs) as after,
    ):
        check_transition(encode(plan), raw, before, installed)
        delta["postinst"] = False
        with pytest.raises(MeiError, match="执行条件"):
            check_transition(encode(plan), raw, before, installed)
        delta.update(before=delta["after"], after=None)
        plan.update(revision=2, requests=[WEB])
        check_transition(encode(plan), raw, installed, after)


def test_index_cannot_relabel_one_archive():
    index = json.loads(read("index.json"))
    index["packages"][1]["sha256"] = index["packages"][0]["sha256"]
    with pytest.raises(MeiError, match="同一归档"):
        verify_index(encode(index), records())


@pytest.mark.parametrize(
    "change,reason",
    [
        ({"target": "linux-x86_64-musl"}, "目标"),
        ({"conflicts": [{"id": WEB, "version": "<1.0.0"}]}, "conflicts"),
        ({"requires": [{"id": WEB, "version": "=0.3.0-alpha.0"}]}, "成环"),
    ],
)
def test_unusable_combination(change, reason):
    backend = modified(BACKEND, lambda m, c, p: m.update(change))
    snapshot = json.loads(read("snapshot.json"))
    snapshot["target"] = "linux-x86_64-gnu"
    snapshot["packages"][1] = backend.pin()
    with pytest.raises(MeiError, match=reason):
        InstalledSnapshot(encode(snapshot), [records()[0], backend])


def test_generic_assets_can_mix_with_abi_specific_backend():
    backend = modified(BACKEND, lambda m, c, p: m.update(target="linux-x86_64-gnu"))
    snapshot = json.loads(read("snapshot.json"))
    snapshot["target"] = "linux-x86_64-gnu"
    snapshot["packages"][1] = backend.pin()
    with InstalledSnapshot(encode(snapshot), [records()[0], backend]) as selected:
        assert selected.pins()[WEB]["target"] == "linux-x86_64"


def test_apple_silicon_package():
    target = "darwin-arm64"
    record = modified(WEB, lambda meta, *_: meta.update(target=target))
    assert record.metadata()["target"] == target
    for tag in ("any", "macosx_11_0_arm64", "macosx_10_12_universal2"):
        assert _matches_target(tag, target)
    for tag in ("macosx_11_0_x86_64", "manylinux_2_28_aarch64", "win_arm64"):
        assert not _matches_target(tag, target)
