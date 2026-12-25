# 组件声明规范（Schema 4）

> 本文适用于现有组件构建与兼容入口。新系统包的记录、索引、安装快照与装配输入见[系统包数据契约](package-contracts.md)。两条路径独立判型。

组件是可以独立构建、交付和选择版本的单元。每个组件在自己的根目录维护一份 `component.toml`。包管理器 `mei` 负责解析这份声明，确定要构建什么、用哪些输入、交付哪些命名制品。一个组件交付至少一个制品，可以交付零到多份服务定义。

## 名称和身份

| 名称 | 作用域与写法 | 示例 |
| --- | --- | --- |
| `id` | 同一源码集合中一个 ID 对应一个组件根。新增官方组件建议用 `ghrah-<功能>`，纯 Web 组件可加 `-web`。已有名称及第三方命名保留 | `ghrah-subject`、`subject-project-web`、`mei` |
| `version` | 独立的 SemVer 版本。与 ID 一起选择组件版本，安装和复建还须核对来源及摘要 | `0.1.0-alpha.1` |
| `tasks.<键>` | 组件内唯一，按构建步骤命名 | `wheel`、`build-web` |
| `artifacts.<键>` | 组件内唯一，按交付物命名。外部引用必须带组件 ID | `wheel`、`web`、`notes` |
| 服务定义 ID | 在本组件版本内唯一。由服务声明给出，文件名为 `services/<id>.toml`。新建服务制品建议直接用定义 ID 作键 | `notes` |

ID 和以上表键均完整匹配 `^[a-z][a-z0-9]*(?:-[a-z0-9]+)*$`。用小写 ASCII 和单连字符分词，禁止下划线、点、连续或尾随连字符。不从路径、语言包名、显示名称、版本或运行实例名推导 ID。任务键和制品键分属不同表，可以同名。

已有制品键是消费契约。例如 `ghrah-kernel` 的 `definition` 指向 `names.toml`，发行版仍引用 `definition`。移动文件时保留这两个名称。改名须显式迁移清单引用、软件源和安装记录，验证旧版本回退。不可通过复制两份可编辑声明维持兼容。

## mei 解析的字段

新清单按 Schema 4 校验。旧版组件 3 仍按原版本解析。迁移时必须同时更改版本和任务结构，禁止混用旧字段。表中可选字段在使用相应功能时须满足各自条件。
组件本身的实现语言是中立的，但是当前对于组件的语言的支持还局限于Web与Python,后续会逐渐的增广

| 字段 | 要求与含义 |
| --- | --- |
| `kind`、`schema`、`id`、`version` | 必填。前两项固定为 `"component"` 和整数 `4` |
| `description`、`license` | 可选说明和 SPDX 许可表达式。缺省许可不代表已经授权。核对同一交付物的原生包元数据和规范化版本 |
| `build.depends_on` | 可选的构建前置组件 ID，不能自引或成环。语言内部依赖和锁定继续由原生项目管理 |
| `build.source_inputs` | Schema 允许省略。新增正式组件应显式列出非空、无重复的源码输入，覆盖原生清单、锁、构建脚本、源码、服务定义、配置和资源。mei 还会纳入组件清单本身 |
| `build.env_inputs` | 影响构建的环境变量名。使用时须有 `source_inputs`。不写入密钥或用户配置 |
| `tasks.<键>` | 有任务时声明 `phase` 和 `backend`。后端由 `id`、整数 `schema` 和按需提供的 `options` 组成。`tools` 描述所需工具，`cwd` 指定工作目录，`depends_on` 只指向本组件同阶段或更早阶段的任务。`prepare`、`build`、`check` 按阶段执行，检查任务不提供制品 |
| `artifacts.<键>` | 至少一项。`kind` 和 `path` 必填。`package` 必须写 `format`，如 `wheel`。`assets` 用消费方认识的格式标识资源。`executable`、`library` 要求 `target`，Linux 目标还要求 `abi` |
| `artifacts.<键>.task`、`destination` | 有任务时从对应任务输出目录选择 `path`，无任务时从源码根选择。`destination` 可指定交付内位置。禁止越界或让不同来源覆盖同一交付路径 |

源码根通常是 Git 仓库根。在多组件仓内，移动 `component.toml` 不会自动让源码路径改按组件目录解释。发行版对组件清单的引用另按发行版文件所在目录解析。核对相对路径时要同时检查这两处。

[任务定义](../src/mei/schemas/component-v4.json#/$defs/task)按后端及阶段检查参数。当前后端版本均为整数 1。未知后端、版本或选项会在执行前报错。

| 后端 ID | 阶段和 `backend.options` |
| --- | --- |
| `uv` | 准备阶段无选项。构建阶段必填 `member`，可用 `constraints` 指定约束文件 |
| `pnpm` | 准备阶段无选项。构建和检查阶段必填 `member`，可选 `script` |
| `command` | 三个阶段都使用非空 `argv` 数组，首项为可执行文件 |

从旧版迁移时，将 `build.uv_constraints` 移到每个 uv 构建任务的 `backend.options.constraints`。路径相对源码仓根，使用时必须指定 `build.source_inputs`。所有约束文件自动计入源码指纹。只要有一个 uv 构建任务未指定约束文件，发行版构建就会重新执行该组件。

## 两种合法交付

下例假定每个示例都在独立源码根，文件已按所列路径备齐。可用 `mei check --component-manifest component.toml` 检查声明。构建仍需真实源码、工具及依赖。

### 同时提供入口和服务定义

```toml
kind = "component"
schema = 4
id = "notebook"
version = "0.1.0"

[build]
source_inputs = ["pyproject.toml", "src", "services"]

[tasks.wheel]
phase = "build"
backend.id = "uv"
backend.schema = 1
backend.options.member = "notebook"

[artifacts.wheel]
kind = "package"
format = "wheel"
task = "wheel"
path = "notebook-*.whl"

[artifacts.notes]
kind = "assets"
format = "ghrah-service"
path = "services/notes.toml"
```

`ghrah-service` 只交付一份 TOML。该文件按 ghrah-service-manager 的《服务声明规范》声明入口、契约和动作，入口用 `artifact = "wheel"` 引用同组件制品。多个服务可以共享同一 wheel，各自交付独立的定义。配置默认值、配置 Schema 和配置文件分别用 `toml-defaults`、`json-schema`、`config-file` 制品交付。

### 只提供静态资源

```toml
kind = "component"
schema = 4
id = "notebook-web"
version = "0.1.0"

[build]
source_inputs = ["web"]

[artifacts.web]
kind = "assets"
format = "web-assets"
path = "web"
```

此组件没有服务定义。资源由发行版选配给明确的宿主。`web-assets` 仅在消费端支持时使用。禁止为了展示、安装或启用资源生成空服务、占位动作或内核身份。命令行工具、引导程序、共享库也可无服务定义，应按具体制品类型区分。

## 校验和交接

1. mei 对照[组件 Schema](../src/mei/schemas/component-v4.json)和[基础类型](../src/mei/schemas/toml-types-v1.json)检查结构、名称、输入、任务图和制品归属。一个服务源文件仅允许一个组件提供。拒绝重复定义、缺失文件、错误格式和跨组件入口。
2. 服务格式与语义由服务管理器负责。mei 在开发、构建和验包时通过[服务适配器](../src/mei/service.py)调用同版离线规则，核对入口与配置引用能在本包解析。`service_contract.py`、`schemas/service-v1.json`、`schemas/service-v2.json` 和 `_service_pin.py` 由管理器的 `tools/export_service_contract.py` 同步，禁止单独编辑副本。构建环境无需安装内核或管理器。组件清单不得嵌入 `providers`、`schemes`、服务动作表或启动策略。构建工具选项不可写入服务定义。
3. 发行版选择组件和定义制品，指定实例、依赖绑定、授权、部署配置和开机集合。打包或安装成功只证明交付完成。服务管理器和内核分别确认就绪与实际登记，安装资源不会产生调用权。

## 相关文档

- [mei 使用说明](../README.md)
- 服务定义字段和注册判据见 ghrah-service-manager 组件中的 `docs/service-manifest.md`。
