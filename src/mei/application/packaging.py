# SPDX-License-Identifier: Apache-2.0
"""打包工程用例。静态计划只读，暂存与安装、写归档相互独立。"""

import json
import os
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

from mei.archive_writer import write_batch
from mei.build import sha256_file
from mei.entity.revision import check_development_revision
from mei.entity.selection import matches
from mei.errors import BuildError, MeiError
from mei.package_allocation import allocate_files, project_package
from mei.recipe import Recipe
from mei.recipe_actions import execute_actions, native_platform
from mei.recipe_inputs import lock_inputs
from mei.staging import collect_files, stage_files


def plan_recipe(recipe: Recipe) -> dict:
    """列出当前目标的选择和待软件源确认的依赖，不运行任何动作。"""
    packages = {}
    pending = []
    for name, pkg in recipe.packages.items():
        packages[name] = {
            "version": pkg["version"],
            "revision": pkg["revision"],
            "files": pkg["files"],
            "requires": pkg["requires"],
            "conflicts": pkg["conflicts"],
        }
        if "development_revision" in pkg:
            packages[name]["development_revision"] = pkg["development_revision"]
        for rule in pkg["requires"]:
            candidate = recipe.packages.get(rule["id"])
            if not candidate or not matches(rule, candidate, conflict=False):
                pending.append({"package": name, "requires": rule})
    return {
        "target": recipe.target,
        "tools": recipe.tools,
        "actions": list(recipe.actions),
        "packages": packages,
        "pending_requires": pending,
    }


def _destination(out: Path) -> None:
    if (
        out.is_symlink()
        or out.is_junction()
        or (out.exists() and (not out.is_dir() or any(out.iterdir())))
    ):
        raise BuildError(f"输出须为新目录或空目录 {out}")


def _publish(tree: Path, out: Path) -> None:
    _destination(out)
    if os.name == "nt" and out.exists():
        # Windows 不能直接替换空目录。仅在完整校验后移交，中途失败时还原。
        moved = []
        try:
            for child in sorted(tree.iterdir()):
                child.rename(out / child.name)
                moved.append(child)
        except OSError:
            for child in reversed(moved):
                (out / child.name).rename(child)
            raise
    else:
        tree.rename(out)


def stage_static(recipe: Recipe, out: Path, *, prebuilt: bool = False) -> dict:
    """用明确提供的本地文件暂存和分包，不执行原生动作或维护脚本。"""
    out = out.expanduser().absolute()
    try:
        if recipe.actions and not prebuilt:
            raise BuildError("配方含构建动作，使用已备产物须显式指定 --prebuilt")
        _destination(out)
        inputs = collect_files(recipe)
        out.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix=".mei-stage-", dir=out.parent) as temp:
            tree = Path(temp) / "result"
            result = _project(recipe, inputs, tree, out)
            result["skipped_actions"] = list(recipe.actions)
            _publish(tree, out)
        return result
    except (MeiError, OSError) as exc:
        raise BuildError(f"{recipe.path} ({recipe.target}): {exc}") from exc


def _project(recipe: Recipe, inputs: dict, tree: Path, out: Path) -> dict:
    tree.mkdir()
    table = stage_files(inputs, tree / "stage")
    allocation = allocate_files(recipe, table)
    packages = {
        name: project_package(recipe, name, output, tree / "stage", tree / "packages" / name)
        for name, output in allocation.items()
    }
    return {
        "target": recipe.target,
        "output": str(out),
        "packages": packages,
        "pending_requires": plan_recipe(recipe)["pending_requires"],
    }


def build_recipe(
    recipe: Recipe,
    out: Path,
    *,
    development: bool = False,
    development_revision: int | None = None,
    lxc_exec: Path | None = None,
    wxc_exec: Path | None = None,
    bubblewrap: bool = False,
) -> dict:
    """从离线来源构建并一次交付候选包和外部回执。"""
    out = out.expanduser().absolute()
    try:
        if development_revision is not None:
            if not development:
                raise BuildError("--development-revision 需要同时指定 --development")
            check_development_revision(development_revision)
            # 同一份配方可以多次使用，来源摘要仍绑定磁盘原文。
            recipe = replace(
                recipe,
                packages={
                    name: {**pkg, "development_revision": development_revision}
                    for name, pkg in recipe.packages.items()
                },
            )
        if sum((lxc_exec is not None, wxc_exec is not None, bubblewrap)) > 1:
            raise BuildError("--lxc-exec、--wxc-exec 和 --bubblewrap 互斥")
        _destination(out)
        host = native_platform(recipe.target)
        out.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix=".mei-build-", dir=out.parent) as temp:
            base = Path(temp)
            locked, sources = lock_inputs(recipe, base, development=development)
            tools, actions, executor = execute_actions(
                locked, base, host=host, lxc_exec=lxc_exec, wxc_exec=wxc_exec, bubblewrap=bubblewrap
            )
            inputs = collect_files(locked, work=base / "work")
            tree = base / "result"
            result = _project(locked, inputs, tree, out)
            batch = write_batch(tree / "packages", tree / "archives")
            result.update(batch)
            receipt = {
                **batch,
                "schema": 1,
                "kind": "recipe-build",
                "target": recipe.target,
                "host": host,
                "source_mode": "development" if development else "commit",
                "offline": True,
                "recipe": recipe.path.name,
                "sources": sources,
                "tools": tools,
                "actions": actions,
                "packages": {
                    name: sha256_file(tree / "packages" / name / "control/package.json")
                    for name in recipe.packages
                },
            }
            if development_revision is not None:
                receipt["development_revision"] = development_revision
            if executor is not None:
                receipt["executor"] = executor
            (tree / "build.json").write_text(
                json.dumps(receipt, sort_keys=True, indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
            result["build"] = {
                "source_mode": receipt["source_mode"],
                "actions": list(recipe.actions),
                "receipt_sha256": sha256_file(tree / "build.json"),
            }
            if development_revision is not None:
                result["build"]["development_revision"] = development_revision
            _publish(tree, out)
            return result
    except (OSError, MeiError) as exc:
        raise BuildError(f"{recipe.path} ({recipe.target}): {exc}") from exc


def pack_recipe(root: Path, out: Path) -> dict:
    """封装已有候选目录，无需原工程，不复用其来源证明。"""
    root = root.expanduser().absolute()
    out = out.expanduser().absolute()
    _destination(out)
    if out.resolve().is_relative_to(root.resolve()):
        raise BuildError("归档目录必须位于分包目录之外")
    out.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".mei-pack-", dir=out.parent) as temp:
        tree = Path(temp) / "result"
        batch = write_batch(root / "packages", tree)
        (tree / "archives.json").write_text(
            json.dumps(batch, sort_keys=True, indent=2) + "\n", encoding="utf-8"
        )
        _publish(tree, out)
        return {**batch, "output": str(out)}
