# SPDX-License-Identifier: Apache-2.0
"""本地模板、能力和软件包的联合预览。"""

from argparse import Namespace
from hashlib import sha256
from pathlib import Path

from mei.adapters.console import emit
from mei.entity.revision import package_label
from mei.errors import MeiError


def register(groups, execute) -> None:
    """只注册只读解析，不能将结果直接提交给安装事务。"""
    parser = groups.add_parser("resolve", help="从模板或 Ability 解析提供方和实际包依赖")
    parser.add_argument("--request", type=Path, required=True, help="本地请求及经核对的提供记录")
    parser.add_argument("--index", type=Path, required=True, help="软件包索引目录")
    parser.add_argument("--index-sha256", help="预期索引摘要")
    parser.add_argument("--target", required=True, help="目标平台")
    parser.add_argument("--json", action="store_true", help="输出所有来路和可行方案")
    parser.set_defaults(func=execute, mei_handler=resolve, mei_scope="resolution")


def resolve(args: Namespace) -> int:
    """返回带请求及快照摘要的解释性结果，未选择时列出全部可行项。"""
    from mei.application.ability_plan import preview_index
    from mei.index import Index
    from mei.package import _parse

    if not args.request.is_file() or args.request.stat().st_size > (8 << 20):
        raise MeiError("需要不超过 8 MiB 的请求文件")
    raw = args.request.read_bytes()
    request = _parse(raw, "解析请求")
    index = Index.load(args.index, expected=args.index_sha256)
    result = preview_index(index, args.target, request, root=args.root)
    result["request_sha256"] = sha256(raw).hexdigest()
    if args.json:
        emit(args.mei_scope, result)
        return 0
    print("只读预览，未更改安装或成员授权")
    for agent in result["agents"]:
        print(f"模板 {agent['id']} 修订 {agent['revision']}")
    if result["selected"] is None:
        print("多个提供方案可行，请指定绑定")
    for choice in result["alternatives"] or [result["selected"]]:
        print("建议复用" if choice == result["selected"] and result["alternatives"] else "候选方案")
        for entry in choice["providers"]:
            print(f"  {entry['ability']}@{entry['version']} → {entry['provider']}")
        for pkg in choice["packages"]:
            if pkg["id"] not in choice["related"]:
                continue
            action = {"add": "新增", "replace": "替换", "reuse": "复用"}[pkg["change"]]
            print(f"  {action} {package_label(pkg)}")
    return 0
