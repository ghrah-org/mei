# SPDX-License-Identifier: Apache-2.0
"""从已备好的来源收集普通文件。暂存规则决定路径和模式，不决定所有者。"""

import hashlib
import os
import stat
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from mei.component import check_delivery_spelling
from mei.errors import BuildError, MeiError
from mei.package_contract import check_path
from mei.recipe import Recipe


def wildcard_matches(pattern: str, name: str) -> bool:
    """只匹配单个文件名中的星号，其余字符均为字面值。"""
    left, _, right = pattern.partition("*")
    return len(name) >= len(left) + len(right) and name.startswith(left) and name.endswith(right)


def _ordinary(path: Path) -> bool:
    """返回是否为目录，同时拒绝链接、重解析点和特殊文件。"""
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode) or path.is_junction():
        raise BuildError(f"禁止链接或目录联接 {path}")
    if stat.S_ISDIR(info.st_mode):
        return True
    if not stat.S_ISREG(info.st_mode):
        raise BuildError(f"需要普通文件 {path}")
    return False


def _locate(root: Path, relative: str) -> Path:
    current = root
    for part in PurePosixPath(relative).parts:
        current = current / part
        _ordinary(current)
    return current


@dataclass(frozen=True)
class Source:
    """已限定可见范围的来源。逐段检查显式路径，遍历时不跟随链接。"""

    root: Path
    includes: tuple[PurePosixPath, ...]
    project: Path
    recipe: bool = False

    def visible(self, rel: PurePosixPath, *, ancestor: bool = False) -> bool:
        path = (self.root / rel).relative_to(self.project)
        if any(part.casefold() == ".git" for part in path.parts):
            return False
        if not self.recipe and path.parts and path.parts[0].casefold() == "ghrah":
            return False
        return not self.includes or any(
            rel.is_relative_to(item) or (ancestor and item.is_relative_to(rel))
            for item in self.includes
        )

    def locate(self, rel: PurePosixPath, *, ancestor: bool = False) -> Path:
        if not self.visible(rel, ancestor=ancestor):
            raise BuildError(f"不在来源可见范围内 {self.root / rel}")
        return _locate(self.root, rel.as_posix())

    def collect(self, pattern: str, dest: str) -> Iterator[tuple[Path, str]]:
        """依次返回生效的来源文件与暂存路径。"""
        rel = PurePosixPath(pattern)
        if "*" in pattern:
            parent = self.locate(rel.parent, ancestor=True)
            candidates = [
                p
                for p in parent.iterdir()
                if wildcard_matches(rel.name, p.name) and self.visible(rel.parent / p.name)
            ]
            if len(candidates) != 1 or _ordinary(candidates[0]):
                raise BuildError(f"{pattern} 必须恰好命中一个普通文件，实际 {len(candidates)} 项")
            yield candidates[0], dest + candidates[0].name
            return
        directory = pattern.endswith("/") or not pattern
        start = self.locate(rel, ancestor=directory)
        if _ordinary(start) != directory:
            raise BuildError(f"文件与目录类型不符 {start}")
        if not directory:
            yield start, dest
            return
        pending = [start]
        count = 0
        while pending:
            for entry in sorted(pending.pop().iterdir()):
                if not self.visible(PurePosixPath(entry.relative_to(self.root)), ancestor=True):
                    continue
                if _ordinary(entry):
                    pending.append(entry)
                else:
                    count += 1
                    yield entry, dest + entry.relative_to(start).as_posix()
        if not count:
            raise BuildError(f"目录未收集到文件 {start}")


def _sources(recipe: Recipe) -> dict[str, Source]:
    project = recipe.root
    result = {"recipe": Source(recipe.path.parent, (), project, True)}
    for name, source in recipe.sources.items():
        if source["kind"] != "local":
            raise BuildError(f"sources.{name}: 静态暂存不获取 Git 来源")
        root = _locate(project, source["path"])
        if not _ordinary(root):
            raise BuildError(f"sources.{name}: 来源根必须是目录 {root}")
        includes = tuple(PurePosixPath(item) for item in source.get("include", []))
        view = Source(root, includes, project)
        view.locate(PurePosixPath("."), ancestor=True)
        for item, rel in zip(source.get("include", []), includes, strict=True):
            path = view.locate(rel)
            if item.endswith("/") and not _ordinary(path):
                raise BuildError(f"sources.{name}.include: 需要目录 {item}")
        result[name] = view
    return result


@dataclass(frozen=True)
class InputFile:
    source: Path
    mode: int
    rule: str


def collect_files(recipe: Recipe, *, work: Path | None = None) -> dict[str, InputFile]:
    """先清点生效规则的收集结果，检查路径冲突后才创建暂存树。"""
    if work is None:
        sources = _sources(recipe)
    else:
        sources = {name: Source(work / name, (), work / name) for name in recipe.sources}
        sources["recipe"] = Source(recipe.path.parent, (), recipe.path.parent, True)
    reserved = {recipe.path}
    for pkg in recipe.packages.values():
        if hook := pkg["hooks"].get("postinst"):
            reserved.add(recipe.path.parent / hook["path"])
    result = {}
    spellings = {}
    for i, rule in recipe.stage.items():
        label = f"stage[{i}] ({rule['from']} → {rule['to']})"
        tag, _, pattern = rule["from"].partition("/")
        try:
            for src, dest in sources[tag].collect(pattern, rule["to"]):
                if src in reserved:
                    raise BuildError(f"配方或维护脚本不能作为载荷 {src}")
                check_path(dest)
                check_delivery_spelling(PurePosixPath(dest), spellings)
                if dest in result:
                    raise BuildError(f"与 {result[dest].rule} 重复暂存 {dest}")
                mode = 0o755 if rule.get("executable") else 0o644
                result[dest] = InputFile(src, mode, label)
        except (OSError, MeiError) as exc:
            raise BuildError(f"{label}: {exc}") from exc
    for dest, item in result.items():
        for parent in PurePosixPath(dest).parents:
            if prior := result.get(parent.as_posix()):
                raise BuildError(f"{prior.rule} 与 {item.rule} 文件与目录冲突 {dest}")
    return result


def _copy(path: Path, out: Path, limit: int) -> tuple[int, str]:
    size = 0
    digest = hashlib.sha256()
    _ordinary(path)
    with path.open("rb") as source, out.open("xb") as target:
        if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
            raise BuildError(f"需要普通文件 {path}")
        while chunk := source.read(1 << 20):
            size += len(chunk)
            if size > limit:
                raise BuildError(f"文件大小超限 {path}")
            digest.update(chunk)
            target.write(chunk)
    return size, digest.hexdigest()


def stage_files(inputs: dict[str, InputFile], stage: Path) -> dict[str, dict]:
    """按确定顺序复制到全新目录，以实际复制的字节生成唯一文件清单。"""
    stage.mkdir()
    table = {}
    for name, item in sorted(inputs.items()):
        path = stage / name
        path.parent.mkdir(parents=True, exist_ok=True)
        size, sha256 = _copy(item.source, path, 512 << 20)
        path.chmod(item.mode)
        table[name] = dict(path=name, mode=item.mode, size=size, sha256=sha256)
    return table


def read_script(recipe: Recipe, relative: str) -> bytes:
    """只读控制区脚本，永不加载或执行。"""
    path = _locate(recipe.path.parent, relative)
    with path.open("rb") as f:
        raw = f.read((1 << 20) + 1)
    if len(raw) > 1 << 20:
        raise BuildError(f"维护脚本超过 1 MiB {relative}")
    return raw
