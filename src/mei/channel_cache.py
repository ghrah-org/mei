# SPDX-License-Identifier: Apache-2.0
"""先校验候选和全部所选归档，最后由软件源配置的一次替换公布新快照。"""

import os
import re
import shutil
import time
from pathlib import Path
from uuid import uuid4

from mei.channel import (
    check_target,
    fingerprint,
    public_key,
    validate_identity,
    validity,
    verify_release,
)
from mei.entity.resolution import Candidates, check_closure
from mei.errors import MeiError
from mei.index import _LIMIT, Index, _key, location
from mei.native_artifact import execution_target
from mei.package_contract import check_structure
from mei.source_transport import endpoint, fetch


def validate(source: dict) -> None:
    """配置只能引用本机生成的快照标识。远程公钥不由服务器指定。"""
    if source["kind"] == "remote":
        endpoint(source["path"], insecure_http_url=source.get("insecure_http_url"))
        if (
            source["key"] != public_key(source["key"])
            or fingerprint(source["key"]) != source["key_sha256"]
        ):
            raise MeiError("软件源公钥与固定摘要不符")
    elif source["kind"] != "directory" or not Path(source["path"]).is_absolute():
        raise MeiError("无效的软件源类型或目录")
    validate_identity(source["publisher"], source["channel"], source["target"])
    if source["snapshot"] is None:
        if source["sha256"] is not None or "release" in source:
            raise MeiError("软件源缺少本机快照标识")
    else:
        if not re.fullmatch("[a-f0-9]{32}", source["snapshot"]):
            raise MeiError("无效的软件源快照标识")
        check_structure("sha256", source["sha256"])
        if source["kind"] == "remote":
            release = source["release"]
            if release["index_sha256"] != source["sha256"] or any(
                release[k] != source[k] for k in ("target", "publisher", "channel")
            ):
                raise MeiError("渠道声明与本机记录不一致")


def register(
    path: Path | None,
    *,
    url: str | None,
    publisher: str | None,
    key: Path | None,
    channel: str,
    target: str | None,
    allow_insecure_http: bool = False,
) -> dict:
    """只记录本地授权。登记和密钥更换均不访问网络。"""
    result = dict(channel=channel, target=target or execution_target(), sha256=None, snapshot=None)
    if allow_insecure_http is not False:
        if allow_insecure_http is not True or not url:
            raise MeiError("HTTP 授权只适用于远程私网源")
        result["insecure_http_url"] = url
    if url is not None:
        if not publisher or not key:
            raise MeiError("远程源需要固定发布者与公钥")
        pin = public_key(key.read_text(encoding="ascii"))
        result.update(
            kind="remote",
            path=url,
            publisher=publisher,
            key=pin,
            key_sha256=fingerprint(pin),
            rotations=[],
        )
    else:
        if not path or not path.expanduser().is_dir():
            raise MeiError("需要本地目录源")
        result.update(kind="directory", path=str(path.expanduser().resolve()), publisher="local")
    validate(result)
    return result


def rotate(source: dict, key: Path, previous: str) -> None:
    """显式核对原公钥摘要，保留已验证的序号、撤回历史及密钥更换记录。"""
    if source.get("kind") != "remote" or previous != source["key_sha256"]:
        raise MeiError("需要远程源和当前有效公钥摘要")
    pin = public_key(key.read_text(encoding="ascii"))
    new = fingerprint(pin)
    if new == previous:
        raise MeiError("新旧公钥相同")
    source["rotations"].append(dict(previous=previous, current=new, at=int(time.time())))
    source.update(key=pin, key_sha256=new)


def cached(home: Path, source: dict, *, prior: bool = False) -> Index:
    """只从本机读取。过期声明可以作为下一次同步的历史，不能据此选择新包。"""
    if not source["snapshot"]:
        raise MeiError("软件源尚未同步，请先运行 mei sync")
    folder = home / "channels" / source["snapshot"]
    index = Index.load(folder, suite=source["channel"], expected=source["sha256"])
    if not index.binary:
        raise MeiError("软件源快照摘要与同步记录不符")
    release = source.get("release")
    if release and not prior:
        validity(release)
    index.provenance = dict(
        kind=source["kind"], target=source["target"], publisher=source["publisher"]
    )
    if release:
        index.provenance.update({k: release[k] for k in ("key_sha256", "serial", "expires")})
    return index


def check_history(old: Index, new: Index) -> None:
    """索引可以追加和撤回，禁止删除、重发、重写投影或复活撤回记录。"""
    if old.binary != new.binary:
        raise MeiError("禁止替换软件源索引格式")
    entries = {_key(row): row for row in new.entries}
    for row in old.entries:
        current = entries.get(_key(row))
        if not current or current["sha256"] != row["sha256"]:
            raise MeiError(f"禁止删除或同号重发 {_key(row)}，请保留记录并标记撤回")
        if row["yanked"] and not current["yanked"]:
            raise MeiError(f"禁止抹去撤回记录 {_key(row)}")
        if current != {**row, "yanked": current["yanked"]}:
            raise MeiError(f"禁止改写原有归档的索引投影 {_key(row)}")


def _link(src: Path, dest: Path):
    try:
        os.link(src, dest)
    except OSError:
        shutil.copyfile(src, dest)


def _selected(index: Index, target: str, packages, archives, recover):
    if packages:
        for name in packages:
            check_structure("id", name)
        selected, excluded = Candidates(index.entries).solve(set(packages), target)
        hashes = {row["sha256"] for row in selected.values()}
    else:
        hashes = (
            set()
            if archives or recover
            else {row["sha256"] for row in index.entries if not row["yanked"]}
        )
        excluded = []
    if set(archives) - {r["sha256"] for r in index.entries if not r["yanked"]}:
        raise MeiError("指定归档不在当前渠道内或已撤回")
    if set(recover) - {r["sha256"] for r in index.entries if r["yanked"]}:
        raise MeiError("恢复必须明确指定已撤回的归档摘要")
    return hashes.union(recover, archives), excluded


def synchronize(
    home: Path,
    source: dict,
    tmp: Path,
    packages: tuple[str, ...],
    archives: tuple[str, ...],
    recover: tuple[str, ...],
) -> None:
    """按摘要复用已核验的字节。候选验证失败不更新活动选择。"""
    stage = tmp / "snapshot"
    (stage / "pool").mkdir(parents=True)
    remote = source["kind"] == "remote"
    metadata = 0
    if remote:
        for name in ("release.json", "release.json.sig"):
            metadata += fetch(source, name, stage / name, 16384)
        release = verify_release(stage, source)
    metadata += fetch(source, "index.json", stage / "index.json", _LIMIT)
    index = Index.load(
        stage, suite=source["channel"], expected=release["index_sha256"] if remote else None
    )
    check_target(index, source["target"])
    if source["snapshot"] and index.digest != source["sha256"]:
        check_history(cached(home, source, prior=True), index)
    check_closure(index.entries)
    wanted, excluded = _selected(index, source["target"], packages, archives, recover)
    pool = home / "binary-cache"
    if pool.is_symlink() or (pool / "pool").is_symlink():
        raise MeiError("软件源归档缓存不允许使用符号链接")
    (pool / "pool").mkdir(parents=True, exist_ok=True)
    hits = []
    downloaded = []
    copies = 0
    for row in index.entries:
        sha = row["sha256"]
        if row["yanked"] and sha not in wanted:
            continue
        name = location(row)
        blob = pool / name
        if blob.is_file() and not blob.is_symlink():
            try:
                _link(blob, stage / name)
                index.inspect(row)
            except MeiError:
                (stage / name).unlink()
            else:
                hits.append(sha)
                continue
        if sha not in wanted:
            continue
        copies += fetch(source, name, stage / name, row["size"])
        index.inspect(row)
        downloaded.append(sha)
    if remote:
        validity(release)
        source["release"] = release
    for sha in downloaded:
        name = location({"sha256": sha})
        new = tmp / sha
        _link(stage / name, new)
        new.replace(pool / name)
    snapshot = source["snapshot"]
    # 相同快照不反复创建硬链接。替换受损缓存时旧读者仍按原路径完成操作。
    if not snapshot or downloaded or not _same_snapshot(home / "channels" / snapshot, stage):
        snapshot = uuid4().hex
        dest = home / "channels" / snapshot
        dest.parent.mkdir(exist_ok=True)
        stage.rename(dest)
    source.update(
        snapshot=snapshot,
        sha256=index.digest,
        transfer=dict(
            requests=sorted(set(packages)),
            archives=sorted(set(archives)),
            excluded=excluded,
            cache_hits=hits,
            fetched=downloaded,
            recovery=sorted(set(recover)),
            metadata_bytes=metadata,
            archive_bytes=copies,
            network_bytes=(metadata + copies) if remote else 0,
        ),
    )


def _same_snapshot(previous: Path, stage: Path) -> bool:
    try:
        for name in ("index.json", "release.json", "release.json.sig"):
            src = stage / name
            other = previous / name
            if src.exists() and (
                other.is_symlink()
                or other.stat().st_size != src.stat().st_size
                or src.read_bytes() != other.read_bytes()
            ):
                return False
        old = previous / "pool"
        return (
            not old.is_symlink()
            and {p.name for p in old.iterdir()} == {p.name for p in (stage / "pool").iterdir()}
            and all(
                not p.is_symlink() and p.samefile(stage / "pool" / p.name) for p in old.iterdir()
            )
        )
    except OSError:
        return False
