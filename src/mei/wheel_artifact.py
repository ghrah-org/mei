# SPDX-License-Identifier: Apache-2.0
"""核验交付 wheel 的内部记录和当前目标解释器兼容性。"""

import base64
import csv
import hashlib
import platform
import re
import zlib
from email import policy
from email.parser import BytesParser
from pathlib import Path, PurePosixPath
from zipfile import BadZipFile, ZipFile

from packaging.specifiers import SpecifierSet
from packaging.tags import parse_tag, sys_tags
from packaging.utils import canonicalize_name, parse_wheel_filename
from packaging.version import Version

from mei.errors import BuildError


def _check_record(wheel: ZipFile, members: set[str], record: str) -> None:
    remaining = members - {f"{record}.jws", f"{record}.p7s"}
    rows = csv.reader(wheel.read(record).decode("utf-8").splitlines(keepends=True), strict=True)
    for name, digest, length in rows:
        if name not in remaining:
            raise ValueError(f"RECORD 路径重复或未出现在归档中: {name}")
        remaining.remove(name)
        if name == record:
            if digest or length:
                raise ValueError("RECORD 自身的摘要与长度必须为空")
            continue
        algorithm, separator, expected = digest.partition("=")
        if not separator or hashlib.new(algorithm).digest_size < 32:
            raise ValueError(f"RECORD 摘要算法不受支持: {name}")
        if length and int(length) != wheel.getinfo(name).file_size:
            raise ValueError(f"RECORD 文件长度不符: {name}")
        with wheel.open(name) as stream:
            actual = hashlib.file_digest(stream, algorithm).digest()
        encoded = base64.urlsafe_b64encode(actual).decode("ascii").rstrip("=")
        if encoded != expected:
            raise ValueError(f"RECORD 文件摘要不符: {name}")
    if remaining:
        raise ValueError(f"RECORD 缺少文件: {', '.join(sorted(remaining))}")


def _matches_target(tag: str, target: str) -> bool:
    if tag == "any":
        return True
    if target == "darwin-arm64":
        return bool(re.fullmatch(r"macosx_\d+_\d+_(?:arm64|universal2)", tag))
    if target == "windows-x86_64":
        return tag == "win_amd64"
    if target == "linux-x86_64-gnu":
        return bool(re.fullmatch(r"manylinux(?:1|2010|2014|_\d+_\d+)_x86_64", tag))
    if target == "linux-x86_64-musl":
        return bool(re.fullmatch(r"musllinux_\d+_\d+_x86_64", tag))
    return False


def verify_wheel(path: Path, recorded_version: str | None, *, target: str | None = None) -> dict:
    """检查最终交付文件，保留可移植 wheel 的标签语义。"""
    try:
        name, version, _, tags = parse_wheel_filename(path.name)
        if str(version) != recorded_version:
            raise ValueError("文件名版本与交付记录不一致")
        if target is not None:
            if not any(_matches_target(tag.platform, target) for tag in tags):
                raise ValueError(f"wheel 平台与声明目标 {target} 不符")
        elif tags.isdisjoint(sys_tags()):
            raise ValueError("wheel 的 Python、ABI 或平台标签与当前目标不兼容")

        dist, release, *_ = path.name.split("-")
        info = f"{dist}-{release}.dist-info"
        with ZipFile(path) as wheel:
            # 只读验包也会打开载荷内的 wheel，外层包的展开预算无法约束内层。
            entries = wheel.infolist()
            if len(entries) > 65536 or sum(item.file_size for item in entries) > 1 << 30:
                raise ValueError("wheel 文件数或总展开大小超限")
            for key in ("METADATA", "WHEEL", "RECORD"):
                if wheel.getinfo(f"{info}/{key}").file_size > 8 << 20:
                    raise ValueError(f"wheel {key} 大小超限")
            members = set(wheel.namelist())
            if len(members) != len(wheel.infolist()):
                raise ValueError("归档内有重复路径")
            for member in members:
                value = member.removesuffix("/")
                relative = PurePosixPath(value)
                if (
                    relative.is_absolute()
                    or ".." in relative.parts
                    or "\\" in value
                    or not relative.parts
                    or relative.as_posix() != value
                ):
                    raise ValueError(f"归档内有无效路径: {member!r}")
            files = {member.filename for member in wheel.infolist() if not member.is_dir()}
            info_dirs = {
                name.split("/")[0] for name in members if name.split("/")[0].endswith(".dist-info")
            }
            if info_dirs != {info}:
                raise ValueError(f"需要与文件名匹配的 .dist-info 目录 {info}")
            parser = BytesParser(policy=policy.default)
            metadata = parser.parsebytes(wheel.read(f"{info}/METADATA"))
            details = parser.parsebytes(wheel.read(f"{info}/WHEEL"))
            if (
                not metadata.get("Metadata-Version")
                or canonicalize_name(metadata.get("Name", "")) != name
                or Version(metadata.get("Version", "")) != version
            ):
                raise ValueError("METADATA 的包名或版本与文件名不一致")
            requires_python = SpecifierSet(metadata.get("Requires-Python", ""))
            if target is None and not requires_python.contains(
                platform.python_version(), prereleases=True
            ):
                raise ValueError("METADATA 的 Requires-Python 与当前解释器不兼容")
            wheel_version = details.get("Wheel-Version", "")
            if not wheel_version.startswith("1.") or not wheel_version[2:].isdigit():
                raise ValueError(f"不支持的 Wheel-Version {wheel_version!r}")
            if details.get("Root-Is-Purelib", "").lower() not in {"true", "false"}:
                raise ValueError("WHEEL 缺少有效的 Root-Is-Purelib")
            if tags != {tag for header in details.get_all("Tag", []) for tag in parse_tag(header)}:
                raise ValueError("WHEEL 的 Tag 与文件名标签不一致")
            _check_record(wheel, files, f"{info}/RECORD")
            return {
                "name": name,
                "version": str(version),
                "requires_dist": [str(value) for value in metadata.get_all("Requires-Dist", [])],
            }
    except (
        BadZipFile,
        csv.Error,
        EOFError,
        KeyError,
        NotImplementedError,
        RuntimeError,
        TypeError,
        ValueError,
        zlib.error,
    ) as exc:
        raise BuildError(f"无效 wheel {path}: {exc}") from exc
