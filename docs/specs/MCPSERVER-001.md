# MCPSERVER-001 — holon-mcp server v0.1

> Status: spec for implementation (G2 gate input; seat_d design-review pending, scaffold proceeds async per 异步不阻塞). Deliverables live in `holon/mcp_server/`.
> 产品决策锚：principal 2026-10-06 21:14「现在启动 Holon holon-mcp v0.1」——MCP server 自 roadmap v0.2 拉前（architecture.md §6 里程碑表随本 spec 更新为注记）。

工作目录与隔离：主仓在 `<repo checkout>`，全部工作在 worktree
`<scratch worktree>`（branch `feature/<name>`）内进行，绝不改动主仓工作区。

开工前读：docs/architecture.md §2/§3/§5/§8、docs/specs/SUBSTRATE-001.md、
holon/substrate/inbox.py、holon/core/registry.py、docs/GITFLOW.md。

## 目标

Pillar 6（MCP 母语）首个真实组件：MCP server 将 Holon 的 registry/fabric/inbox 以 MCP tools
暴露，使 Mailbox 型席位（seat_d，桌面不可 call）获得零传递协作能力——不再依赖人肉复制管道。

## 核心设计原则

**纯无状态 shim**：server 不持有任何业务状态，全部 tool 调用落到 holon-core/substrate 既有函数与
文件/git 织物上。source of truth = fabric/files；server 是可丢弃前端。server 挂 → L1 文件协议
照常可用（降级路径）；server 重启 → 零状态恢复，无 split-brain。v0.1 零新语义：不新增任何
core/substrate 未定义的业务逻辑。

## 交付（全部在 holon/mcp_server/ 下）

1. **server.py** — MCP server 主体，官方 `mcp` Python SDK（stdio transport）。
   唯一允许的新第三方依赖：`mcp`（pillar-6 例外，记入 pyproject；其余仍 stdlib+既有依赖）。
   6 个 tools（每个 1:1 映射既有能力）：
   - `registry_list()` → holon-core registry 席位清单
   - `card_get(seat)` → AgentCard（含 parent_holon/holons[] holarchy 字段）
   - `inbox_poll(seat)` → substrate inbox.py 扫描（to-\<seat\>/ 命名约定解析）
   - `inbox_read(path)` → 读单件（路径白名单：仅约定邮箱目录内，防越界读）
   - `post_receipt(seat, topic, title, body)` → 按命名约定写回执文件（seat_d 缺失的核心能力）
   - `status()` → registry 摘要 + 近 N 条 fabric 事件 + 各邮箱深度（holon status 的 MCP 面）
2. **__main__.py** — 入口；pyproject 加 console script `holon-mcp`（stdio 模式，供 MCP 客户端
   配置 `command: holon-mcp`）
3. **config.py** — 环境变量读取：`HOLON_REPO`（fabric 仓路径）、`HOLON_BRIDGE_ROOT`（邮箱根目录，
   默认值留空必填）。零硬编码路径
4. **tests/test_mcp_server.py** — mcp SDK ClientSession 内存流直连（不落真进程）：六 tools
   往返；post_receipt 落盘命名与 SUBSTRATE-001 inbox 解析互逆；inbox_read 越界路径拒绝；
   无状态性测试（两次全新 server 实例读同一 tmp 目录结果一致）
5. Python 3.12；除 `mcp` 外零新增依赖

## 传输与安全边界（v0.1 裁剪）

- 仅 stdio（本地进程，seat_d 桌面客户端直连）。HTTP/SSE 网络暴露延后——需要 auth 设计，随 v0.2
- 无 server 端鉴权（stdio 进程边界即信任边界，同机同用户）
- 写面 v0.1 仅 post_receipt（task 下发/fabric append 涉及 ratification 流，属 G3 变更，不做）

## 硬约束

- 绝不触碰 `~/bridge` 及任何现网目录（测试只用 tmp_path）
- 禁止 push main/develop；不得 reset/rebase develop
- 不改 holon/core、holon/substrate 既有文件（只 import，不改写）

## 工作流

小步提交；推 feature/<name> 开 PR 到 develop（draft 可）；PR 描述附 spec 要点与测试输出
摘要。

## 评审请求（seat_d 设计评审席）

本 spec + architecture.md G1 freeze 一并送审（to-seat_d/ L1 桥）；重点请攻：tools 面裁剪是否守住
六支柱意图（车钩归一化/claimed-ratified 不被 shim 蒸发）、post_receipt 是否需要先经 governance
policy 校验（v0.2 候选）、stdio-only 裁剪对 fleet 其他席位是否够用。
