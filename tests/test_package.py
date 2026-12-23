# SPDX-License-Identifier: Apache-2.0
"""从组件构建目录到只读验包，覆盖维护脚本和不可信归档。"""

import hashlib
import json
from pathlib import Path
from zipfile import ZipFile, ZipInfo

import pytest

from mei import package
from mei.cli import main
from mei.component import load_component
from mei.component_build import build_snapshot

META = "metadata/package.json"
RECORD = "metadata/manifest.json"
SCRIPT = "scripts/postinst.py"
ENTRY = "data/artifacts/entry/main.mjs"
OPTIONS = """
revision = 2
requires = [{id="kernel",version="=0.1.0-alpha.0",revision=3}]
conflicts = [{id="legacy",version=">=1.0.0, <2.0.0"}]

[hooks.postinst]
path = "scripts/postinst.py"
runner = "python3.15"
timeout_seconds = 5
writes = ["staging"]
"""


@pytest.fixture
def delivery(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    root = tmp_path / "counter"
    root.mkdir()
    (root / "component.toml").write_text("""
kind = "component"
schema = 3
id = "counter"
version = "1.0.0"
license = "MIT"

[artifacts.definition]
kind = "assets"
format = "ghrah-service"
path = "counter.toml"

[artifacts.entry]
kind = "assets"
format = "node-script"
path = "main.mjs"
""")
    (root / "counter.toml").write_text("""
kind = "service"
schema = 1
id = "counter"
provider = "counter"
service_kind = "counter"
entry = {type="node-script",artifact="entry"}

[schemes.counter]
contract = "lab.counter/v1"
actions = ["read","increment"]
""")
    (root / "main.mjs").write_text("throw Error('do not run')")
    (root / "package.toml").write_text(OPTIONS)
    (root / "scripts").mkdir()
    (root / SCRIPT).write_text(f"open({str(tmp_path / 'ran')!r}, 'w').close()")
    out = tmp_path / "delivery"
    component = load_component(root / "component.toml")
    build_snapshot(component, "a" * 40, out, tmp_path, inputs={})
    return out


def invoke(capsys, *args, success=True):
    status = main([*map(str, args), "--json"])
    captured = capsys.readouterr()
    assert not captured.err
    response = json.loads(captured.out)
    assert response["scope"] == "package"
    if success:
        assert status == 0 and not response["diagnostics"], response
        return response["data"]
    assert status != 0 and response["data"] is None
    return response["diagnostics"][0]


@pytest.fixture
def archive(delivery, capsys):
    args = ["pack", delivery, "--package-manifest", "counter/package.toml"]
    result = invoke(capsys, *args)
    return Path(result["path"])


def test_roundtrip(archive, delivery, capsys):
    result = invoke(capsys, "inspect", archive)
    assert archive.name == f"counter-1.0.0-2-{result['package']['target']}.ghpkg"
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    assert result["sha256"] == digest
    assert result["services"]["definition"]["schemes"]["counter"]["actions"] == [
        "read",
        "increment",
    ]
    assert result["manifest"]["license"] == "MIT"
    meta = result["package"]
    assert "license" not in meta
    assert meta["requires"][0]["revision"] == 3
    assert meta["conflicts"][0]["id"] == "legacy"
    assert not result["dependencies_resolved"] and not result["digest_matched"]
    with ZipFile(archive) as z:
        assert z.read(RECORD) == (delivery / "manifest.json").read_bytes()
        assert z.read(SCRIPT) == (Path("counter") / SCRIPT).read_bytes()
        assert z.read(ENTRY) == (Path("counter/main.mjs")).read_bytes()
        assert z.namelist() == sorted(z.namelist())
    assert invoke(capsys, "verify", archive, "--sha256", digest.upper())["digest_matched"]
    assert "SHA-256" in invoke(capsys, "verify", archive, "--sha256", "0" * 64, success=False)
    assert main(["inspect", str(archive)]) == 0
    text = capsys.readouterr().out
    assert all(key in text for key in ["MIT", "counter", "increment", "postinst", "依赖待解析"])
    invoke(
        capsys,
        "pack",
        delivery,
        "--package-manifest",
        "counter/package.toml",
        "--out",
        "copy.ghpkg",
    )
    assert Path("copy.ghpkg").read_bytes() == archive.read_bytes()
    assert not Path("ran").exists()


def test_no_implicit_options_or_overwrite(delivery, capsys):
    manifest = delivery / "manifest.json"
    record = json.loads(manifest.read_bytes())
    record.pop("license")
    record["dependency_manifests"] = {"builder": "1" * 64}
    manifest.write_text(json.dumps(record))
    Path("package.toml").write_text(OPTIONS)
    out = "dist/test.ghpkg"
    args = ["pack", delivery, "--out", out]
    meta = invoke(capsys, *args)["package"]
    assert meta["revision"] == 1 and not meta["hooks"] and not meta["requires"]
    assert main(["inspect", out]) == 0
    assert "未声明" in capsys.readouterr().out
    original = Path(out).read_bytes()
    assert "已存在" in invoke(capsys, *args, success=False)
    assert original == Path(out).read_bytes()
    for invalid in ("delivery/test.ghpkg", "test.zip"):
        invoke(capsys, "pack", delivery, "--out", invalid, success=False)
        assert not Path(invalid).exists()


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("revision = 2", "revision = true"),
        ("revision = 2", "revision = 0"),
        ("revision = 2", 'id = "other"'),
        ("=0.1.0-alpha.0", ">=0.1.0"),
        ("=0.1.0-alpha.0", "=0.1.0a0"),
        (">=1.0.0, <2.0.0", ">=1.0.0 || <2.0.0"),
        ("postinst", "unknown"),
        ("postinst", "preinst"),
        ("staging", "home"),
        ("python3.15", "sh"),
        ("scripts/", "../scripts/"),
        ("scripts/", "scripts/../"),
        ("seconds = 5", "seconds = 0"),
    ],
)
def test_invalid_options(delivery, capsys, old, new):
    Path("counter/package.toml").write_text(OPTIONS.replace(old, new))
    invoke(capsys, "pack", delivery, "--package-manifest", "counter/package.toml", success=False)
    assert not list(Path().glob("*.ghpkg"))


def test_bad_inputs(delivery, capsys):
    script = Path("counter") / SCRIPT
    script.unlink()
    script.symlink_to(Path("counter/main.mjs").resolve())
    args = ["pack", delivery, "--package-manifest", "counter/package.toml"]
    assert "链接" in invoke(capsys, *args, success=False)
    (delivery / ENTRY.removeprefix("data/")).write_text("tampered")
    assert "制品内容" in invoke(capsys, "pack", delivery, success=False)
    assert not list(Path().glob("*.ghpkg"))


def rewrite(archive, modify):
    with ZipFile(archive) as z:
        files = {name: z.read(name) for name in z.namelist()}
    modify(files)
    with ZipFile(archive, "w") as z:
        for key, value in files.items():
            z.writestr(key, value)


@pytest.mark.parametrize("name", [SCRIPT, RECORD, ENTRY])
def test_tampered_content(archive, capsys, name):
    rewrite(archive, lambda files: files.update({name: files[name] + b" "}))
    for action in ("inspect", "verify"):
        invoke(capsys, action, archive, success=False)
    assert not Path("ran").exists()


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("schema", True),
        ("schema", 2),
        ("id", "foreign"),
        ("version", "2.0.0"),
        ("target", "other"),
        ("unknown", []),
        ("license", "MIT"),
        ("hooks", {}),
        ("conflicts", None),
        ("requires", [{}]),
    ],
)
def test_bad_metadata(archive, capsys, key, value):
    def change(files):
        files[META] = json.dumps({**json.loads(files[META]), key: value})

    rewrite(archive, change)
    invoke(capsys, "verify", archive, success=False)


def test_duplicate_json_and_missing_member(archive, capsys):
    rewrite(archive, lambda files: files.update({META: b'{"schema":1,' + files[META][1:]}))
    assert "重复" in invoke(capsys, "verify", archive, success=False)
    rewrite(archive, lambda files: files.pop(RECORD))
    assert "缺少" in invoke(capsys, "inspect", archive, success=False)


@pytest.mark.parametrize(
    "extra",
    [
        "../out",
        "/abs",
        "scripts\\a",
        "scripts/./a",
        "data//x",
        "C:/out",
        "scripts/hidden.py",
        "data/artifacts/ENTRY/extra",
        "data/artifacts/entry",
        "data/aux",
        "metadata/other",
    ],
)
def test_unsafe_or_extra_members(archive, capsys, extra):
    rewrite(archive, lambda files: files.update({extra: b"unexpected"}))
    invoke(capsys, "verify", archive, success=False)


def test_duplicate_and_link(archive, capsys):
    with ZipFile(archive, "a") as z, pytest.warns(UserWarning):
        z.writestr(META, b"duplicate")
    assert "重复" in invoke(capsys, "verify", archive, success=False)

    def link(files):
        info = ZipInfo(SCRIPT)
        info.external_attr = 0o120777 << 16
        files[info] = files.pop(SCRIPT)

    rewrite(archive, link)
    assert "普通文件" in invoke(capsys, "verify", archive, success=False)


def test_bad_zip_and_limits(archive, monkeypatch, capsys):
    monkeypatch.setattr(package, "_MAX_SCRIPT", 1)
    assert "超限" in invoke(capsys, "verify", archive, success=False)
    archive.write_bytes(b"broken")
    assert "归档" in invoke(capsys, "verify", archive, success=False)


def test_service_rechecked_after_rehashing(archive, capsys):
    def change(files):
        record = json.loads(files[RECORD])
        entry = record["artifacts"]["definition"]["files"][0]
        key = "data/" + entry["path"]
        files[key] = files[key].replace(b'artifact="entry"', b'artifact="absent"')
        entry["sha256"] = hashlib.sha256(files[key]).hexdigest()
        files[RECORD] = json.dumps(record).encode()
        meta = json.loads(files[META])
        meta["manifest_sha256"] = hashlib.sha256(files[RECORD]).hexdigest()
        files[META] = json.dumps(meta).encode()

    rewrite(archive, change)
    assert "absent" in invoke(capsys, "inspect", archive, success=False)


def test_external_digest_covers_valid_metadata_changes(archive, capsys):
    original = hashlib.sha256(archive.read_bytes()).hexdigest()

    def change(files):
        files[META] = json.dumps({**json.loads(files[META]), "revision": 3})

    rewrite(archive, change)
    assert invoke(capsys, "verify", archive)["package"]["revision"] == 3
    assert "SHA-256" in invoke(capsys, "verify", archive, "--sha256", original, success=False)
