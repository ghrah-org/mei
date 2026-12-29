# SPDX-License-Identifier: Apache-2.0
"""包修订的比较、精确身份和显示。安装根的事务修订不使用这些规则。"""

from mei.errors import MeiError

IDENTITY = ("id", "version", "revision", "development_revision", "target")


def check_development_revision(number: int) -> None:
    """在锁定输入和启动构建工具之前检查显式开发序号。"""
    if type(number) is not int or not 1 <= number <= 2147483647:
        raise MeiError("development_revision 必须是 1 至 2147483647 的整数")


def revision_key(meta: dict) -> tuple[int, int]:
    """正式修订只在比较时补零。开发序号从 1 开始，不能脱离基线修订。"""
    revision = meta.get("revision")
    if type(revision) is not int or revision < 1:
        raise MeiError("revision 必须是正整数")
    if "development_revision" not in meta:
        return revision, 0
    number = meta["development_revision"]
    check_development_revision(number)
    return revision, number


def identity_key(meta: dict) -> tuple:
    """索引与历史按字面版本区分身份，选版另外使用 SemVer 顺序。"""
    return meta["id"], meta["version"], *revision_key(meta), meta["target"]


def identity_fields(meta: dict) -> dict:
    """投影包身份。正式包保持原有字段和编码顺序。"""
    return {k: meta[k] for k in IDENTITY if k in meta}


def revision_text(meta: dict) -> str:
    """显示修订或生成归档文件名中的修订段。"""
    revision, number = revision_key(meta)
    return f"{revision}-dev.{number}" if number else str(revision)


def package_label(meta: dict) -> str:
    """为包检查、索引和计划提供一致的版本说明。"""
    return f"{meta['id']} {meta['version']} 修订 {revision_text(meta)} ({meta['target']})"
