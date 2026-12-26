# SPDX-License-Identifier: Apache-2.0
"""独立读取系统包。控制预览不打开载荷帧，完整校验从同一份私有快照取摘要与内容。"""

import hashlib
import io
import tempfile
import tomllib
from compression import zstd
from contextlib import nullcontext
from pathlib import Path
from typing import BinaryIO
from zipfile import ZipFile

from packaging.utils import parse_wheel_filename

from mei import archive_codec as codec
from mei.errors import MeiError
from mei.native_artifact import verify_native
from mei.package import parse_json
from mei.package_contract import check_catalog, validate_control
from mei.service import resolve_entry
from mei.wheel_artifact import verify_wheel


def _snapshot(source: BinaryIO, dest: BinaryIO) -> str:
    source.seek(0)
    digest = hashlib.sha256()
    while block := source.read(codec.CHUNK):
        if dest.tell() + len(block) > codec.MAX_ARCHIVE:
            raise MeiError("归档大小超限")
        dest.write(block)
        digest.update(block)
    return digest.hexdigest()


def _artifact(path: Path, fmt: str, target: str) -> set[str]:
    if fmt == "wheel":
        _, version, _, _ = parse_wheel_filename(path.name)
        verify_wheel(path, str(version), target=target)
        with ZipFile(path) as wheel:
            return set(wheel.namelist())
    if fmt == "executable":
        system, arch, *abi = target.split("-")
        verify_native(
            path,
            f"{system}-{arch}",
            "executable",
            abi[0] if abi else "static" if system == "linux" else None,
        )
    if fmt == "toml-defaults":
        with path.open("rb") as f:
            tomllib.load(f)
    if fmt == "json-schema":
        if not isinstance(parse_json(path.read_bytes(), path.name), dict):
            raise MeiError(f"无效的配置 Schema {path.name}")
    return set()


def _entry_modules(services: dict, wheels: dict) -> None:
    for service in services.values():
        entry = resolve_entry(service)
        if entry["type"] != "python-module":
            continue
        module = entry["module"].replace(".", "/")
        paths = wheels[entry["artifact"]]
        if not any(module + suffix in paths for suffix in (".py", "/__init__.py", "/__main__.py")):
            raise MeiError(f"服务 {service['id']} 的 wheel 缺少入口模块 {module}")


def _control(stream: BinaryIO) -> tuple[dict, dict, list, tuple[int, int]]:
    sections = codec.sections(stream)
    reader = codec.TarReader(stream, sections[codec.CONTROL], codec.CONTROL)
    control = codec.control_files(reader)
    meta, table = validate_control(control)
    for item in table:
        codec.header(item["path"], item["size"], item["mode"])
    return control, meta, table, sections[codec.DATA]


def _verify(
    stream: BinaryIO, section: tuple[int, int], meta: dict, table: list, *, keep: bool = False
) -> tuple[dict, dict, dict]:
    length = codec.tar_size(item["size"] for item in table)
    reader = codec.TarReader(stream, section, codec.DATA, expected=length)
    rules = {a["path"]: a for a in meta["artifacts"]}
    payload = {}
    wheels = {}
    for item in table:
        name, mode, size = item["path"], item["mode"], item["size"]
        if reader.read(512) != codec.header(name, size, mode):
            raise MeiError(f"载荷 USTAR 头、模式或顺序不符 {name}")
        rule = rules.get(name, {})
        fmt = rule.get("format")
        binary = fmt in ("wheel", "executable")
        document = fmt in (
            "ghrah-service",
            "distribution-lock",
            "distribution-inputs",
            "toml-defaults",
            "json-schema",
        )
        if fmt == "node-script" and not name.endswith(".mjs"):
            raise MeiError(f"Node 服务入口必须为 .mjs 文件 {name}")
        if document and size > 8 << 20:
            raise MeiError(f"制品声明超过 8 MiB {name}")
        digest = hashlib.sha256()
        content = bytearray()
        # 临时文件只用已验证的文件名，每项独立目录，绝不按 tar 路径解包。
        with tempfile.TemporaryDirectory() if binary or document else nullcontext() as folder:
            file = Path(folder) / Path(name).name if folder else None
            with file.open("xb") if file else nullcontext() as output:
                remaining = size
                while remaining:
                    block = reader.read(min(codec.CHUNK, remaining))
                    digest.update(block)
                    if output:
                        output.write(block)
                    if keep or fmt in ("ghrah-service", "distribution-inputs", "distribution-lock"):
                        content.extend(block)
                    remaining -= len(block)
            if digest.hexdigest() != item["sha256"]:
                raise MeiError(f"载荷摘要不符 {name}")
            reader.padding(size)
            if file:
                members = _artifact(file, fmt, meta["target"])
                if fmt == "wheel":
                    wheels[rule.get("name") or rule.get("export")] = members
        payload[name] = (bytes(content), mode)
    reader.finish()
    services, exports, _ = check_catalog(meta, payload)
    _entry_modules(services, wheels)
    return services, exports, payload


def inspect_stream(source: BinaryIO, expected: str | None, *, control_only: bool) -> dict:
    """预览不计算整包摘要。完整核验只说明内容一致性，不证明发布者身份。"""
    try:
        with tempfile.SpooledTemporaryFile(max_size=8 << 20) as private:
            if control_only and expected is not None:
                raise MeiError("仅预览控制区不能核对整包摘要")
            stream = source if control_only else private
            sha = None if control_only else _snapshot(source, private)
            if expected is not None and sha != expected.lower():
                raise MeiError("归档 SHA-256 与预期不符")
            _, meta, table, data = _control(stream)
            result = {
                "container": "ghpkg-binary/1.0",
                "package": meta,
                "files": table,
                "payload_verified": False,
                "sha256": sha,
                "digest_matched": False,
                "dependencies_resolved": False,
                "publisher_verified": False,
            }
            if not control_only:
                services, exports, payload = _verify(stream, data, meta, table)
                for artifact in meta["artifacts"]:
                    if artifact["format"] == "distribution-lock":
                        raw = payload[artifact["path"]][0]
                        result["distribution_lock"] = parse_json(raw, "distribution-lock")
                result.update(
                    services=services,
                    exports=sorted(exports),
                    digest_matched=expected is not None,
                    payload_verified=True,
                )
            return result
    except (zstd.ZstdError, ValueError, EOFError, RecursionError, OverflowError) as exc:
        raise MeiError(f"无效 .ghpkg 归档 {exc}") from exc


def decode_archive(raw: bytes) -> tuple[dict, dict]:
    """供已有字节输入的 PackageRecord 使用，保留文件内容。文件验包使用流式接口。"""
    try:
        with io.BytesIO(raw) as stream:
            control, meta, table, section = _control(stream)
            _, _, payload = _verify(stream, section, meta, table, keep=True)
            return control, payload
    except (zstd.ZstdError, ValueError, EOFError, RecursionError, OverflowError) as exc:
        raise MeiError(f"无效 .ghpkg 归档 {exc}") from exc
