# SPDX-License-Identifier: Apache-2.0
"""独立组件命令。宿主 CLI 可复用参数声明与执行入口，无需搜索外部程序。"""

import argparse
import logging
import os
import subprocess
import sys
from collections.abc import Sequence
from importlib.metadata import version
from pathlib import Path

from mei.adapters.console import emit
from mei.entity.revision import package_label, revision_text
from mei.errors import MeiError

PACKAGE_SUFFIX = ".ghpkg"


def register_projects(groups: argparse._SubParsersAction) -> None:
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


def register_package_commands(groups: argparse._SubParsersAction) -> None:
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
            if action == "inspect":
                cmd.add_argument(
                    "--control-only", action="store_true", help="仅预览新版控制区，不校验载荷"
                )
            if action == "verify":
                cmd.add_argument("--sha256", help="从可信来源获得的整个归档的 SHA-256")
        cmd.add_argument("--json", action="store_true", help="输出机器可读的结果和诊断")
        cmd.set_defaults(func=execute, mei_handler=_package, mei_action=action, mei_scope="package")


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
        result = inspect_package(
            args.path.expanduser(),
            getattr(args, "sha256", None),
            control_only=getattr(args, "control_only", False),
        )
    if args.json:
        emit("package", result)
        return 0
    meta = result["package"]
    print(package_label(meta))
    print(f"文件 {result['path']}")
    if "payload_verified" in result:
        print(f"许可证 {meta['license']}，载荷文件 {len(result['files'])} 项")
        if not result["payload_verified"]:
            print("仅控制区通过，载荷未校验。未验证发布者身份。")
            return 0
        for key in result["services"]:
            print(f"服务 {key}")
        for key in result["exports"]:
            print(f"公开制品 {key}")
    print(f"SHA-256 {result['sha256']}")
    if action == "inspect":
        if "manifest" in result:
            manifest = result["manifest"]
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
                revision = f" 修订 ≥ {revision_text(item)}" if "revision" in item else ""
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


def add_manifest_options(parser: argparse.ArgumentParser) -> argparse._MutuallyExclusiveGroup:
    """返回互斥组，允许发行工具追加发行版入口。"""
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--component-manifest", type=Path, help="组件清单 Schema 4（兼容 2、3）")
    source.add_argument("--service-manifest", type=Path, help="独立服务定义 Schema 2（兼容 1）")
    parser.add_argument("--json", action="store_true")
    return source


def add_build_options(build: argparse.ArgumentParser) -> argparse._MutuallyExclusiveGroup:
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


def register_protocol(groups: argparse._SubParsersAction) -> None:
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
        emit(scope, data)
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


def _register_recipe(groups: argparse._SubParsersAction) -> None:
    group = groups.add_parser("recipe", help="检查配方、离线构建和分包")
    actions = group.add_subparsers(dest="recipe_action", required=True)
    for action, description in (
        ("plan", "只读检查配方"),
        ("stage", "暂存并分配本地产物"),
        ("build", "离线构建、分包并生成归档"),
        ("pack", "从已分包目录生成归档"),
    ):
        cmd = actions.add_parser(action, help=description, allow_abbrev=False)
        cmd.add_argument("path", type=Path, nargs="?", default=Path("."), help="工程根或配方")
        if action != "pack":
            cmd.add_argument("--target", help="多目标工程须显式选择目标")
        if action != "plan":
            cmd.add_argument("--out", type=Path, required=True, help="新目录或空目录")
        if action == "build":
            executor = cmd.add_mutually_exclusive_group()
            executor.add_argument(
                "--bubblewrap",
                action="store_true",
                help="仅 Linux，显式使用旧版 Bubblewrap 挂载布局",
            )
            executor.add_argument(
                "--lxc-exec",
                type=Path,
                help="Linux x64 官方执行器绝对路径（默认从 PATH 查找 lxc-exec）",
            )
            executor.add_argument(
                "--wxc-exec",
                type=Path,
                help="Windows x64 执行器绝对路径（默认查找 PATH 中的 wxc-exec.exe，隔离桌面）",
            )
            cmd.add_argument(
                "--development", action="store_true", help="包含本地选区改动，标记为开发快照"
            )
            cmd.add_argument(
                "--development-revision",
                metavar="N",
                help="配合 --development 为本次各输出包指定开发序号（1 至 2147483647）",
            )
        if action == "stage":
            cmd.add_argument("--prebuilt", action="store_true", help="显式使用已备产物，跳过动作")
        cmd.add_argument("--json", action="store_true")
        cmd.set_defaults(func=execute, mei_handler=_recipe, mei_scope="recipe")


def _recipe(args: argparse.Namespace) -> int:
    from mei.application.packaging import build_recipe, plan_recipe, stage_static
    from mei.recipe import load_recipe

    if args.recipe_action == "pack":
        from mei.application.packaging import pack_recipe

        result = pack_recipe(args.path, args.out)
        if args.json:
            emit("recipe", result)
        else:
            print(f"已封装并回读 {len(result['archives'])} 个包，输出目录 {result['output']}")
        return 0
    recipe = load_recipe(args.path, target=args.target)
    if args.recipe_action == "plan":
        result = plan_recipe(recipe)
    elif args.recipe_action == "build":
        number = args.development_revision
        if number is not None and not (
            number.isascii() and number.isdecimal() and len(number) <= 10
        ):
            raise MeiError("--development-revision 必须是 1 至 2147483647 的十进制整数")
        result = build_recipe(
            recipe,
            args.out,
            development=args.development,
            development_revision=int(number) if number is not None else None,
            lxc_exec=args.lxc_exec,
            wxc_exec=args.wxc_exec,
            bubblewrap=args.bubblewrap,
        )
    else:
        result = stage_static(recipe, args.out, prebuilt=args.prebuilt)
    if args.json:
        emit("recipe", result)
        return 0
    print(f"目标 {recipe.target}")
    if "build" in result:
        print(f"离线构建 {result['build']['source_mode']}，已执行 {len(recipe.actions)} 个动作")
    elif recipe.actions:
        print(f"未执行动作 {', '.join(recipe.actions)}")
    for name, package in result["packages"].items():
        if args.recipe_action == "plan":
            print(f"{name} {package['version']} 修订 {revision_text(package)}")
        elif "development_revision" in package["record"]:
            record = package["record"]
            print(
                f"{name} {record['version']} r{revision_text(record)}  "
                f"{len(package['files'])} 个文件"
            )
        else:
            print(f"{name} 分配 {len(package['files'])} 个文件")
    for item in result["pending_requires"]:
        print(f"{item['package']} 待核对依赖 {item['requires']['id']}")
    if "archives" in result:
        print(f"已封装并回读 {len(result['archives'])} 个包，输出目录 {result['output']}/archives")
    elif "output" in result:
        print(f"分包完成，尚未封装归档。输出目录 {result['output']}")
    return 0


def execute(args: argparse.Namespace) -> int:
    """运行一次已解析的命令，统一独立 CLI 和嵌入调用的输出与退出码。"""
    try:
        if handler := getattr(args, "mei_handler", None):
            return handler(args)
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
                emit("component", result)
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
            emit(
                getattr(args, "mei_scope", None) or manifest_scope(args),
                getattr(exc, "detail", None),
                [str(exc)],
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
    from mei.adapters.offline import register

    register(groups, execute)
    from mei.adapters.ability_plan import register as register_resolve

    register_resolve(groups, execute)
    register_projects(groups)
    register_package_commands(groups)
    _register_recipe(groups)
    for command in ("check", "metadata"):
        manifest = groups.add_parser(command, help="离线检查或查看组件和服务清单")
        add_manifest_options(manifest)
        manifest.set_defaults(func=execute, mei_action=command)
    build = groups.add_parser("build", help="从固定提交构建组件")
    add_build_options(build)
    build.set_defaults(func=execute, mei_action="build")
    register_protocol(groups)
    args = parser.parse_args(argv)
    if args.root and getattr(args, "mei_scope", None) not in {
        "simulation",
        "installation",
        "resolution",
    }:
        parser.error("--root 仅适用于系统包变更、resolve 或 status")
    if args.simulate and getattr(args, "mei_scope", None) != "simulation":
        parser.error("--simulate 仅适用于 add、remove、update")
    if not args.command:
        parser.print_help()
        return 0
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.WARNING)
    return args.func(args)
