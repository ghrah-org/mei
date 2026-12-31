# SPDX-License-Identifier: Apache-2.0
"""签名渠道声明。授权来自设备固定的公钥，候选只声明自身身份。"""

import base64
import hashlib
import re
import subprocess
import time
from pathlib import Path

from mei.errors import MeiError
from mei.index import Index
from mei.native_artifact import incompatibility
from mei.package import _parse
from mei.package_allocation import encode_record
from mei.package_contract import check_structure

NAMESPACE = "mei-package-index-v1"
MAX_LIFETIME = 31 * 86400


class ExpiredChannelError(MeiError):
    """签名声明已过期，供只读维护端区分网络和核验失败。"""


def public_key(value: str) -> str:
    """只保留 OpenSSH Ed25519 公钥，禁止注入 allowed_signers 的选项或其他身份。"""
    if not isinstance(value, str):
        raise MeiError("公钥格式无效")
    fields = value.strip().split(maxsplit=2)
    if len(fields) < 2 or fields[0] != "ssh-ed25519" or "\n" in value.strip():
        raise MeiError("需要单个 OpenSSH Ed25519 公钥")
    try:
        blob = base64.b64decode(fields[1], validate=True)
    except ValueError as exc:
        raise MeiError("公钥编码无效") from exc
    if len(blob) != 51 or not blob.startswith(b"\0\0\0\x0bssh-ed25519\0\0\0\x20"):
        raise MeiError("公钥格式无效")
    return "ssh-ed25519 " + base64.b64encode(blob).decode("ascii")


def fingerprint(key: str) -> str:
    """对 OpenSSH 公钥的二进制内容取十六进制 SHA-256。"""
    return hashlib.sha256(base64.b64decode(public_key(key).split()[1])).hexdigest()


def validate_identity(publisher: str, channel: str, target: str) -> None:
    """渠道、目标和签名者在登记时确定。"""
    if not isinstance(publisher, str) or not re.fullmatch(
        "[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}", publisher
    ):
        raise MeiError("无效的发布者标识")
    check_structure("id", channel)
    check_structure("target", target)


def validity(doc: dict) -> None:
    """只允许正整数序号和有界的 UTC 秒级有效期。"""
    if any(
        type(doc[k]) is not int or not 0 < doc[k] <= 2**53 - 1
        for k in ("serial", "issued", "expires")
    ):
        raise MeiError("渠道序号或时间无效")
    now = time.time()
    if now >= doc["expires"]:
        raise ExpiredChannelError("签名索引已过期")
    if now < doc["issued"]:
        raise MeiError("签名索引尚未生效")
    if doc["expires"] - doc["issued"] > MAX_LIFETIME:
        raise MeiError("签名索引有效期超过 31 天")


def check_target(index: Index, target: str) -> None:
    """一个渠道快照绑定单一执行目标，可包含适用于该目标的通用包。"""
    if not index.binary:
        raise MeiError("渠道只接收 package-index/2，禁止导入旧 ZIP 源")
    for row in index.entries:
        if why := incompatibility(row["target"], target):
            raise MeiError(f"渠道目标不匹配 {row['id']} {why}")


def release_document(index: Index, publisher: str, target: str, serial: int, expires: int) -> bytes:
    """离线生成待签的声明原文。不读取私钥，也不上传或改写索引。"""
    validate_identity(publisher, index.suite, target)
    check_target(index, target)
    index.verify()
    doc = dict(
        kind="mei-channel",
        schema=1,
        channel=index.suite,
        publisher=publisher,
        target=target,
        serial=serial,
        issued=int(time.time()),
        expires=expires,
        index_sha256=index.digest,
    )
    validity(doc)
    return encode_record(doc)


def verify_release(folder: Path, source: dict) -> dict:
    """只对签名通过的原始字节解码，旧序号和同序号异文都不能替换当前源。"""
    raw = (folder / "release.json").read_bytes()
    publisher = source["publisher"]
    allowed = folder / "allowed_signers"
    allowed.write_text(f"{publisher} {source['key']}\n", encoding="ascii")
    try:
        result = subprocess.run(
            [
                "ssh-keygen",
                "-Y",
                "verify",
                "-f",
                str(allowed),
                "-I",
                publisher,
                "-n",
                NAMESPACE,
                "-s",
                str(folder / "release.json.sig"),
            ],
            input=raw,
            capture_output=True,
            timeout=15,
        )
    except FileNotFoundError as exc:
        raise MeiError("同步签名源需要安装支持 -Y verify 的 OpenSSH ssh-keygen") from exc
    finally:
        allowed.unlink()
    if result.returncode:
        raise MeiError("渠道签名未通过已授权发布者验证")
    doc = _parse(raw, "release.json")
    expected = dict(
        kind="mei-channel",
        schema=1,
        channel=source["channel"],
        publisher=publisher,
        target=source["target"],
    )
    if (
        set(doc) != set(expected) | {"serial", "issued", "expires", "index_sha256"}
        or type(doc["schema"]) is not int
        or any(doc[k] != v for k, v in expected.items())
    ):
        raise MeiError("签名声明与渠道、发布者或目标不符")
    check_structure("sha256", doc["index_sha256"])
    validity(doc)
    sha = hashlib.sha256(raw).hexdigest()
    previous = source.get("release")
    if previous and (
        doc["serial"] < previous["serial"]
        or (
            doc["serial"] == previous["serial"]
            and (sha != previous["sha256"] or previous["key_sha256"] != source["key_sha256"])
        )
    ):
        raise MeiError("拒绝序号回退或同序号替换")
    return {**doc, "sha256": sha, "key_sha256": source["key_sha256"]}
