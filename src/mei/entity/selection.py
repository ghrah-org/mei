# SPDX-License-Identifier: Apache-2.0
"""从已核验的包记录计算版本顺序、组合约束和 Python 依赖，不读安装库或执行脚本。"""

import operator
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

from packaging.markers import UndefinedComparison, UndefinedEnvironmentName
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

from mei.entity.revision import identity_fields, revision_key, revision_text
from mei.errors import MeiError
from mei.native_artifact import incompatibility
from mei.package_metadata import version_terms

_COMPARE = {
    "=": operator.eq,
    ">": operator.gt,
    ">=": operator.ge,
    "<": operator.lt,
    "<=": operator.le,
}


def semver(version: str) -> tuple:
    """输入已由组件 Schema 验证。忽略构建元数据，数字按长度和字面值比较。"""
    core, _, pre = version.partition("+")[0].partition("-")
    numbers = tuple((len(part), part) for part in core.split("."))
    identifiers = tuple(
        (0, len(part), part) if part.isdigit() else (1, 0, part) for part in pre.split(".") if part
    )
    return numbers, not pre, identifiers


def matches(relation: dict, selected: dict, *, conflict: bool) -> bool:
    """核对依赖或冲突区间、预发布版本及最低修订。"""
    value = semver(selected["version"])
    terms = version_terms(relation["version"], relation["id"])
    if "development_revision" in relation and "revision" not in relation:
        raise MeiError(f"{relation['id']} 指定开发修订时必须同时指定 revision")
    if "revision" in relation and (len(terms) != 1 or terms[0][0] != "="):
        raise MeiError(f"{relation['id']} 仅精确版本可指定最低修订")
    allow_pre = conflict or value[1]
    for op, version in terms:
        bound = semver(version)
        if not _COMPARE[op](value, bound):
            return False
        if not bound[1] and value[0] == bound[0]:
            allow_pre = True
    return allow_pre and (
        "revision" not in relation or revision_key(selected) >= revision_key(relation)
    )


def release(meta: dict) -> tuple:
    return semver(meta["version"]), *revision_key(meta)


def preference(meta: dict, installed: str | None, digest: str) -> tuple:
    """同版本同修订优先保留安装选择，首装再考虑已匹配的专用目标。"""
    return release(meta), digest == installed, meta["target"].count("-") == 2


@dataclass(frozen=True)
class Package:
    """已核验的包及其用于选择的摘要和接口。"""

    meta: dict
    sha256: str
    services: list[str]
    wheels: dict
    path: Path | None = None
    selection: dict = field(default_factory=dict)
    interface: str = ""

    def summary(self) -> dict:
        """返回变更前后可公开的包信息。"""
        return {
            **identity_fields(self.meta),
            "sha256": self.sha256,
            "services": self.services,
            "hooks": sorted(self.meta["hooks"]),
        }

    def order(self) -> tuple:
        """按 SemVer 优先级和修订号排序。"""
        return release(self.meta)

    def label(self) -> str:
        """返回供诊断使用的身份。"""
        return f"{self.meta['id']} {self.meta['version']} 修订 {revision_text(self.meta)}"


def propose(
    action: str, before: dict[str, Package], requests: Sequence[str], candidates: dict
) -> dict[str, Package]:
    """在基线副本上应用候选，拒绝隐式替换和降级。"""
    after = before.copy()
    if action == "remove":
        for key in sorted(set(requests)):
            if key not in before:
                raise MeiError(f"无法移除 {key}，当前组合中没有该组件")
            del after[key]
        return after
    if action not in {"add", "update"}:
        raise MeiError(f"未知包操作 {action}")
    for key, package in candidates.items():
        prior = before.get(key)
        if prior is None:
            if action == "update":
                raise MeiError(f"无法更新 {key}，当前组合中没有该组件，请使用 add")
        elif prior.sha256 == package.sha256:
            continue
        elif package.order() == prior.order():
            raise MeiError(f"{prior.label()} 与 {package.label()} 版本优先级和修订相同但摘要不同")
        elif action == "add":
            raise MeiError(f"{prior.label()} 已存在，请使用 update")
        elif prior.selection and not package.selection:
            raise MeiError(f"{prior.label()} 不能直接替换为普通包，否则会丢失组合约束")
        elif package.order() < prior.order():
            raise MeiError(f"不支持降级 {prior.label()} → {package.label()}")
        after[key] = package
    return after


def _check_selection(profile: Package, selected: dict[str, Package]) -> list[str]:
    errors = []
    for name, rule in profile.selection.items():
        member = selected.get(name)
        if member is None or member.sha256 == rule["sha256"]:
            continue
        if "interface_sha256" not in rule:
            errors.append(f"{profile.label()} 固定了 {name} 的归档摘要，不能单独替换")
        elif member.order() <= release(rule):
            errors.append(f"{name} 替代归档必须高于 {profile.label()} 的基线版本与修订")
        elif member.interface != rule["interface_sha256"]:
            errors.append(
                f"{name} 的交付接口与 {profile.label()} 不兼容，请检查服务定义、制品布局和依赖"
            )
    return errors


def check_relations(selected: dict[str, Package], target: str) -> list[str]:
    """核对完整组合的目标、固定成员、依赖与冲突。"""
    errors = []
    for key in sorted(selected):
        package = selected[key]
        errors.extend(_check_selection(package, selected))
        if reason := incompatibility(package.meta["target"], target):
            errors.append(f"{package.label()} 的目标与本机不兼容，{reason}")
        for relation_type in ("requires", "conflicts"):
            conflict = relation_type == "conflicts"
            for relation in package.meta[relation_type]:
                other = selected.get(relation["id"])
                wanted = "{id} {version}".format_map(relation)
                if "revision" in relation:
                    wanted += f" 修订 ≥ {revision_text(relation)}"
                if other is None:
                    if not conflict:
                        errors.append(f"{package.label()} 缺少依赖 {wanted}")
                    continue
                matched = matches(relation, other.meta, conflict=conflict)
                if conflict and matched:
                    errors.append(f"{package.label()} 声明冲突 {wanted}，已选 {other.label()}")
                if not conflict and not matched:
                    errors.append(f"{package.label()} 要求 {wanted}，已选 {other.label()}")
    return errors


def check_wheels(before: dict[str, Package], selected: dict[str, Package]) -> tuple[list, list]:
    """按当前共享 Python 环境核对组合内的 wheel，外部依赖留给发行版锁定。"""
    prior = {wheel["name"] for pkg in before.values() for wheel in pkg.wheels.values()}
    providers = {}
    errors = []
    pending = set()
    for key in sorted(selected):
        for wheel in selected[key].wheels.values():
            name = wheel["name"]
            if name in providers:
                errors.append(f"Python 包 {name} 由 {providers[name][0]} 和 {key} 重复提供")
            else:
                providers[name] = key, wheel["version"]
    for key in sorted(selected):
        for wheel in selected[key].wheels.values():
            for raw in wheel["requires_dist"]:
                try:
                    req = Requirement(raw)
                    if req.marker and not req.marker.evaluate():
                        continue
                except (ValueError, UndefinedComparison, UndefinedEnvironmentName) as exc:
                    errors.append(f"{key} 的 Requires-Dist 无效 {raw!r}，{exc}")
                    continue
                name = canonicalize_name(req.name)
                if name in providers:
                    provider, version = providers[name]
                    if not req.specifier.contains(version, prereleases=True):
                        errors.append(
                            f"{key} 要求 Python 包 {req}，{provider} 提供 {name} {version}"
                        )
                    if req.url or req.extras:
                        pending.add(f"{key} → {req}")
                elif name in prior:
                    errors.append(f"{key} 仍依赖已移除的 Python 包 {req}")
                else:
                    pending.add(f"{key} → {req}")
    return errors, sorted(pending)
