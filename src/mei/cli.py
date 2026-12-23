# SPDX-License-Identifier: Apache-2.0
"""独立组件命令。宿主 CLI 可复用参数声明与执行入口，无需搜索外部程序。"""

import argparse
import json
import logging
import os
import subprocess
import sys
from collections.abc import Sequence
from importlib.metadata import version
from pathlib import Path

from mei.errors import MeiError

PACKAGE_SUFFIX = ".ghpkg"


def register_projects(groups) -> None:
    """为独立 CLI 或宿主的组件子命令注册项目入口。"""
    from mei.project import TOOLCHAINS

    for action, help_text in (
        ("new", "用原生工具链在新目录创建组件项目"),
        ("init", "在已有项目中新增 component.toml"),
    ):
        cmd = groups.add_parser(action, help=help_text, description=help_text)
        if action == "new":
            cmd.add_argument("path", type=Path, help="尚不存在的项目目录")
        else:
            cmd.add_argument("path", type=Path, nargs="?", default=Path("."), help="默认当前目录")
        cmd.add_argument(
            "--toolchain",
            choices=TOOLCHAINS,
            help="原生工具链，新建默认 uv，已有项目自动识别",
        )
        cmd.add_argument("--id", help="组件 ID，默认从目录名或原生包名生成")
        cmd.add_argument("--version", help="组件 SemVer 版本，不修改原生包版本")
        cmd.add_argument("--license", help="显式声明组件 SPDX 许可证表达式")
        cmd.add_argument("--json", action="store_true", help="输出机器可读的结果和诊断")
        cmd.set_defaults(func=execute, mei_action=action, mei_scope="component")


def _register_sources(groups):
    source = groups.add_parser("source", help="管理本地 Git 软件源")
    actions = source.add_subparsers(dest="source_action", required=True)
    for action, label in (
        ("add", "登记本地 Git 仓库"),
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
        cmd.add_argument("--json", action="store_true")
        cmd.set_defaults(
            func=execute, mei_scope="source", mei_action="source", source_action=action
        )


def _source(args):
    from mei.sources import configure

    data = configure(
        args.source_action,
        getattr(args, "name", None),
        getattr(args, "path", None),
        getattr(args, "branch", "unstable"),
    )
    if args.json:
        print(
            json.dumps(
                {"schema": 1, "scope": "source", "data": data, "diagnostics": []},
                ensure_ascii=False,
            )
        )
    elif not data["sources"]:
        print("尚未配置软件源")
    else:
        for name, source in data["sources"].items():
            mark = "*" if name == data["active"] else " "
            commit = source["commit"] or "未同步"
            print(f"{mark} {name}  {source['path']}  {source['branch']}  {commit}")
    return 0


def _register_index(groups) -> None:
    cmd = groups.add_parser("index", help="生成、列出或核验本地 unstable 索引")
    actions = cmd.add_subparsers(dest="index_action", required=True)
    for action, label in (
        ("build", "向索引追加已验证的包"),
        ("list", "列出索引版本"),
        ("verify", "核验索引及全部归档"),
    ):
        sub = actions.add_parser(action, help=label)
        if action == "build":
            sub.add_argument("--out", type=Path, required=True, help="索引仓库根目录")
            sub.add_argument("packages", type=Path, nargs="+")
        else:
            sub.add_argument(
                "--index", type=Path, help="索引目录，依次默认 MEI_INDEX、已同步的软件源"
            )
        sub.add_argument("--json", action="store_true")
        sub.set_defaults(func=execute, mei_scope="index", mei_action="index")


def _index(args: argparse.Namespace) -> int:
    from mei.index import build_index
    from mei.sources import selected_index

    if args.index_action == "build":
        index = build_index(args.out, args.packages)
    else:
        index = selected_index(args.index)
        if not index:
            raise MeiError("请配置软件源或用 --index 或 MEI_INDEX 指定索引仓库根目录")
        if args.index_action == "verify":
            index.verify()
    if args.json:
        data = {**index.summary(), "packages": index.entries}
        print(
            json.dumps(
                {"schema": 1, "scope": "index", "data": data, "diagnostics": []}, ensure_ascii=False
            )
        )
    else:
        print(f"unstable  {len(index.entries)} 份归档  SHA-256 {index.digest}")
        if args.index_action == "list":
            for entry in index.entries:
                label = "{id} {version} 修订 {revision} ({target})".format_map(entry["package"])
                print(label + (" 已撤回" if entry["yanked"] else ""))
        else:
            print("已核验全部归档")
    return 0


def _register_changes(groups) -> None:
    status = groups.add_parser("status", help="查看离线实例的安装修订与选定软件包")
    status.add_argument("--root", type=Path, default=argparse.SUPPRESS, help="离线实例根目录")
    status.add_argument("--json", action="store_true")
    status.set_defaults(func=execute, mei_action="status", mei_scope="installation")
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
            "--trust-sha256",
            action="append",
            default=[],
            metavar="DIGEST",
            help="允许该受信归档的维护脚本在隔离环境执行，可重复",
        )
        cmd.add_argument(
            "--installed",
            type=Path,
            action="append",
            default=[],
            metavar="FILE",
            help="仅用于手工模拟已安装包，可重复，与 --root 互斥",
        )
        if action != "remove":
            cmd.add_argument(
                "--index", type=Path, help="unstable 索引目录，依次默认 MEI_INDEX、已同步的软件源"
            )
        cmd.add_argument(
            "requests",
            nargs="*" if action == "update" else "+",
            metavar="ID" if action == "remove" else "ID或路径",
            help="要移除的组件 ID"
            if action == "remove"
            else "组件 ID 或本地包路径，update 省略时检查全部已安装组件",
        )
        cmd.add_argument("--json", action="store_true", help="输出机器可读的变更和诊断")
        cmd.set_defaults(func=execute, mei_action=action, mei_scope="simulation")


def _change(args: argparse.Namespace) -> int:
    from mei.installation import change, status
    from mei.simulation import simulate

    root = args.root or os.environ.get("MEI_ROOT")
    if args.mei_action == "status":
        if not root:
            raise MeiError("请用 --root 或 MEI_ROOT 指定离线实例")
        data = status(Path(root))
        if args.json:
            print(
                json.dumps(
                    {"schema": 1, "scope": "installation", "data": data, "diagnostics": []},
                    ensure_ascii=False,
                )
            )
        else:
            print(f"离线实例 {data['root']}，修订 {data['revision']}")
            for package in data["installed"]:
                print("{id} {version} 修订 {revision}  {path}".format_map(package))
            print(f"已安装 {len(data['installed'])} 个包，保留 {len(data['retained'])} 份历史制品")
        return 0
    if args.installed and (args.root or not args.simulate):
        raise MeiError("--installed 仅用于手工模拟，不能与 --root 或实际写入同时使用")
    from mei.sources import selected_index

    index = None
    if args.mei_action in {"add", "update"}:
        index = selected_index(args.index)
        if not index and not args.requests:
            raise MeiError("更新全部组件需要已同步的软件源、--index 或 MEI_INDEX")
    if args.simulate and (args.installed or not root):
        result = simulate(args.mei_action, args.installed, args.requests, index=index)
    else:
        if not root:
            raise MeiError("实际变更需要 --root 或 MEI_ROOT 指定离线实例，预览请用 --simulate")
        if not args.simulate:
            args.mei_scope = "installation"
        result = change(
            Path(root),
            args.mei_action,
            args.requests,
            simulate=args.simulate,
            trusted=args.trust_sha256,
            index=index,
        )
    errors = result.pop("diagnostics")
    if args.json:
        print(
            json.dumps(
                {"schema": 1, "scope": args.mei_scope, "data": result, "diagnostics": errors},
                ensure_ascii=False,
            )
        )
    else:
        mode = "只读模拟" if args.simulate else "离线变更"
        print(f"{mode} {args.mei_action} ({result['target']})")
        if "root" in result:
            print(f"实例 {result['root']}，修订 {result['revision']}")
        if "index" in result:
            print("索引 {suite}  SHA-256 {sha256}".format_map(result["index"]))
            if commit := result["index"].get("commit"):
                print(f"Git 提交 {commit}")
            for name in result["skipped"]:
                print(f"保留 {name}，没有可用的同版或新版候选")
        prefix = "已" if result.get("applied") else "拟"
        label = {"add": "新增", "remove": "移除", "update": "更新"}[args.mei_action]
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
        if args.simulate:
            for key in result.get("pending_trust", {}):
                print(f"{key} 含维护脚本，实际安装需要独立确认的 --trust-sha256")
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
    return 1 if errors else 0


def register_package_commands(groups) -> None:
    """向独立入口或宿主注册同一组离线包命令。"""
    for action, help_text in (
        ("pack", "将组件交付目录封装为 .ghpkg"),
        ("inspect", "核验并查看软件包内容、安装关系和维护脚本"),
        ("verify", "验证归档和制品，可对照外部 SHA-256"),
    ):
        cmd = groups.add_parser(action, help=help_text, description=help_text)
        if action == "pack":
            cmd.add_argument("delivery", type=Path, help="含 manifest.json 的组件构建输出目录")
            cmd.add_argument(
                "--package-manifest", type=Path, help="补充安装关系与脚本的 package.toml"
            )
            cmd.add_argument(
                "--out", type=Path, help="输出 .ghpkg 路径，默认在当前目录按包身份命名"
            )
        else:
            cmd.add_argument("path", type=Path, help=".ghpkg 文件")
            if action == "verify":
                cmd.add_argument("--sha256", help="从可信来源获得的整个归档的 SHA-256")
        cmd.add_argument("--json", action="store_true", help="输出机器可读的结果和诊断")
        cmd.set_defaults(func=execute, mei_action=action, mei_scope="package")


def _package(args: argparse.Namespace) -> int:
    from mei.package import inspect_package, pack

    action = args.mei_action
    if action == "pack":
        result = pack(
            args.delivery.expanduser(),
            args.package_manifest.expanduser() if args.package_manifest else None,
            args.out.expanduser() if args.out else None,
        )
    else:
        result = inspect_package(args.path.expanduser(), getattr(args, "sha256", None))
    if args.json:
        print(
            json.dumps(
                {"schema": 1, "scope": "package", "data": result, "diagnostics": []},
                ensure_ascii=False,
            )
        )
        return 0
    meta = result["package"]
    manifest = result["manifest"]
    print("{id} {version} 修订 {revision} ({target})".format_map(meta))
    print(f"文件 {result['path']}")
    print(f"SHA-256 {result['sha256']}")
    if action == "inspect":
        print(f"许可证 {manifest.get('license', '未声明')}")
        print(f"源提交 {manifest['commit']}")
        for key, artifact in manifest["artifacts"].items():
            print(f"制品 {key} ({artifact.get('format', artifact['kind'])}) {artifact['path']}")
        for service in result["services"].values():
            print(f"服务 {service['id']}")
            for scheme, spec in service["schemes"].items():
                print(f"  {scheme} ({spec['contract']}) {', '.join(spec['actions'])}")
        for field, label in (("requires", "依赖"), ("conflicts", "冲突")):
            for item in meta[field]:
                revision = f" 修订 ≥ {item['revision']}" if "revision" in item else ""
                rule = result.get("selection", {}).get(item["id"]) if field == "requires" else None
                mode = ""
                if rule:
                    mode = "（滚动）" if "interface_sha256" in rule else "（固定归档）"
                print(f"{label} {item['id']} {item['version']}{revision}{mode}")
        if not meta["hooks"]:
            print("无维护脚本")
        for name, hook in meta["hooks"].items():
            writes = ", ".join(hook["writes"]) or "只读"
            print(
                f"维护脚本 {name} {hook['path']} ({hook['runner']}, "
                f"{hook['timeout_seconds']}s, {writes})"
            )
            print(f"  SHA-256 {hook['sha256']}")
    if action == "pack":
        print("打包完成，已回读验证。")
    if result["digest_matched"]:
        print("归档 SHA-256 与预期一致。")
    print("包结构与内容校验通过，依赖待解析。未验证发布者身份，未执行脚本。")
    return 0


def add_manifest_options(parser: argparse.ArgumentParser):
    """返回互斥组，允许发行工具追加发行版入口。"""
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--component-manifest", type=Path, help="组件清单 Schema 2 或 3")
    source.add_argument("--service-manifest", type=Path, help="独立服务定义 Schema 1")
    parser.add_argument("--json", action="store_true")
    return source


def add_build_options(build: argparse.ArgumentParser):
    """声明构建源码和组件交付位置。"""
    build.add_argument("--repo", help="源码仓库路径（优先于环境变量 GHRAH_MONOREPO_ROOT）")
    build.add_argument(
        "--ref",
        help="要构建的源码版本：latest、branch:<名称>、tag:<名称> 或 commit:<提交编号>；"
        "默认 latest",
    )
    build.add_argument("--out", required=True, help="组件或发行版交付目录")
    build.add_argument(
        "--input",
        action="append",
        default=[],
        metavar="ID=DIR",
        help="单组件构建所需的上游组件交付目录，可重复",
    )
    build_source = build.add_mutually_exclusive_group(required=True)
    build_source.add_argument("--component-manifest", help="所选提交中相对仓根的组件 TOML")
    return build_source


def register_protocol(groups) -> None:
    """在宿主给出的命令组下注册协议生成和校验。"""
    cmd = groups.add_parser(
        "protocol",
        help="从注册表和服务清单生成单动作 YAML",
        description="从处理器导出动作说明。--python 和 --node 在子进程中加载受信代码。",
    )
    source = cmd.add_mutually_exclusive_group(required=True)
    source.add_argument("--component-manifest", type=Path, help="组件清单，读取静态服务定义")
    source.add_argument("--service-manifest", type=Path, help="服务定义 TOML")
    source.add_argument("--distribution-manifest", type=Path, help="按发行版选中入口")
    cmd.add_argument("--service", help="组件的服务 ID 或发行版中的服务名")
    cmd.add_argument("--scheme", required=True, help="服务内的 Scheme 名")
    cmd.add_argument("--feature", help="仅显示指定的 Observer 配置")
    handlers = cmd.add_mutually_exclusive_group(required=True)
    handlers.add_argument("--python", type=Path, help="受信 Python 注册表文件")
    handlers.add_argument("--node", type=Path, help="受信 Node 注册表文件或 TypeScript 源文件")
    handlers.add_argument("--registry", type=Path, help="离线 JSON 注册表，不执行组件代码")
    cmd.add_argument("--symbol", default="handlers", help="导出符号名，默认 handlers")
    cmd.add_argument("--python-bin", help="组件的 Python 解释器，需安装 Pydantic 2")
    cmd.add_argument("--supplement", type=Path, help="补充语义和约束的 YAML 文件")
    cmd.add_argument("--action", help="只生成一个动作，省略 --out 时输出至标准输出")
    cmd.add_argument("--out", type=Path, help="生成目录，按服务名/Scheme/动作名.yaml 组织")
    cmd.add_argument("--check", action="store_true", help="只比对现有文件，不写入")
    cmd.add_argument("--complete", action="store_true", help="要求注册表覆盖整个 Scheme")
    cmd.set_defaults(func=execute, mei_action="protocol")


def manifest_scope(args: argparse.Namespace) -> str:
    """识别互斥清单参数选择的诊断范围。"""
    for scope in ("component", "service", "distribution"):
        if getattr(args, f"{scope}_manifest", None) is not None:
            return scope
    raise MeiError("请选择组件、服务或发行版清单")


def show_manifest(args: argparse.Namespace) -> int:
    """输出清单检查结果和已解析的静态元数据。"""
    scope = manifest_scope(args)
    if scope == "component":
        from mei.component import load_component

        path = args.component_manifest.expanduser().resolve()
        data = load_component(path).metadata()
    elif scope == "service":
        from mei.service import load_service

        path = args.service_manifest.expanduser().resolve()
        data = load_service(path)
    elif scope == "distribution":
        from mei.distribution import load_distribution

        manifest = load_distribution(args.distribution_manifest)
        path, data = manifest.path, manifest.metadata()
    if args.json or args.command == "metadata":
        print(
            json.dumps(
                {
                    "schema": 1,
                    "scope": scope,
                    "data": data,
                    "diagnostics": [],
                },
                ensure_ascii=False,
            )
        )
    else:
        print(f"配置文件检查通过: {path}")
        if scope == "distribution":
            pending = data["unresolved_components"] + data["unresolved_service_definitions"]
            if pending:
                print(f"待核对交付物的引用: {', '.join(sorted(set(pending)))}")
        print("本次仅检查配置，未启动组件或设置组件连接，也未授予 Agent 权限。")
    return 0


def build_source(args: argparse.Namespace) -> tuple[Path, str]:
    """把两种构建入口的源码参数固定到本地提交。"""
    from mei.source import RefSource, resolve_commit

    repo_arg = args.repo or os.environ.get("GHRAH_MONOREPO_ROOT")
    if not repo_arg:
        raise MeiError("构建请用 --repo 指定源码仓库，或设置环境变量 GHRAH_MONOREPO_ROOT")
    repo = Path(repo_arg).expanduser()
    if not repo.is_dir():
        raise MeiError(f"源码仓库路径不存在: {repo}")
    return repo, resolve_commit(repo, RefSource.parse(args.ref))


def _build(args: argparse.Namespace) -> int:
    repo, commit = build_source(args)
    if getattr(args, "no_cache", False) or getattr(args, "cache_dir", None):
        raise MeiError("--no-cache 和 --cache-dir 仅用于发行版构建")
    from mei.component_build import build_component

    out_dir = Path(args.out).expanduser()
    inputs = {}
    for value in args.input:
        key, _, path = value.partition("=")
        if not key or not path or key in inputs:
            raise MeiError("--input 需要不重复的 ID=DIR")
        inputs[key] = Path(path).expanduser().resolve()
    record = build_component(repo, commit, args.component_manifest, out_dir, inputs=inputs)
    print(f"组件构建完成: {record['id']} {record['version']} → {out_dir}")
    return 0


def execute(args: argparse.Namespace) -> int:
    """运行一次已解析的命令，统一独立 CLI 和嵌入调用的输出与退出码。"""
    try:
        if args.mei_action == "source":
            return _source(args)
        if args.mei_action == "index":
            return _index(args)
        if getattr(args, "mei_scope", None) in {"simulation", "installation"}:
            return _change(args)
        if getattr(args, "mei_scope", None) == "package":
            return _package(args)
        if args.mei_action in {"new", "init"}:
            from mei.project import initialize

            result = initialize(
                args.path,
                create=args.mei_action == "new",
                toolchain=args.toolchain,
                component_id=args.id,
                version=args.version,
                license_expression=args.license,
            )
            if args.json:
                print(
                    json.dumps(
                        {"schema": 1, "scope": "component", "data": result, "diagnostics": []},
                        ensure_ascii=False,
                    )
                )
            else:
                print(
                    f"组件 {result['id']} 已初始化（{result['toolchain']}）: {result['manifest']}"
                )
            return 0
        if args.mei_action == "protocol":
            from mei.protocol.generate import generate

            return generate(args)
        if args.mei_action == "build":
            return _build(args)
        return show_manifest(args)
    except (MeiError, OSError, ValueError, subprocess.SubprocessError) as exc:
        if getattr(args, "json", False):
            print(
                json.dumps(
                    {
                        "schema": 1,
                        "scope": getattr(args, "mei_scope", None) or manifest_scope(args),
                        "data": None,
                        "diagnostics": [str(exc)],
                    },
                    ensure_ascii=False,
                )
            )
        else:
            print(f"[错误] {exc}", file=sys.stderr)
        return getattr(exc, "exit_code", 1)


def main(argv: Sequence[str] | None = None) -> int:
    """解析独立命令行，返回退出状态。"""
    parser = argparse.ArgumentParser(
        prog="mei",
        description=f"ghrah 组件开发与系统包管理工具（{PACKAGE_SUFFIX}）",
        allow_abbrev=False,
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {version('mei')}")
    parser.add_argument("-v", "--verbose", action="store_true", help="显示调试日志")
    parser.add_argument(
        "-s", "--simulate", action="store_true", help="只读模拟 add、remove 或 update"
    )
    parser.add_argument("--root", type=Path, help="离线实例根目录，默认 MEI_ROOT")
    groups = parser.add_subparsers(dest="command")
    _register_changes(groups)
    _register_sources(groups)
    _register_index(groups)
    register_projects(groups)
    register_package_commands(groups)
    for command in ("check", "metadata"):
        manifest = groups.add_parser(command, help="离线检查或查看组件和服务清单")
        add_manifest_options(manifest)
        manifest.set_defaults(func=execute, mei_action=command)
    build = groups.add_parser("build", help="从固定提交构建组件")
    add_build_options(build)
    build.set_defaults(func=execute, mei_action="build")
    register_protocol(groups)
    args = parser.parse_args(argv)
    if args.root and getattr(args, "mei_scope", None) not in {"simulation", "installation"}:
        parser.error("--root 仅适用于系统包变更或 status")
    if args.simulate and getattr(args, "mei_scope", None) != "simulation":
        parser.error("--simulate 仅适用于 add、remove、update")
    if not args.command:
        parser.print_help()
        return 0
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.WARNING)
    return args.func(args)
