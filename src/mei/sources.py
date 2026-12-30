# SPDX-License-Identifier: Apache-2.0
"""外部管理端的软件源。显式同步本地或远程源，查询和事务只读已经核验的快照。"""

import hashlib
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

from mei import channel_cache
from mei.errors import MeiError, MissingArchiveError
from mei.index import _LIMIT, Index, location
from mei.package_metadata import SHA256
from mei.package_snapshot import merge_indexes

_NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}")
_COMMIT = re.compile("[a-f0-9]{40}|[a-f0-9]{64}")


def _home() -> Path:
    return (
        Path(os.environ.get("MEI_HOME") or Path.home() / ".local/share/mei").expanduser().resolve()
    )


def _read(home: Path) -> dict:
    path = home / "sources.json"
    if not path.exists():
        return {"schema": 1, "active": None, "sources": {}}
    try:
        data = json.loads(path.read_bytes())
        sources = data["sources"]
        if type(data["schema"]) is not int or data["schema"] != 1 or not isinstance(sources, dict):
            raise ValueError
        if data["active"] is not None and data["active"] not in sources:
            raise ValueError
        for name, source in sources.items():
            if not isinstance(source, dict) or not _NAME.fullmatch(name):
                raise ValueError
            if "kind" in source:
                channel_cache.validate(source)
                continue
            if (
                not Path(source["path"]).is_absolute()
                or not _NAME.fullmatch(source["branch"])
                or (source["commit"], source["sha256"]) != (None, None)
                and not (_COMMIT.fullmatch(source["commit"]) and SHA256.fullmatch(source["sha256"]))
            ):
                raise ValueError
        return data
    except (TypeError, ValueError, KeyError) as exc:
        raise MeiError(f"软件源配置无效 {path}") from exc


def _cached(home: Path, source: dict) -> Index:
    if "kind" in source:
        return channel_cache.cached(home, source)
    if not source["commit"]:
        raise MeiError("软件源尚未同步，请先运行 mei sync")
    index = Index.load(home / "snapshots" / source["commit"])
    if index.digest != source["sha256"]:
        raise MeiError("软件源快照摘要与同步记录不符")
    index.commit = source["commit"]
    return index


def selected_index(explicit: Path | None, *, suite: str | None = None) -> Index | None:
    path = explicit or os.environ.get("MEI_INDEX")
    if path:
        return Index.load(Path(path), suite=suite or "unstable")
    home = _home()
    data = _read(home)
    if data["active"] is None:
        return None
    index = _cached(home, data["sources"][data["active"]])
    if suite and index.suite != suite:
        raise MeiError("默认软件源渠道不匹配")
    return index


_EMPTY = b'{"kind":"package-index","schema":2,"suite":"unstable","packages":[]}'


class PackageSources:
    """显式合并新格式快照，先查全体身份，再做任何目标过滤。"""

    def __init__(self, indexes: list[Index]):
        if any(not index.binary for index in indexes):
            raise MeiError("需要 package-index/2 软件源，禁止混用旧索引")
        self.indexes = sorted(indexes, key=lambda i: (i.digest, str(i.root)))
        self.digest, self.by_hash = merge_indexes(
            [(i.digest, i.entries) for i in self.indexes]
            or [(hashlib.sha256(_EMPTY).hexdigest(), [])]
        )
        self.origins = {}
        for index in self.indexes:
            for row in index.entries:
                self.origins.setdefault(row["sha256"], []).append(index)

    def documents(self):
        """复读计划绑定的精确索引。纯移除可以使用空索引。"""
        return [(index.root / "index.json").read_bytes() for index in self.indexes] or [_EMPTY]

    def _origin(self, sha):
        if sha not in self.by_hash:
            raise MeiError(f"离线源缺少精确归档 {sha}")
        row = self.by_hash[sha]
        for source in self.origins[sha]:
            if (source.root / location(row)).exists():
                return source, row
        raise MissingArchiveError(row["id"], sha, self.digest, row["target"])

    def inspect(self, sha):
        source, row = self._origin(sha)
        return source.inspect(row)

    def archive(self, sha):
        source, row = self._origin(sha)
        return source.archive(row)


def _git(repo: Path, *args: str, output=None) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_NOSYSTEM="1",
        GIT_ALLOW_PROTOCOL="file",
        GIT_TERMINAL_PROMPT="0",
        GIT_NO_REPLACE_OBJECTS="1",
    )
    result = subprocess.run(
        ["git", "-c", f"core.hooksPath={os.devnull}", *args],
        cwd=repo,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=output or subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if result.returncode:
        raise MeiError(
            "Git 同步失败 " + (result.stderr.decode(errors="replace").strip() or args[0])
        )
    return result.stdout.decode().strip() if output is None else ""


def _sync(home: Path, source: dict, tmp: Path) -> None:
    """只导出固定路径的 Git 对象，不执行检出过滤器或仓库脚本。"""
    repo = tmp / "repo"
    repo.mkdir()
    _git(repo, "init", "--quiet", "--bare")
    _git(
        repo,
        "fetch",
        "--quiet",
        "--no-tags",
        "--",
        source["path"],
        "refs/heads/" + source["branch"],
    )
    commit = _git(repo, "rev-parse", "--verify", "FETCH_HEAD^{commit}")
    old = source["commit"]
    if old:
        _git(repo, "merge-base", "--is-ancestor", old, commit)
    stage = tmp / "snapshot"
    (stage / "pool").mkdir(parents=True)

    def extract(revision: str, directory: Path, name: str, size: int):
        obj = f"{revision}:{name}"
        if int(_git(repo, "cat-file", "-s", obj)) > size:
            raise MeiError(f"软件源文件过大 {name}")
        with (directory / name).open("xb") as output:
            _git(repo, "cat-file", "blob", obj, output=output)

    extract(commit, stage, "index.json", _LIMIT)
    index = Index.load(stage)
    if old:
        # 从 Git 恢复上一次的索引，以便本机缓存丢失或损坏后仍能同步。
        extract(old, tmp, "index.json", _LIMIT)
        prior = Index.load(tmp)
        if prior.digest != source["sha256"]:
            raise MeiError("旧提交与软件源记录不符")
        channel_cache.check_history(prior, index)
    for entry in index.entries:
        extract(commit, stage, location(entry), entry["size"])
    index.verify()
    destination = home / "snapshots" / commit
    destination.parent.mkdir(exist_ok=True)
    if destination.exists():
        try:
            cached = Index.load(destination)
            if cached.digest != index.digest:
                raise MeiError("已缓存的快照与 Git 内容不一致")
            cached.verify()
        except MeiError:
            destination.rename(tmp / "damaged")
    if not destination.exists():
        stage.rename(destination)
    source.update(commit=commit, sha256=index.digest)


def configure(
    action: str,
    name: str | None = None,
    path: Path | None = None,
    branch: str = "unstable",
    *,
    url: str | None = None,
    allow_insecure_http: bool = False,
    publisher: str | None = None,
    key: Path | None = None,
    channel: str = "unstable",
    target: str | None = None,
    previous: str | None = None,
    packages: tuple[str, ...] = (),
    archives: tuple[str, ...] = (),
    recover: tuple[str, ...] = (),
) -> dict:
    home = _home()
    if action == "list":
        return _read(home)
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock = home / "sources.lock"
    try:
        lock.mkdir()
    except FileExistsError as exc:
        raise MeiError(f"软件源正在变更，检查锁目录 {lock}") from exc
    try:
        with tempfile.TemporaryDirectory(dir=home) as temp:
            tmp = Path(temp)
            data = _read(home)
            sources = data["sources"]
            if action == "sync" and name is None:
                name = data["active"]
            if action in ("add-directory", "add-remote"):
                if not name or not _NAME.fullmatch(name) or name in sources:
                    raise MeiError("无效或已存在的软件源名称")
                if (action == "add-remote") != (url is not None):
                    raise MeiError("远程源需要指定 URL")
                sources[name] = channel_cache.register(
                    path,
                    url=url,
                    publisher=publisher,
                    key=key,
                    channel=channel,
                    target=target,
                    allow_insecure_http=allow_insecure_http,
                )
                if data["active"] is None:
                    data["active"] = name
            elif action == "add":
                if not name or not _NAME.fullmatch(name) or not _NAME.fullmatch(branch):
                    raise MeiError("无效的软件源名称或分支")
                _git(tmp, "check-ref-format", "refs/heads/" + branch)
                if name in sources:
                    raise MeiError(f"软件源已存在 {name}")
                if not path or not path.expanduser().is_dir():
                    raise MeiError("需要本地 Git 仓库目录")
                source = path.expanduser().resolve()
                if not ((source / ".git").exists() or (source / "HEAD").is_file()):
                    raise MeiError(f"需要本地 Git 仓库 {source}")
                sources[name] = dict(path=str(source), branch=branch, commit=None, sha256=None)
                if data["active"] is None:
                    data["active"] = name
            elif name not in sources:
                raise MeiError(f"请先用 mei source add 配置软件源 {name or ''}")
            elif action == "use":
                data["active"] = name
            elif action == "remove":
                del sources[name]
                if name == data["active"]:
                    data["active"] = None
            elif action == "rotate":
                if not key or not previous:
                    raise MeiError("需要新公钥和原公钥摘要")
                channel_cache.rotate(sources[name], key, previous)
            elif action == "sync":
                if "kind" in sources[name]:
                    channel_cache.synchronize(home, sources[name], tmp, packages, archives, recover)
                elif packages or archives or recover:
                    raise MeiError("旧 Git 同步不支持筛选和撤回恢复")
                else:
                    _sync(home, sources[name], tmp)
            else:
                raise MeiError("未知的软件源操作")
            pending = tmp / "sources.json"
            pending.write_text(
                json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
            )
            pending.replace(home / "sources.json")
            return data
    finally:
        lock.rmdir()
