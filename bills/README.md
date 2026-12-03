# Bills MCP

本地账单处理 MCP。只处理本地文件，不访问网络，不直接修改 Beancount。

## 工具

- `bills_inspect_zip` — 列出 ZIP 内容、大小、加密状态
- `bills_unlock_zip` — 优先 Keychain，可选 6 位数字穷举，解压到 inbox
- `bills_parse_alipay_csv` — 解析支付宝 GBK CSV
- `bills_parse_wechat_xlsx` — 解析微信 XLSX
- `bills_parse_pdf_text` — 提取 PDF 文本，供后续解析/核对
- `bills_cleanup` — 本批账单成功处理后，删除 inbox 内原始 ZIP/PDF/CSV/XLSX 和解压目录

## 密码

密码只存 macOS Keychain，不返回给模型：

```sh
security add-generic-password -U -s pim-bills-alipay -a catebsh@gmail.com -w
security add-generic-password -U -s pim-bills-wechat -a catebsh@gmail.com -w
security add-generic-password -U -s pim-bills-citic -a catebsh@gmail.com -w
```

`bills_unlock_zip` 先查 Keychain；只有明确传 `allow_bruteforce=true` 才枚举
`000000–999999`。成功后自动写回 Keychain。

## 输出

解析结果只在 MCP 响应中返回，不生成标准化 JSON 或其他中间文件。

不会直接写 `bills/journal/`。

## OpenCode 注册

```json
{
  "mcp": {
    "servers": {
      "bills": {
        "type": "local",
        "command": [
          "uv", "run", "--project", "/Users/enmu/Nexus/Toolkit/MCPs/bills",
          "python", "/Users/enmu/Nexus/Toolkit/MCPs/bills/bills_mcp.py"
        ],
        "cwd": "/Users/enmu/Nexus/Toolkit/MCPs/bills"
      }
    }
  }
}
```
