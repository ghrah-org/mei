# SPDX-License-Identifier: Apache-2.0
"""在已核对身份的候选集合上求解。发布、预览和精确重放共用关系判断。"""

from collections import defaultdict
from collections.abc import Iterable
from graphlib import CycleError, TopologicalSorter

from mei.entity.revision import revision_text
from mei.entity.selection import matches, preference, release
from mei.errors import MeiError
from mei.native_artifact import incompatibility


def _violation(owner, selected, *, complete=False):
    for field in ("requires", "conflicts"):
        conflict = field == "conflicts"
        for rule in owner[field]:
            other = selected.get(rule["id"])
            if other is None:
                if complete and not conflict:
                    return f"{owner['id']}.requires → 缺少依赖 {rule['id']}"
            elif matches(rule, other, conflict=conflict) == conflict:
                floor = f" 修订 ≥ {revision_text(rule)}" if "revision" in rule else ""
                return f"{owner['id']}.{field} → {other['id']} {rule['version']}{floor}"
    return None


def check_selection(selected: dict[str, dict], target: str) -> None:
    """校验最终集合，精确重放和安装快照均不得补选其他候选。"""
    graph = TopologicalSorter()
    for key, row in selected.items():
        if problem := incompatibility(row["target"], target):
            raise MeiError(f"{key} 目标 {problem}")
        graph.add(key, *(r["id"] for r in row["requires"]))
        if why := _violation(row, selected, complete=True):
            raise MeiError(why)
    try:
        graph.prepare()
    except CycleError as exc:
        raise MeiError("包依赖成环 " + " → ".join(exc.args[1])) from exc


class Candidates:
    """按名分组。选择顺序独立于软件源顺序，遇到深层约束时回退上层选择。"""

    def __init__(self, rows: Iterable[dict]):
        self.groups = defaultdict(list)
        for row in rows:
            self.groups[row["id"]].append(row)

    def solve(
        self,
        roots: set[str],
        target: str,
        *,
        installed=None,
        updates=(),
        pin=None,
        removed=(),
        pins=None,
    ) -> tuple[dict, list]:
        installed = installed or {}
        pins = dict(pins or {})
        if pin and pins.setdefault(pin["id"], pin["sha256"]) != pin["sha256"]:
            raise MeiError("同一包不能固定两个不同摘要")
        roots = roots | pins.keys()
        excluded = {}
        failures = []
        selected = {}

        def reject(chain, reason, row=None):
            digest = row["sha256"] if row else None
            if len(excluded) < 512:
                excluded[chain, digest, reason] = dict(
                    chain=list(chain), sha256=digest, reason=reason
                )
            if len(failures) < 12:
                failures.append(" → ".join(chain) + "，" + reason)

        def choices(chain):
            key = chain[-1]
            old = installed.get(key)
            prior = old and old["sha256"]
            options = {row["sha256"]: row for row in self.groups.get(key, ())}
            if old:
                options[prior] = old
            if key in removed:
                reject(chain, "该依赖已请求移除")
                return
            if not options:
                reject(chain, "缺少依赖或候选")
                return

            def rank(row):
                return (
                    key not in updates and row["sha256"] == prior,
                    preference(row, prior, row["sha256"]),
                )

            viable = []
            for row in sorted(options.values(), key=rank, reverse=True):
                why = incompatibility(row["target"], target)
                if key in pins and row["sha256"] != pins[key]:
                    reject(chain, "与指定提供方的归档摘要不符", row)
                    continue
                if row["yanked"] and row["sha256"] != prior:
                    why = "已撤回"
                elif old and row["sha256"] != prior and release(row) <= release(old):
                    why = "禁止降级或同级替换"
                if not why:
                    why = _violation(row, selected)
                if not why:
                    for other in selected.values():
                        if why := _violation(other, {key: row}):
                            break
                if why:
                    reject(chain, why, row)
                else:
                    viable.append(row)
            yield from viable

        ordered = sorted(roots, key=lambda name: (name not in updates, name))

        def pending():
            for key in ordered:
                if key not in selected:
                    return (key,)
            for path, _ in stack:
                for rule in selected[path[-1]]["requires"]:
                    if rule["id"] not in selected:
                        return (*path, rule["id"])
            return None

        # 显式栈避免依赖链耗尽 Python 递归栈。每层只保留当前包的备选项。
        stack = []
        for _ in range(65_536):
            chain = pending()
            if chain:
                stack.append((chain, choices(chain)))
            else:
                try:
                    check_selection(selected, target)
                    return selected, list(excluded.values())
                except MeiError as exc:
                    reject(stack[-1][0], str(exc))
            while stack:
                chain, options = stack[-1]
                key = chain[-1]
                selected.pop(key, None)
                if (row := next(options, None)) is not None:
                    selected[key] = row
                    break
                stack.pop()
            else:
                raise ResolutionError(failures, list(excluded.values()))
        raise MeiError("候选组合超过求解预算")


class ResolutionError(MeiError):
    def __init__(self, failures, excluded):
        super().__init__("找不到兼容组合，" + "；".join(failures))
        self.excluded = excluded


def check_closure(rows: list[dict]) -> None:
    """逐个固定仍在发布的坐标，禁止用同名的其他版本替它通过检查。"""
    catalog = Candidates(rows)
    for row in rows:
        if not row["yanked"]:
            catalog.solve({row["id"]}, row["target"], pin=row)
