# SPDX-License-Identifier: Apache-2.0
"""系统包的离线数据契约。容器解码器负责校验帧、头部、模式、重复条目与解压预算。"""

import hashlib
import json
import unicodedata
from collections.abc import Callable, Mapping
from copy import deepcopy
from functools import cache
from importlib.resources import files
from itertools import pairwise
from pathlib import Path

from jsonschema.protocols import Validator

from mei.component import check_delivery_spelling
from mei.entity.revision import IDENTITY as IDENTITY
from mei.entity.revision import identity_fields
from mei.errors import MeiError
from mei.manifest import StrictIntegerValidator
from mei.package import parse_json
from mei.package_metadata import canonical_path, version_terms
from mei.service import check_service_artifacts, parse_service

type Payload = Mapping[str, tuple[bytes, int]]
type Decoder = Callable[[bytes], tuple[dict[str, bytes], Payload]]

_DISTRIBUTION = {"distribution-lock", "distribution-inputs"}
_FILES = {
    "wheel",
    "executable",
    "node-script",
    "file",
    "ghrah-service",
    "toml-defaults",
    "json-schema",
    "config-file",
    *_DISTRIBUTION,
}
_TREES = {"tree", "web-assets", "ability-definitions"}


def digest(raw: bytes) -> str:
    """计算原始对象摘要，不重新编码。"""
    return hashlib.sha256(raw).hexdigest()


@cache
def _validator(section: str) -> Validator:
    schema = json.loads(files("mei").joinpath("schemas/package-contracts-v1.json").read_bytes())
    if section not in schema["$defs"]:
        raise MeiError(f"未知包契约 {section}")
    return StrictIntegerValidator({**schema, "$ref": f"#/$defs/{section}"})


def read_document(section: str, raw: bytes) -> dict | list:
    """检查指定结构。跨文件事实由对应的包、索引和快照入口复核。"""
    if len(raw) > 8 << 20:
        raise MeiError(f"{section}: 超过 8 MiB")
    data = parse_json(raw, section)
    try:
        # 拒绝转义的不成对代理码，避免路径和日志无法编码。
        json.dumps(data, ensure_ascii=False).encode()
    except (ValueError, RecursionError) as exc:
        raise MeiError(f"{section}: 非法 JSON 文本") from exc
    check_structure(section, data)
    return data


def check_structure(section: str, data: object) -> None:
    """检查已解析字段，供配方与已编码记录共用。"""
    error = next(_validator(section).iter_errors(data), None)
    if error:
        raise MeiError(f"{section}:{error.json_path}: {error.message}")


def check_order(keys: list, field: str) -> None:
    """检查数组的规范顺序与唯一性。"""
    if any(left >= right for left, right in pairwise(keys)):
        raise MeiError(f"{field}: 重复或顺序错误")


def check_relations(meta: dict) -> None:
    """依赖和冲突分别按包名排序。单项等号才允许最低修订。"""
    for field in ("requires", "conflicts"):
        items = meta[field]
        label = f"{meta['id']}.{field}"
        check_order([item["id"] for item in items], label)
        for i, item in enumerate(items):
            at = f"{label}[{i}]"
            if item["id"] == meta["id"]:
                raise MeiError(f"{at}.id: 禁止自引用")
            terms = version_terms(item["version"], at)
            if "+" in item["version"]:
                raise MeiError(f"{at}.version: 禁止构建元数据")
            if "revision" in item and (len(terms) != 1 or terms[0][0] != "="):
                raise MeiError(f"{at}.revision: 只允许用于单项精确版本")


def check_path(path: str) -> None:
    """文件和目录成员使用同一套具体相对路径规则。"""
    canonical_path(path)
    if unicodedata.normalize("NFC", path) != path or any(
        unicodedata.category(ch) == "Cc" for ch in path
    ):
        raise MeiError(f"非法路径 {path!r}")


def _check_files(table: list, payload: Payload | None) -> None:
    check_order([f["path"] for f in table], "files.json")
    names = {f["path"] for f in table}
    if payload is not None and set(payload) != names:
        raise MeiError("files.json: 文件集合与载荷不符")
    spellings = {}
    for item in table:
        name = item["path"]
        check_path(name)
        path = canonical_path(name)
        check_delivery_spelling(path, spellings)
        if any(p.as_posix() in names for p in path.parents):
            raise MeiError(f"files.json: 文件与目录前缀冲突 {name}")
        if payload is None:
            continue
        raw, mode = payload[name]
        if (len(raw), mode, digest(raw)) != (item["size"], item["mode"], item["sha256"]):
            raise MeiError(f"files.json: {name} 内容、大小或模式不符")


def _check_hooks(meta: dict, control: dict[str, bytes]) -> None:
    expected = {"package.json", "files.json"}
    if hook := meta["hooks"].get("postinst"):
        path = hook["path"]
        check_path(path)
        if not path.startswith("scripts/") or path not in control:
            raise MeiError("hooks.postinst.path: 缺少控制区脚本")
        if len(control[path]) > 1 << 20 or digest(control[path]) != hook["sha256"]:
            raise MeiError("hooks.postinst: 脚本超限或摘要不符")
        expected.add(path)
    if expected != control.keys():
        raise MeiError("hooks: 控制区有未声明文件")


def check_format(fmt: str, directory: bool, key: str | None, label: str) -> None:
    """配方与包读取器共用制品类型和可见性约束。"""
    if fmt not in (_TREES if directory else _FILES):
        raise MeiError(f"{label}.format: 未支持的格式或文件类型不符 {fmt}")
    if key and (fmt == "ghrah-service" or fmt in _DISTRIBUTION):
        raise MeiError(f"{label}: {fmt} 必须是无键单文件")


def check_catalog(
    meta: dict, payload: Payload, *, preview: bool = False
) -> tuple[dict, dict, dict]:
    """核对制品归属与名称。只有完整读取时才解析服务和发行版。"""
    artifacts = meta["artifacts"]
    check_order([r["path"] for r in artifacts], "package.artifacts")
    claimed = set()
    services = {}
    local = {}
    exports = {}
    distribution = {}
    directories = {}
    for name in payload:
        for parent in Path(name).parents:
            directories.setdefault(parent.as_posix() + "/", []).append(name)
    for i, item in enumerate(artifacts):
        path, fmt = item["path"], item["format"]
        label = f"{meta['id']}.artifacts[{i}]"
        directory = path.endswith("/")
        check_path(path.removesuffix("/"))
        paths = directories.get(path, []) if directory else [path]
        if not paths or paths[0] not in payload or claimed.intersection(paths):
            raise MeiError(f"{label}.path: 路径缺失或重复领取 {path}")
        claimed.update(paths)
        key = item.get("name") or item.get("export")
        check_format(fmt, directory, key, label)
        if fmt in _DISTRIBUTION:
            if fmt in distribution:
                raise MeiError(f"{label}: 发行版输入必须是唯一无键文件")
            if preview:
                distribution[fmt] = b""
                continue
            raw = payload[path][0]
            doc = read_document(fmt, raw)
            if doc["id"] != meta["id"]:
                raise MeiError(f"{label}: 发行版 ID 与组合包不符")
            if fmt == "distribution-lock":
                names = [pin["id"] for pin in doc["members"]]
                check_order(names, "distribution-lock.members")
                if meta["id"] in names:
                    raise MeiError("组合包不得锁定自身")
            distribution[fmt] = raw
            continue
        if fmt == "ghrah-service":
            if preview:
                continue
            service = parse_service(payload[path][0], Path(path))
            if service["schema"] != 2 or service["id"] in services:
                raise MeiError(f"{label}: 服务版本不符或同包定义 ID 重复")
            services[service["id"]] = service
            continue
        if fmt == "executable" and payload[path][1] != 0o755:
            raise MeiError(f"{label}: 缺少执行位")
        if key:
            if key in local:
                raise MeiError(f"{label}: 包内键重复 {key}")
            kind = {"wheel": "package", "executable": "executable"}.get(fmt, "assets")
            local[key] = {"kind": kind, "format": fmt}
            if "export" in item:
                exports[key] = (item, sorted(paths))
    for definition, service in services.items():
        check_service_artifacts(service, local, f"{meta['id']}.{definition}")
    if distribution and distribution.keys() != _DISTRIBUTION:
        raise MeiError("发行版输入和锁必须成对交付")
    return services, exports, distribution


def validate_control(control: dict[str, bytes]) -> tuple[dict, list]:
    """核对与载荷内容无关的全部控制信息。"""
    if not {"package.json", "files.json"} <= control.keys():
        raise MeiError("控制区缺少 package.json 或 files.json")
    for name in ("package.json", "files.json"):
        if control[name].endswith((b"\r", b"\n")):
            raise MeiError(f"{name}: 控制 JSON 不允许末尾换行")
    meta = read_document("package", control["package.json"])
    if digest(control["files.json"]) != meta["files_sha256"]:
        raise MeiError("package.files_sha256: 文件表摘要不符")
    table = read_document("files", control["files.json"])
    if len(table) + len(control) > 16384 or (
        sum(map(len, control.values())) + sum(item["size"] for item in table) > 1 << 30
    ):
        raise MeiError("控制区和载荷总预算超限")
    check_relations(meta)
    _check_hooks(meta, control)
    _check_files(table, None)
    declared = {item["path"]: (b"", item["mode"]) for item in table}
    if any(h["path"] in declared for h in meta["hooks"].values()):
        raise MeiError("维护脚本路径与载荷重复")
    if not table and (not meta["requires"] or meta["hooks"] or meta["artifacts"]):
        raise MeiError("空载荷仅允许无脚本、无制品的依赖元包")
    check_catalog(meta, declared, preview=True)
    return meta, table


def validate_contents(control: dict[str, bytes], payload: Payload) -> tuple[dict, dict, dict, dict]:
    """在封装前和完整解码后，用同一套规则检查控制区与载荷。"""
    meta, table = validate_control(control)
    _check_files(table, payload)
    return meta, *check_catalog(meta, payload)


def project_entry(meta: dict, sha256: str, size: int, *, yanked: bool) -> dict:
    """从完整验包结果构造索引行，按契约顺序输出关系。"""
    row = identity_fields(meta)
    row.update(sha256=sha256, size=size, summary=meta["summary"], license=meta["license"])
    for field in ("requires", "conflicts"):
        row[field] = [
            {k: rule[k] for k in ("id", "version", "revision", "development_revision") if k in rule}
            for rule in meta[field]
        ]
    return {**row, "yanked": yanked}


class PackageRecord:
    """保存从同一份归档得到的记录和文件。只对外提供声明过的资源。"""

    def __init__(self, archive: bytes, decode: Decoder | None = None):
        if len(archive) > 1056 << 20 or not archive.startswith(b"!<arch>\n"):
            raise MeiError("需要大小合规的 ar 归档")
        if decode is None:
            from mei.binary_archive import decode_archive

            decode = decode_archive
        control, payload = decode(archive)
        meta, self._services, self._exports, self._distribution = validate_contents(
            control, payload
        )
        self._files = read_document("files", control["files.json"])
        self._meta = meta
        self._payload = dict(payload)
        self._sha256 = digest(archive)
        self._size = len(archive)

    def materialize(self, directory: Path) -> None:
        """在新目录还原经核验的归档文件，不复制安装根的可变状态。"""
        directory.mkdir()
        for name, (raw, mode) in self._payload.items():
            path = directory / name
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("xb") as stream:
                stream.write(raw)
            path.chmod(mode)

    def files(self) -> list[dict]:
        """返回归档内已核验的相对路径、摘要、长度和模式。"""
        return deepcopy(self._files)

    def metadata(self) -> dict:
        """返回独立的包记录副本。"""
        return deepcopy(self._meta)

    def distribution(self) -> tuple[bytes, bytes]:
        """按用途返回同一组合包内已验的锁和装配输入。"""
        if not self._distribution:
            raise MeiError(f"{self._meta['id']}: 未交付发行版")
        return self._distribution["distribution-lock"], self._distribution["distribution-inputs"]

    def pin(self) -> dict:
        """返回精确身份和归档摘要。"""
        return {**identity_fields(self._meta), "sha256": self._sha256}

    def index_entry(self, *, yanked: bool) -> dict:
        """仅投影可查询字段。归档位置由摘要确定。"""
        return project_entry(self._meta, self._sha256, self._size, yanked=yanked)

    def definition(self, key: str) -> dict:
        """按定义 ID 取得已校验的同包服务。"""
        if key not in self._services:
            raise MeiError(f"{self._meta['id']}: 未知服务定义 {key}")
        return deepcopy(self._services[key])

    def resource(self, key: str, format_name: str) -> dict[str, bytes]:
        """读取公开资源，目录返回相对成员，单文件返回自身文件名。"""
        if key not in self._exports:
            raise MeiError(f"{self._meta['id']}: 未公开资源 {key}")
        rule, paths = self._exports[key]
        if rule["format"] != format_name:
            raise MeiError(f"{key}: 需要格式 {format_name}")
        prefix = rule["path"]
        return {
            p.removeprefix(prefix) if prefix.endswith("/") else Path(p).name: self._payload[p][0]
            for p in paths
        }
