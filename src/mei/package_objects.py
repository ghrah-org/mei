# SPDX-License-Identifier: Apache-2.0
"""私有归档和文件树。读取者持有归档句柄，回收只触及已登记对象。"""

import hashlib
import json
import os
import re
import stat
from contextlib import ExitStack
from pathlib import Path

from mei.binary_archive import decode_archive
from mei.errors import MeiError
from mei.package_contract import PackageRecord, digest
from mei.staging import _ordinary


def container(root: Path) -> Path:
    parent = root / "packages"
    _directory(parent)
    return parent


def _directory(node):
    if node.is_symlink() or node.is_junction() or (node.exists() and not _ordinary(node)):
        raise MeiError(f"无效的安装对象目录 {node}")


def directory(root: Path, token: str) -> Path:
    if not re.fullmatch("[0-9a-f]{32}", token):
        raise MeiError("无效对象标识")
    path = container(root) / token
    _directory(path)
    return path


def _file(path: Path):
    if _ordinary(path) or path.stat().st_nlink != 1:
        raise MeiError(f"需要独立普通文件 {path}")


def _sync(directory: Path):
    if os.name == "posix":
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _write(path: Path, raw: bytes, mode: int):
    with path.open("xb") as stream:
        stream.write(raw)
        stream.flush()
        if os.name == "posix":
            os.fchmod(stream.fileno(), mode)
        os.fsync(stream.fileno())


def prepare(path: Path, source: Path, sha: str):
    """仅使用验过摘要和路径的同一份归档字节。每个候选对象独占目录。"""
    if source.stat().st_size > 1056 << 20:
        raise MeiError("候选归档超限")
    raw = source.read_bytes()
    if digest(raw) != sha:
        raise MeiError("准备期间归档摘要变化")
    control, payload = decode_archive(raw)
    hook = json.loads(control["package.json"])["hooks"].get("postinst")
    path.mkdir(mode=0o700, parents=True)
    _write(path / "package.ghpkg", raw, 0o600)
    data = path / "data"
    data.mkdir()
    for name, (content, mode) in payload.items():
        file = data / name
        file.parent.mkdir(parents=True, exist_ok=True)
        _write(file, content, mode)
    for folder, _, _ in path.walk(top_down=False, on_error=_raise):
        _sync(folder)
    for folder in (path.parent, path.parent.parent, path.parent.parent.parent):
        _sync(folder)
    return control[hook["path"]] if hook else None


def save_derived(path: Path, contents: dict[str, bytes]):
    """仅在清单已入库后写入。中断时每个部分写入的文件都能追溯。"""
    output = path / "derived"
    if not _ordinary(output) or any(output.iterdir()):
        raise MeiError("postinst 输出目录已占用")
    for name, raw in contents.items():
        file = output / name
        file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        _write(file, raw, 0o600)
    for folder, _, _ in output.walk(top_down=False, on_error=_raise):
        _sync(folder)
    _sync(path)


def _raise(exc):
    raise exc


def _paths(path: Path, files: list[dict], *, partial=False):
    expected = {item["path"]: item for item in files}
    directories = {parent.as_posix() for name in expected for parent in Path(name).parents}
    found = set()
    for folder, dirs, names in path.walk(on_error=_raise):
        for name in dirs:
            node = folder / name
            if not _ordinary(node) or node.relative_to(path).as_posix() not in directories:
                raise MeiError(f"未登记的目录 {node}")
        for name in names:
            file = folder / name
            _file(file)
            key = file.relative_to(path).as_posix()
            if key not in expected:
                raise MeiError(f"未登记的文件 {file}")
            found.add(key)
            if not partial:
                item = expected[key]
                info = file.stat()
                with file.open("rb") as stream:
                    sha = hashlib.file_digest(stream, "sha256").hexdigest()
                if (
                    info.st_size != item["size"]
                    or sha != item["sha256"]
                    or (os.name == "posix" and stat.S_IMODE(info.st_mode) != item["mode"])
                ):
                    raise MeiError(f"已装文件内容或权限不符 {file}")
    if not partial and found != expected.keys():
        raise MeiError(f"已装文件缺失 {sorted(expected.keys() - found)}")


def read_object(
    path: Path, sha: str, files: list, handles: ExitStack, derived=None, *, preparing=False
) -> PackageRecord:
    archive = path / "package.ghpkg"
    _file(archive)
    stream = handles.enter_context(archive.open("rb"))
    if os.name == "posix":
        import fcntl

        fcntl.flock(stream, fcntl.LOCK_SH | fcntl.LOCK_NB)
    if os.fstat(stream.fileno()).st_size > 1056 << 20:
        raise MeiError("安装归档超限")
    raw = stream.read()
    if digest(raw) != sha:
        raise MeiError("安装归档摘要不符")
    record = PackageRecord(raw)
    if record.files() != files:
        raise MeiError("安装文件所有权与归档不符")
    data = path / "data"
    expected = {archive, data}
    if not preparing and record.metadata()["hooks"]:
        output = path / "derived"
        if derived is None or not _ordinary(output):
            raise MeiError("postinst 派生物登记缺失")
        expected.add(output)
        _paths(output, derived)
    elif derived is not None:
        raise MeiError("无效的派生物归属")
    if not _ordinary(data) or set(path.iterdir()) != expected:
        raise MeiError("安装对象布局不符")
    _paths(data, files)
    return record


def discard(path: Path, files: list, derived=None):
    """先检查所有权。Windows 的普通读句柄阻止删除，POSIX 使用共享锁。"""
    if not path.exists():
        return
    archive = path / "package.ghpkg"
    trees = {path / "data": files}
    if derived is not None:
        trees[path / "derived"] = derived
    if set(path.iterdir()) - {archive} - trees.keys():
        raise MeiError(f"对象含未登记文件 {path}")
    for tree, owned in trees.items():
        if tree.exists():
            if not _ordinary(tree):
                raise MeiError("安装对象的私有目录无效")
            _paths(tree, owned, partial=True)
    if archive.exists():
        _file(archive)
        if os.name == "posix":
            import fcntl

            with archive.open("rb") as stream:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                archive.unlink()
        else:
            archive.unlink()
    for tree in trees:
        if not tree.exists():
            continue
        for folder, _, names in tree.walk(top_down=False, on_error=_raise):
            for name in names:
                (folder / name).unlink()
            folder.rmdir()
    path.rmdir()
    _sync(path.parent)
