# mei（梅）

待到山花烂漫时

`mei` 是 ghrah 的包管理器，面向组件开发者、智能体和系统维护者。命令按需执行，退出后不保留后台服务。在常规发行版中推荐包含以支持组件开发，新增组件，更新组件等维护功能，固定组件组合版本的发行版可以省去它。

该包管理器设计上包含了类似Linux发行版的软件包安装、依赖解析和更新系统等维护功能，也包含了类似Cargo等的项目管理功能。

当前预览版 `0.1.0a6` 以 [打包配方](ghrah/recipe.toml) 声明自身。Schema 3 使用独立验证的归档，支持本地目录与[签名渠道](docs/package-contracts.md#登记和同步签名渠道)。先模拟安装并保存计划，提交后从只读快照装配。发行工具链按各自的锁选择 mei 版本。运行时实例无需安装工具包。旧组件工程、Git 同步和 ZIP 命令仅保留给历史实例和仍在迁移的消费者。两代索引与安装根必须分开。

本版统一支持私网 HTTP 签名源的逐地址授权、设置模块描述校验和 Apple Silicon 系统包识别。`darwin-arm64` 可选用通用 wheel、macOS arm64 或 universal2 wheel。配方执行仍限于已支持的 Linux 和 Windows 环境。

配套 wheel 统一设置 `SOURCE_DATE_EPOCH=315532800` 并使用 `uv-build-constraints.txt`。在本仓库执行 `SOURCE_DATE_EPOCH=315532800 uv build --no-sources --wheel --build-constraints uv-build-constraints.txt`。工具链按锁文件校验 wheel 摘要。

## 在源码目录运行

准备 Python 3.15 和 uv，在本仓库根目录执行以下命令。

```sh
uv sync --locked
uv run --locked mei --help
uv run --locked mei --version
uv run --locked python -m mei --version
```

最后两条命令调用同一个入口。使用项目环境可以避免与宿主机上的同名命令混淆。上述操作无需启动 ghrah 实例或智能体。

## 从打包配方构建多个包

用 `mei recipe plan` 查看配方，`mei recipe build` 从受控来源离线构建并把每个包写入 `archives/`。已备好文件时可以先用 `mei recipe stage` 分包，再用 `mei recipe pack` 封装。带原生动作的构建需要可用的隔离后端和本地依赖缓存。

有工具或动作的配方默认使用 [MXC 1.3.0](docs/recipe.md#使用官方-mxc-执行器)。请在构建机的 `PATH` 中准备 Linux x86_64 的 `lxc-exec` 或 [Windows x64](docs/recipe.md#windows-x64-原生动作) 的 `wxc-exec.exe`，也可用 `--lxc-exec` 或 `--wxc-exec` 指定绝对路径。缺失、校验或隔离失败会终止构建。Linux 可用 `--bubblewrap` 显式选择旧后端。纯资源配方无需执行器。

新版 `.ghpkg` 使用 ar 和两份独立的 zstd 压缩流。`mei inspect` 和 `mei verify` 可脱离源码完整验包。`mei inspect --control-only` 只读取新版控制信息，载荷仍未校验。详见[配方构建与分包](docs/recipe.md)。新版索引可独立发布、同步、预览并核对精确计划，见[从软件源生成离线计划](docs/package-contracts.md#从软件源生成离线计划)。新版无脚本包可在独立根内[提交安装计划并读取快照](docs/package-contracts.md#提交无脚本安装计划)。Linux x86_64 上可单独[批准新版 postinst](docs/package-contracts.md#批准新版-postinst)。旧 ZIP 实例继续使用原有入口。要验证新版安装，请[保留旧实例并在独立根重建选择](docs/package-contracts.md#保留旧实例并在独立根重建选择)。

## 新建组件

`mei new <目录>` 先在临时目录调用原生工具，再把项目和 `component.toml` 放入新目录。即使已有目录为空也不会覆盖。以下示例假设已激活 mei 的环境。也可以在仓库根目录通过 `uv run --locked mei` 调用。

```sh
mei new counter --license Apache-2.0
mei new counter-web --toolchain pnpm
mei new counter-cli --toolchain cargo
mei check --component-manifest counter/component.toml
```

| 工具链 | 原生初始化 | `mei build` 默认交付物 |
| --- | --- | --- |
| `uv`（默认） | `uv init --package`，使用 Hatch 构建后端 | Python wheel |
| `pnpm` | `pnpm init --bare` 和 `pnpm pkg set`，生成最小包清单 | `pnpm pack` 生成的 `.tgz` |
| `cargo` | `cargo init --bin` | `cargo package --no-verify` 生成的 `.crate` 源码包 |

初始化不会执行构建、安装服务、修改父工作区成员列表或提交 Git。Node 模板仅包含包元数据，Rust 默认打包源码。如需交付前端目录或已编译的二进制文件，请按实际项目修改任务和制品声明。

## 接入已有项目

在项目内运行 `mei init`，或传入一个已存在的目录。它只新增 `component.toml`，不运行原生工具或项目脚本，也不改动原生清单、源码和锁文件。已有组件清单时直接报错。若同目录存在多份原生清单，用 `--toolchain` 明确选择。

```sh
mei init ./existing-python
mei init ./mixed --toolchain pnpm --id demo-web --version 1.2.0 --json
```

默认从 `pyproject.toml`、`package.json` 或 `Cargo.toml` 中读取包名并规范为小写短横线 ID。新项目默认使用目录名生成 ID。组件版本默认采用原生版本，缺省时为 `0.1.0`，Python 的 `1.2.3a1` 等预发布形式会转换为 `1.2.3-alpha.1`。无法转换为 SemVer 时请传 `--version`。`--id`、`--version`、`--license` 和 `--json` 两个命令均支持。省略 `--license` 时不推断组件授权，显式传入时仅声明组件授权，不改写原生许可。

在已有 Git 仓库内，任务的 `cwd` 按仓库根目录填写。独立新项目由使用者决定如何纳入 Git。正式构建前请先将项目文件和组件清单提交到同一个仓库。

## 检查和构建组件

[组件清单](component.toml) 使用 [Schema 4](src/mei/schemas/component-v4.json)。也支持 [Schema 3](src/mei/schemas/component-v3.json)、 [Schema 2](src/mei/schemas/component-v2.json) 和独立的[服务定义](src/mei/schemas/service-v2.json)。在本仓库可以先离线检查，再从固定 Git 提交构建出一个包含 wheel 和 `manifest.json` 的交付目录。

```sh
uv run --locked mei check --component-manifest component.toml --json
uv run --locked mei metadata --component-manifest component.toml
uv run --locked mei build --repo . --ref commit:HEAD --component-manifest component.toml --out dist/mei-component
```

输出目录必须尚不存在，未提交的更改不参与构建。`--ref` 也支持 `latest`、`branch:<名称>` 和 `tag:<名称>`。构建会执行所选仓库声明的任务，仅构建受信源码。涉及跨组件构建依赖时，由发行工具组织依赖顺序和制品传递。

在包含服务定义的项目中，按以下示例换成实际服务文件、注册表及动作名。

```sh
mei check --service-manifest services/demo.toml
mei protocol --service-manifest services/demo.toml --scheme item --registry actions.json --action get
```

`--registry` 读取离线 JSON。`--python` 和 `--node` 会由子进程加载受信代码，TypeScript 导出需要可用的 TypeScript 包。指定 `--out` 可批量写入 YAML，追加 `--check` 只比对现有文件。`mei protocol --help` 列出组件及发行版来源的选择方式。

## 将交付目录封装为系统包

`mei pack` 的输入是 `mei build` 生成的组件 Schema 4 或 3 交付目录。沿用上例的输出，可以制作一个没有维护脚本的系统包。

```sh
mei pack dist/mei-component --out dist/mei.ghpkg
mei inspect dist/mei.ghpkg
mei verify dist/mei.ghpkg
```

用 `--package-manifest` 显式传入包级声明。以下示例假设计数器已构建到 `dist/counter`，维护脚本位于 `counter/scripts/postinst.py`。在 `counter/package.toml` 中填写安装关系和脚本要求。

```toml
revision = 1
requires = [
  { id = "ghrah-kernel", version = "=0.1.0-alpha.0" },
  { id = "ghrah-observer-backend", version = "=0.1.0-alpha.0" },
]
conflicts = []

[hooks.postinst]
path = "scripts/postinst.py"
runner = "python3.15"
timeout_seconds = 5
writes = ["staging"]
```

```sh
mei pack dist/counter --package-manifest counter/package.toml --out dist/counter.ghpkg
mei inspect dist/counter.ghpkg --json
mei verify dist/counter.ghpkg --sha256 "$EXPECTED_SHA256"
```

- 省略 `--out` 时，在当前目录按 `<id>-<version>-<revision>-<target>.ghpkg` 命名。打包前检查交付目录，回读验证成功后才发布文件。同名文件不会被覆盖。相同输入字节与文件权限得到相同的归档。
- 省略 `--package-manifest` 时，修订号默认为 1，依赖、冲突和脚本均为空。组件身份、平台与授权沿用交付记录。构建依赖不自动成为安装依赖。安装关系支持 `=`、`>`、`>=`、`<`、`<=` 和逗号连接的 SemVer 约束。仅精确版本可附正整数 `revision` 作为修订下限。
- 脚本路径相对 `package.toml`，限 `scripts/` 下的 Python 文件，超时为正整数秒。`writes = []` 表示只读。`postinst` 可声明 `["staging"]`，`postrm` 可声明 `["derived"]` 表示旧版受管派生物。`preinst` 和 `prerm` 只允许只读。三个命令都不执行脚本。
- 对旧组件包，`inspect` 和 `verify` 都验证包结构、交付记录、脚本摘要和载荷，复用当前环境的制品检查规则，包括 wheel 与解释器的兼容性。`inspect` 还展示服务、安装关系和维护脚本。三条命令都支持 `--json`，其中 `data.package` 是包元数据，`data.manifest` 保留交付记录，`data.services` 按制品名列出服务定义。
- `EXPECTED_SHA256` 应来自独立可信渠道。省略 `--sha256` 时只检查内部一致性。通过检查不能证明发布者身份，也不表示依赖已满足或已获安装授权。

旧组件命令 `mei pack` 生成的 `.ghpkg` 使用 ZIP。`metadata/package.json` 描述包，`metadata/manifest.json` 逐字节保留原交付记录，`data/` 保存原交付相对路径下的文件，`scripts/` 只收录声明的脚本。当前仅支持普通文件，不支持符号链接或空目录制品。归档最多包含 16,384 个文件，总展开大小不超过 1 GiB，单份元数据、单个脚本和单个载荷文件分别限制为 8 MiB、1 MiB 和 512 MiB。

## 从旧版 unstable 索引按组件名安装

`unstable` 是实验软件源。以下安装示例和原有组件选版规则适用于旧版 `component-index/1`。新版 `package-index/2` 请使用独立目录和[精确计划](docs/package-contracts.md#提交无脚本安装计划)。Git 仓库的根目录包含 `index.json` 和 `pool/`。管理端可以登记多个本地仓库，每次只选一个默认源，避免在不同仓库之间隐式混选包。下面使用一个新的管理目录和一个空实例，假设当前目录下有一份可信的 `ghrah-index` 本地仓库。

```sh
unset MEI_INDEX
export MEI_HOME="$PWD/mei-client"
export MEI_ROOT="$PWD/offline"
mei source add local ./ghrah-index
mei source list
mei sync
mei index verify
mei index list
mei add -s ghrah
mei add ghrah
mei status
mei update -s
```

`MEI_HOME` 默认为 `~/.local/share/mei`。其中的 `sources.json` 记录软件源路径、分支、提交和索引摘要，`snapshots/` 保存核验过的索引和归档。多个 `MEI_ROOT` 可以共用管理端缓存。固定发行版可由外部的 Toolchain 从实例中装配，目标环境无需安装 mei。

- `mei source add NAME PATH [--branch unstable]` 登记本地 Git 仓库。第一个源自动成为默认源。`mei source use NAME` 切换默认，`mei source remove NAME` 仅移除配置，移除默认源后需要重新指定默认。`mei source list --json` 可查看记录。
- `mei sync [NAME]` 只同步指定源或默认源。本地 Git 源读取指定分支的提交，忽略工作树改动。后续提交须为快进，撤回时保留原始条目和归档。完整验证通过后才切换快照。同步失败保留原选择，已同步的源可以离线使用。同步不会安装或更新组件。
- 临时使用工作树时，显式 `--index PATH` 优先于环境变量 `MEI_INDEX`，两者都优先于默认源。直接读取工作树会包括未提交的变更。含维护脚本的包仍需要单独授权。
- 指定索引后，裸名称始终按组件 ID 查找。用 `./file.ghpkg` 或明确路径选择本地文件。没有配置索引时保留原来的本地短文件名查找方式。
- `add` 按本机平台、SemVer 和包修订选择最高的未撤回候选，并按约束补齐缺少的依赖。已有组件和显式指定的归档保持固定。选定组合存在冲突时会停止，不会在所有版本之间自动回溯。
- `update` 只更新已安装组件，省略名称时检查全部已安装组件。不会自动降级或顺带新装其他组件。整批更新会核对最终依赖关系。`remove` 不依赖软件源。
- `index list` 读取索引元数据。`index verify` 核验所有归档。变更时会复核选中归档的大小、SHA-256、元数据和实际制品。索引摘要随变更记录保存。摘要可以发现内容变化，不能证明仓库来源或自动授权脚本。

### 固定与滚动成员

发行版组合包可以指定哪些成员允许独立更新。`mei inspect ./ghrah.ghpkg` 会标记固定归档和滚动成员。组合包的 `packages.json` 保存原始归档摘要，缺少 `rolling.json` 时全部固定。`rolling.json` 对每个开放成员保存基线版本、修订和交付接口摘要。允许的 SemVer 区间取自组合包的 `requires`。

```sh
mei sync
mei update -s ghrah
mei update ghrah
mei update -s ghrah-agentconf-client
mei update ghrah-agentconf-client
```

上述命令假定发行方已在当前源提供滚动组合和兼容的新版客户端。第一对命令切换组合策略。之后只需点名更新符合策略的成员。请先核对预览，再执行相应的写入命令。全量更新会同时考虑组合包的新版本。要长期保留固定策略，使用独立的源或分支。

- 固定成员须匹配归档摘要。点名替换会报告冲突，全量更新在组合约束未改变时保留原归档。
- 滚动成员允许保留基线原件或选用高于基线的兼容包。检查包括目标平台、服务定义、提供方声明、wheel 分发名和 `Requires-Dist`、Web 文件路径与维护脚本。服务定义等其余制品按交付记录精确比较。静态检查无法证明代码实际行为兼容。
- 模拟与写入共用检查。更新成功后只改变离线包选择。运行实例仍由发行版工具装配、预检和激活。

单独构建一个依赖已交付组件的新版包时，可用 `--input ID=DIR` 指定上游交付目录。名称与 `build.depends_on` 必须完全对应，多个输入可重复传参。下面的 `NEW_COMMIT` 指包含新版客户端的源码提交。

```sh
mei build --repo ./ghrah-v0.3.0 --ref "commit:$NEW_COMMIT" \
  --component-manifest examples/subject-project-v2/components/ghrah-agentconf-client.toml \
  --input ghrah-kernel=./dist/ghrah/components/ghrah-kernel --out ./dist/new-client
```

### 维护静态索引

在发布者的 `unstable` 工作目录中，使用 `mei index build --out . /path/to/packages/*.ghpkg` 初始化或追加归档。相同身份禁止不同内容。撤回时执行 `mei index build --out . --yank 整包摘要`，保留归档和历史记录。核验后在同一次 Git 提交中记录索引和归档。同一源只允许一个发布进程。仓库签名暂未实现。

## 管理离线实例

离线实例是一份单独的安装目录。第一次写入时选择一个空目录或尚不存在的路径。`--root 目录` 只对本次调用生效，也可以导出 `MEI_ROOT` 让后续命令都指向同一个实例。未指定实例时，实际变更会报错。这里使用独立的安装数据库，不会接管 Toolchain 管理的运行中系统。

以下为直接使用本地归档的示例，假设未设置 `MEI_INDEX`，当前目录已有 Kernel、Service Manager、Observer Backend 和计数器的归档。`add`、`update`、`inspect`、`verify` 和 `--installed` 都可省略 `.ghpkg`。例如 `ghrah-kernel` 优先查找 `ghrah-kernel.ghpkg`，也可匹配当前目录唯一的 `ghrah-kernel-0.1.0-alpha.0-1-linux-x86_64.ghpkg`。有多个版本时请填写明确的文件名。`remove` 使用包内组件 ID。

```sh
export MEI_ROOT="$PWD/offline"
mei add ghrah-kernel ghrah-service-manager
mei status

# 从数据库读取当前组合。单独添加计数器会报告缺少 Observer Backend。
mei add -s lab-counter
mei add -s ghrah-observer-backend lab-counter

# COUNTER_SHA256 来自独立确认的计数器归档记录。
mei add ghrah-observer-backend lab-counter --trust-sha256 "$COUNTER_SHA256"
mei status --json

# 通过明确的路径选择另一目录中的修订版
mei update -s ./next/ghrah-kernel ./next/ghrah-service-manager
mei update ./next/ghrah-kernel ./next/ghrah-service-manager
mei remove -s ghrah-kernel
mei remove lab-counter
mei remove ghrah-observer-backend ghrah-service-manager ghrah-kernel
```

安装会核验归档、还原组件交付目录并执行批准的维护脚本。`mei status --json` 的 `installed` 列出已选包，`path` 下有 `package.ghpkg`、`delivery/` 和可选的 `derived/`。第三方 Python 依赖装配、引导、启动和服务切换留给发行版及运行时。本次安装不会把 wheel 安装到调用者的 Python 环境。

`mei.sqlite3` 保存实例修订、归档身份、安装选择、已提交操作与脚本回执。整批变更成功后才提交选择，重复请求相同归档不会增加修订或重复运行脚本。更新保留旧制品，`status` 中的 `retained` 可查看旧目录。卸载回收该组件在此实例中当前和保留的制品及派生物，保留操作历史和用户数据。若进程在提交附近中断，下次实际写入会按提交记录清理暂存目录及已卸载的制品。请勿手工修改数据库或 `objects/` 内的文件。

### 带维护脚本的包

安装或更新含脚本的包时，每份新归档都要通过 `--trust-sha256` 显式授权，可重复传入。旧包声明 `prerm` 时，升级或移除还需再次传入旧归档的 `--trust-sha256`。若新包也含脚本，分别确认新旧两个摘要。摘要应从独立可信记录取得。仅对照刚读取的不明归档自身的摘要无法确认其来源。

先用 `-s --json` 查看 `prerm`、`pending_prerm` 和 `pending_trust`。前两项说明待撤下的脚本和本次尚未确认的旧归档，最后一项列出新归档。mei 会核对旧库中的成功安装计划、原归档和脚本。证据缺失、授权未确认或执行失败时，保留旧选择。根据诊断中的旧包摘要和原操作号核对记录，切勿删除旧库或手工清理制品。

本版支持 Linux 上的 Bubblewrap（`bwrap`）隔离执行 Python 3.15 脚本。`preinst` 和 `prerm` 只读，声明了 `staging` 的 `postinst` 可在临时工作目录生成普通文件。工作目录按文件名提供该包的服务定义，脚本从标准输入读取操作上下文，须返回含布尔值 `changed` 的 JSON 对象。执行最长 60 秒，非零退出、超时、回执错误、无法建立隔离都会阻止提交。暂不支持提交后执行的 `postrm`，含该声明的包会被拒绝。

## 从模板或能力查到实际包

`mei resolve` 在本地做只读预览。指定 `--root` 时以已有安装根为基线，省略时按空根推演。使用已核对的 `package-index/2` 和该快照对应的模板与提供记录。可传 `--index-sha256` 固定索引摘要。

```sh
mei resolve --index "$INDEX" --request "$REQUEST" --target linux-x86_64-gnu --json
mei --root "$ROOT" resolve --index "$INDEX" --request "$REQUEST" --target linux-x86_64-gnu
```

请求是一个本地 JSON 对象，允许组合以下数组。未提供的数组视为空。一个仅查系统包的请求可写成 `{"packages":["ghrah-subject"]}`。

| 字段 | 每项内容 |
| --- | --- |
| `agents` | 模板 `id`、正整数 `revision`、`members`。每个成员包含 `namespace`、`name`、`version`、完整 `member`、`type` 和 `ability_type`。无需提示词或配置 |
| `abilities` | 单独请求一个成员，字段同上。也可以用 `ability` 和 `version` 请求整份能力 |
| `packages` | 直接请求的包名 |
| `providers` | 每项固定 `ability`、`version`、提供包名 `provider`、包归档摘要 `package_sha256`、定义摘要 `digest` 和 `source`。成员列表 `members` 每项含 `member`、`kind`、`ability_type`。内置定义填 `builtin`、`kernel`，宿主声明填 `host`、`external` |
| `bindings` | 选定提供记录的前五个字段，精确到两个 SHA-256 摘要。绑定无效时停止，避免改选 |

同一能力的成员由一份定义满足，成员类型为 `operation`、`skill` 或 `mcp`。尚未确认多版本并存时拒绝同一能力的不同版本。提供方组合超过 256 种时先明确绑定。包求解器同时检查直接请求、现有安装、依赖、冲突和平台，包预检再核验变更的归档和组合锁。

JSON 响应中的 `data.selected.related` 是这次请求涉及的去重包名，`packages` 还保留原有安装。多个方案可行且没有唯一复用选择时，`selected` 为空，查看 `alternatives` 后补充绑定。输入中的能力与包映射由调用方提供并核实来源。此命令不能证明运行时登记、可执行性或成员授权，不会导入模板、安装包或签发执行计划。

## 模拟系统包变更

在 `add`、`remove` 或 `update` 上加 `--simulate` 或 `-s`，会以只读方式打开当前离线实例数据库，检查完整组合并输出拟变更。模拟不创建实例、不执行维护脚本、不下载依赖、不修改选择。未设置实例时默认从空组合开始。

还可用可重复的 `--installed` 指定一组假定已安装的归档。该选项只支持模拟，会覆盖 `MEI_ROOT`，不能与显式 `--root` 混用。例如下面的命令检查两个指定的归档，不读取实例数据库。

```sh
mei remove -s --installed ghrah-kernel --installed ghrah-service-manager ghrah-kernel
```

`add` 与 `update` 接受本地归档或已配置索引中的组件 ID，`remove` 接受一个或多个组件 ID。`add` 不替换已有组件，`update` 只更新基线中的组件。按 SemVer 优先级再按包修订号比较，不允许降级。相同归档重复加入不会产生变更。同一组件的版本优先级及修订号相同而摘要不同会报错。

- 每次检查变更后的全部组件，包括保留的组件。缺少 `requires`、版本或修订不满足、任一方的 `conflicts` 命中、目标与本机不兼容都会阻止变更。不会自动挑选版本或连带移除其他包。
- 依赖区间要包含相同基础版本的显式预发布条件，才能接受预发布包。例如 `>=0.1.0-alpha.0,<0.2.0` 接受 `0.1.0-alpha.2`。冲突直接按版本比较。SemVer 构建元数据不参与排序。
- 另按当前解释器检查 wheel 和组合内的 Python 依赖，未提供的外部 Python 依赖会列为待发行版核对。通过模拟只说明已检查的组合关系成立。第三方依赖装配、服务绑定、热更新与重启条件仍需另行验证。
- `--json` 输出 `scope = "simulation"`。`data.changes` 含拟变更包的前后版本、修订、摘要、服务和钩子，`data.unchanged` 列出保留的包。即使组合检查失败，也保留可计算的变更清单。调用者应同时检查退出码、`data.compatible`、`diagnostics` 和 `data.pending_python_requirements`。无效输入或操作无法组成提案时 `data` 为空。

## 测试与构建

```sh
uv run --locked pytest
uv run --locked pytest -o addopts=  # 含 uv、pnpm、Cargo 和 Bubblewrap 集成测试
uv run --locked ruff check .
uv run --locked ruff format --check .
uv build --wheel --build-constraints uv-build-constraints.txt
```

`uv build` 生成的 Python wheel 位于 `dist/`，供 Python 环境安装。

## 作为 v0.3.0 的可选命令组件交付

旧格式的[组件清单](component.toml) 用于兼容现有工程，遵循[组件声明规范](docs/component-manifest.md)。组件与命令名均为 `mei`。组件独立版本采用 SemVer，Python 包采用 PEP 440，例如 `0.1.0-alpha.6` 对应 `0.1.0a6`。构建先执行 `verify-identity`，核对名称、版本、许可和命令入口，再由 uv 生成唯一的 `wheel` 制品。它没有前置组件、服务定义、绑定、开机项或默认写权限。

发行方可在 Schema 4 发行版中选入固定提交。下面从受信本地仓生成 TOML 片段，先确认 HEAD 包含要交付的全部文件。共享发行版应使用所有构建机都能读取的仓库 URL。

```sh
printf '[components.mei]\nmanifest = "component.toml"\ngit = { url = "%s", commit = "%s" }\n' \
  "$(uv run --locked python -c 'from pathlib import Path; print(Path.cwd().as_uri())')" \
  "$(git rev-parse HEAD)"
```

发行方在自己的 `pyproject.toml` 中维护 `component-mei` 依赖组和 `uv.lock`，与本仓运行依赖核对。v0.3.0 的集成分支已提供该组。Toolchain 构建选入本组件的发行版时才导出这组依赖。离线检查如显示外仓待解析，需在完成构建后检查 `build-receipt.json` 的 `components.mei.producer_commit` 和 `runtime-plan.json` 的 `wheels.mei`。安装后用该代解释器执行 `python -I -m mei --version`。去掉外仓引用重新构建即可省略命令，服务与开机集合无需改变。

交付命令不会接管运行中的实例。对离线目录执行 `mei add` 只提交该目录内的包选择。切换运行代仍需 Toolchain 装配、安装和预检。不要把 `MEI_ROOT` 指向 Toolchain 的安装目录。

### 代码职责

| 入口或模块 | 职责 |
| --- | --- |
| `mei.cli`、`mei.adapters` | 独立入口和 Toolchain 共用组件命令的参数与执行逻辑。只有独立入口挂载软件源、索引和离线实例命令。终端适配器处理环境变量与输出。 |
| `mei.application.offline` | `query_status` 查询指定实例，`preview` 接受显式基线或只读实例，`apply` 要求明确的实例根目录。 |
| `mei.entity.selection`、`mei.simulation` | 前者判断版本、依赖、冲突与组合兼容性，后者核验候选并计算变更。Toolchain 重新装配时复用 `validate_selection`。 |
| `mei.installation` | 在 SQLite 写事务内读取最新基线、重新规划并提交选择，管理制品与维护脚本回执。 |

## 与 ghrah Toolchain 配合

`ghrah component` 下的 `new`、`init`、`pack`、`inspect`、`verify` 和 `protocol`，以及 `ghrah check` 和 `ghrah metadata` 的组件和服务入口、`ghrah build --component-manifest` 共用上述命令实现。发行版装配和实例管理由 Toolchain 负责。安装本组件无需注册服务或设置开机启动项。

## 许可证

[Apache-2.0](LICENSE)
