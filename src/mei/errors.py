# SPDX-License-Identifier: Apache-2.0
"""组件命令的可报告错误。"""


class MeiError(Exception):
    """面向调用者的错误。"""


class SourceError(MeiError):
    """源码仓或版本引用不可用。"""


class BuildError(MeiError):
    """构建命令、制品或交付记录不符合要求。"""


class MissingArchiveError(MeiError):
    """精确选择缺件时提供可重试的归档坐标，调用者无需解析终端文字。"""

    def __init__(self, key: str, sha: str, source: str, target: str):
        self.detail = dict(
            code="MISSING_ARCHIVE", id=key, sha256=sha, source_sha256=source, target=target
        )
        super().__init__(f"离线源缺少精确归档 {key} {sha}")
