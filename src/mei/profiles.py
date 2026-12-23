# SPDX-License-Identifier: Apache-2.0
"""组合包固定成员的归档摘要，滚动成员另核对交付接口与最低版本。"""

import hashlib
import json

from mei.errors import MeiError
from mei.package_metadata import SHA256, check_identity


def interface_digest(info: dict) -> str:
    """允许 wheel 实现和 Web 文件内容变化，保留服务契约、文件布局和运行依赖。"""
    record = info["manifest"]
    artifacts = {}
    for key, spec in record["artifacts"].items():
        if key in info["wheels"]:
            wheel = info["wheels"][key]
            artifacts[key] = {
                "wheel": wheel["name"],
                "requires_dist": sorted(wheel["requires_dist"]),
            }
        elif spec.get("format") == "web-assets" and spec["kind"] == "assets":
            artifacts[key] = {
                "web": spec["path"],
                "files": sorted(f["path"] for f in spec["files"]),
            }
        else:
            artifacts[key] = spec
    contract = {
        "id": record["id"],
        "target": record["target"],
        "providers": record.get("providers", {}),
        "artifacts": artifacts,
        "hooks": info["package"]["hooks"],
    }
    return hashlib.sha256(json.dumps(contract, sort_keys=True).encode()).hexdigest()


def selection(meta: dict, hashes: dict, rolling: dict) -> dict:
    """旧组合包只有 packages.json，所有成员继续精确匹配。"""
    requires = {item["id"]: item for item in meta["requires"]}
    if (
        hashes.keys() != requires.keys()
        or len(requires) != len(meta["requires"])
        or not rolling.keys() <= hashes.keys()
    ):
        raise MeiError("组合包的固定清单、滚动声明与依赖不一致")
    result = {}
    for name, digest in hashes.items():
        if not isinstance(digest, str) or not SHA256.fullmatch(digest):
            raise MeiError(f"组合包的归档摘要无效 {name}")
        rule = {"sha256": digest}
        if name in rolling:
            if name in {"ghrah-kernel", "ghrah-service-manager"}:
                raise MeiError(f"引导组件须固定 {name}")
            entry = rolling[name]
            if (
                not isinstance(entry, dict)
                or entry.keys() != {"version", "revision", "interface_sha256"}
                or not isinstance(entry["interface_sha256"], str)
                or not SHA256.fullmatch(entry["interface_sha256"])
                or type(entry["revision"]) is not int
                or entry["revision"] < 1
            ):
                raise MeiError(f"组合包滚动声明无效 {name}")
            check_identity({"id": name, "target": meta["target"], "version": entry["version"]})
            rule.update(entry)
        result[name] = rule
    return result
