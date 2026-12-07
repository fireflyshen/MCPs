# Bills MCP

本地账单与复式账本 MCP：提供账单解析/去重、账本校验、月报统计、ROI 审计与按需汇率抓取，以及 Emacs / Neovim / Vim 的账本编辑支持。

## 工具

- `bills_inspect_zip` — 列出 ZIP 内容、大小、加密状态
- `bills_unlock_zip` — 优先 Keychain，可选 6 位数字穷举，解压到 inbox
- `bills_parse_statement` — 一键 inspect + 解锁/破解 + 解析 + 数字
  `tx_id` + 账本去重
- `bills_check_overlap` — 对已解压 CSV/XLSX 做解析、数字 `tx_id` 计算与账本去重
- `bills_parse_alipay_csv` — 解析支付宝 GBK CSV，返回 20 位数字 `tx_id`
- `bills_parse_wechat_xlsx` — 解析微信 XLSX，返回 20 位数字 `tx_id`
- `bills_compute_tx_id` — 从 source + canonical_key 计算 20 位数字 `tx_id`
- `bills_parse_pdf_text` — 提取 PDF 文本，供后续解析/核对
- `bills_cleanup`
  — 本批账单成功处理后，删除 inbox 内原始 ZIP/PDF/CSV/XLSX 和解压目录
- `bills_check_ledger` — 校验账本格式、规范元数据、去重键、时序与 CNY 估值
- `bills_update_fx` — 通过官方 `beanprice` 抓取最新外汇汇率并幂等更新 `prices/fx.bean`（每次记账/导入账单时调用，取代 GitHub Actions）
- `bills_monthly_summary` — 生成指定月份的收支、账户余额与 CNY 估值汇总（JSON/Markdown）
- `bills_generate_roi` — 生成月度或年度消费 ROI 审计报告并写入 `roi/`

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

解析结果只在 MCP 响应中返回，不生成标准化 JSON 或其他中间文件。每条交易同时返回：

- `tx_id`：20 位纯数字，全局去重键，直接写入账本
- `raw_tx_id`：平台/银行原始唯一键，仅用于审计和重算
- `time`：`invalid / full / date_only` 计数；`invalid > 0` 时禁止写入
- `time_invalid`：时间格式不合法的原始行，供修正账单

不会直接写 `bills/journal/`。AI 流程必须使用 MCP 返回的 `tx_id`
做重复匹配，不得在提示词或脚本里手写、加前缀或再次哈希。

## OpenCode 注册

```json
{
  "mcp": {
    "servers": {
      "bills": {
        "type": "local",
        "command": [
          "uv",
          "run",
          "--project",
          "/Users/enmu/.local/share/opencode/mcps/bills",
          "python",
          "/Users/enmu/.local/share/opencode/mcps/bills/bills_mcp.py"
        ],
        "cwd": "/Users/enmu/.local/share/opencode/mcps/bills"
      }
    }
  }
}
```
