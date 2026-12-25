# SPDX-License-Identifier: Apache-2.0
"""将已安装的包选择绑定到发行版的服务、资源和启动图。"""

from pathlib import Path

from mei.distribution import Distribution
from mei.errors import MeiError
from mei.manifest import _validate
from mei.package_allocation import encode_record
from mei.package_contract import read_document
from mei.package_snapshot import InstalledSnapshot


def distribution_documents(
    snapshot: InstalledSnapshot, profile: str, layout: dict
) -> tuple[bytes, bytes]:
    """只锁声明的成员，排除组合包和安装根内无关的直接请求。"""
    if (
        layout.get("kind") != "package-distribution"
        or type(layout.get("schema")) is not int
        or layout["schema"] != 1
        or layout.get("id") != profile
        or "components" in layout
    ):
        raise MeiError("需要匹配的 package-distribution/1 声明")
    names = layout.get("members")
    pins = snapshot.pins()
    if (
        not isinstance(names, list)
        or not all(isinstance(n, str) for n in names)
        or profile in names
        or not set(names) <= pins.keys()
    ):
        raise MeiError("发行版包含自身或缺少已安装成员")
    lock = {
        "kind": "distribution-lock",
        "schema": 1,
        "id": profile,
        "members": [pins[name] for name in sorted(names)],
    }
    snapshot.check_members(lock["members"])
    services = {}
    for area in ("services", "templates"):
        for key, ref in layout.get(area, {}).items():
            if key in services:
                raise MeiError(f"服务实例与模板重复 {key}")
            services[key] = {k: ref[k] for k in ("package", "definition")}
    inputs = {
        "kind": "distribution-inputs",
        "schema": 1,
        "id": profile,
        "services": services,
        "resources": layout.get("resources", {}),
    }
    raw = encode_record(lock), encode_record(inputs)
    for doc, content in zip((lock, inputs), raw, strict=True):
        read_document(doc["kind"], content)
    return raw


def bind_distribution(
    data: dict, path: Path, directory: Path, catalog: dict
) -> tuple[Distribution, dict]:
    """把已核验的包内键和公开资源绑定到共享的启动图校验器。"""
    if "profile" in data:
        profile = data.pop("profile")
        if not isinstance(profile, dict) or set(profile) != {"summary", "license", "maintainers"}:
            raise MeiError("组合包须声明摘要、许可证和维护者")
    data.pop("members")
    resources = data.pop("resources", {})
    data.update(kind="distribution", schema=4, components=dict.fromkeys(catalog))
    uses = {}

    def source(item):
        if "component" in item:
            raise MeiError("包来源只能通过 package 指定")
        item["component"] = item.pop("package")

    def resource(item, usage):
        key = item.pop("resource")
        ref = resources[key]
        uses[usage] = key
        return {"component": ref["package"], "artifact": ref["export"]}

    source(data["system"]["kernel"])
    for area in ("services", "templates"):
        for item in data.get(area, {}).values():
            source(item)
    for instance, projections in data.get("projections", {}).items():
        for name, item in projections.items():
            if item["kind"] == "artifact":
                raise MeiError("投影只能使用公开资源")
            if item["kind"] == "resource":
                if set(item) != {"kind", "resource", "to"}:
                    raise MeiError(f"{name}: 资源投影字段无效")
                item.update(kind="artifact", **resource(item, f"projections.{instance}.{name}"))
    for publisher, item in data.get("integrations", {}).get("observer", {}).items():
        if "assets" in item:
            raise MeiError("发布只能使用公开资源")
        item["assets"] = resource(item, f"integrations.observer.{publisher}")
    if set(uses.values()) != resources.keys():
        raise MeiError("含未使用的公开资源")
    _validate(data, "distribution", path, version=4, bound=True)
    deliveries = {
        name: (directory / name, {"artifacts": entries}) for name, entries in catalog.items()
    }
    graph = Distribution(path, data, {}, deliveries)
    # 定义 ID 与普通制品名有各自的命名空间。
    for choice in graph.instances.values():
        choice["definition"] = "@" + choice["definition"]
    graph.check()
    return graph, uses
