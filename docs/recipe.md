# 配方构建与分包

打包工程在项目根目录的 `ghrah/recipe.toml` 中声明来源、构建动作、暂存规则和输出包。一个工程可以生成多个包。[Observer 示例](../tests/fixtures/packaging/project/ghrah/recipe.toml)使用 `kind = "packaging"` 和 `schema = 3`。示例的 wheel 和网页只用于核对文件分配。

## 从样本生成两包

在 mei 仓库根目录执行下面的命令。输出目录须不存在或为空。单目标工程可省略 `--target`，多目标工程须明确选择。

```sh
project=tests/fixtures/packaging/project
uv run --locked mei recipe plan "$project" --target linux-x86_64 --json
uv run --locked mei recipe stage "$project" --out build/observer --json
```

也可以直接传入 `ghrah/` 内的配方文件路径。命令不会向上查找清单。`plan` 只读配方，报告生效的包、工具声明和动作顺序。它不检查工具是否安装，也不证明输入文件已备齐。

`stage` 读取已备好的本地文件。若选中的配方含构建动作，须显式加 `--prebuilt`，结果中的 `skipped_actions` 列出跳过的动作。两条命令都不拉取 Git 来源，不运行构建动作或维护脚本。请使用内容稳定的本地输入，输出目录宜放在来源之外。

## 从来源到包内路径

1. `[sources.main]` 以工程内的本地目录为根。可用 `include` 限定可见路径。`recipe/` 单独指向 `ghrah/`。普通来源不能绕过这个边界读取打包目录。
2. `[[stage]]` 把来源映射到暂存树。例如 `main/wheels/*.whl` 到 `lib/observer/` 要求在文件名处使用一个星号，且恰好匹配一个普通文件。以斜杠结尾的目录递归收集可见文件，包含隐藏文件。链接、特殊文件和目标冲突会阻断暂存。
3. 每个包用 `files` 认领暂存路径。所有文件都须归属一个包，漏领或重复认领均失败。目录声明的成员表必须与实际文件一致。普通文件可以不命名。包内引用用 `name`，对外引用用 `export` 并标明格式，两者在同一包内不能重名。

## 读懂结果

`stage/` 保留全部八份文件。`packages/ghrah-observer-backend/data/` 包含 wheel 与服务定义，`packages/ghrah-observer/data/` 包含四份壳文件和两份样式文件。每个包的 `control/files.json` 记录各文件路径、大小、模式和 SHA-256，`control/package.json` 给出包身份、关系、制品与文件表摘要。详见[系统包数据契约](package-contracts.md)。

`pending_requires` 列出本次输出尚未满足的依赖。这些依赖仍需在软件源中求解。暂存成功只说明当前文件通过分配和包内容校验。该目录没有可发布的来源证明，也没有生成可安装的 `.ghpkg`。

## 从源码离线构建

`mei recipe build` 对选中的本地来源和配方目录默认逐文件核对 Git 提交中的内容、路径和执行位。显式选择 `include` 后，选区外的本地修改不影响构建。缺文件、额外文件、链接和子模块会中止执行。允许从本机 Git 仓库路径或 `file://` 地址读取 `kind = "git"` 来源。必须给出完整提交 ID，`path` 可选取仓内子树。该命令不访问远端。先由维护者准备仓库和依赖缓存。

```sh
mei recipe build ./project --out ./result --json
mei recipe build ./project --development --out ./preview --json
```

第二条命令接受开发快照。Git 工作树使用受控文件和未被忽略的新增文件。没有 Git 仓库时，普通本地来源须用 `include` 列出输入。配方目录另行快照。回执用 `source_mode = "development"` 标识此类结果，不能作为发布锁。显式固定的 Git 来源始终从指定提交读取。

### 指定开发修订

要把本地修改作为一次独立升级交给测试安装根，同时指定 `--development` 和 `--development-revision N`。例如配方中 `revision = 5`，第一次和第二次构建分别生成 `r5-dev.1` 和 `r5-dev.2`。

```sh
mei recipe build ./project --development --development-revision 1 --out ./dev1 --json
# 修改源码后使用新序号
mei recipe build ./project --development --development-revision 2 --out ./dev2 --json
```

- 单用 `--development` 只接受工作树快照，保留配方中的包身份。若把改过内容的快照和同号正式包放入同一软件源，索引会拒绝同号重发。
- 序号由调用方指定，范围为 1 至 2147483647。mei 不查询软件源或分配序号。多包共用本次序号，各自保留配方版本、基线修订和依赖条件。构建不会改写配方。
- `build.json` 的 `development_revision`、命令 JSON 的 `data.build.development_revision` 和各包记录都保存本次序号。归档名例如 `demo-1.0.0-5-dev.2-linux-x86_64.ghpkg`。构建完成后仍需将归档加入软件源并同步。
- 同一版本下，下一正式修订 `r6` 高于所有 `r5-dev.N`。回到原来的 `r5` 属于降级。详见[正式修订与开发修订](package-contracts.md#正式修订与开发修订)。

### 原生动作的运行条件

构建目标须与宿主匹配。工具探测和原生动作默认使用[官方 MXC 执行器](#使用官方-mxc-执行器)。没有声明工具和动作的纯资源配方无需执行器。运行有动作的配方前，请先检查其来源和命令。运行环境允许工具写入挂载的本机依赖缓存，只应执行受信任的配方。

- 声明的工具必须能从 `PATH` 找到并响应 `--version`。系统工具和输入只读。在 `MEI_INPUTS` 下按来源名读取快照，在 `MEI_WORK` 下按来源名访问工作副本。`MEI_WORK` 下的 `recipe` 是配方目录的只读视图。原生工具应在工作副本中生成产物。
- 拒绝网络访问。uv 和 pnpm 使用本机已有缓存，未准备好的依赖会导致失败。运行环境不转发调用方的凭据和代理。需要的额外环境变量用动作的 `env` 指定，不能覆盖固定变量，例如 `MEI_TARGET`、`MEI_INPUTS`、`MEI_WORK`、`PATH`。
- `prepare`、`build`、`check` 依次串行运行。每个动作直接接收 `argv`，上限为 600 秒，配方可以缩短。工具探测上限 30 秒。单个动作的合并输出上限为 1 MiB。超限、非零退出或目录越界会终止构建，命令报告出错动作与诊断，保留已有输出目录。
- 全部动作通过后，按正常暂存规则分包。输出根的 `build.json` 另记来源、原生锁和配方文件摘要、工具路径及版本、动作顺序、命令摘要和各包记录摘要。准备动作以单独参数引用 `../recipe/patches/` 中的补丁时，回执按参数顺序记录文件和摘要。脚本内部的操作顺序由脚本自身决定。

### 使用官方 MXC 执行器

请先从 [Microsoft MXC 1.3.0](https://github.com/microsoft/mxc/releases/tag/v1.3.0) 发行包中准备对应宿主的执行器。mei 默认按宿主从 `PATH` 查找，也可以用下列参数指定绝对路径。执行器由构建者选择，配方不能指定。`--lxc-exec`、`--wxc-exec` 和 `--bubblewrap` 互斥。找不到执行器、摘要不符或隔离失败会终止构建，不会自动切换后端或在宿主裸跑。

#### Linux x86_64 原生动作

为 `x64/lxc-exec` 赋予执行权限。构建机需支持独立网络和 PID 命名空间。以下命令分别演示默认查找、指定路径和显式使用旧后端。

```sh
export PATH="/opt/mxc/1.3.0:$PATH"
mei recipe build ./project --out ./build/default
mei recipe build ./project --lxc-exec /opt/mxc/1.3.0/lxc-exec --out ./build/mxc
mei recipe build ./project --bubblewrap --out ./build/legacy
```

Linux 上 MXC 使用 `containment = "process"`。本次验证的 Linux 后端由 MXC 自行调用 Bubblewrap，构建机仍需安装 `bwrap`。mei 不再创建外层沙箱。每次启动都校验执行器 SHA-256，按同一文件描述符执行。校验、隔离或执行失败即停止，不回退重跑。`build.json` 的 `executor` 记录制品身份和请求的隔离类型。

**配方使用相对路径或环境变量。** 仅旧后端 `--bubblewrap` 保留 `/work`、`/inputs` 和 `/home/build`。MXC 对本次构建的真实目录授权，`MEI_WORK`、`MEI_INPUTS` 和 `HOME` 的值随构建变化。请勿把临时绝对路径写进制品。以 `cwd = "main"` 为例，参数 `../recipe/patches/fix` 可直接读取只读补丁。脚本也可用 `Path(os.environ["MEI_INPUTS"]) / "main"` 读取输入快照。`argv` 中的变量名按字面量传递，mei 不替换参数中的路径或展开变量。

Linux 启动器先绑定父进程退出信号并核对调用方 PID，再原位执行官方 CLI。启动前丢失调用方时停止，运行期间调用方退出时由内核终止 CLI，工作进程树随 MXC 的隔离环境回收。mei 继续管理超时、输出限额与构建结果。此选项目前只验证了 Linux x86_64。

在源码仓运行双后端配方和生命周期测试时，可设置 `MEI_TEST_LXC_EXEC` 指向同一制品。这个变量只供测试使用。

```sh
MEI_TEST_LXC_EXEC=/opt/mxc/1.3.0/lxc-exec uv run --locked pytest -o addopts= \
  tests/test_recipe_build.py tests/test_recipe_executor.py tests/test_recipe_mxc.py -k 'not offline_observer_twice'
```

#### Windows x64 原生动作

在非提权交互用户会话中准备 [Microsoft MXC 1.3.0](https://github.com/microsoft/mxc/releases/tag/v1.3.0) 的 `x64/wxc-exec.exe`。宿主需支持原生 ProcessContainer。配方须声明 `windows-x86_64` 目标。仅声明 Linux 的配方不会自动转换。默认查找 `PATH` 中的 `wxc-exec.exe`，也可指定 `--wxc-exec C:\build\mxc\wxc-exec.exe`。

将配方声明的工具放在专用目录，确保 `PATH` 能直接找到对应的 `.exe` 和配套运行文件。例如使用 `python3.15` 的配方需要可用的 `python3.15.exe`。工具目录会被授予只读权限，避免放入凭据和其他项目。用预先准备的独立缓存副本离线构建。以下路径仅为示例，按实际依赖选择变量。

```powershell
$env:PATH = "C:\build\tools;C:\build\mxc;" + $env:PATH
$env:UV_CACHE_DIR = "C:\build\cache\uv"
$env:pnpm_config_store_dir = "C:\build\cache\pnpm"
$env:pnpm_config_cache_dir = "C:\build\cache\meta"
mei recipe build .\project --out .\result
```

- 每次探测和动作都校验执行文件副本的 SHA-256。通过 `processcontainer` 运行，允许容器内使用 Win32k，隔离桌面，禁用剪贴板、输入注入和桌面控制。拒绝入站、出站及宿主回环。工具环境由 mei 显式构造。
- 临时盘符指向本次构建根，避免工具向上查找配置时访问宿主盘根。保留一个可用盘符（M 到 Z）。配方使用相对路径、`MEI_WORK` 和 `MEI_INPUTS`，不依赖盘符。来源副本、临时用户目录及显式选择的依赖缓存可写。未提供缓存时只用临时目录。pnpm 使用平铺依赖布局和文件复制，构建工具可能把不同的路径写入制品。
- 每次执行使用独立的 Windows Job Object。监督进程绑定 Job 和盘符后等待 mei 确认。管道断开、超时和输出超限均结束本次执行并尝试撤销盘符。强制终止整个监督链可能残留映射或临时文件。此功能只用于受信任的配方。
- 在源码仓中将 `MEI_TEST_WXC_EXEC` 设置为同一个官方执行器的绝对路径后，运行 `uv run --locked python tests/test_recipe_wxc.py`。需要 `python3.15.exe`。该环境变量不影响普通构建。

## 写入归档与独立验包

`mei recipe build` 在输出目录下生成 `archives/*.ghpkg`，并将编码器参数、大小与整包 SHA-256 记入 `build.json`。使用 `pending_requires` 核对未满足的外部依赖。只要一个包写入或回读失败，整组输出都不会移交。

如果已经执行前面的静态分包示例，可直接封装其 `packages/` 下的内容。`recipe pack` 不读取原工程，不执行动作，不为已备文件补造来源证明。输出目录须在分包目录之外，且为空或不存在。`archives.json` 与各包并列存放。

```sh
uv run --locked mei recipe pack build/observer --out build/archives --json
pkg=build/archives/ghrah-observer-backend-0.1.0-alpha.0-3-linux-x86_64.ghpkg
uv run --locked mei inspect "$pkg" --control-only --json
uv run --locked mei verify "$pkg" --json
```

将任意一个包复制到仅安装了 mei 的机器后，仍可用 `mei verify <文件> --sha256 <预期摘要>` 复核来源提供的原始字节。验包不执行包内程序。请从独立可信渠道取得预期值。

| 命令 | 检查范围 |
| --- | --- |
| `inspect --control-only` | 只适用于新版，检查 ar 布局、控制帧、包记录、文件表和脚本。`payload_verified=false`，不提供整包摘要 |
| `inspect` | 默认完整验包，并显示服务、公开制品、依赖和脚本 |
| `verify` | 完整验包，可核对整包摘要。新格式还会核验载荷单帧、受限 USTAR 头、内容、模式、声明目标及服务入口 |

新版写入器采用 `ghpkg-binary 1.0`，控制区和载荷区分别用单线程 zstd 19 级压缩。每次分发应保存首次确认的原始字节。编码器版本可能影响压缩结果，同一发布身份禁止换包。命令不会覆盖已有输出，跨软件源的历史身份核对由入源流程负责。

完整验包通过只能证明文件内容与记录一致。它不证明发布者身份、依赖满足、宿主解释器兼容或获得安装授权。使用独立目录[从软件源生成离线计划](package-contracts.md#从软件源生成离线计划)。旧组件安装入口拒绝新格式。
