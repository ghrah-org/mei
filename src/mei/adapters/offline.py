# SPDX-License-Identifier: Apache-2.0
"""只在 mei 独立入口挂载软件源、索引与离线实例命令。"""

import argparse
import json
import os
import sys
from collections.abc import Callable
from pathlib import Path

from mei.adapters.console import emit
from mei.entity.revision import package_label
from mei.errors import MeiError


def register(
    groups: argparse._SubParsersAction, execute: Callable[[argparse.Namespace], int]
) -> None:
    """注册按需运行的维护命令，复用宿主的诊断处理。"""
    _register_changes(groups, execute)
    _register_sources(groups, execute)
    _register_index(groups, execute)


def _register_sources(groups, execute):
    source = groups.add_parser("source", help="管理本地 Git、目录和签名远程源")
    actions = source.add_subparsers(dest="source_action", required=True)
    for action, label in (
        ("add", "登记本地 Git 仓库"),
        ("add-directory", "登记可信的本地新版目录源"),
        ("add-remote", "登记固定发布者公钥的签名渠道"),
        ("rotate", "以当前公钥摘要确认更换签名公钥"),
        ("list", "列出软件源和同步记录"),
        ("use", "选择默认软件源"),
        ("remove", "移除配置，保留缓存"),
        ("sync", "同步指定源或默认源"),
    ):
        group = groups if action == "sync" else actions
        cmd = group.add_parser(action, help=label)
        if action != "list":
            cmd.add_argument("name", nargs="?" if action == "sync" else None)
        if action == "add":
            cmd.add_argument("path", type=Path)
            cmd.add_argument("--branch", default="unstable")
        if action == "add-directory":
            cmd.add_argument("path", type=Path)
        if action in ("add-directory", "add-remote"):
            cmd.add_argument("--target")
            cmd.add_argument("--channel", default="unstable")
        if action == "add-remote":
            cmd.allow_abbrev = False
            cmd.add_argument("url")
            cmd.add_argument("--publisher", required=True)
            cmd.add_argument(
                "--allow-insecure-http",
                action="store_true",
                help="仅授权本次登记的私网 IP 地址使用明文 HTTP，仍强制验签",
            )
        if action in ("rotate", "add-remote"):
            cmd.add_argument("--key", type=Path, required=True)
        if action == "rotate":
            cmd.add_argument("--previous-key-sha256", required=True)
        if action == "sync":
            cmd.add_argument(
                "--archive",
                action="append",
                default=[],
                metavar="SHA256",
                help="按完整摘要补齐未撤回的归档，可重复",
            )
            cmd.add_argument(
                "--select",
                action="append",
                default=[],
                metavar="ID",
                help="只获取所选组件及其依赖，可重复",
            )
            cmd.add_argument(
                "--recover-yanked",
                action="append",
                default=[],
                metavar="SHA256",
                help="显式取回已撤回的归档，不授权安装",
            )
        cmd.add_argument("--json", action="store_true")
        cmd.set_defaults(
            func=execute,
            mei_handler=execute_offline,
            mei_scope="source",
            mei_action="source",
            source_action=action,
        )


def _source(args: argparse.Namespace) -> int:
    from mei.sources import configure

    data = configure(
        args.source_action,
        getattr(args, "name", None),
        getattr(args, "path", None),
        getattr(args, "branch", "unstable"),
        url=getattr(args, "url", None),
        allow_insecure_http=getattr(args, "allow_insecure_http", False),
        publisher=getattr(args, "publisher", None),
        key=getattr(args, "key", None),
        channel=getattr(args, "channel", "unstable"),
        target=getattr(args, "target", None),
        previous=getattr(args, "previous_key_sha256", None),
        packages=tuple(getattr(args, "select", [])),
        archives=tuple(getattr(args, "archive", [])),
        recover=tuple(getattr(args, "recover_yanked", [])),
    )
    if args.json:
        emit("source", data)
    elif not data["sources"]:
        print("尚未配置软件源")
    else:
        for name, source in data["sources"].items():
            mark = "*" if name == data["active"] else " "
            commit = source.get("commit") or source["sha256"] or "未同步"
            branch = source.get("branch") or source["channel"]
            print(f"{mark} {name}  {source['path']}  {branch}  {commit}")
            if source.get("insecure_http_url"):
                print("  已授权明文 HTTP，传输未加密，仍强制校验签名")
            if pin := source.get("key_sha256"):
                print(f"  发布者 {source['publisher']}  公钥 SHA-256 {pin}")
            if (
                args.source_action == "sync"
                and name == (args.name or data["active"])
                and (stats := source.get("transfer"))
            ):
                print(
                    f"  复用 {len(stats['cache_hits'])} 份  获取 {len(stats['fetched'])} 份  "
                    f"网络正文 {stats['network_bytes']} 字节"
                )
    return 0


def _register_index(groups, execute) -> None:
    cmd = groups.add_parser("index", help="生成、列出或核验渠道索引")
    actions = cmd.add_subparsers(dest="index_action", required=True)
    for action, label in (
        ("build", "向索引追加已验证的包"),
        ("release", "核验新版索引并生成待签名的 release.json"),
        ("list", "列出索引版本"),
        ("verify", "核验索引及全部归档"),
    ):
        sub = actions.add_parser(action, help=label)
        sub.add_argument("--channel", help="指定索引渠道，目录默认 unstable")
        if action == "build":
            sub.add_argument("--out", type=Path, required=True, help="索引仓库根目录")
            sub.add_argument("packages", type=Path, nargs="*")
            sub.add_argument(
                "--yank",
                action="append",
                default=[],
                metavar="SHA256",
                help="保留归档并撤回，可重复",
            )
        elif action == "release":
            sub.add_argument("--index", type=Path, required=True)
            sub.add_argument("--publisher", required=True)
            sub.add_argument("--target", required=True)
            sub.add_argument("--serial", type=int, required=True)
            sub.add_argument("--expires", type=int, required=True, help="有效期截止的 UTC 秒数")
            sub.add_argument("--out", type=Path, required=True, help="尚不存在的声明文件")
        else:
            sub.add_argument(
                "--index", type=Path, help="索引目录，依次默认 MEI_INDEX、已同步的软件源"
            )
        sub.add_argument("--json", action="store_true")
        sub.set_defaults(
            func=execute, mei_handler=execute_offline, mei_scope="index", mei_action="index"
        )


def _index(args: argparse.Namespace) -> int:
    from mei.index import build_index
    from mei.sources import selected_index

    if args.index_action == "release":
        from mei.channel import release_document
        from mei.index import Index

        index = Index.load(args.index, suite=args.channel or "unstable")
        raw = release_document(index, args.publisher, args.target, args.serial, args.expires)
        with args.out.open("xb") as stream:
            stream.write(raw)
        if args.json:
            emit("index", json.loads(raw))
        else:
            print(f"待签名声明 {args.out}")
        return 0
    if args.index_action == "build":
        if not args.packages and not args.yank:
            raise MeiError("需要待发布的包或撤回摘要")
        index = build_index(
            args.out, args.packages, yank=tuple(args.yank), suite=args.channel or "unstable"
        )
    else:
        index = selected_index(args.index, suite=args.channel)
        if not index:
            raise MeiError("请配置软件源或用 --index 或 MEI_INDEX 指定索引仓库根目录")
        if args.index_action == "verify":
            index.verify()
    if args.json:
        data = {**index.summary(), "packages": index.entries}
        emit("index", data)
    else:
        print(f"{index.suite}  {len(index.entries)} 份归档  SHA-256 {index.digest}")
        if args.index_action == "list":
            for entry in index.entries:
                label = package_label(entry.get("package", entry))
                print(label + (" 已撤回" if entry["yanked"] else ""))
        else:
            print("已核验全部归档")
    return 0


def _register_changes(groups, execute) -> None:
    status = groups.add_parser("status", help="查看离线实例的安装修订与选定软件包")
    status.add_argument("--root", type=Path, default=argparse.SUPPRESS, help="离线实例根目录")
    status.add_argument("--json", action="store_true")
    status.add_argument("--operation", help="查询指定操作的提交结果")
    for name, label in (("snapshot", "读取已装快照"), ("recover", "核对中断操作并重试对象清理")):
        sub = groups.add_parser(name, help=label)
        sub.add_argument("--root", type=Path, default=argparse.SUPPRESS)
        sub.add_argument("--json", action="store_true")
        if name == "snapshot":
            sub.add_argument("--revision", type=int, help="当前或仍保留的安装修订")
        sub.set_defaults(
            func=execute, mei_handler=execute_offline, mei_action=name, mei_scope="installation"
        )
    status.set_defaults(
        func=execute, mei_handler=execute_offline, mei_action="status", mei_scope="installation"
    )
    for action, label in (("add", "添加"), ("remove", "移除"), ("update", "更新")):
        cmd = groups.add_parser(
            action,
            help=f"{label}离线实例的系统包",
            allow_abbrev=False,
            description=f"{label}离线实例的系统包，使用 --simulate 只读检查。",
        )
        cmd.add_argument(
            "-s",
            "--simulate",
            action="store_true",
            default=argparse.SUPPRESS,
            help="只读模拟，不执行脚本或修改实例",
        )
        cmd.add_argument(
            "--root", type=Path, default=argparse.SUPPRESS, help="离线实例根目录，默认 MEI_ROOT"
        )
        cmd.add_argument(
            "--approve-postinst",
            action="append",
            default=[],
            metavar="SHA256",
            help="在本次提交中批准预览所列 postinst 授权摘要，有效期五分钟，可重复",
        )
        cmd.add_argument(
            "--trust-sha256",
            action="append",
            default=[],
            metavar="DIGEST",
            help="允许该旧 ZIP 归档的维护脚本在隔离环境执行，可重复",
        )
        cmd.add_argument(
            "--installed",
            type=Path,
            action="append",
            default=[],
            metavar="FILE",
            help="仅用于手工模拟已安装包，可重复，与 --root 互斥",
        )
        cmd.add_argument("--index", type=Path, action="append", help="索引目录，新格式可重复指定")
        cmd.add_argument("--target", help="新格式预览的执行目标，默认采用基线或本机")
        cmd.add_argument("--root-id", help="新格式逻辑安装根标识，空根默认 preview")
        cmd.add_argument(
            "--snapshot", type=Path, help="只读安装快照，配合 --installed 指定已装归档"
        )
        cmd.add_argument(
            "--recover-yanked",
            action="append",
            default=[],
            metavar="SHA256",
            help="仅允许精确计划恢复指定的已撤回归档",
        )
        cmd.add_argument("--apply-plan", type=Path, help="按指定计划提交新格式安装选择")
        cmd.add_argument("--operation", help="新格式安装操作号，与 --apply-plan 配合")
        cmd.add_argument(
            "--also-remove", action="append", default=[], help="在同一计划内额外移除指定包"
        )
        cmd.add_argument("--check-plan", type=Path, help="只读核对 package-plan/1 原文，不写入实例")
        cmd.add_argument(
            "requests",
            nargs="*" if action == "update" else "+",
            metavar="ID" if action == "remove" else "ID或路径",
            help="要移除的组件 ID"
            if action == "remove"
            else "组件 ID 或本地包路径，update 省略时检查全部已安装组件",
        )
        cmd.add_argument("--json", action="store_true", help="输出机器可读的变更和诊断")
        cmd.set_defaults(
            func=execute, mei_handler=execute_offline, mei_action=action, mei_scope="simulation"
        )


def execute_offline(args: argparse.Namespace) -> int:
    """把终端的路径和选择传给用例，保持 JSON 与文本输出一致。"""
    if args.mei_action == "source":
        return _source(args)
    if args.mei_action == "index":
        return _index(args)

    from mei.application.offline import apply, query_status

    root = args.root
    if root is None and (default := os.environ.get("MEI_ROOT")):
        root = Path(default)
    if args.mei_action in {"recover", "snapshot"} or (
        args.mei_action == "status" and args.operation
    ):
        from mei import installation

        if root is None:
            raise MeiError("请指定离线实例根目录")
        if args.mei_action == "snapshot":
            with installation.open_snapshot(root, args.revision) as snapshot:
                data = snapshot.document()
        elif args.mei_action == "status":
            data = installation.operation_status(root, args.operation)
        else:
            data = installation.recover(root)
        if args.json:
            emit("installation", data)
        else:
            print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0
    if args.mei_action == "status":
        data = query_status(root)
        if args.json:
            emit("installation", data)
        else:
            print(f"离线实例 {data['root']}，修订 {data['revision']}")
            for package in data["installed"]:
                print("{id} {version} 修订 {revision}  {path}".format_map(package))
            print(f"已安装 {len(data['installed'])} 个包，保留 {len(data['retained'])} 份历史制品")
        return 0
    if args.recover_yanked and not (args.check_plan or args.apply_plan):
        raise MeiError("恢复撤回归档必须提供精确计划")
    binary = args.snapshot or args.root_id or args.target or args.check_plan or args.also_remove
    if args.apply_plan or args.operation is not None:
        if (
            not args.apply_plan
            or not args.operation
            or root is None
            or args.simulate
            or args.check_plan
            or args.snapshot
            or args.installed
            or args.trust_sha256
        ):
            raise MeiError(
                "提交需要 --root、--apply-plan 和 --operation，禁止模拟、旧归档授权或手工基线"
            )
        import time

        from mei.postinst import Approval

        args.mei_scope = "installation"
        result = apply(
            args.mei_action,
            args.requests,
            root=root,
            index=args.index,
            root_id=args.root_id,
            target=args.target,
            also_remove=args.also_remove,
            plan=args.apply_plan.read_bytes(),
            operation=args.operation,
            recover=args.recover_yanked,
            approvals=[Approval(value, time.time() + 300) for value in args.approve_postinst],
        )
        if args.json:
            emit("installation", result)
        else:
            print(f"操作 {result['operation']} 已确认，安装修订 {result['revision']}，未启动服务")
        return 0
    if args.approve_postinst:
        raise MeiError("--approve-postinst 仅用于 --apply-plan 提交")
    if binary and (args.trust_sha256 or not (args.simulate or args.check_plan)):
        raise MeiError("新格式请使用 --simulate、--check-plan 或 --apply-plan")
    if args.snapshot and args.root:
        raise MeiError("--snapshot 不能与 --root 合用")
    if args.check_plan and args.simulate:
        raise MeiError("--check-plan 不能与 --simulate 合用")
    if args.installed and (args.root or not (args.simulate or args.snapshot)):
        raise MeiError("--installed 仅用于手工模拟或快照，不能与 --root 或实际写入同时使用")
    if args.snapshot:
        from mei.package_contract import PackageRecord
        from mei.package_snapshot import InstalledSnapshot

        with InstalledSnapshot(
            args.snapshot.read_bytes(), (PackageRecord(p.read_bytes()) for p in args.installed)
        ) as snapshot:
            result = _preview(args, snapshot=snapshot)
    elif binary or args.simulate:
        result = _preview(args, root=None if args.installed else root)
    else:
        if root is None:
            raise MeiError("实际变更需要 --root 或 MEI_ROOT 指定离线实例，预览请用 --simulate")
        args.mei_scope = "installation"
        result = apply(
            args.mei_action, args.requests, root=root, trusted=args.trust_sha256, index=args.index
        )
    errors = result["diagnostics"]
    if args.json:
        emit(args.mei_scope, {k: v for k, v in result.items() if k != "diagnostics"}, errors)
    elif "plan" in result:
        for change in result.get("changes", []):
            print(
                " → ".join(
                    package_label(item) for item in (change["before"], change["after"]) if item
                )
            )
            if change["postinst"]:
                task = result["postinst"][change["id"]]
                print("  postinst 需要隔离执行与单独授权")
                print(json.dumps(task, ensure_ascii=False, indent=2))
        for error in errors:
            print(f"[阻止] {error}", file=sys.stderr)
        print("仅预检，未安装。尚未确认 " + "、".join(result["unconfirmed"]))
    else:
        _print_change(result)
    return 1 if errors else 0


def _preview(args, *, root=None, snapshot=None):
    from mei.application.offline import apply, preview

    options = dict(
        index=args.index,
        root_id=args.root_id,
        target=args.target,
        snapshot=snapshot,
        also_remove=args.also_remove,
    )
    if args.check_plan:
        return apply(
            args.mei_action,
            args.requests,
            plan=args.check_plan.read_bytes(),
            root=root,
            recover=args.recover_yanked,
            **options,
        )
    return preview(
        args.mei_action,
        args.requests,
        root=root,
        installed=() if snapshot else args.installed,
        **options,
    )


def _print_change(result: dict) -> None:
    errors = result["diagnostics"]
    mode = "只读模拟" if result["simulate"] else "离线变更"
    print(f"{mode} {result['action']} ({result['target']})")
    if "root" in result:
        print(f"实例 {result['root']}，修订 {result['revision']}")
    if "index" in result:
        print("索引 {suite}  SHA-256 {sha256}".format_map(result["index"]))
        if commit := result["index"].get("commit"):
            print(f"Git 提交 {commit}")
        for name in result["skipped"]:
            print(f"保留 {name}，没有可用的同版或新版候选")
    prefix = "已" if result.get("applied") else "拟"
    label = {"add": "新增", "remove": "移除", "update": "更新"}[result["action"]]
    for change in result["changes"]:
        versions = [
            "{version} 修订 {revision}".format_map(item)
            for item in (change["before"], change["after"])
            if item
        ]
        print(f"{prefix}{label} {change['id']} {' → '.join(versions)}")
        for side, phases in (
            ("before", ("prerm", "postrm")),
            ("after", ("preinst", "postinst")),
        ):
            item = change[side]
            if item:
                role = "旧包" if side == "before" else "新包"
                if item["services"]:
                    print(f"  {role}服务定义 {', '.join(item['services'])}")
                for phase in phases if not result.get("applied") else ():
                    if phase in item["hooks"]:
                        print(f"  {role}声明 {phase}（未执行）")
    print(f"{prefix}变更 {len(result['changes'])} 个包，保留 {len(result['unchanged'])} 个包")
    for requirement in result["pending_python_requirements"]:
        print(f"待发行版核对 Python 依赖 {requirement}")
    if result["simulate"]:
        for key, sha in result.get("pending_trust", {}).items():
            print(f"{key} 新包维护脚本需要独立确认的 --trust-sha256 {sha}")
        for key, sha in result.get("pending_prerm", {}).items():
            print(f"{key} 旧包 prerm 需要本次独立确认的 --trust-sha256 {sha}")
    for error in errors:
        print(f"[阻止] {error}", file=sys.stderr)
    print("变更检查未通过。" if errors else "包组合检查通过。")
    if result.get("applied"):
        for receipt in result["receipts"]:
            print("{package} 已执行 {phase}".format_map(receipt))
        print("离线制品已提交，未启动或切换服务。")
        if "cleanup_pending" in result:
            print(f"卸载已提交，文件待清理 {result['cleanup_pending']}", file=sys.stderr)
    else:
        print("未改变安装选择，未执行维护脚本，未检查运行时激活条件。")
