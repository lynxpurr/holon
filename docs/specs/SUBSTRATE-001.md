# SUBSTRATE-001 — substrate event fabric v0.1

> Status: spec (as given, verbatim). Deliverables live in `holon/substrate/`.

工作目录与隔离：主仓在 `<repo checkout>`，全部工作在 worktree
`<scratch worktree>`（branch `feature/<name>`）内进行，绝不改动主仓工作区。

开工前读：docs/architecture.md §2/§3/§6、holon/core/registry.py（代码风格参考）、docs/GITFLOW.md。

## 目标

append-only 事件织物 over git + mailbox（inbox）协议，吸收 bridge 现行约定。

## 交付（全部在 holon/substrate/ 下）

1. **events.py** — Event dataclass：id(uuid 字符串)、ts(ISO8601 UTC)、actor(席位id)、
   kind ∈ {task,claim,receipt,wake,approval,state}、payload(dict)、
   refs(list[str] 指向前置事件id)、meta(dict)；按 kind 校验 payload
   （receipt 必须含 evidence 行列表；state 必须含 from/to）；非法抛 SubstrateError
2. **fabric.py** — class Fabric(repo_path)：init() 确保 git 仓库；append(event) 写
   events/<yyyymm>/<id>.json 并 git commit（message: "event: <kind> <shortid>"）；
   read_since(event_id|ts) 按链序回放 list[Event]；verify() 校验 refs 存在且链内 ts 单调；
   纯本地 git 操作无网络
3. **inbox.py** — 扫描 to-<seat>/ 邮箱目录（bridge 命名约定
   YYYY-MM-DD_HHMM_<seat>-<topic>.md），解析首行 [RECEIPT] 头，产出
   {file,seat,topic,ts,is_receipt,title}；配套同命名约定写出函数；只操作传入路径
4. **tests/test_substrate.py** — append→read_since 往返；篡改检测（断 ref→verify 抛错）；
   inbox 解析 fixture（内联样例，全部 tmp_path）
5. Python 3.12，零新增第三方依赖（stdlib only）

## 硬约束

- 绝不触碰 `~/bridge` 及任何现网目录（测试只用 tmp_path）
- 禁止 push main/develop
- 不得 reset/rebase develop

## 工作流

小步提交；推 feature/<name> 开 PR 到 develop（draft 可）。

## 验收

- pytest tests/ -q 全绿
- `python -c "from holon.substrate import events, fabric, inbox"` 通过
- holon/substrate/__init__.py docstring 写清模块用途
