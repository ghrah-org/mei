# SPDX-License-Identifier: Apache-2.0
"""从精确的模板成员和提供记录出发，联合求解实际组件包。只返回解释性预览。"""

from collections import defaultdict
from collections.abc import Iterable
from contextlib import ExitStack
from itertools import product
from math import prod
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from mei import package_store
from mei.application.package_plan import _closure, package_plan
from mei.entity.resolution import Candidates, ResolutionError
from mei.entity.revision import identity_fields
from mei.errors import MeiError
from mei.index import Index
from mei.package_snapshot import check_installed
from mei.sources import PackageSources

type Name = Annotated[str, Field(min_length=1, max_length=256, pattern=r"^\S+$")]
type Digest = Annotated[str, Field(pattern="^[0-9a-f]{64}$")]
type Kind = Literal["operation", "skill", "mcp"]
type AbilityType = Literal["kernel", "external"]


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class _Requirement(_Record):
    namespace: Name
    name: Name
    version: Name
    member: Name
    type: Kind
    ability_type: AbilityType

    @property
    def key(self):
        name = self.namespace if self.name == self.namespace else f"{self.namespace}.{self.name}"
        if not self.member.startswith(name + "."):
            raise MeiError(f"成员不属于所需能力 {name}")
        return name, self.version


class _Template(_Record):
    id: Name
    revision: int = Field(gt=0)
    members: list[_Requirement]


class _Member(_Record):
    member: Name
    kind: Kind
    ability_type: AbilityType


class _Ability(_Record):
    ability: Name
    version: Name

    @property
    def key(self):
        return (self.ability, self.version)


class _Binding(_Ability):
    provider: Name
    package_sha256: Digest
    digest: Digest


class _Provider(_Binding):
    members: list[_Member]
    source: Literal["builtin", "host"]


class _Request(_Record):
    agents: list[_Template] = []
    abilities: list[_Requirement | _Ability] = []
    packages: list[Name] = []
    providers: list[_Provider] = []
    bindings: list[_Binding] = []


def _requirements(request):
    wanted = defaultdict(list)
    seen = set()
    for agent in request.agents:
        if agent.id in seen:
            raise MeiError(f"模板重复或修订不一致 {agent.id}")
        seen.add(agent.id)
        for item in agent.members:
            wanted[item.key].append((item, {"agent": agent.id, "revision": agent.revision}))
    for item in request.abilities:
        wanted[item.key].append((item, {"direct": True}))
    versions = {}
    for ability, version in wanted:
        if versions.setdefault(ability, version) != version:
            raise MeiError(f"{ability} 需要多个版本，尚未确认宿主支持并存")
    return wanted


def _groups(request, rows, wanted):
    locks = {b.key: b for b in request.bindings}
    if len(locks) != len(request.bindings) or not locks.keys() <= wanted.keys():
        raise MeiError("存在重复或无对应请求的提供方绑定")
    offers = defaultdict(list)
    seen = set()
    for p in request.providers:
        key = (p.key, p.provider, p.package_sha256)
        if key in seen or len({m.member for m in p.members}) != len(p.members):
            raise MeiError(f"提供记录或成员重复 {p.ability} {p.version} {p.provider}")
        seen.add(key)
        offers[p.key].append(p)
    for key, requirements in sorted(wanted.items()):
        required = {
            _Member(member=item.member, kind=item.type, ability_type=item.ability_type)
            for item, _ in requirements
            if isinstance(item, _Requirement)
        }
        valid = []
        rejected = []
        for p in offers[key]:
            row = rows.get(p.package_sha256)
            if key in locks and not _matches(p, locks[key]):
                reason = "与锁定实现不符"
            elif not row or row["id"] != p.provider:
                reason = "归档缺失或摘要与提供包不符"
            elif row["yanked"]:
                reason = "提供包已撤回"
            elif not p.members or any(
                not m.member.startswith(p.ability + ".")
                or m.ability_type != ("kernel" if p.source == "builtin" else "external")
                for m in p.members
            ):
                reason = "成员命名或来源种类不符"
            elif not required.issubset(p.members):
                reason = "单份定义未覆盖全部成员和种类"
            else:
                valid.append(p)
                continue
            rejected.append(f"{p.provider} {reason}")
        if not valid:
            why = "，".join(rejected[:8]) or "无该精确版本的提供记录"
            raise MeiError(f"{key[0]}@{key[1]} 无可用提供方，{why}")
        yield sorted(valid, key=lambda p: (p.provider, p.package_sha256))


def _matches(provider, binding):
    return (provider.provider, provider.package_sha256, provider.digest) == (
        binding.provider,
        binding.package_sha256,
        binding.digest,
    )


def _resolve(request, rows, target, installed, solve):
    try:
        req = _Request.model_validate(request)
    except ValidationError as exc:
        raise MeiError(f"解析请求字段无效 {exc.errors()[0]['loc']}") from None
    check_installed(rows.values(), installed)
    wanted = _requirements(req)
    if not (req.packages or req.abilities or req.agents):
        raise MeiError("至少需要一个模板、能力或系统包")
    groups = list(_groups(req, rows, wanted))
    if prod(map(len, groups)) > 256:
        raise MeiError("提供方组合超过 256 种，请先明确绑定")
    choices, failures = [], []
    for selection in product(*groups):
        pins = {}
        for p in selection:
            if pins.setdefault(p.provider, p.package_sha256) != p.package_sha256:
                failures.append(f"{p.provider} 需要两个不同的包修订")
                break
        else:
            roots = sorted(set(req.packages) | pins.keys())
            try:
                selected = solve(roots, pins)
            except ResolutionError as exc:
                failures.append(str(exc))
                continue
            paths = []
            for p in selection:
                path = p.model_dump(exclude={"members"})
                path["required_by"] = [
                    {**origin, **item.model_dump()} for item, origin in wanted[p.key]
                ]
                paths.append(path)
            packages = []
            for key, row in sorted(selected.items()):
                prior = installed.get(key)
                mode = (
                    "add"
                    if not prior
                    else ("reuse" if prior["sha256"] == row["sha256"] else "replace")
                )
                packages.append(
                    {
                        **identity_fields(row),
                        "sha256": row["sha256"],
                        "change": mode,
                        "requires": sorted(rule["id"] for rule in row["requires"]),
                    }
                )
            choices.append(
                {
                    "providers": paths,
                    "packages": packages,
                    "related": sorted(_closure(selected, roots)),
                }
            )
    if not choices:
        raise MeiError("无兼容的提供包组合，" + "；".join(failures[:6]))
    reused = [
        choice
        for choice in choices
        if all(
            installed.get(p["provider"], {}).get("sha256") == p["package_sha256"]
            for p in choice["providers"]
        )
    ]
    preferred = reused or choices
    return {
        "target": target,
        "applied": False,
        "agents": [a.model_dump(exclude={"members"}) for a in req.agents],
        "direct_packages": sorted(set(req.packages)),
        "selected": preferred[0] if len(preferred) == 1 else None,
        "alternatives": choices if len(choices) > 1 else [],
        "excluded": failures[:12],
    }


def preview(rows: Iterable[dict], target: str, request: dict, *, installed=None) -> dict:
    """对经过核对的索引记录求依赖闭包，不读取归档，不证明登记或执行授权。"""
    installed = installed or {}
    table = {r["sha256"]: r for r in rows}
    catalog = Candidates(table.values())

    def solve(roots, pins):
        selected, _ = catalog.solve(
            set(roots) | installed.keys(), target, installed=installed, pins=pins
        )
        return selected

    return _resolve(request, table, target, installed, solve)


def preview_index(index: Index, target: str, request: dict, *, root: Path | None = None) -> dict:
    """按同一个安装快照复核实际归档、深层依赖和发行组合锁。"""
    return _resolve_index(index, target, request, root, None)


def plan_installation(
    index: Index, target: str, request: dict, *, root: Path, root_id: str
) -> dict:
    """受信调用者核验提供方后，在同一基线上取得可重放的精确包计划。无写入或授权。"""
    if not root_id:
        raise MeiError("安装计划需要明确的安装根身份")
    return _resolve_index(index, target, request, root, root_id)


def _resolve_index(index, target, request, root, root_id):
    source = PackageSources([index])
    with ExitStack() as stack:
        snapshot = None
        if root is not None:
            current = package_store.preview_snapshot(root)
            if current:
                snapshot = stack.enter_context(current)
            elif root_id is None:
                raise MeiError("指定的安装根没有生效代")
        installed = snapshot.entries() if snapshot else {}

        def plan_for(roots, pins):
            return package_plan(
                "add",
                roots,
                source,
                snapshot=snapshot,
                root_id=root_id,
                target=target,
                installation_root=root,
                provider_pins=pins,
            )

        def solve(roots, pins):
            report = plan_for(roots, pins)
            if not report["compatible"]:
                raise ResolutionError(report["diagnostics"], report["excluded"])
            return {
                r["id"]: source.by_hash.get(r["sha256"]) or installed[r["id"]]
                for r in report["selected"]
            }

        result = _resolve(request, source.by_hash, target, installed, solve)
        if root_id is not None:
            choice = result["selected"]
            if choice is None:
                raise MeiError("存在多个可行提供方，请先明确选择")
            pins = {p["provider"]: p["package_sha256"] for p in choice["providers"]}
            roots = sorted(set(result["direct_packages"]) | pins.keys())
            if not roots:
                raise MeiError("没有要安装的实际包")
            report = plan_for(roots, pins)
            if not report["compatible"] or {p["id"]: p["sha256"] for p in report["selected"]} != {
                p["id"]: p["sha256"] for p in choice["packages"]
            }:
                raise MeiError("解析结果与安装计划不一致")
            result["installation"] = {
                "requests": roots,
                "plan": report["plan"],
                "changes": report["changes"],
            }
        result["index_sha256"] = index.digest
        if snapshot:
            name, rev, _ = snapshot.identity()
            result["installed"] = {"root": name, "revision": rev}
        return result
