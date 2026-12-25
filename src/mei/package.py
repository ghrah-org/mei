# SPDX-License-Identifier: Apache-2.0
"""确定性封装与离线验包。只还原交付文件，维护脚本始终作为字节串处理。"""

import hashlib
import json
import os
import re
import shutil
import stat
import tempfile
import zlib
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZIP_STORED, BadZipFile, ZipFile, ZipInfo

from mei.component import check_delivery_spelling
from mei.component_build import verify_component_artifacts
from mei.errors import MeiError
from mei.manifest import _load
from mei.package_metadata import (
    SHA256,
    canonical_path,
    check_options,
    check_package,
    package_record,
    payload_files,
)
from mei.service import load_service

_META = "metadata/package.json"
_RECORD = "metadata/manifest.json"
_MAX_MEMBERS = 16384
_MAX_METADATA = 8 << 20
_MAX_SCRIPT = 1 << 20
_MAX_FILE = 512 << 20
_MAX_TOTAL = 1 << 30


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise MeiError(f"JSON 键重复 {key!r}")
        result[key] = value
    return result


def _invalid_number(value):
    raise MeiError(f"JSON 不允许此数值 {value!r}")


def parse_json(raw: bytes, label: str) -> object:
    """按原始 UTF-8 字节读取包数据，禁止重复键、浮点数和非常数。"""
    try:
        return json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_unique,
            parse_constant=_invalid_number,
            parse_float=_invalid_number,
        )
    except MeiError as exc:
        raise MeiError(f"{label}: {exc}") from exc
    except (ValueError, RecursionError) as exc:
        raise MeiError(f"{label} 不是有效的 JSON 对象: {exc}") from exc


def _parse(raw: bytes, label: str) -> dict:
    value = parse_json(raw, label)
    if not isinstance(value, dict):
        raise MeiError(f"{label} 必须是 JSON 对象")
    return value


def _budget(sizes: dict[str, int]):
    if len(sizes) > _MAX_MEMBERS or sum(sizes.values()) > _MAX_TOTAL:
        raise MeiError("归档文件数或总展开大小超限")
    spellings = {}
    for name, size in sizes.items():
        path = canonical_path(name)
        if len(path.parts) > 128 or len(name.encode()) > 4096:
            raise MeiError("包内路径过长")
        check_delivery_spelling(path, spellings)
        if any(parent.as_posix() in sizes for parent in path.parents):
            raise MeiError(f"包内文件与目录冲突 {name}")
        limit = {"metadata": _MAX_METADATA, "scripts": _MAX_SCRIPT}.get(path.parts[0], _MAX_FILE)
        if not 0 <= size <= limit:
            raise MeiError(f"归档成员大小超限 {name}")


def _members(archive: ZipFile) -> set[str]:
    sizes = {}
    for item in archive.infolist():
        name = item.filename
        if name in sizes:
            raise MeiError(f"重复归档成员 {name!r}")
        mode = item.external_attr >> 16
        if (
            item.orig_filename != name
            or item.is_dir()
            or item.external_attr & 0x10
            or stat.S_IFMT(mode) not in (0, stat.S_IFREG)
            or item.flag_bits & 1
            or item.compress_type not in (ZIP_STORED, ZIP_DEFLATED)
        ):
            raise MeiError(f"只接受未加密的普通文件 {name!r}")
        sizes[name] = item.file_size
    _budget(sizes)
    if not {_META, _RECORD} <= sizes.keys():
        raise MeiError("缺少 metadata/package.json 或 metadata/manifest.json")
    return set(sizes)


def _read(archive: ZipFile, root: Path, *, preview: bool = False) -> dict:
    members = _members(archive)
    raw = archive.read(_RECORD)
    record = _parse(raw, _RECORD)
    payload = payload_files(record)
    meta = _parse(archive.read(_META), _META)
    check_package(meta, record, raw)
    scripts = {hook["path"] for hook in meta["hooks"].values()}
    expected = {_META, _RECORD, *scripts, *("data/" + name for name in payload)}
    if extra := members - expected:
        raise MeiError(f"未声明归档成员 {min(extra)!r}")
    if missing := expected - members:
        raise MeiError(f"缺少归档成员 {min(missing)!r}")
    for hook in meta["hooks"].values():
        if hashlib.sha256(archive.read(hook["path"])).hexdigest() != hook["sha256"]:
            raise MeiError(f"维护脚本摘要不符 {hook['path']}")
    (root / "manifest.json").write_bytes(raw)
    for name, entry in payload.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        with archive.open("data/" + name) as source, path.open("xb") as dest:
            shutil.copyfileobj(source, dest)
        path.chmod(entry["mode"])
    wheels = {}
    verify_component_artifacts(root, wheels=wheels, zip_preview=preview)
    services = {
        key: load_service(root / spec["path"])
        for key, spec in record["artifacts"].items()
        if spec.get("format") == "ghrah-service"
    }
    result = {"package": meta, "manifest": record, "services": services, "wheels": wheels}
    if record["artifacts"].get("distribution", {}).get("path") == "artifacts/distribution/release":
        from mei.profiles import selection

        directory = root / "artifacts/distribution/release"
        locks = directory / "packages.json"
        rolling = directory / "rolling.json"
        if locks.is_file() or rolling.is_file():

            def read(name: Path):
                if not name.is_file() or name.stat().st_size > _MAX_METADATA:
                    raise MeiError(f"组合包清单无效 {name.name}")
                return _parse(name.read_bytes(), name.name)

            result["selection"] = selection(
                meta, read(locks), read(rolling) if rolling.is_file() else {}
            )
    return result


def archive_path(path: Path) -> Path:
    """优先匹配确切文件名，其次接受同目录内唯一的标准版本文件名。"""
    path = path.expanduser()
    if path.suffix == ".ghpkg":
        return path
    exact = path.with_name(path.name + ".ghpkg")
    if exact.is_file():
        return exact
    pattern = re.compile(re.escape(path.name) + r"-[0-9]+\.[0-9]+\.[0-9]+.*-[0-9]+-.+\.ghpkg")
    choices = [p for p in path.parent.iterdir() if pattern.fullmatch(p.name) and p.is_file()]
    if len(choices) > 1:
        raise MeiError(f"{path} 匹配多个版本，请指定确切的包文件名")
    return choices[0] if choices else exact


def inspect_package(
    path: Path,
    expected_sha256: str | None = None,
    *,
    delivery: Path | None = None,
    control_only: bool = False,
    legacy_only: bool = False,
) -> dict:
    """核对归档、维护脚本与交付物。安装时可还原到调用者独占的新目录。"""
    requested = path.expanduser()
    path = archive_path(requested)
    if path.suffix != ".ghpkg" or not path.is_file():
        raise MeiError(f"需要 .ghpkg 文件 {path}")
    if expected_sha256 is not None and not SHA256.fullmatch(expected_sha256.lower()):
        raise MeiError("预期 SHA-256 必须是 64 位十六进制摘要")
    with path.open("rb") as stream:
        if os.fstat(stream.fileno()).st_size > _MAX_TOTAL + (32 << 20):
            raise MeiError("归档大小超限")
        prefix = stream.read(8)
        stream.seek(0)
        if prefix == b"!<arch>\n":
            if legacy_only or delivery is not None:
                raise MeiError("旧版索引与安装入口不接收 ghpkg-binary 归档")
            from mei.binary_archive import inspect_stream

            result = inspect_stream(stream, expected_sha256, control_only=control_only)
        elif prefix.startswith(b"PK\x03\x04"):
            if control_only:
                raise MeiError("旧 ZIP 不支持仅预览控制区")
            result = _legacy(stream, expected_sha256, delivery)
        else:
            raise MeiError("无效 .ghpkg 归档魔数")
    if path != requested and path.name != requested.name + ".ghpkg":
        if result["package"]["id"] != requested.name:
            raise MeiError(f"文件名与包内组件 ID 不一致 {path}")
    return {**result, "path": str(path)}


def _legacy(stream, expected_sha256: str | None, delivery: Path | None) -> dict:
    digest = hashlib.file_digest(stream, "sha256").hexdigest()
    if expected_sha256 is not None and digest != expected_sha256.lower():
        raise MeiError("归档 SHA-256 与预期不符")
    stream.seek(0)
    try:
        with ZipFile(stream) as archive:
            if delivery is None:
                with tempfile.TemporaryDirectory() as temp:
                    result = _read(archive, Path(temp), preview=True)
            else:
                delivery.mkdir()
                result = _read(archive, delivery)
    except (BadZipFile, EOFError, RuntimeError, zlib.error, OverflowError) as exc:
        raise MeiError(f"无效 .ghpkg 归档: {exc}") from exc
    return {
        **result,
        "sha256": digest,
        "digest_matched": expected_sha256 is not None,
        "dependencies_resolved": False,
    }


def _file(root: Path, name: str) -> Path:
    path = root
    for part in canonical_path(name).parts:
        path = path / part
        if path.is_symlink() or path.is_junction():
            raise MeiError(f"不支持链接 {path}")
    if not path.is_file():
        raise MeiError(f"需要普通文件 {path}")
    return path


def _inputs(delivery: Path, package_manifest: Path | None) -> tuple[dict, dict]:
    manifest = _file(delivery, "manifest.json")
    if manifest.stat().st_size > _MAX_METADATA:
        raise MeiError("交付记录过大")
    raw = manifest.read_bytes()
    record = _parse(raw, _RECORD)
    payload = payload_files(record)
    members = {"data/" + name: _file(delivery, name) for name in payload}
    if package_manifest is not None and not package_manifest.is_file():
        raise MeiError(f"需要 package.toml 文件 {package_manifest}")
    options = check_options(_load(package_manifest) if package_manifest else {}, packaged=False)
    for hook in options["hooks"].values():
        script = _file(package_manifest.parent, hook["path"])
        if script.stat().st_size > _MAX_SCRIPT:
            raise MeiError(f"维护脚本过大 {script}")
        members[hook["path"]] = content = script.read_bytes()
        hook["sha256"] = hashlib.sha256(content).hexdigest()
    meta = package_record(record, raw, options)
    members[_RECORD] = raw
    members[_META] = (
        json.dumps(meta, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    ).encode()
    _budget(
        {
            name: len(value) if isinstance(value, bytes) else value.stat().st_size
            for name, value in members.items()
        }
    )
    verify_component_artifacts(delivery)
    return meta, members


def pack(delivery: Path, package_manifest: Path | None, out: Path | None) -> dict:
    """复核交付目录，在输出文件所在文件系统回读验证后再发布，不覆盖同名包。"""
    delivery = delivery.resolve()
    meta, members = _inputs(delivery, package_manifest)
    if out is None:
        out = Path("{id}-{version}-{revision}-{target}.ghpkg".format_map(meta))
    if not out.suffix:
        out = out.with_name(out.name + ".ghpkg")
    if out.suffix != ".ghpkg" or out.resolve().is_relative_to(delivery):
        raise MeiError("输出必须是交付目录外的 .ghpkg 文件")
    if out.exists() or out.is_symlink():
        raise MeiError(f"软件包已存在 {out}")
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out.parent) as tmp:
        path = Path(tmp) / "package.ghpkg"
        with ZipFile(path, "w") as archive:
            for name, content in sorted(members.items()):
                info = ZipInfo(name)
                info.create_system = 3
                info.external_attr = 0o100644 << 16
                with archive.open(info, "w") as dest:
                    if isinstance(content, bytes):
                        dest.write(content)
                    else:
                        with content.open("rb") as source:
                            shutil.copyfileobj(source, dest)
        result = inspect_package(path)
        os.link(path, out)
    return {**result, "path": str(out)}
