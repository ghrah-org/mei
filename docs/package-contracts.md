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
| [package/2](../tests/fixtures/packaging/ghrah-observer-backend.package.json) | `id, version, revision, target` 和可选的 `development_revision` 确定身份。另有 `summary, license, maintainers, requires, conflicts, hooks, artifacts, files_sha256`。描述字段 `description, homepage, upstream` 可缺省 |
| [files.json](../tests/fixtures/packaging/ghrah-observer-backend.files.json) | 每个普通载荷恰好一项 `path, size, mode, sha256`。模式为 420 或 493。相对路径不含 `data/` 包装层。文件表摘要取原始字节 |
| [package-index/2](../tests/fixtures/packaging/index.json) | `suite, packages`。每项为精确锁、归档字节数 `size`、`summary, license, requires, conflicts, yanked`。软件源相对位置按 `pool/<sha256>.ghpkg` 推导。无可编辑路径，无旧交付摘要 |
| [package-plan/1](../tests/fixtures/packaging/plan.json) | `root, revision, target, requests, source_sha256, changes`。单源摘要取索引原文。多源规则见下文。每项变化记录 `id, before, after, postinst`。前后值为归档摘要，空的一侧用 `null`。`postinst` 表示候选要求执行，不构成授权 |
| [installed-snapshot/1](../tests/fixtures/packaging/snapshot.json) | `root, revision, target, requests, packages`。每个包一份精确锁。`requests` 仅列直接请求，保留的历史对象和缓存不出现在当前选择里 |
| [distribution-lock/1](../tests/fixtures/packaging/lock.json) | `id, members`。组合包 ID 与所有成员的精确锁。不能包含组合包自身 |
| [distribution-inputs/1](../tests/fixtures/packaging/inputs.json) | `id, services, resources`。服务按实例键指向 `package, definition`，资源按用途指向 `package, export, format, members`。与锁同属一个组合包 |

精确锁是完整包身份加 `sha256`，整包摘要不写回包内。`root` 是安装根的逻辑 ID。安装修订允许 0 至 9007199254740991，包修订允许 1 至 2147483647。目标只接受 `linux-x86_64`、其 `-gnu` 和 `-musl` 变体以及 `windows-x86_64`。快照目标代表执行环境，可选择匹配的两段通用包。

## 正式修订与开发修订

同一版本的开发包以正式修订为基线。下例是 `r5-dev.2` 的精确锁，归档文件名为 `demo-1.0.0-5-dev.2-linux-x86_64.ghpkg`。摘要仅为格式示例。

```json
{
  "id": "demo",
  "version": "1.0.0",
  "revision": 5,
  "development_revision": 2,
  "target": "linux-x86_64",
  "sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
}
```

- 正式包省略 `development_revision`。开发包在包记录、索引行、快照包锁和发行成员锁中保留该字段，取值为 1 至 2147483647 的整数。禁止写入 0、空值、浮点数或字符串。计划和快照顶层的 `revision` 仍只表示安装根的事务修订。
- [选版](../src/mei/entity/selection.py)先比较 SemVer，再比较正式修订，最后比较开发序号。只在比较时将缺省序号视为 0。因此 `r5 < r5-dev.1 < r5-dev.2 < r5-dev.10 < r6`。普通更新禁止从 `r5-dev.2` 降回 `r5`。
- `requires` 和 `conflicts` 仅在单项精确版本上允许修订下界。指定开发序号还须给出基线修订。例如 `{ id = "demo", version = "=1.0.0", revision = 5, development_revision = 2 }` 匹配同一版本的 `r5-dev.2`、更高开发序号和 `r6`，不匹配 `r5` 或 `r5-dev.1`。仅写 `revision = 5` 也匹配 `r5` 和 `r5-dev.1`。
- 精确锁要逐项相等。不同源的同一开发身份若对应不同归档，联合查询和安装历史检查都会拒绝。软件源名称不参与身份比较。
- 旧版 mei 会拒绝包含新字段的记录。首次成功安装开发包时，`packages.sqlite3` 随提交增设开发身份历史表并升级到第 3 版。只读预览、纯正式包安装和失败回滚均不会触发这次升级。以后即使换回正式包，该安装根仍需新版 mei 管理。试用时应使用独立安装根。

`mei recipe build --development` 允许从工作树构建快照。构建方可同时传入 [`--development-revision N`](recipe.md#指定开发修订)，给本次各输出包指定开发序号。单用 `--development` 不改变包身份。旧 ZIP 组件包不支持此字段。

## 校验次序

1. 以 UTF-8 读取，每份 JSON 至多 8 MiB。拒绝未知字段、缺少必填项、重复键、非法 Unicode、浮点数、非有限数和用布尔值代替整数。只有计划的前后摘要允许空值。摘要为 64 位小写十六进制。失败抛出 `MeiError`，结构错误标出结构名及 JSON 路径。
2. `PackageRecord(archive)` 默认调用 [独立读取器](../src/mei/binary_archive.py)，保留已验资源和原始归档摘要。内存接口持有全部文件，适合已取得字节的消费方。仅需验包时优先使用 `inspect_package(path, expected_sha256)`。它逐段验证文件，不保留整组载荷。显式传入 `decode` 只适用于可信解码器或固定测试向量。
3. 归档须写齐空值的实际容器类型。缺省关系为 `[]`，无脚本为 `{}`，无制品为 `[]`。仅有依赖且无脚本和制品的元包可没有载荷。`postinst` 声明 `path, runner, timeout_seconds, writes, sha256`，超时 1 至 60 秒，只允许 `["staging"]`。控制区脚本不得冒充载荷。检查不执行脚本。
4. 文件表和制品按路径严格升序。每条制品只含具体 `path`、`format` 和至多一个 `name` 或 `export`。目录以 `/` 结尾，成员仅从本包已核文件表按边界选取。无格式文件只进文件表。所有键在包内唯一。服务定义无键，声明 ID 与文件名一致。内部入口和配置由服务管理器的同版离线规则检查。
5. 关系、直接请求、计划变化、快照和组合锁成员按包名严格升序，资源所需成员按相对路径严格升序。索引按 [identity_key](../src/mei/entity/revision.py) 给出的 `(id, version, revision, development_revision, target)` 严格升序。这里字符串按字面排序，修订按整数排序。选版另用 SemVer。`verify_index` 把每一行与归档投影逐项核对，索引本身不提供信任或授权。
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

**重放和权限。** `--json` 的 `data.plan` 可单独保存为 `--check-plan` 输入。`reasons` 区分直接请求和依赖方，`excluded` 记录排除原因，`pending_trust` 标明需授权的归档。重放不重新择优，源变化或缺包均阻止。设备侧仅可在核对当前源的精确计划时通过 `apply(..., recover=[摘要])` 按整包摘要批准恢复撤回包，结果的 `recovered` 记录包名、摘要和源快照。命令行须在精确计划上单独传入 `--recover-yanked SHA256`。预检不会执行维护动作、提交安装选择或启动服务。`unconfirmed` 列出仍须在实际装机前确认的条件。

## 登记和同步签名渠道

新版目录源和远程源都使用 `package-index/2`。下载发生在 `mei sync`。预览、重放和安装只读取已经取得的文件。先设置一个专用的 `MEI_HOME`。显式传入 `--index` 或设置 `MEI_INDEX` 会改用调用者指定的目录。验证签名源时应取消该环境变量，并选择正确的默认源。

### 在设备上固定来源

目录源必须由操作者事先确认可信。远程源需通过独立渠道取得发布者的 OpenSSH Ed25519 公钥。下面两组命令分别演示本地和远程接入。`INDEX` 指向已核验的主版目录，`URL` 是 HTTPS 渠道根地址，`PUBKEY` 是设备上保存的公钥路径。目标是运行实例所在平台，示例使用 Linux x86_64。

```sh
unset MEI_INDEX
mei source add-directory local "$INDEX" --target linux-x86_64
mei sync local --select ghrah --json
mei source use local
mei add ghrah --root-id example -s --json

mei source add-remote preview "$URL" --publisher release-team --key "$PUBKEY" \
  --channel unstable --target linux-x86_64
mei sync preview --select ghrah --json
mei source use preview
mei source list --json
mei add ghrah --root-id example -s --json
```

`--select ID` 只请求求解后的包和依赖，可重复指定。省略选择条件时获取该索引内尚未撤回的归档。缓存按整包 SHA-256 复用，每次命中都核对大小、摘要、控制区、载荷和索引投影。签名源只接受单一目标可运行的包。默认仅 `127.0.0.1` 和 `[::1]` 可以用 HTTP 做本机测试。客户端不接受 URL 凭据、重定向和内容压缩。

`data.sources.<名称>.transfer` 记录请求、排除项、复用和获取的摘要。元数据字节包括渠道声明、签名和索引。归档字节只统计本次读取的源文件。`network_bytes` 是两者实际接收的 HTTP 正文字节之和，不含协议头和 TLS 开销。目录源的网络字节为零。`index verify` 要求全部归档均在场，按需同步后检查选中项应使用预览和精确重放。

### 在受控内网显式授权 HTTP

当内网暂时无法提供 HTTPS 时，先通过独立可信渠道取得发布公钥并核对指纹。使用独立的 `MEI_HOME`，只在登记具体源时完整输入 `--allow-insecure-http`。以下使用示例地址。

```sh
mei source add-remote lan http://192.168.1.10:18080/v1/runtime/unstable/linux-x86_64-gnu/ \
  --publisher ghrah-lan-runtime --key "$PUBKEY" --channel unstable \
  --target linux-x86_64-gnu --allow-insecure-http
mei source list --json
mei sync lan --select ghrah --json
```

该选项仅用于 HTTP 的私网 IP 字面地址（IPv4 的 `10.0.0.0/8`、`172.16.0.0/12`、`192.168.0.0/16` 和 IPv6 的 `fc00::/7`）。拒绝域名、公网、链路本地和带作用域的地址。HTTPS 不能携带这个选项，也不会自动降级。授权以 `insecure_http_url` 写入该源的本地记录，包含端口和路径。再次同步无需传参，改址或其他源不能继承。旧版 mei 无法读取含内网 HTTP 地址的配置，请隔离管理目录。

HTTP 传输可被旁观或阻断。不要通过该入口交付凭据或保密材料。发布者签名、声明有效期、序号、索引历史和包摘要仍须通过校验。需要停用时先停止同步并切换默认源。移除登记会同时清除该源的授权和序号历史，保留缓存，重新登记前需独立核对当前可信版本。

### 准备签名文件

在隔离目录中用 `mei index build --out "$INDEX" --channel unstable` 加上选定归档生成本地源。每个渠道独立维护索引和序号。远程目录包含以下文件。

| 相对路径 | 内容 |
| --- | --- |
| `release.json` | `kind=mei-channel`、`schema=1`、`channel`、`publisher`、`target`、`serial`、`issued`、`expires`、`index_sha256` |
| `release.json.sig` | 对声明原始字节的 OpenSSH 签名，命名空间固定为 `mei-package-index-v1` |
| `index.json` | 整份原始字节的 SHA-256 必须与声明一致，`suite` 对应渠道 |
| `pool/<sha256>.ghpkg` | 与索引投影和摘要一致的归档 |

在具备发布授权的签名环境中执行以下命令。`SERIAL` 是递增正整数，`EXPIRES` 为截止时刻的 UTC 秒数，`SIGNING_KEY` 指签名环境中的密钥。输出文件须尚不存在。签名与对外发布分开执行。

```sh
mei index release --index "$INDEX" --publisher release-team --channel unstable \
  --target linux-x86_64 --serial "$SERIAL" --expires "$EXPIRES" \
  --out "$INDEX/release.json"
ssh-keygen -Y sign -f "$SIGNING_KEY" -n mei-package-index-v1 "$INDEX/release.json"
```

同步需要支持 `ssh-keygen -Y verify` 的 OpenSSH。设备按固定公钥验证声明，检查 `issued ≤ 当前时间 < expires`，最长有效期 31 天。同序号只接受同一公钥和相同原文。已发布身份只能保留或撤回。禁止删除、同号重发、重写历史投影或取消撤回。候选先写临时区，验收完成后通过原子替换 `sources.json` 切换快照。网络失败保留上一次选择。过期的渠道不能用于新安装和重放，已有实例仍保留原安装代。

更换密钥时，先独立核对新公钥及 `mei source list --json` 列出的旧 `key_sha256`，调用 `mei source rotate preview --previous-key-sha256 "$OLD" --key "$NEW_PUBKEY"`。本机记录更换时间和新旧摘要。使用新公钥时必须递增序号。删除来源会删除该登记的历史，请勿用删除后重建代替换钥。

### 补件、撤回和恢复

精确计划把请求、源摘要、目标和旧选择绑定到同一逻辑根。预览与重放同时核验新组合和保留组合的 `distribution-lock`。最低版本满足而实际成员摘要不符时，预览返回 `compatible=false`，不生成可提交的计划。发行方应一并核对撤回组合和其成员后仍可选的完整版本。

- 缺少归档时，CLI 非零退出。`--json` 的 `data` 含 `code=MISSING_ARCHIVE`、`id`、`sha256`、`source_sha256` 和 `target`。用 `mei sync preview --archive "$SHA"` 补齐指定归档，再以原计划重放。源摘要变化时需要新计划。
- 已撤回归档只允许按完整摘要恢复。`mei sync preview --recover-yanked "$SHA"` 只取回文件。操作者另行复核当前源的精确计划，在 `--check-plan` 和 `--apply-plan` 时分别传入 `--recover-yanked "$SHA"`。提交仍需独立操作号，维护动作仍须单独授权。回执的 `recovered` 可用于追溯。
- 在已安装 mei 的验收环境运行 `python -I tools/verify_channel.py --before "$OLD_INDEX" --after "$NEW_INDEX" --out "$OUT" --keep-install`。输入为两份完整的 ghrah 目录源。脚本启动临时回环服务，生成一次性签名密钥，保存两轮计划、回执、缺件和撤回材料。结束后密钥和临时客户端配置销毁。可用保留的 `$OUT/install` 离线装配。测试公钥和软件源仅供演练。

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

### 系统设置目录

当根应用 `system-settings` 提供 `module-catalog` 路由时，直接子项须在同一个 Web 导出中选择 `settings-module.json` 和入口 JS。描述符合[模块契约 v1](../src/mei/settings-module-v1.json)，不得指定提供者。选中的服务实例名必须与服务定义 ID 相同。视图文件和节点必须匹配服务声明。通过 `placement = { parent = "system-settings", slot = "auto" }` 请求按服务名排序分配宿主允许的空槽，原模型连接保留恢复槽。显式指定插槽时仍检查父声明、重复和归属。

只有安装快照参与装配。工具链消费同一核定结果生成目录，禁止通过 settings、投影或覆盖写入保留字段 `settings_module_catalog`。旧宿主和挂在 Subject 下的特性沿用原规则。目录是展示数据，业务动作仍由各自服务授权。
