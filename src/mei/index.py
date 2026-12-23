# SPDX-License-Identifier: Apache-2.0
"""可由 Git 分发的静态软件包索引。索引只提供候选，不授予脚本执行权限。"""

import hashlib
import json
import os
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path

from mei.errors import MeiError
from mei.package import _parse, inspect_package
from mei.package_metadata import SHA256, _fields, check_identity, check_options

_HEADER = {"kind": "component-index", "schema": 1, "suite": "unstable"}
_LIMIT = 8 << 20


def _key(entry):
    meta = entry["package"]
    return meta["id"], meta["target"], meta["version"], meta["revision"]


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

    @classmethod
    def load(cls, root: Path):
        root = root.expanduser().resolve()
        path = root / "index.json"
        if path.is_symlink() or not path.is_file() or path.stat().st_size > _LIMIT:
            raise MeiError(f"需要普通索引文件且不超过 8 MiB {path}")
        raw = path.read_bytes()
        data = _parse(raw, str(path))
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
        return cls(root, entries, hashlib.sha256(raw).hexdigest())

    def archive(self, entry: dict) -> Path:
        path = self.root / entry["file"]
        if path.parent.is_symlink() or path.is_symlink() or not path.is_file():
            raise MeiError(f"索引归档缺失或为链接 {path}")
        if path.stat().st_size != entry["size"]:
            raise MeiError(f"索引归档大小不符 {path}")
        return path

    def inspect(self, entry: dict) -> dict:
        result = inspect_package(self.archive(entry), entry["sha256"])
        if (
            result["package"] != entry["package"]
            or result["manifest"].get("license") != entry["license"]
        ):
            raise MeiError(f"索引元数据与归档不符 {entry['file']}")
        return result

    def verify(self):
        for entry in self.entries:
            self.inspect(entry)

    def summary(self):
        return {
            "suite": _HEADER["suite"],
            "sha256": self.digest,
            **({"commit": self.commit} if self.commit else {}),
        }


def build_index(root: Path, paths: list[Path]) -> Index:
    """只追加新身份，完整验证后最后替换 index.json。已有撤回状态原样保留。"""
    root = root.expanduser().resolve()
    pool = root / "pool"
    if pool.is_symlink():
        raise MeiError("索引 pool 不能是符号链接")
    pool.mkdir(parents=True, exist_ok=True)
    index = root / "index.json"
    previous = Index.load(root).entries if index.exists() or index.is_symlink() else []
    records = {_key(entry): entry for entry in previous}
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        staged = {}
        for source in paths:
            result = inspect_package(source)
            digest = result["sha256"]
            archive = Path(result["path"])
            entry = {
                "package": result["package"],
                "license": result["manifest"].get("license"),
                "sha256": digest,
                "file": f"pool/{digest}.ghpkg",
                "size": archive.stat().st_size,
                "yanked": False,
            }
            key = _key(entry)
            if key in records:
                if records[key]["sha256"] != digest:
                    raise MeiError(f"禁止同号重发 {key}")
                continue
            records[key] = entry
            destination = root / entry["file"]
            if not destination.exists():
                staged[destination] = Path(tmp) / destination.name
                shutil.copyfile(archive, staged[destination])
                inspect_package(staged[destination], digest)

        entries = [records[key] for key in sorted(records)]
        raw = (
            json.dumps(
                {**_HEADER, "packages": entries}, ensure_ascii=False, indent=2, sort_keys=True
            )
            + "\n"
        ).encode()
        if len(raw) > _LIMIT:
            raise MeiError("索引超过 8 MiB")
        result = Index(root, entries, hashlib.sha256(raw).hexdigest())
        for entry in entries:
            if root / entry["file"] not in staged:
                result.inspect(entry)
        for destination, blob in staged.items():
            os.link(blob, destination)
        pending = Path(tmp) / "index.json"
        pending.write_bytes(raw)
        os.replace(pending, index)
        return result
