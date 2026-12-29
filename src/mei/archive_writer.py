# SPDX-License-Identifier: Apache-2.0
"""只从已分配的控制与数据目录产生归档。整组回读通过后由调用方移交。"""

import hashlib
import os
import platform
import stat
from collections.abc import Iterator
from compression import zstd
from pathlib import Path

from mei import archive_codec as codec
from mei.binary_archive import inspect_stream
from mei.entity.revision import revision_text
from mei.errors import BuildError, MeiError
from mei.package_allocation import encode_record
from mei.package_contract import validate_control
from mei.staging import _ordinary


def encoder_info() -> dict:
    """归档参数只用于构建回执。"""
    return {
        "container": "ghpkg-binary/1.0",
        "encoder": "compression.zstd",
        "zstd": zstd.zstd_version,
        "python": platform.python_version(),
        "platform": platform.system(),
        "options": {k.name: v for k, v in codec.OPTIONS.items()},
    }


def _members(root: Path) -> Iterator[tuple[str, Path]]:
    if not _ordinary(root):
        raise BuildError(f"需要目录 {root}")
    pending = [root]
    while pending:
        for entry in pending.pop().iterdir():
            if _ordinary(entry):
                pending.append(entry)
            else:
                yield entry.relative_to(root).as_posix(), entry


def _control(root: Path) -> tuple[dict, dict, list]:
    control = {}
    for name, path in _members(root):
        required = name in ("package.json", "files.json")
        if len(control) >= 3 or not (required or name.startswith("scripts/")):
            raise BuildError(f"未知控制记录 {name}")
        limit = (8 if required else 1) << 20
        with path.open("rb") as stream:
            raw = stream.read(limit + 1)
        if len(raw) > limit:
            raise BuildError(f"控制记录超限 {name}")
        control[name] = raw
    meta, table = validate_control(control)
    if (
        encode_record(meta) != control["package.json"]
        or encode_record(table) != control["files.json"]
    ):
        raise BuildError("写包需要规范编码的控制 JSON")
    return control, meta, table


def _control_blocks(control: dict) -> Iterator[bytes]:
    for name in (
        "package.json",
        "files.json",
        *sorted(control.keys() - {"package.json", "files.json"}),
    ):
        raw = control[name]
        yield codec.header(name, len(raw), 0o644)
        yield raw
        yield bytes(-len(raw) % 512)


def _data_blocks(root: Path, table: list) -> Iterator[bytes]:
    remaining = {item["path"] for item in table}
    for name, _ in _members(root):
        if name not in remaining:
            raise BuildError(f"文件表外的载荷 {name}")
        remaining.remove(name)
    if remaining:
        raise BuildError(f"载荷缺少 {min(remaining)}")
    for item in table:
        name, size, mode = item["path"], item["size"], item["mode"]
        path = root / name
        yield codec.header(name, size, mode)
        digest = hashlib.sha256()
        with path.open("rb") as f:
            info = os.fstat(f.fileno())
            if info.st_size != size or (os.name != "nt" and stat.S_IMODE(info.st_mode) != mode):
                raise BuildError(f"文件大小或模式不符 {name}")
            left = size
            while left:
                block = f.read(min(codec.CHUNK, left))
                if not block:
                    raise BuildError(f"文件截断 {name}")
                left -= len(block)
                digest.update(block)
                yield block
            if f.read(1) or digest.hexdigest() != item["sha256"]:
                raise BuildError(f"载荷摘要不符 {name}")
        yield bytes(-size % 512)


def _write(root: Path, out: Path) -> dict:
    if not _ordinary(root) or {p.name for p in root.iterdir()} != {"control", "data"}:
        raise BuildError(f"需要完整的 control 和 data 两个子目录 {root}")
    control, meta, table = _control(root / "control")
    if meta["id"] != root.name:
        raise BuildError(f"包目录与记录 ID 不一致 {root}")
    name = f"{meta['id']}-{meta['version']}-{revision_text(meta)}-{meta['target']}.ghpkg"
    path = out / name
    with path.open("xb") as stream:
        codec.start_archive(stream)
        codec.write_frame(
            stream,
            codec.CONTROL,
            codec.tar_size(map(len, control.values())),
            _control_blocks(control),
        )
        codec.write_frame(
            stream,
            codec.DATA,
            codec.tar_size(f["size"] for f in table),
            _data_blocks(root / "data", table),
        )
    with path.open("rb") as stream:
        checked = inspect_stream(stream, None, control_only=False)
    if checked["package"] != meta or checked["files"] != table:
        raise BuildError("归档回读与构建记录不符")
    return {"file": name, "sha256": checked["sha256"], "size": path.stat().st_size}


def write_batch(packages: Path, out: Path) -> dict:
    """在调用方的私有临时目录中按包名写入，各包都必须通过完整读取器。"""
    if not _ordinary(packages):
        raise BuildError(f"缺少分包目录 {packages}")
    out.mkdir()
    archives = {}
    for root in sorted(packages.iterdir()):
        try:
            archives[root.name] = _write(root, out)
        except (OSError, MeiError, zstd.ZstdError, ValueError) as exc:
            raise BuildError(f"封装 {root.name} 失败 {exc}") from exc
    if not archives:
        raise BuildError("没有可封装的输出包")
    return {"archives": archives, "encoder": encoder_info()}
