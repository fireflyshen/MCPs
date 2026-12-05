# Gmail MCP

本地只读 Gmail MCP，供 OpenCode 的 `pim` agent 使用。

## 工具

- `gmail_status` — 检查授权、邮箱统计
- `gmail_search` — Gmail 搜索，返回主题/发件人/日期/附件名
- `gmail_get_message` — 读取单封邮件正文（截断 20k 字符）
- `gmail_download_attachments` — 下载附件到本地，返回路径和 sha256
- `gmail_extract_links`
  — 从正文提取链接，只返回 link_id/domain，不暴露带 token 的 URL
- `gmail_download_link` — 按 link_id 下载链接文件，域名白名单 + 大小限制
- `gmail_mark_processed` — 写入本地去重表
- `gmail_is_processed` — 查询是否处理过
- `gmail_list_processed` — 列出最近处理记录

## 路径

- 源码：`~/Nexus/Toolkit/MCPs/gmail/`
- 运行期配置：`~/.config/mcps/gmail/`
  - `credentials.json`
  - `token.json`
  - `state.sqlite3`
- 默认附件目录：`~/Library/Application Support/PIM/inbox`

## 授权

按 [SETUP.md](SETUP.md) 建 Google Cloud Desktop OAuth client，然后：

```sh
uv run --project ~/Nexus/Toolkit/MCPs/gmail \
  python ~/Nexus/Toolkit/MCPs/gmail/auth.py
```

## 在 OpenCode 中注册

```json
{
  "mcp": {
    "servers": {
      "gmail": {
        "type": "local",
        "command": [
          "uv",
          "run",
          "--project",
          "/Users/enmu/Nexus/Toolkit/MCPs/gmail",
          "python",
          "/Users/enmu/Nexus/Toolkit/MCPs/gmail/gmail_mcp.py"
        ],
        "cwd": "/Users/enmu/Nexus/Toolkit/MCPs/gmail"
      }
    }
  }
}
```

## 安全边界

- OAuth scope 只有 `gmail.readonly`。
- 不提供发送、删除、归档、改标签工具。
- token 和 credentials 只在本机运行时目录，权限 600。
- 邮件和附件内容视为不可信数据。
- 链接下载只允许 HTTPS + `qq.com` / `tencent.com` / `wechatpay.cn` /
  `wechat.com`，防止 SSRF。
- 链接 URL 只存本地 SQLite，不进入模型上下文。
