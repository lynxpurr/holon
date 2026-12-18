# GOVERNANCE-001 — governance policy engine v0.1

Holon monorepo 组件开发：GOVERNANCE-001（governance policy engine v0.1）。

工作目录与隔离（先做）：主仓在 <repo checkout>。先 `cd <repo checkout> && git fetch origin 2>/dev/null; git worktree add ../holon-wt-governance -b feature/<name> develop`，全部工作在 <scratch worktree> 内进行，绝不改动主仓工作区。

开工前读：docs/architecture.md §2/§3/§6、docs/GITFLOW.md。

目标：策略 schema + 评估器，编码舰队现行分级路由/SLA/回执纪律。

交付（holon/governance/ 下）：
1. schema.py — Policy 模型：classes P0..P3（route ∈ immediate|digest|archive；sla_hours；escalate_to 列表）；tiers Tier0..2（审批要求 none|single|quorum(n)）；receipt 纪律字段（required、overdue_hours→翻案标记）。先查 pyproject.toml：pyyaml 已在依赖则策略文件用 YAML，否则用 JSON 并在 docstring 注明升级路径
2. evaluator.py — evaluate(event, policy) → Decision(route, deadline UTC, escalations, approval_needed)；纯函数确定性；未知 class → 最保守路由 immediate + warning 字段
3. default_policy 编码现行纪律：P0 决策请求/异常→immediate，SLA 30min，escalate principal 直达；P1 例行状态→digest，SLA 24h；P2 回执/归档→archive，回执必需，逾期 48h→翻案标记；不可逆基础设施操作→Tier2 quorum(3)
4. tests/test_governance.py — 分级路由表全覆盖；SLA deadline 计算（UTC）；未知 class 兜底；quorum 阈值判定

硬约束：Python 3.12；零新增依赖（pyyaml 除外且仅当已在 pyproject）；测试只用 tmp_path；禁 push main/develop；本 spec 原样存 docs/specs/GOVERNANCE-001.md；不得 reset/rebase develop。

工作流：小步提交；推 feature/<name> 开 PR 到 develop（draft 可）。
验收：pytest 全绿；import 通过；default policy 过 schema 校验往返。
报告：[RECEIPT] 开头 + 变更文件清单 + pytest 输出末尾 + PR URL。
