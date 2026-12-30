# SPDX-License-Identifier: Apache-2.0
"""只从装配选中的 Web 资源读取设置描述，身份取自受管发布。"""

import json
import re
from pathlib import Path

from jsonschema import Draft202012Validator

from mei.manifest import ManifestError

FILE = "settings-module.json"
HOST = "system-settings"
SETTING = "settings_module_catalog"
# 来自系统设置契约 module-v1/schema.json，离线使用，不执行提供者代码。
_SCHEMA = Draft202012Validator(
    json.loads(Path(__file__).with_name("settings-module-v1.json").read_bytes())
)


def _unique(pairs: list[tuple]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("描述字段重复")
    return result


def _read(root: Path, assets: Path, feature: dict, label: str) -> dict:
    path = assets / FILE
    view = assets / feature["module"]
    try:
        if (
            not assets.is_dir()
            or not assets.resolve().is_relative_to(root.resolve())
            or any(
                p.is_symlink() or not p.is_file() or p.resolve().parent != assets.resolve()
                for p in (path, view)
            )
        ):
            raise ValueError("缺少设置模块描述或视图，或路径越界")
        if path.stat().st_size > 32768:
            raise ValueError("设置模块描述过大")
        value = json.loads(path.read_text("utf-8"), object_pairs_hook=_unique)
        json.dumps(value, ensure_ascii=False).encode()
        if (
            not _SCHEMA.is_valid(value)
            or type(value["version"]) is not int
            or type(value["order"]) is not int
        ):
            raise ValueError("不兼容的设置模块描述")
        if any(value[k] != feature[k] for k in ("node", "module")):
            raise ValueError("描述未指向该提供者的已选视图")
    except (ValueError, OSError, RecursionError) as exc:
        raise ManifestError(f"{label}: {FILE} 无效：{exc}") from exc
    return value


def settings_modules(selected: dict, definitions: dict, deliveries: dict) -> list[dict] | None:
    """分配父声明允许的普通槽位，保留连接恢复槽。旧设置及 Subject 沿用原装配。"""
    if HOST not in selected or HOST not in definitions:
        return None
    feature = definitions[HOST].get("observer", {}).get(selected[HOST]["feature"], {})
    if "module-catalog" not in feature.get("routes", {}):
        return None
    if definitions[HOST]["id"] != HOST or "placement" in selected[HOST]:
        raise ManifestError("系统设置目录须由独立根应用提供")
    children = {
        key: row for key, row in selected.items() if row.get("placement", {}).get("parent") == HOST
    }
    used = {row["placement"]["slot"] for row in children.values()}
    free = iter(s for s in feature.get("slots", []) if s.startswith("module-") and s not in used)
    rows = []
    for key, row in sorted(children.items()):
        label = f"integrations.observer.{key}"
        placement = row["placement"]
        if placement["slot"] == "auto":
            placement["slot"] = "connections" if key == "agentconf-client" else next(free, None)
            if placement["slot"] is None:
                raise ManifestError(f"{label}: 系统设置没有剩余挂载位")
        if (key == "agentconf-client") != (placement["slot"] == "connections"):
            raise ManifestError(f"{label}: 连接恢复槽只接受原发布者")
        ref = row["assets"]
        if key not in definitions or ref["component"] not in deliveries:
            continue  # 源码静态检查可延期，交付物装配时必须齐全。
        service = definitions[key]
        child = service.get("observer", {}).get(row["feature"])
        if (
            key != service["id"]
            or not re.fullmatch(r"[a-z][a-z0-9-]{0,63}", key)
            or not child
            or not re.fullmatch(r"[a-z][a-z0-9-]{0,63}", placement["slot"])
        ):
            raise ManifestError(f"{label}: 提供者、挂载位或特性与声明不符")
        root, record = deliveries[ref["component"]]
        artifact = record["artifacts"].get(ref["artifact"])
        if not artifact or artifact.get("format") != "web-assets":
            raise ManifestError(f"{label}: 需要 Web 资源")
        descriptor = _read(root, root / artifact["path"], child, label)
        if key == "agentconf-client" and descriptor["id"] != "connections":
            raise ManifestError(f"{label}: 连接恢复标识不匹配")
        rows.append({"provider": key, "slot": placement["slot"], "descriptor": descriptor})
    return rows
