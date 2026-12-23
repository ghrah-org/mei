# SPDX-License-Identifier: Apache-2.0
"""组件命令的可报告错误。"""


class MeiError(Exception):
    """面向调用者的错误。"""


class SourceError(MeiError):
    """源码仓或版本引用不可用。"""


class BuildError(MeiError):
    """构建命令、制品或交付记录不符合要求。"""
