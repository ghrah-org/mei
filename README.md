# mei（梅花）

mei 是 ghrah 的可选命令行组件，面向组件开发者、智能体和系统维护者。命令按需执行，退出后不保留后台服务。构建机可以独立安装它，固定版本的发行版可以省去它。

当前版本提供可安装的命令入口、帮助和版本查询。计划支持创建组件骨架、调用语言工具链构建制品、生成和检查 `.ghpkg` 系统包，以及在授权范围内安装、更新和卸载组件。项目的语言依赖、编译和测试仍由 uv、pnpm、Cargo 等原生工具管理。

## 在源码目录运行

准备 Python 3.15 和 uv，在本仓库根目录执行以下命令。

```sh
uv sync --locked
uv run --locked mei --help
uv run --locked mei --version
uv run --locked python -m mei --version
```

最后两条命令调用同一个入口。使用项目环境可以避免与宿主机上的同名命令混淆。上述操作无需启动 ghrah 实例或智能体。

## 测试与构建

```sh
uv run --locked pytest
uv run --locked ruff check .
uv run --locked ruff format --check .
uv build --wheel --build-constraints uv-build-constraints.txt
```

构建产生的 Python wheel 位于 `dist/`。`.ghpkg` 是 ghrah 系统包的后缀。当前构建只生成 wheel。

## 作为 ghrah 组件交付

[组件清单](component.toml) 使用 Schema 3，仅交付一个命令 wheel。使用支持组件 `license` 字段的 ghrah Toolchain 可核对清单，并从已提交的源码构建组件。

```sh
ghrah check --component-manifest component.toml
ghrah build --repo . --ref commit:HEAD --component-manifest component.toml --out dist/component
```

组件构建需要一个尚未使用的输出目录。安装 wheel 后可直接运行 `mei`，无需注册服务或设置开机启动项。

## 许可证

[Apache-2.0](LICENSE)
