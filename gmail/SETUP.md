# Gmail MCP — Google Cloud setup

This is the local Python Gmail MCP server. OAuth credentials and token stay on
this Mac.

## 1. Create a Google Cloud project

1. Open <https://console.cloud.google.com/>.
2. Create a project named `pim-gmail`.
3. Go to **APIs & Services → Library**, search for **Gmail API**, and click
   **Enable**.

## 2. Configure the OAuth consent screen

1. Open **Google Auth Platform** (or **OAuth consent screen**).
2. User type: **External**.
3. App name: `PIM Gmail`; fill in support email and developer contact.
4. Add scope: `https://www.googleapis.com/auth/gmail.readonly`.
5. Add your Gmail address under **Test users**.
6. Save.

For the first test, **Testing** status is fine. For long-running automation,
change publishing status to **In production** later and re-authorize once.
Google may show an "unverified app" warning; expected for personal use.

## 3. Create the OAuth client

1. Go to **APIs & Services → Credentials**.
2. **Create credentials → OAuth client ID**.
3. Application type: **Desktop app**.
4. Name: `PIM Gmail Desktop`.
5. Download the JSON file.

Save it here:

```sh
mkdir -p ~/.config/mcps/gmail
mv ~/Downloads/client_secret_*.json ~/.config/mcps/gmail/credentials.json
chmod 600 ~/.config/mcps/gmail/credentials.json
```

## 4. Authorize

```sh
uv run --project ~/Nexus/Toolkit/MCPs/gmail \
  python ~/Nexus/Toolkit/MCPs/gmail/auth.py
```

A browser opens. Choose your Gmail account, approve the read-only scope. If you
see "Google hasn't verified this app", click **Advanced → Go to PIM Gmail
(unsafe)** only if you created this client yourself.

The token is saved to `~/.config/mcps/gmail/token.json` with mode 600.

## 5. Verify

```sh
cd ~/Nexus/PIM
opencode mcp list
```

Then run the read-only test:

```sh
opencode run --agent pim --archived \
  "先用 gmail_status 检查 Gmail 授权，再用 gmail_search 搜索最近 3 封带附件的账单邮件，只列主题/发件人/日期/附件名；不要下载、不要写入。"
```

## Notes

- Scope is read-only: no send, delete, archive, or label changes.
- `credentials.json` and `token.json` must never be committed.
- If the token expires or you change your Google password, run
  `auth.py --force`.
- To revoke access: Google Account → Security → Third-party apps & services →
  remove `PIM Gmail`.
