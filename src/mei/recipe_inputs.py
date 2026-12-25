# SPDX-License-Identifier: Apache-2.0
"""离线固定打包来源。受控文件与配方分别记账，不使用 Git 检出过滤器。"""

import os
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path, PurePosixPath
from urllib.parse import unquote, urlsplit

from mei.build import sha256_file
from mei.component import check_delivery_spelling
from mei.component_build import SOURCE_EPOCH
from mei.errors import BuildError
from mei.inputs import input_digest
from mei.package_contract import check_path
from mei.recipe import Recipe
from mei.staging import _locate, _ordinary


def _git(repo: Path, *args: str, optional: bool = False) -> bytes:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_NO_LAZY_FETCH="1", GIT_NO_REPLACE_OBJECTS="1", GIT_ALLOW_PROTOCOL="file")
    if optional and not shutil.which("git"):
        return b""
    result = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, env=env, timeout=60
    )
    if result.returncode and not optional:
        raise BuildError(
            f"离线读取 Git 来源 {repo} 失败 {result.stderr.decode(errors='replace')[-500:]}"
        )
    return result.stdout if not result.returncode else b""


def _repository(root: Path, url: str) -> Path:
    parts = urlsplit(url)
    if parts.scheme == "file" and not parts.netloc and not parts.query and not parts.fragment:
        path = Path(unquote(parts.path))
    elif not parts.scheme:
        path = Path(url)
    else:
        raise BuildError("离线构建需要已备好的本地 Git 仓库或 file:// 地址")
    repo = (root / path).resolve(strict=True)
    if (
        not (repo / ".git").exists()
        and _git(repo, "rev-parse", "--is-bare-repository").strip() != b"true"
    ):
        raise BuildError(f"需要 Git 仓库根 {repo}")
    return repo


def _selected(name: str, include: list[str]) -> bool:
    return not include or any(name == p or name.startswith(p.rstrip("/") + "/") for p in include)


def _tree(repo: Path, commit: str, subdir: str) -> dict[str, tuple[int, str]]:
    ref = f"{commit}:{subdir}" if subdir != "." else commit
    files = {}
    for row in _git(repo, "ls-tree", "--full-tree", "-rz", ref).split(b"\0"):
        if row:
            info, name = row.split(b"\t", 1)
            mode, _, oid = info.decode().split()
            files[os.fsdecode(name)] = (int(mode, 8), oid)
    return files


def _local_files(path: Path, include: list[str], project: bool) -> set[str]:
    if _git(path, "rev-parse", "--is-inside-work-tree", optional=True).strip() == b"true":
        rows = _git(path, "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", ".")
        return {os.fsdecode(p) for p in rows.split(b"\0") if p}
    if not include and not project:
        raise BuildError("非 Git 开发来源必须用 include 明确选择输入")
    files = set()
    for item in include or ["."]:
        start = _locate(path, item)
        if not _ordinary(start):
            files.add(item)
            continue
        for base, dirs, names in start.walk():
            for d in dirs.copy():
                if d.casefold() == ".git":
                    dirs.remove(d)
                else:
                    _ordinary(base / d)
            files.update((base / f).relative_to(path).as_posix() for f in names)
    return files


def _snapshot(recipe: Recipe, tag: str, source: dict, dest: Path, development: bool) -> dict:
    local = source["kind"] == "local"
    root = recipe.root
    subdir = source.get("path", ".")
    include = source.get("include", [])
    is_recipe = tag == "recipe"
    if (
        not is_recipe
        and local
        and (subdir.split("/")[0].casefold() == "ghrah" or ".git" in subdir.casefold().split("/"))
    ):
        raise BuildError("普通来源不能指向配方或仓库内部")
    if local:
        path = _locate(root, subdir)
        if not _ordinary(path):
            raise BuildError(f"本地来源不是目录 {path}")
        repo = path
        commit = _git(repo, "rev-parse", "--verify", "HEAD", optional=development).decode().strip()
        prefix = (
            _git(repo, "rev-parse", "--show-prefix", optional=development)
            .decode()
            .strip()
            .rstrip("/")
        )
        tree_path = prefix or "."
    else:
        repo = _repository(root, source["url"])
        commit = source["commit"]
        tree_path = subdir
    if commit and _git(repo, "cat-file", "-t", commit).strip() != b"commit":
        raise BuildError(f"需要完整 Git 提交 {commit}")
    if (
        local
        and not development
        and tree_path != "."
        and not _git(repo, "cat-file", "-t", f"{commit}:{tree_path}", optional=True)
    ):
        raise BuildError(f"目录 {tree_path} 尚未进入提交，开发快照请指定 --development")
    tree = _tree(repo, commit, tree_path) if not (local and development) else {}
    names = _local_files(path, include, is_recipe) if local else set(tree)

    def visible(name: str) -> bool:
        parts = PurePosixPath(name).parts
        return _selected(name, include) and not (
            local and not is_recipe and subdir == "." and parts[0].casefold() == "ghrah"
        )

    if local:
        # 输出位于工程内部时，锁定过程中刚写入的输入不可再次成为来源。
        names = {n for n in names if not (path / n).is_relative_to(dest.parents[1])}
    names = {n for n in names if visible(n)}
    if local and development and commit:
        # Git 的缓存清单含工作树已删除、尚未暂存的文件。显式 include 仍须命中。
        deleted = _git(path, "ls-files", "-z", "--deleted", "--", ".")
        names.difference_update(os.fsdecode(p) for p in deleted.split(b"\0") if p)
    if local and not development:
        expected = {n for n in tree if visible(n)}
        if expected != names:
            raise BuildError(f"来源与提交的文件集合不符 {sorted(expected ^ names)[:4]}")
    for item in include:
        if not any(_selected(n, [item]) for n in names):
            raise BuildError(f"include 未命中 {item}")
    if not names:
        raise BuildError(f"来源没有受控文件 {tag}")
    dest.mkdir()
    files = {}
    spellings = {}
    for name in sorted(names):
        check_path(name)
        rel = PurePosixPath(name)
        if any(part.casefold() == ".git" for part in rel.parts):
            raise BuildError(f"禁止读取仓库内部 {name}")
        check_delivery_spelling(rel, spellings)
        target = dest / name
        target.parent.mkdir(parents=True, exist_ok=True)
        if local:
            src = _locate(path, name)
            if _ordinary(src):
                raise BuildError(f"需要普通文件 {src}")
            executable = bool(src.stat().st_mode & 0o111)
            shutil.copyfile(src, target)
        if not local or not development:
            mode, oid = tree[name]
            if mode not in (0o100644, 0o100755):
                raise BuildError(f"不能检出链接或子模块 {name}")
            raw = _git(repo, "cat-file", "blob", oid)
            if local:
                if target.read_bytes() != raw or executable != (mode == 0o100755):
                    raise BuildError(f"输入偏离提交 {commit} 的 {name}")
            else:
                target.write_bytes(raw)
                executable = mode == 0o100755
        target.chmod(0o555 if executable else 0o444)
        os.utime(target, (SOURCE_EPOCH, SOURCE_EPOCH))
        files[name] = {"sha256": sha256_file(target), "executable": executable}
    return {
        "kind": source["kind"],
        "commit": commit or None,
        "path": tree_path,
        "sha256": input_digest(files),
        "files": files,
    }


def lock_inputs(recipe: Recipe, base: Path, *, development: bool) -> tuple[Recipe, dict]:
    """固定选区，输出来源回执和用于暂存的工作视图。"""
    inputs = base / "inputs"
    work = base / "work"
    inputs.mkdir()
    work.mkdir()
    records = {}
    sources = {"recipe": {"kind": "local", "path": "ghrah"}, **recipe.sources}
    for tag, source in sources.items():
        try:
            records[tag] = _snapshot(recipe, tag, source, inputs / tag, development)
        except (OSError, BuildError, subprocess.SubprocessError) as exc:
            raise BuildError(f"来源 {tag} 锁定失败 {exc}") from exc
        if tag != "recipe":
            shutil.copytree(inputs / tag, work / tag)
            for name, info in records[tag]["files"].items():
                (work / tag / name).chmod(0o755 if info["executable"] else 0o644)
    frozen = inputs / "recipe" / recipe.path.name
    if records["recipe"]["files"].get(recipe.path.name, {}).get("sha256") != recipe.sha256:
        raise BuildError("锁定时配方已变化或未纳入来源")
    return replace(recipe, path=frozen), records
