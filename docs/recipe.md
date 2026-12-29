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

### 原生动作的运行条件

当前原生动作要求 Linux 和可用的独立网络与 PID 命名空间。默认使用 `bwrap`，也可以[选择 MXC](#使用官方-mxc-执行器)。构建目标须与宿主匹配。纯资源配方可省去动作和工具。运行有动作的配方前，请先检查其来源和命令。运行环境允许工具写入挂载的本机依赖缓存，只应执行受信任的配方。

- 声明的工具必须能从 `PATH` 找到并响应 `--version`。系统工具和输入只读。在 `MEI_INPUTS` 下按来源名读取快照，在 `MEI_WORK` 下按来源名访问工作副本。`MEI_WORK` 下的 `recipe` 是配方目录的只读视图。原生工具应在工作副本中生成产物。
- 使用独立网络和进程命名空间。uv 和 pnpm 使用本机已有缓存，未准备好的依赖会导致失败。运行环境不转发调用方的凭据和代理。需要的额外环境变量用动作的 `env` 指定，不能覆盖固定变量，例如 `MEI_TARGET`、`MEI_INPUTS`、`MEI_WORK`、`PATH`。
- `prepare`、`build`、`check` 依次串行运行。每个动作直接接收 `argv`，上限为 600 秒，配方可以缩短。工具探测上限 30 秒。单个动作的合并输出上限为 1 MiB。超限、非零退出或目录越界会终止构建，命令报告出错动作与诊断，保留已有输出目录。
- 全部动作通过后，按正常暂存规则分包。输出根的 `build.json` 另记来源、原生锁和配方文件摘要、工具路径及版本、动作顺序、命令摘要和各包记录摘要。准备动作以单独参数引用 `../recipe/patches/` 中的补丁时，回执按参数顺序记录文件和摘要。脚本内部的操作顺序由脚本自身决定。

### 使用官方 MXC 执行器

Linux x86_64 默认直接使用 Bubblewrap。若要试用 MXC，在构建机上预备 [Microsoft MXC 1.3.0](https://github.com/microsoft/mxc/releases/tag/v1.3.0) 发行包中的 `x64/lxc-exec`，赋予执行权限。在 `build` 命令中传入它的绝对路径。执行器由构建者选择，配方不能指定。纯资源构建不会启动或加载执行器。

```sh
mei recipe build ./project --lxc-exec /opt/mxc/1.3.0/lxc-exec --out ./build/mxc
```

选择 MXC 后，mei 将工具探测和配方动作交给官方执行器，使用 `containment = "process"`。本次验证的 Linux 后端由 MXC 自行调用 Bubblewrap，构建机仍需安装 `bwrap`。mei 不再创建外层沙箱。每次启动都校验执行器 SHA-256，按同一文件描述符执行。校验、隔离或执行失败即停止，不回退重跑。`build.json` 的 `executor` 记录制品身份和请求的隔离类型。

**配方使用相对路径或环境变量。** 默认后端保留 `/work`、`/inputs` 和 `/home/build`。MXC 对本次构建的真实目录授权，`MEI_WORK`、`MEI_INPUTS` 和 `HOME` 的值随构建变化。请勿把临时绝对路径写进制品。以 `cwd = "main"` 为例，参数 `../recipe/patches/fix` 可直接读取只读补丁。脚本也可用 `Path(os.environ["MEI_INPUTS"]) / "main"` 读取输入快照。`argv` 中的变量名按字面量传递，mei 不替换参数中的路径或展开变量。

Linux 启动器先绑定父进程退出信号并核对调用方 PID，再原位执行官方 CLI。启动前丢失调用方时停止，运行期间调用方退出时由内核终止 CLI，工作进程树随 MXC 的隔离环境回收。mei 继续管理超时、输出限额与构建结果。此选项目前只验证了 Linux x86_64。

在源码仓运行双后端配方和生命周期测试时，可设置 `MEI_TEST_LXC_EXEC` 指向同一制品。这个变量只供测试使用。

```sh
MEI_TEST_LXC_EXEC=/opt/mxc/1.3.0/lxc-exec uv run --locked pytest -o addopts= \
  tests/test_recipe_build.py tests/test_recipe_mxc.py -k 'not offline_observer_twice'
```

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
