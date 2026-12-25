# SPDX-License-Identifier: Apache-2.0
"""仅在统一暂存树上分配所有权。控制记录独立于构建路径和其他输出包。"""

import json
import os
import shutil
import stat
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from packaging.utils import parse_wheel_filename

from mei.errors import BuildError, MeiError
from mei.package_contract import digest, validate_contents
from mei.recipe import Recipe
from mei.staging import read_script, wildcard_matches
from mei.wheel_artifact import verify_wheel


@dataclass
class Allocation:
    """单个输出的具体文件和已解析的制品。"""

    files: list[dict] = field(default_factory=list)
    artifacts: list[dict] = field(default_factory=list)


def _matches(rule: dict, table: dict, label: str) -> list[str]:
    path = rule["path"]
    if path.endswith("/"):
        found = [k for k in table if k.startswith(path)]
        if not found:
            raise BuildError(f"{label}: 空目录匹配 {path}")
        if "members" in rule:
            expected = set(rule["members"])
            actual = {k.removeprefix(path) for k in found}
            if expected != actual:
                raise BuildError(
                    f"{label}: {path} 成员不符，缺少 {sorted(expected - actual)}，"
                    f"多出 {sorted(actual - expected)}"
                )
        return found
    if "*" in path:
        parent, _, pattern = path.rpartition("/")
        found = [
            key
            for key in table
            if key.rpartition("/")[0] == parent
            and wildcard_matches(pattern, key.rpartition("/")[2])
        ]
    else:
        found = [path] if path in table else []
    if len(found) != 1:
        raise BuildError(f"{label}: {path} 必须恰好命中一个文件，实际 {len(found)} 项")
    return found


def allocate_files(recipe: Recipe, table: dict[str, dict]) -> dict[str, Allocation]:
    """展开文件规则，拒绝同包及跨包重复、空匹配与任何遗漏。"""
    claims = {}
    result = {}
    for key, pkg in recipe.packages.items():
        output = Allocation()
        for i, rule in enumerate(pkg["files"]):
            label = f"packages.{key}.files[{i}]"
            found = _matches(rule, table, label)
            for name in found:
                if name in claims:
                    raise BuildError(f"{name}: {label} 与 {claims[name]} 重复认领")
                claims[name] = label
                output.files.append(table[name])
            if "format" in rule:
                item = {k: v for k, v in rule.items() if k != "members"}
                if "*" in rule["path"]:
                    item["path"] = found[0]
                output.artifacts.append(item)
        output.files.sort(key=lambda item: item["path"])
        output.artifacts.sort(key=lambda item: item["path"])
        result[key] = output
    missing = table.keys() - claims.keys()
    if missing:
        raise BuildError(f"暂存文件未分配 {sorted(missing)}")
    return result


def encode_record(value: object) -> bytes:
    """按控制记录的稳定 JSON 编码写入。"""
    return json.dumps(
        value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False
    ).encode()


def _control(recipe: Recipe, name: str, output: Allocation) -> dict[str, bytes]:
    control = {"files.json": encode_record(output.files)}
    meta = {k: v for k, v in recipe.packages[name].items() if k != "files"}
    if hook := meta["hooks"].get("postinst"):
        raw = read_script(recipe, hook["path"])
        control[hook["path"]] = raw
        meta["hooks"] = {"postinst": {**hook, "sha256": digest(raw)}}
    meta.update(
        kind="package",
        schema=2,
        id=name,
        target=recipe.target,
        artifacts=output.artifacts,
        files_sha256=digest(control["files.json"]),
    )
    control["package.json"] = encode_record(meta)
    return control


class _Payload(Mapping[str, tuple[bytes, int]]):
    """按需回读已分配的文件，不将整组载荷常驻内存。"""

    def __init__(self, root: Path, files: list[dict]):
        self.root = root
        self.modes = {item["path"]: item["mode"] for item in files}

    def __iter__(self) -> Iterator[str]:
        return iter(self.modes)

    def __len__(self) -> int:
        return len(self.modes)

    def __contains__(self, name: object) -> bool:
        return name in self.modes

    def __getitem__(self, name: str) -> tuple[bytes, int]:
        mode = self.modes[name]
        path = self.root / name
        if os.name != "nt":
            mode = stat.S_IMODE(path.stat().st_mode)
        return path.read_bytes(), mode


def project_package(recipe: Recipe, name: str, output: Allocation, stage: Path, root: Path) -> dict:
    """投出单个候选包并回读。提交整组输出由调用者负责。"""
    try:
        control = _control(recipe, name, output)
        data = root / "data"
        data.mkdir(parents=True)
        for item in output.files:
            path = data / item["path"]
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(stage / item["path"], path)
            path.chmod(item["mode"])
        for key, raw in control.items():
            dest = root / "control" / key
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(raw)
            dest.chmod(0o644)
        actual = {key: (root / "control" / key).read_bytes() for key in control}
        meta, services, exports, _ = validate_contents(actual, _Payload(data, output.files))
        for artifact in output.artifacts:
            if artifact["format"] == "wheel":
                wheel = data / artifact["path"]
                _, version, _, _ = parse_wheel_filename(wheel.name)
                verify_wheel(wheel, str(version), target=recipe.target)
        return {
            "record": meta,
            "files": output.files,
            "services": sorted(services),
            "exports": sorted(exports),
        }
    except (OSError, MeiError, ValueError) as exc:
        raise BuildError(f"packages.{name}: {exc}") from exc
