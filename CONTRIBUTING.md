# 贡献指南

Holon 是一个治理层（governance harness），不是一个编排框架。改动通常落在两条线上：
**代码**（`holon/`）、**规格**（`docs/specs/`）。
本项目对"声明≠实现"零容忍：文档与代码必须一致，宁可 fail loud 也不要静默降级。

## 开发环境

- Python **3.12**（`pyproject.toml` 钉 `>=3.12,<3.13`）
- 安装：`python -m pip install -e .` 加开发依赖 `pytest`、`opentelemetry-proto`、`ruff`
- 跑测试：`python -m pytest -q`（源码检出即可运行，无需先安装：`pyproject` 已配 `pythonpath`）
- 跑 lint：`ruff check .`（CI 的 `lint` job 跑同一条命令）

## 分支纪律

完整规则见 [`docs/GITFLOW.md`](docs/GITFLOW.md)，要点：

1. 一切改动走 `feature/<name>` → PR → `develop`；**不要直接推 `develop` / `main`**。
2. `main` 只接受来自 `develop` 的 PR，只打 tag。
3. **事件/fabric 提交永不 rebase / squash / force-push**（`events/` 下的文件是历史事实）。

## 提交信息

沿用仓库既有风格：`type(scope): 摘要`，例如 `fix(dualrun): …`、`docs(spec): …`、`test(station): …`。
摘要写"做了什么、为什么"，不写"更新代码"。

## PR 要求

- 测试全绿：`python -m pytest -q`，新增行为必须带测试（失败路径也要有）。
- lint 全绿：`ruff check .`。
- 破坏性变更必须在 PR 描述与 `CHANGELOG.md` 中写明（当前处于 `0.1.0`，允许破坏性变更，但必须显式记录）。
- 行为变更同步规格：涉及已落地规格的，改 `docs/specs/<SPEC>.md` 的状态与验收项。
- 文档里的数字必须来自工具输出，不得抄 PR 描述。
- 不提交密钥、令牌、个人标识或单机绝对路径。

## 报告问题

- 普通问题：GitHub issue（请附复现步骤、期望/实际、版本与提交）。
- 安全问题：**不要开公开 issue**，见 [`SECURITY.md`](SECURITY.md)。
