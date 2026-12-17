"""mei 命令行入口。"""

import argparse
from collections.abc import Sequence
from importlib.metadata import version

PACKAGE_SUFFIX = ".ghpkg"


def main(argv: Sequence[str] | None = None) -> int:
    """解析终端或调用方提供的参数。"""
    parser = argparse.ArgumentParser(
        prog="mei",
        description=f"ghrah 组件开发与系统包管理工具（{PACKAGE_SUFFIX}）",
        allow_abbrev=False,
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {version('mei')}")
    parser.parse_args(argv)
    parser.print_help()
    return 0
