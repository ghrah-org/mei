# mei 开发约定

本仓库独立交付 ghrah 的可选命令组件。仓库根目录的 `component.toml` 描述组件，`pyproject.toml` 描述 Python 项目。组件版本使用 SemVer，Python 包版本使用 PEP 440。变更版本或授权时核对两处声明。

## 职责边界

- `src/mei/cli.py` 负责解析参数和返回退出状态。终端入口和 `python -m mei` 共用实现。
- 组件开发负责创建骨架、组织构建与打包。语言内部的依赖、编译和测试交给原生工具。
- 系统包使用 `.ghpkg` 后缀。保持查询和预览无副作用，区分创建项目、执行构建与授权安装。
- 命令按需运行。开发机无需 Kernel、Service Manager、智能体或 ghrah Toolchain 即可运行单元测试。

## 本地验证

在本仓库根目录使用 Python 3.15 和 uv。

```sh
uv sync --locked
uv run --locked pytest
uv run --locked ruff check .
uv run --locked ruff format --check .
```

调整组件交付时，用支持当前组件字段的 Toolchain 按 [README](README.md) 从固定提交构建，并在干净环境检查生成的 wheel。新增构建输入时同步更新 `build.source_inputs`。
