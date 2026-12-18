# 安全政策

## 凭据边界（当前实现）

holon-mcp 是凭据边界的**形态**：**凭据留在服务端，成员只持有限域令牌。**

- 每个 MCP 客户端每次调用用 `Authorization: Bearer <token>` 认证，令牌解析为席位身份；未认证调用返回 `401` 形状的工具错误。
- 令牌是静态的"席位→令牌"映射，由服务端通过 `HOLON_MCP_TOKENS` 配置（例如 `seat_d=<token>,principal=<token>`）。
- 未设置或为空 ⇒ 认证**关闭并打印响亮告警**（本地开发向后兼容）；配置畸形则**硬失败**，绝不静默降级。
- 密钥卫生由测试强制：任何已配置令牌或 `*_KEY` / `*_TOKEN` 环境变量值都不得出现在工具响应或错误信息中。

范围之外（P2）：LLM/供应商流量代理与网关级路由、短期/签发令牌与轮换、注册表签发身份、客户端令牌工具。
规格：[`docs/specs/MCPSERVER-002-P1.md`](docs/specs/MCPSERVER-002-P1.md)。

## 其他边界

- L1 bridge 根目录对 mirror 只读（只 `stat` 与 `read`），从不写入、改名或删除。
- fabric 事件是 append-only：已推送的事件文件不修改、不删除、不重写历史。

## 报告漏洞

请**不要**在公开 issue 中报告安全问题，也不要在 issue、PR 或日志片段中粘贴令牌。

通过 GitHub 的 **Private vulnerability reporting**（Security → Report a vulnerability）私下报告；
若该入口不可用，请直接联系维护者 @lynxpurr。

报告请包含：受影响版本/提交、复现步骤、影响范围，以及你已验证的最小复现（如有）。

## 支持范围

当前为 `0.1.0`，无长期支持分支；修复落在 `develop` 并随下一次发布带出。
