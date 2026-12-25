# SPDX-License-Identifier: Apache-2.0
"""归档正反例。固定向量独立于写入器，坏包只改需要验证的一层。"""

import hashlib
import io
import json
import os
import tarfile
from compression import zstd

import pytest
from packaging_samples import BACKEND, ROOT, WEB, archive, sections

from mei import archive_codec as codec
from mei.application.packaging import pack_recipe, stage_static
from mei.binary_archive import decode_archive, inspect_stream
from mei.cli import main
from mei.errors import MeiError
from mei.package import inspect_package
from mei.package_contract import PackageRecord
from mei.recipe import load_recipe


def encode(obj):
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def ar(control, data):
    raw = b"!<arch>\n"
    for key, value in [
        ("ghpkg-binary/", b"1.0\n"),
        ("control.tar.zst/", control),
        ("data.tar.zst/", data),
    ]:
        raw += f"{key:16}{'0':12}{'0':6}{'0':6}{'100644':8}{len(value):<10}`\n".encode()
        raw += value + b"\n" * (len(value) % 2)
    return raw


def frames(raw):
    length = int(raw[120:130])
    data = 132 + length + length % 2
    return raw[132 : 132 + length], raw[data + 60 : data + 60 + int(raw[data + 48 : data + 58])]


def compress(raw):
    return zstd.compress(raw, options={zstd.CompressionParameter.checksum_flag: 1})


def tar(files):
    result = b""
    for path, (raw, mode) in files:
        item = tarfile.TarInfo(path)
        item.size = len(raw)
        item.mode = mode
        result += item.tobuf(tarfile.USTAR_FORMAT, encoding="utf-8") + raw + bytes(-len(raw) % 512)
    return result + bytes(1024)


def repack(ctrl, data):
    return ar(
        compress(tar([(k, (v, 0o644)) for k, v in ctrl.items()])),
        compress(tar(sorted(data.items()))),
    )


def read(raw, preview=False):
    return inspect_stream(io.BytesIO(raw), None, control_only=preview)


def change(raw, offset, value):
    return raw[:offset] + value + raw[offset + len(value) :]


@pytest.mark.parametrize("key", [WEB, BACKEND, "other", "profile", "meta", "hook"])
def test_fixed_bytes(key):
    raw = archive(key)
    result = read(raw)
    assert result["sha256"] == digest(raw)
    assert result["payload_verified"] and not result["publisher_verified"]
    assert not result["digest_matched"] and not result["dependencies_resolved"]
    record = PackageRecord(raw)
    assert record.metadata() == result["package"] == read(raw, True)["package"]
    assert record.pin()["sha256"] == result["sha256"]
    assert decode_archive(raw) == sections(raw)


def test_pack_fixed_project_and_cli(tmp_path, capsys):
    stage = tmp_path / "staged"
    stage_static(load_recipe(ROOT / "project"), stage)
    copies = []
    for i in range(2):
        out = tmp_path / str(i)
        assert main(["recipe", "pack", str(stage), "--out", str(out), "--json"]) == 0
        result = json.loads(capsys.readouterr().out)["data"]
        assert result["encoder"]["options"]["compression_level"] == 19
        contents = {}
        for name, info in result["archives"].items():
            path = out / info["file"]
            assert path.stat().st_size == info["size"]
            raw = path.read_bytes()
            assert sections(raw) == sections(archive(name))
            assert inspect_package(path, info["sha256"].upper())["digest_matched"]
            contents[name] = raw
        copies.append(contents)
    assert copies[0] == copies[1] and set(copies[0]) == {WEB, BACKEND}
    with pytest.raises(MeiError):
        pack_recipe(stage, out)
    with pytest.raises(MeiError, match="SHA-256"):
        inspect_package(path, "f" * 64)


def test_preview_is_not_verification(tmp_path, capsys):
    ctrl, data = frames(archive(WEB))
    broken = ar(ctrl, data[:-1] + bytes([data[-1] ^ 1]))
    path = tmp_path / "broken.ghpkg"
    path.write_bytes(broken)
    assert main(["inspect", str(path), "--control-only", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)["data"]
    assert result["sha256"] is None and not result["payload_verified"]
    assert "services" not in result
    assert main(["inspect", str(path), "--control-only"]) == 0
    assert "载荷未校验" in capsys.readouterr().out
    for cmd in ("inspect", "verify"):
        assert main([cmd, str(path)]) != 0
    with pytest.raises(MeiError):
        inspect_package(path, digest(broken), control_only=True)


def test_dispatch_never_falls_back(tmp_path):
    path = tmp_path / "p.ghpkg"
    path.write_bytes(archive(WEB) + archive("legacy"))
    with pytest.raises(MeiError, match="尾部"):
        inspect_package(path)
    path.write_bytes(archive(WEB))
    for options in (dict(legacy_only=True), dict(delivery=tmp_path / "delivery")):
        with pytest.raises(MeiError, match="旧版"):
            inspect_package(path, **options)
    assert not (tmp_path / "delivery").exists()
    path.write_bytes(archive("legacy"))
    assert inspect_package(path, digest(archive("legacy")))["digest_matched"]
    with pytest.raises(MeiError):
        inspect_package(path, control_only=True)


@pytest.mark.parametrize(
    "offset,value",
    [
        (0, b"?"),
        (8, b"debian-binary/"),
        (24, b"1"),
        (36, b"1"),
        (42, b"1"),
        (48, b"100755"),
        (56, b"04"),
        (66, b"?"),
        (68, b"2.0\n"),
        (72, b"data.tar.zst/   "),
        (120, b"9999999999"),
        (120, b"-4"),
    ],
)
def test_ar_headers(offset, value):
    with pytest.raises(MeiError):
        read(change(archive(WEB), offset, value), True)


def test_ar_boundaries():
    ctrl, data = frames(archive(WEB))
    raw = ar(ctrl, b"x")
    for bad in (raw[:-1], raw[:-1] + b" ", raw + b"\0", raw[:120], raw[:6]):
        with pytest.raises(MeiError):
            read(bad, True)


@pytest.mark.parametrize(
    "change_frame",
    [
        lambda b: b[:-1],
        lambda b: b + b,
        lambda b: b + b"x",
        lambda b: b"\x50\x2a\x4d\x18" + b[4:],
        lambda b: change(b, 4, bytes([b[4] | 1])),
        lambda b: change(b, 4, bytes([b[4] | 8])),
        lambda b: change(b, 4, bytes([b[4] | 16])),
        lambda b: zstd.compress(zstd.decompress(b)),
        lambda b: zstd.compress(
            zstd.decompress(b),
            options={
                zstd.CompressionParameter.checksum_flag: 1,
                zstd.CompressionParameter.content_size_flag: 0,
            },
        ),
        lambda b: b[:4] + b"\x84\x70" + (1024).to_bytes(4, "little") + b[6:],
        lambda b: b[:4] + b"\xa4" + (9 << 20).to_bytes(4, "little") + b[6:],
    ],
)
def test_frame_boundaries(change_frame):
    ctrl, data = frames(archive("meta"))
    with pytest.raises(MeiError):
        read(ar(change_frame(ctrl), data), True)
    damaged = ar(ctrl, change_frame(data))
    assert not read(damaged, True)["payload_verified"]
    with pytest.raises(MeiError):
        read(damaged)


@pytest.mark.parametrize(
    "offset,value",
    [
        (0, b"../"),
        (100, b"0000777"),
        (108, b"1"),
        (124, b"\x80"),
        (136, b"1"),
        (148, b"000000"),
        (156, b"x"),
        (156, b"2"),
        (156, b"\x00"),
        (157, b"x"),
        (257, b"gnu"),
        (263, b"99"),
        (265, b"x"),
        (329, b"1"),
        (345, b"parent"),
        (500, b"x"),
        (512, b"!"),
        (525, b"a"),
        (-2, b"x"),
    ],
)
def test_tar_fields_padding_and_file_hash(offset, value):
    ctrl, data = frames(archive(WEB))
    decoded = zstd.decompress(data)
    damaged = ar(ctrl, compress(change(decoded, offset, value)))
    with pytest.raises(MeiError):
        read(damaged)


@pytest.mark.parametrize(
    "change_tar",
    [
        lambda b: b + bytes(512),
        lambda b: b[:-512],
        lambda b: b[:1024] + b,
        lambda b: change(b, 156, b"L"),
        lambda b: change(b, 100, b"0000755"),
        lambda b: change(b, 512, b"!"),
    ],
)
def test_control_records(change_tar):
    ctrl, data = frames(archive(WEB))
    with pytest.raises(MeiError):
        read(ar(compress(change_tar(zstd.decompress(ctrl))), data), True)


def test_name_splitting_and_modes():
    for name in ("a" * 100, "a" * 155 + "/" + "b" * 100, "样本/" + "b" * 98, "p/q/" + "z" * 98):
        head = codec.header(name, 3, 0o755)
        assert len(head) == 512 and tarfile.TarInfo.frombuf(head, "utf-8", "strict").name == name
    for name in (
        "a" * 101,
        "a" * 156 + "/" + "b" * 100,
        "a/../b",
        "e\u0301",
        "nul",
        "./abc",
        "d//a",
    ):
        with pytest.raises(MeiError):
            codec.header(name, 0, 0o644)


@pytest.mark.parametrize(
    "names",
    [["a", "a"], ["d", "d/f"], ["test", "Test"], ["a/x", "A/y"], ["../foo"], ["con"], ["a" * 101]],
)
def test_table_paths(names):
    ctrl, data = sections(archive(WEB))
    m = json.loads(ctrl["package.json"])
    m["artifacts"] = []
    ctrl["files.json"] = encode(
        [dict(path=n, mode=420, size=0, sha256=digest(b"")) for n in sorted(names)]
    )
    m["files_sha256"] = digest(ctrl["files.json"])
    ctrl["package.json"] = encode(m)
    with pytest.raises(MeiError):
        read(repack(ctrl, data), True)


def test_script_cannot_impersonate_control():
    ctrl, data = sections(archive("hook"))
    script = next(k for k in ctrl if k.startswith("scripts/"))
    raw = ctrl.pop(script)
    for name, body in [(script, b"changed"), ("scripts/other", raw), ("extra", raw)]:
        with pytest.raises(MeiError):
            read(repack(ctrl | {name: body}, data), True)


def test_budget_before_data(monkeypatch):
    ctrl, data = sections(archive(WEB))
    m = json.loads(ctrl["package.json"])
    table = json.loads(ctrl["files.json"])
    for n in (1, 2):
        table[n]["size"] = 512 << 20
    ctrl["files.json"] = encode(table)
    m["files_sha256"] = digest(ctrl["files.json"])
    ctrl["package.json"] = encode(m)
    with pytest.raises(MeiError, match="总预算"):
        read(repack(ctrl, data), True)
    monkeypatch.setattr(codec, "MAX_ARCHIVE", 100)
    with pytest.raises(MeiError, match="超限"):
        read(archive(WEB))


def test_rollback_after_first_package(tmp_path):
    stage = tmp_path / "s"
    stage_static(load_recipe(ROOT / "project"), stage)
    out = tmp_path / "out"
    out.mkdir()
    next(stage.rglob("packages/*/data/lib/observer/*.whl")).write_bytes(b"bad")
    with pytest.raises(MeiError):
        pack_recipe(stage, out)
    assert not list(out.iterdir()) and not list(tmp_path.glob(".mei-pack-*"))


def test_large_frame_with_bounded_window():
    stream = io.BytesIO()
    codec.start_archive(stream)
    codec.write_frame(stream, codec.CONTROL, 1024, [])
    count = 72
    block = bytes(codec.CHUNK)
    codec.write_frame(stream, codec.DATA, count * len(block) + 1024, (block for _ in range(count)))
    parts = codec.sections(stream)
    reader = codec.TarReader(stream, parts[codec.DATA], codec.DATA)
    for _ in range(count):
        assert reader.read(len(block)) == block
    reader.finish()


def replace_files(ctrl, data, **fields):
    ctrl["files.json"] = encode(
        [
            dict(path=key, size=len(raw), sha256=digest(raw), mode=mode)
            for key, (raw, mode) in sorted(data.items())
        ]
    )
    meta = json.loads(ctrl["package.json"])
    meta.update(files_sha256=digest(ctrl["files.json"]), **fields)
    ctrl["package.json"] = encode(meta)
    return repack(ctrl, data)


def test_windows_executable_checked_independent_of_host():
    import struct

    payload = bytearray(256)
    payload[:2] = b"MZ"
    struct.pack_into("<I", payload, 60, 64)
    struct.pack_into("<4sHHIIIHHH", payload, 64, b"PE\0\0", 0x8664, 1, 0, 0, 0, 112, 2, 0x20B)
    struct.pack_into("<H", payload, 64 + 24 + 68, 3)
    ctrl, _ = sections(archive(WEB))
    data = {"bin/demo.exe": (bytes(payload), 493)}
    artifacts = [dict(format="executable", path="bin/demo.exe")]
    assert read(replace_files(ctrl, data, target="windows-x86_64", artifacts=artifacts))[
        "payload_verified"
    ]
    with pytest.raises(MeiError, match="声明目标"):
        read(replace_files(ctrl, data, target="linux-x86_64"))
    with pytest.raises(MeiError, match="执行位"):
        read(replace_files(ctrl, {"bin/demo.exe": (payload, 420)}), True)


def test_service_module_and_wheel_rechecked_after_hashes():
    ctrl, data = sections(archive(BACKEND))
    key = "services/observer.toml"
    raw, mode = data[key]
    data[key] = (raw.replace(b"ghrah_observer_backend", b"missing"), mode)
    with pytest.raises(MeiError, match="入口模块"):
        read(replace_files(ctrl, data))
    key = next(k for k in data if k.endswith(".whl"))
    data[key] = (b"not a wheel", 420)
    with pytest.raises(MeiError, match="wheel"):
        read(replace_files(ctrl, data))


def test_preview_skips_data_and_checks_declared_budget():
    raw = archive(WEB)
    ctrl, data = frames(raw)
    offset = 132 + len(ctrl) + len(ctrl) % 2 + 60

    class Preview(io.BytesIO):
        def read(self, n=-1):
            assert self.tell() + n <= offset or self.tell() == offset + len(data)
            return super().read(n)

    assert not inspect_stream(Preview(raw), None, control_only=True)["payload_verified"]


def test_duplicate_json_and_overlong_file_table():
    ctrl, data = sections(archive(WEB))
    raw = ctrl["package.json"]
    for altered in (b'{"kind":"package",' + raw[1:], raw + b"\n", b"\xef\xbb\xbf" + raw):
        with pytest.raises(MeiError):
            read(repack(ctrl | {"package.json": altered}, data), True)
    with pytest.raises(MeiError):
        read(repack(ctrl | {"files.json": b"x" * ((8 << 20) + 1)}, data), True)


def test_no_links_or_unlisted_inputs(tmp_path):
    root = tmp_path / "view"
    stage_static(load_recipe(ROOT / "project"), root)
    extra = root / "packages" / WEB / "data/extra"
    extra.touch()
    with pytest.raises(MeiError, match="文件表外"):
        pack_recipe(root, tmp_path / "out")
    extra.unlink()
    if os.name == "posix":
        extra.symlink_to(root)
        with pytest.raises(MeiError, match="链接"):
            pack_recipe(root, tmp_path / "out")
