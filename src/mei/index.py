# SPDX-License-Identifier: Apache-2.0
"""可由 Git 分发的静态软件包索引。索引只提供候选，不授予脚本执行权限。"""

import hashlib
import json
import os
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path

from mei.entity.resolution import check_closure
from mei.entity.revision import identity_key
from mei.errors import MeiError
from mei.native_artifact import target_parts
from mei.package import _parse, inspect_package
from mei.package_contract import check_structure, project_entry
from mei.package_metadata import SHA256, _fields, check_identity, check_options
from mei.package_snapshot import read_index

_HEADER = {"kind": "component-index", "schema": 1, "suite": "unstable"}
_BINARY = {"kind": "package-index", "schema": 2, "suite": "unstable"}
_LIMIT = 8 << 20


def _key(entry):
    if "package" not in entry:
        return identity_key(entry)
    meta = entry["package"]
    return meta["id"], "-".join(target_parts(meta["target"])), meta["version"], meta["revision"]


def location(entry):
    return f"pool/{entry['sha256']}.ghpkg"


def _projection(result, size, yanked=False):
    if result.get("payload_verified"):
        return project_entry(result["package"], result["sha256"], size, yanked=yanked)
    return {
        "package": result["package"],
        "license": result["manifest"].get("license"),
        "sha256": result["sha256"],
        "file": location(result),
        "size": size,
        "yanked": yanked,
    }


def _validate(entry):
    _fields(entry, {"package", "license", "file", "size", "sha256", "yanked"}, "索引条目")
    digest = entry["sha256"]
    if not isinstance(digest, str) or not SHA256.fullmatch(digest):
        raise MeiError("索引归档摘要无效")
    if entry["file"] != f"pool/{digest}.ghpkg":
        raise MeiError("索引归档路径必须与摘要一致")
    if type(entry["size"]) is not int or entry["size"] <= 0 or type(entry["yanked"]) is not bool:
        raise MeiError("索引文件大小或撤回标记无效")
    if entry["license"] is not None and not isinstance(entry["license"], str):
        raise MeiError("索引许可证无效")
    meta = entry["package"]
    options = ("revision", "requires", "conflicts", "hooks")
    _fields(
        meta, {"kind", "schema", "id", "version", "target", "manifest_sha256", *options}, "包元数据"
    )
    if (
        meta["kind"] != "component-package"
        or type(meta["schema"]) is not int
        or meta["schema"] != 1
    ):
        raise MeiError("不支持的索引包格式")
    if not isinstance(meta["manifest_sha256"], str) or not SHA256.fullmatch(
        meta["manifest_sha256"]
    ):
        raise MeiError("索引清单摘要无效")
    check_identity(meta)
    check_options({key: meta[key] for key in options}, packaged=True)


@dataclass
class Index:
    root: Path
    entries: list[dict]
    digest: str
    commit: str | None = None
    binary: bool = False
    suite: str = "unstable"
    provenance: dict | None = None

    @classmethod
    def load(cls, root: Path, *, suite: str = "unstable", expected: str | None = None):
        root = root.expanduser().resolve()
        path = root / "index.json"
        if path.is_symlink() or not path.is_file() or path.stat().st_size > _LIMIT:
            raise MeiError(f"需要普通索引文件且不超过 8 MiB {path}")
        raw = path.read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        if expected is not None and expected != digest:
            raise MeiError("软件源索引摘要与固定记录不符")
        data = _parse(raw, str(path))
        if isinstance(data, dict) and data.get("kind") == "package-index":
            current = read_index(raw)
            if current["suite"] != suite:
                raise MeiError(f"渠道不符，需要 {suite} 软件包索引")
            return cls(root, current["packages"], digest, binary=True, suite=suite)
        if suite != "unstable":
            raise MeiError("历史 ZIP 索引仅支持 unstable")
        _fields(data, {*_HEADER, "packages"}, "索引")
        if type(data["schema"]) is not int or any(data[k] != v for k, v in _HEADER.items()):
            raise MeiError("需要 unstable 软件包索引 Schema 1")
        entries = data["packages"]
        if not isinstance(entries, list):
            raise MeiError("索引 packages 必须是数组")
        seen = set()
        for entry in entries:
            _validate(entry)
            if _key(entry) in seen:
                raise MeiError(f"索引含重复身份 {_key(entry)}")
            seen.add(_key(entry))
        return cls(root, entries, digest)

    def archive(self, entry: dict) -> Path:
        path = self.root / location(entry)
        if path.parent.is_symlink() or path.is_symlink() or not path.is_file():
            raise MeiError(f"索引归档缺失或为链接 {path}")
        if path.stat().st_size != entry["size"]:
            raise MeiError(f"索引归档大小不符 {path}")
        return path

    def inspect(self, entry: dict) -> dict:
        path = self.archive(entry)
        result = inspect_package(path, entry["sha256"], legacy_only=not self.binary)
        if entry != _projection(result, path.stat().st_size, entry["yanked"]):
            raise MeiError(f"索引元数据与归档不符 {location(entry)}")
        return result

    def verify(self):
        for entry in self.entries:
            self.inspect(entry)
        if self.binary:
            check_closure(self.entries)

    def summary(self):
        return {
            "suite": self.suite,
            **(self.provenance or {}),
            "sha256": self.digest,
            **({"commit": self.commit} if self.commit else {}),
        }


def build_index(
    root: Path, paths: list[Path], *, yank: tuple[str, ...] = (), suite: str = "unstable"
) -> Index:
    """只追加新身份。撤回以完整摘要指定，重复发布不恢复已撤回条目。"""
    check_structure("id", suite)
    root = root.expanduser().resolve()
    pool = root / "pool"
    if pool.is_symlink():
        raise MeiError("索引 pool 不能是符号链接")
    pool.mkdir(parents=True, exist_ok=True)
    lock = root / ".publish.lock"
    try:
        lock.mkdir()
    except FileExistsError as exc:
        raise MeiError(f"软件源正在发布，检查锁目录 {lock}") from exc
    try:
        with tempfile.TemporaryDirectory(dir=root) as tmp:
            return _publish(root, paths, set(yank), Path(tmp), suite)
    finally:
        lock.rmdir()


def _publish(root: Path, paths: list[Path], yank: set[str], tmp: Path, suite: str) -> Index:
    index = root / "index.json"
    previous = Index.load(root, suite=suite) if index.exists() or index.is_symlink() else None
    records = {_key(e): e for e in previous.entries} if previous else {}
    binary = previous.binary if previous else None
    staged = {}
    for source in paths:
        result = inspect_package(source)
        current = bool(result.get("payload_verified"))
        if binary is not None and current != binary:
            raise MeiError("禁止混写 package-index 与旧版索引")
        binary = current
        archive = Path(result["path"])
        entry = _projection(result, archive.stat().st_size)
        key = _key(entry)
        if key in records:
            if records[key]["sha256"] != entry["sha256"]:
                raise MeiError(f"禁止同号重发 {key}")
            continue
        records[key] = entry
        destination = root / location(entry)
        if not destination.exists() and not destination.is_symlink():
            blob = tmp / destination.name
            shutil.copyfile(archive, blob)
            verified = inspect_package(blob, entry["sha256"])
            if entry != _projection(verified, blob.stat().st_size):
                raise MeiError(f"待发布归档与索引不符 {key}")
            staged[destination] = blob

    entries = [records[key] for key in sorted(records)]
    for entry in entries:
        if entry["sha256"] in yank:
            entry["yanked"] = True
            yank.remove(entry["sha256"])
    if yank:
        raise MeiError(f"撤回摘要不存在 {sorted(yank)}")
    header = {**_BINARY, "suite": suite} if binary else _HEADER
    raw = (
        json.dumps(
            {**header, "packages": entries}, ensure_ascii=False, indent=2, sort_keys=not binary
        )
        + "\n"
    ).encode()
    pending = tmp / "index.json"
    pending.write_bytes(raw)
    result = Index.load(tmp, suite=suite)
    result.root = root
    for entry in entries:
        if root / location(entry) not in staged:
            result.inspect(entry)
    if result.binary:
        check_closure(entries)
    for destination, blob in staged.items():
        os.link(blob, destination)
    os.replace(pending, index)
    return result
