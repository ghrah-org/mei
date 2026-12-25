# 系统包数据契约

这份参考说明如何离线核对两包之间的关系，以及怎样把选定的内容交给发行版。例子使用[固定样本](../tests/fixtures/packaging/)。文件入口默认核验整个包。[配方命令](recipe.md)可生成新版归档。新版包使用独立安装根。已有 ZIP 实例仍走组件交付路径。

## 运行版与管理工具分别交付

`ghrah/recipe.toml` 使用 `kind="packaging"`、`schema=3`。`packages.toml` 是工具链使用的 `package-distribution` 声明，版本独立为 1。每个运行版选择成员包，导出资源按成员清单核对。运行计划的 Schema 3、服务定义的 Schema 2 和历史组件的 Schema 4 各自演进。组合包精确选择成员和归档摘要。只读安装快照提供装配输入，运行服务不用读取软件源。

`mei` 与 `ghrah-toolchain` 的管理包只交付 wheel，由宿主在单独环境装入锁定依赖。安装系统包只登记和释放文件，不会自动修改宿主 Python 或创建全局命令。两包单独建源，测试目录和示例占位文件不得进入运行版索引。

历史 ZIP 中 `ghrah-agentconf-client` 的 `derived/index.json` 和 `lab-counter` 的 `derived/catalog.json` 只演示首次安装。新发行版直接消费安装快照中的包名、版本和服务定义。不要在新源保留这两个脚本或复用旧摘要授权。

## 先读样本

[最小配方](../tests/fixtures/packaging/project/ghrah/recipe.toml)只收集已备好的文件。后端含一个无运行逻辑的 wheel 和一份服务 2 定义。界面含四份壳文件和两份主题文件。为使样本闭合，移除了真实后端的 Kernel 依赖和 Names 槽。归档和占位文件只用于测试。不能用它们运行 Observer 或发布到正式软件源。

[结构定义](../src/mei/schemas/package-contracts-v1.json)中的 `$defs` 由 [read_document](../src/mei/package_contract.py) 选取。按结构名、`kind` 与整数 `schema` 检查。`files` 是裸数组。下表每行给出一份完整输入。

| 结构 | 数据形状与约束 |
| --- | --- |
| [package/2](../tests/fixtures/packaging/ghrah-observer-backend.package.json) | `id, version, revision, target` 确定身份。另有 `summary, license, maintainers, requires, conflicts, hooks, artifacts, files_sha256`。仅 `description, homepage, upstream` 可缺省 |
| [files.json](../tests/fixtures/packaging/ghrah-observer-backend.files.json) | 每个普通载荷恰好一项 `path, size, mode, sha256`。模式为 420 或 493。相对路径不含 `data/` 包装层。文件表摘要取原始字节 |
| [package-index/2](../tests/fixtures/packaging/index.json) | `suite, packages`。每项为精确锁、归档字节数 `size`、`summary, license, requires, conflicts, yanked`。软件源相对位置按 `pool/<sha256>.ghpkg` 推导。无可编辑路径，无旧交付摘要 |
| [package-plan/1](../tests/fixtures/packaging/plan.json) | `root, revision, target, requests, source_sha256, changes`。单源摘要取索引原文。多源规则见下文。每项变化记录 `id, before, after, postinst`。前后值为归档摘要，空的一侧用 `null`。`postinst` 表示候选要求执行，不构成授权 |
| [installed-snapshot/1](../tests/fixtures/packaging/snapshot.json) | `root, revision, target, requests, packages`。每个包一份精确锁。`requests` 仅列直接请求，保留的历史对象和缓存不出现在当前选择里 |
| [distribution-lock/1](../tests/fixtures/packaging/lock.json) | `id, members`。组合包 ID 与所有成员的精确锁。不能包含组合包自身 |
| [distribution-inputs/1](../tests/fixtures/packaging/inputs.json) | `id, services, resources`。服务按实例键指向 `package, definition`，资源按用途指向 `package, export, format, members`。与锁同属一个组合包 |

精确锁是身份四项加 `sha256`，整包摘要不写回包内。`root` 是安装根的逻辑 ID。安装修订允许 0 至 9007199254740991，包修订允许 1 至 2147483647。目标只接受 `linux-x86_64`、其 `-gnu` 和 `-musl` 变体以及 `windows-x86_64`。快照目标代表执行环境，可选择匹配的两段通用包。单项精确版本关系里的修订是下界，发行版锁中的修订必须相等。

## 校验次序

1. 以 UTF-8 读取，每份 JSON 至多 8 MiB。拒绝未知字段、缺少必填项、重复键、非法 Unicode、浮点数、非有限数和用布尔值代替整数。只有计划的前后摘要允许空值。摘要为 64 位小写十六进制。失败抛出 `MeiError`，结构错误标出结构名及 JSON 路径。
2. `PackageRecord(archive)` 默认调用 [独立读取器](../src/mei/binary_archive.py)，保留已验资源和原始归档摘要。内存接口持有全部文件，适合已取得字节的消费方。仅需验包时优先使用 `inspect_package(path, expected_sha256)`。它逐段验证文件，不保留整组载荷。显式传入 `decode` 只适用于可信解码器或固定测试向量。
3. 归档须写齐空值的实际容器类型。缺省关系为 `[]`，无脚本为 `{}`，无制品为 `[]`。仅有依赖且无脚本和制品的元包可没有载荷。`postinst` 声明 `path, runner, timeout_seconds, writes, sha256`，超时 1 至 60 秒，只允许 `["staging"]`。控制区脚本不得冒充载荷。检查不执行脚本。
4. 文件表和制品按路径严格升序。每条制品只含具体 `path`、`format` 和至多一个 `name` 或 `export`。目录以 `/` 结尾，成员仅从本包已核文件表按边界选取。无格式文件只进文件表。所有键在包内唯一。服务定义无键，声明 ID 与文件名一致。内部入口和配置由服务管理器的同版离线规则检查。
5. 关系、直接请求、计划变化、快照和组合锁成员按包名严格升序，资源所需成员按相对路径严格升序。索引按 `(id, version, revision, target)` 严格升序。这里字符串按字面排序，修订按整数排序。选版另用 SemVer。`verify_index` 把每一行与归档投影逐项核对，索引本身不提供信任或授权。
6. `InstalledSnapshot(raw, records)` 从已读记录中按摘要选取，核对精确身份、目标、直接请求、依赖、冲突和环。`check_transition` 对照相邻快照、索引原文和逐包变化，拒绝源漂移、降级及执行条件变化。该函数不提交事务，不代替历史身份库、宿主探测或授权复查。
7. 在 `with` 内调用 `pins()`、`metadata(package)`、`definition(package, id)`、`resource(package, key, format_name)` 或 `distribution(package)`。返回副本或不可变字节。关闭后不能继续读取。直接从字节构造的测试快照只持有内存副本。从安装根打开的快照另外持有归档句柄。

## 从软件源生成离线计划

在 mei 仓库根目录使用新的本地测试目录。下列命令用固定样本演示同批发布、单选后端、选装完整界面和精确核验。归档字节与索引均与样本一致时，可直接用已保存的计划核验。真实后端另需配套的 Kernel 包。

```sh
samples=tests/fixtures/packaging
repo=build/observer-source
uv run --locked mei index build --out "$repo" "$samples"/ghrah-*.ghpkg
uv run --locked mei index verify --index "$repo"
uv run --locked mei add -s ghrah-observer-backend --index "$repo" --target linux-x86_64
uv run --locked mei add -s ghrah-observer --root-id desktop --index "$repo" --target linux-x86_64 --json
uv run --locked mei add ghrah-observer --root-id desktop --index "$repo" --target linux-x86_64 --check-plan "$samples/plan.json"
```

**发布和同步。** 首包确定索引格式。旧 ZIP 和新 ar 包不能混在同一索引。按每个未撤回包的目标独立验证其依赖闭包，整批通过才替换索引。用 `index build --out "$repo" --yank SHA256` 撤回，必要时重复指定摘要，一起撤回已无法满足依赖的上层包。撤回理由保存在发布者的 Git 提交中。索引及归档提交到本地 Git 仓库后，可用 `mei source add` 和 `mei sync` 完整校验并缓存快照。默认只选当前源。同步和预览都不写安装库。

**多个来源。** 重复传入 `--index` 显式联合查询。同一身份对应不同摘要时，筛选平台前就拒绝。同一归档在任一所选源已撤回时，普通选择排除它。单源使用索引原始字节的 SHA-256。多源将不同的索引摘要按小写十六进制排序，以 LF 连接，加上 `package-index/2` 和一个 LF 作为前缀，对这段无尾换行的 ASCII 文本计算 SHA-256。`check_transition` 接收单份索引字节或多份原文，按同一规则核对。

**选择与基线。** `--target` 指定执行环境。省略时采用快照目标或探测本机。两段环境只能选两段包，已知 Linux ABI 时还可选择同 ABI 的包。直接请求允许 unstable 预发布版本。普通依赖须显式给出相同主次补丁的预发布界限。先比较 SemVer 和修订，同级保留已装选择，首装优先可用的专用包。`--root-id` 是逻辑标识，无快照默认模拟空根 `preview`。已有选择用 `--snapshot snapshot.json` 与每个已装包的 `--installed 包路径` 提供。更新保留直接请求，移除只处理点名包，仍被依赖时阻止。此处不清理孤立依赖。

**重放和权限。** `--json` 的 `data.plan` 可单独保存为 `--check-plan` 输入。`reasons` 区分直接请求和依赖方，`excluded` 记录排除原因，`pending_trust` 标明需授权的归档。重放不重新择优，源变化或缺包均阻止。设备侧仅可在核对当前源的精确计划时通过 `apply(..., recover=[摘要])` 按整包摘要批准恢复撤回包，结果的 `recovered` 记录包名、摘要和源快照。命令行没有此授权。预检不会执行维护动作、提交安装选择或启动服务。`unconfirmed` 列出仍须在实际装机前确认的条件。

## 保留旧实例并在独立根重建选择

迁移演练只重建软件包选择。旧根的 `mei.sqlite3`、`objects/`、配置和业务数据留在原地。新根使用 `packages.sqlite3` 与 `packages/`。两个目录须互相独立，不能相同，也不能相互嵌套。旧实例继续可用，服务切换和业务数据写入权交接由各自的管理者另行处理。

以下例子假定旧根安装了 Kernel、Observer 后端、独立的网页壳和主题。新源需要已验证的 Kernel、后端和 `ghrah-observer`。先查看旧选择，确认新包使用尚未占用的身份，按新发行版的意图指定直接请求。旧库没有直接请求清单，不能将全部旧成员自动当作直接请求。

| 旧归属 | 新归属 | 需要核对 |
| --- | --- | --- |
| `ghrah-kernel` | `ghrah-kernel` | `names` 服务定义与入口 |
| `ghrah-observer-backend` | `ghrah-observer-backend` | `observer` 服务定义、入口与对 Kernel 的依赖 |
| `ghrah-observer-web` | `ghrah-observer` 的 `shell` | 壳的公开成员 |
| `ghrah-web-style` | `ghrah-observer` 的 `style` | 主题的公开成员 |

下面的 `old`、`new`、`repo` 指向原实例、新安装目录和新版软件源。把证据保存在两个安装根以外的独立工作目录。这里的直接请求是 `ghrah-observer`，其余两包由依赖引入。

```sh
mei status --root "$old" --json > old-before.json
mei index verify --index "$repo" --json
mei add ghrah-observer --root "$new" --root-id desktop --index "$repo" -s --json > preview.json
python -c 'import json; print(json.dumps(json.load(open("preview.json"))["data"]["plan"]))' > plan.json
mei add ghrah-observer --root "$new" --root-id desktop --index "$repo" --check-plan plan.json
mei add ghrah-observer --root "$new" --root-id desktop --index "$repo" --apply-plan plan.json --operation migration
mei status --root "$new" --operation migration --json
mei snapshot --root "$new" --json
mei status --root "$old" --json > old-after.json
```

若写入进程中断，先在新根用 `mei status --root "$new" --operation migration --json` 核对提交结果。已提交时使用原结果。未提交时确认原写入进程已退出，用 `mei recover --root "$new" --json` 处理未发布的候选，复查操作状态和当前修订。基线、源与意图相同时可用同一操作号及原计划重试。若需要重新求解，请改用新操作号。旧根不执行 `recover`、卸载或脚本。新根验收失败时继续使用原实例。

## 提交无脚本安装计划

系统包由精确计划写入新安装根。开始时指定空目录或不存在的路径。旧 ZIP 安装根不能直接迁入。下例沿用上面的固定索引，适合 Linux x86_64 上的独立测试目录。计划指定的目标必须与实际宿主兼容。固定样本只验证包管理，不具备运行功能。

```sh
root=build/observer-system
uv run --locked mei add ghrah-observer --root "$root" --index "$repo" --apply-plan "$samples/plan.json" --operation install-1
uv run --locked mei status --root "$root" --operation install-1 --json
uv run --locked mei snapshot --root "$root" --revision 1 --json
uv run --locked mei update --root "$root" --index "$repo" -s --json
uv run --locked mei remove ghrah-observer ghrah-observer-backend --root "$root" -s --json > build/remove.json
uv run --locked python -c 'import json; print(json.dumps(json.load(open("build/remove.json"))["data"]["plan"]))' > build/remove-plan.json
uv run --locked mei remove ghrah-observer ghrah-observer-backend --root "$root" --apply-plan build/remove-plan.json --operation remove-1
uv run --locked mei recover --root "$root" --json
```

- 先用 `-s --json` 查看 `data.plan`，实际写入指定同一动作、请求、源和 `--apply-plan`。新根预览可用 `--root-id desktop` 指定逻辑名称，此后沿用快照标识。`--check-plan` 始终只读。纯移除可省略源，此时使用无候选的空索引。`update` 或 `add` 可重复传入 `--also-remove 包名` 明确同一计划内要撤下的包。保留的依赖必须全部满足。
- 每笔操作指定根内唯一的 `--operation`。失去响应时先查询 `status --operation`。同号同计划重试可直接取得原成功结果。同号换计划会失败。重新求解后使用新操作号。改变直接请求即使没有文件变动也会产生新安装修订。完全不变的选择只记录操作结果。
- `packages.sqlite3` 提交成功后整组选择才生效。`packages/` 下每个对象保留原归档和经过校验的私有文件。`status --json` 给出直接请求、依赖方和待回收对象。`recover` 检查中断记录并重试已登记的清理，不会重装软件包。`unrecognized` 列出未登记的对象目录，留待人工核对。用户数据和运行实例不参与回收。
- 安装成功只确认包选择。发行版装配和服务启动需要另行完成。

### 批准新版 postinst

`postinst` 是在提交前准备本包私有数据的可选动作。若新包声明此动作，安装或升级须先取得独立授权。移除、保留同一包、重试已经提交的操作和回收都不执行脚本。前面的 Observer 两包没有此动作。下例假设本地软件源还提供一个依赖 Observer 的 `observer-cache` 包。

```sh
mei add observer-cache --root "$root" --index "$repo" -s --json > preview.json
python -c 'import json; print(json.dumps(json.load(open("preview.json"))["data"]["plan"]))' > plan.json
mei add observer-cache --root "$root" --index "$repo" --check-plan plan.json
# 核对上一步展示的安装位置、计划、来源、包、脚本、执行器和权限后，手动填写批准的摘要。
mei add observer-cache --root "$root" --index "$repo" --apply-plan plan.json --operation cache-1 --approve-postinst "$approval"
mei status --root "$root" --operation cache-1 --json
```

- `data.postinst.<包名>` 列出执行条件。`root_required` 表示需要先指定实际安装根。`unsupported` 表示当前目标或执行器不受支持。`approval_required` 提供 `approval_sha256`，实际隔离能力仍须运行时检查。每个动作分别传一次 `--approve-postinst`。摘要用来确认范围，不能当作秘密凭证。旧 ZIP 的 `--trust-sha256`、归档摘要和计划本身都不能授权。
- 终端确认仅在本次调用内有效，最长五分钟。调用 `mei.application.offline.apply` 时可传 `approvals=[Approval(摘要, 到期时间, 政策检查函数)]`，类型由 `mei.postinst` 提供。到期时间使用 Unix 秒。无参数的检查函数在整组预检、该包执行前和整组提交前均须返回真。授权过期或撤回会丢弃候选。未提交的操作重试须重新提供授权。
- 已验证环境为 Linux x86_64、非 root、CPython 3.15.2。需要可用的用户及挂载命名空间、`/usr/bin/unshare`、`/usr/bin/bwrap`、libseccomp 和匹配的 Python 运行库。隔离不可用时拒绝运行。Windows 仅支持无脚本变更和无需运行脚本的移除。
- 脚本只读本包 `/input` 和 `/hook.py`，工作目录为独享的空 `/staging`。标准输入是一份 UTF-8 JSON，含 `schema=1`、`operation_id`、`attempt`、`phase=postinst`、`action`、`package`、`old`、`new`。首次安装为 `install`，`old` 为 `null`。升级为 `upgrade`，提供前后精确包身份。输出仅接受形如 `{"changed":true}` 的单个对象。标准输出和标准错误各限 4096 字节，错误文本不进入回执。
- 执行时间按包声明限制在 1 至 60 秒。当前限制为一个进程、256 MiB 地址空间、128 个目录或文件条目、单文件 1 MiB、合计 8 MiB。禁止网络、子进程、链接和可执行文件输出。实际文件清单由 mei 独立计算，`changed` 只记录脚本报告。
- `receipts[].postinst` 记录批准范围、有效期、输入摘要、尝试次数和输出清单。私有文件保存在同一安装对象的 `derived/`，权限为 `0600`，不进入快照包文件表、导出或服务注册。失败后用 `status --operation` 核对提交事实，必要时用 `recover` 重试清理。未知文件保留，旧对象随保留修订和读取句柄释放后回收。
- 新格式安装库版本 1 可直接只读打开。首次写入会事务性升至版本 2，为对象增加派生文件清单。升级后须使用支持版本 2 的 mei。旧 ZIP 根保持独立。

### 持有只读快照

当前修订和上一修订可按编号打开。`snapshot --json` 的 `data` 仅描述当时的精确选择。要跨越多次升级持续读取文件，应使用下列接口。省略修订号时打开最新已提交选择。

```python
from pathlib import Path
from mei.installation import open_snapshot

with open_snapshot(Path("build/observer-system"), revision=1) as snapshot:
    pins = snapshot.pins()
    definition = snapshot.definition("ghrah-observer-backend", "observer")
    theme = snapshot.resource("ghrah-observer", "style", "web-assets")
    owners = snapshot.files("ghrah-observer")
```

打开时复验安装对象，随后从同一份内存副本读取。打开的快照继续持有对应的磁盘对象，即使该修订已退出保留范围。最后一个读者退出后，下一次写操作或 `recover` 可继续回收。快照关闭后查询会失败。

### 从快照导出发行版

`mei.package_distribution.distribution_documents(snapshot, profile, layout)` 读取显式选择，返回 `distribution-lock/1` 和 `distribution-inputs/1` 两份 JSON 字节。前者锁定成员的包名、版本、修订、目标与归档摘要。后者按实例名记录服务来源与定义 ID，按用途记录公开资源键、格式和必需文件。声明要列出完整依赖闭包，安装根中的其他包不会自动入选。

装配者须在同一个 `with open_snapshot(...)` 内完成选择和文件读取。`snapshot.materialize(lock["members"], new_directory)` 在独立新目录下按包名写出已验归档文件，不复制维护动作派生物、数据库或用户数据。调用方负责清理未通过校验的暂存目录。组合包本身的身份单独记录。`snapshot.distribution(profile)` 按制品格式返回成对的锁与运行输入，工具链另按公开键 `layout` 和 `requirements` 读取声明与原生依赖锁。

## 复核

在 mei 仓根执行下列命令。第二条仅用于显式比对已签出的工具链测试副本。样本有意变更时增加 `--write` 同步，再分别复跑两仓测试。

```sh
uv run --locked pytest -q tests/test_package_contract.py
uv run --locked python tools/export_package_samples.py --toolchain ../ghrah-toolchain
```

旧入口见[组件声明规范](component-manifest.md)。
