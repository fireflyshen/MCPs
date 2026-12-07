# Mcps

本仓库维护所有本地 MCP server。

## 目录约定

```text
Mcps/
├── gmail/              # Gmail MCP
│   ├── gmail_mcp.py
│   ├── auth.py
│   ├── pyproject.toml
│   ├── SETUP.md
│   └── README.md
└── <future-mcp>/       # 以后新增的 MCP
```

## 两条路径必须分开

- **源码**：`~/Nexus/Toolkit/MCPs/<name>/`，可以进 git。
- **运行期敏感文件**：`~/.config/mcps/<name>/`，包括
  `credentials.json`、`token.json`、`state.sqlite3`，不进入 git。

这样换机器时只 clone 源码；授权和 token 重新生成即可。

## 新增一个 MCP

1. 在 `Mcps/` 下建目录，例如 `Mcps/calendar/`。
2. 放 `pyproject.toml` 和 server 入口（Python 用 `uv` 管理）。
3. 运行期配置固定放 `~/.config/mcps/calendar/`。
4. 在 `~/.config/opencode/opencode.json` 的 `mcp.servers` 里注册：

   ```json
   {
     "type": "local",
     "command": [
       "uv",
       "run",
       "--project",
       "/Users/enmu/.local/share/opencode/mcps/calendar",
       "python",
       "/Users/enmu/.local/share/opencode/mcps/calendar/server.py"
     ]
   }
   ```

5. 用只读测试验证 `opencode mcp list` 显示 connected。

## 安全规则

- 不提交 `credentials.json`、`token.json`、`state.sqlite3`。
- MCP 默认只申请最小 scope；Gmail 只读。
- 下载文件默认落在 `~/Library/Application Support/PIM/inbox`，不写入仓库。
- 需要新增写操作时，单独评审，不要直接扩大现有 scope。

## 当前 MCP

- [Gmail](gmail/README.md)
  — 只读 Gmail 搜索、正文读取、附件下载、链接下载、本地去重。
- [Bills](bills/README.md) —
  账单解析/去重、账本校验、月报/ROI 审计、按需外汇汇率抓取与编辑器插件。
- Gmail MCP 支持“附件”和“微信/银行下载链接”两种账单来源；链接 token 不进入模型。
