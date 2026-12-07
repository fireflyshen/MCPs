#!/usr/bin/env python3
"""一次性 Gmail OAuth 授权脚本。

流程：
1. 读取 Google Cloud 下载的 Desktop OAuth client（credentials.json）。
2. 打开浏览器，让用户授权 gmail.readonly。
3. 本地回调拿到 authorization code，换取 access/refresh token。
4. 把 token 写到 ~/.config/mcps/gmail/token.json，权限 600。

之后 MCP server 会用 refresh token 自动续期，不需要反复运行本脚本。
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from google_auth_oauthlib.flow import InstalledAppFlow

# 只申请只读权限；与 gmail_mcp.py 中的 SCOPES 保持一致。
SCOPES = ["https://www.googleapis.com/auth/gmail.readonly"]

def _default_config_dir() -> Path:
    if sys.platform == "win32":
        base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return Path(base) / "mcps"
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "mcps"


# 代码在本仓库；credentials/token 放在系统配置目录，不进入 git。
CONFIG_DIR = Path(
    os.environ.get("MCP_CONFIG_DIR", _default_config_dir())
).expanduser()
GMAIL_CONFIG_DIR = Path(
    os.environ.get("GMAIL_CONFIG_DIR", CONFIG_DIR / "gmail")
).expanduser()
CREDENTIALS_PATH = Path(
    os.environ.get("GMAIL_CREDENTIALS", GMAIL_CONFIG_DIR / "credentials.json")
).expanduser()
TOKEN_PATH = Path(
    os.environ.get("GMAIL_TOKEN", GMAIL_CONFIG_DIR / "token.json")
).expanduser()


def main() -> int:
    """执行一次桌面 OAuth 流程，并把 token 落盘。"""
    parser = argparse.ArgumentParser(
        description="Authorize Gmail read-only access"
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="replace an existing token.json",
    )
    args = parser.parse_args()

    # credentials.json 必须来自 Google Cloud 的 Desktop OAuth client。
    if not CREDENTIALS_PATH.exists():
        print(f"Missing OAuth client file: {CREDENTIALS_PATH}")
        print(
            "Create a Desktop OAuth client in Google Cloud and save the JSON there."
        )
        return 1

    # 默认不覆盖已有 token；需要重新授权时显式传 --force。
    if TOKEN_PATH.exists() and not args.force:
        print(f"Token already exists: {TOKEN_PATH}")
        print("Use --force to authorize again and replace it.")
        return 0

    # run_local_server 会启动一个本地回调端口并打开浏览器；
    # port=0 让系统自动选空闲端口。
    flow = InstalledAppFlow.from_client_secrets_file(
        str(CREDENTIALS_PATH), SCOPES
    )
    creds = flow.run_local_server(
        port=0,
        open_browser=True,
        authorization_prompt_message="Open this URL to authorize Gmail read-only access: {url}",
        success_message="Authorization complete. You can close this window.",
    )

    # token 含 refresh token，属于敏感文件：目录存在即可，文件权限收紧到 600。
    TOKEN_PATH.parent.mkdir(parents=True, exist_ok=True)
    TOKEN_PATH.write_text(creds.to_json(), encoding="utf-8")
    if os.name != "nt":
        os.chmod(TOKEN_PATH, 0o600)
    print(f"Token saved: {TOKEN_PATH}")
    print("Scope: gmail.readonly (read-only)")
    return 0


if __name__ == "__main__":
    # 用退出码把成功/失败传给 shell，方便脚本化调用。
    raise SystemExit(main())
