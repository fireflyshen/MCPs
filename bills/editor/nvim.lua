-- Self-contained Beancount / Bills workflow for Neovim.
-- Loaded automatically by EditorProfiles' generic project-local loader.

local M = {}

local editor_dir = vim.fn.fnamemodify(debug.getinfo(1, "S").source:sub(2), ":p:h")
local toolkit_dir = vim.fn.fnamemodify(editor_dir, ":h")
local bills_root = vim.g.bills_ledger_root or vim.env.BILLS_ROOT or vim.fn.expand("~/Nexus/Bills")

local index_cache = {}
local pending = {}
local index_generation = 0

local function current_file()
  local name = vim.api.nvim_buf_get_name(0)
  return name ~= "" and name or (bills_root .. "/main.bean")
end

local function tool_command(args)
  local py_rel = vim.fn.has("win32") == 1 and "/.venv/Scripts/python.exe" or "/.venv/bin/python"
  local py = toolkit_dir .. py_rel
  if vim.fn.executable(py) ~= 1 then
    py = vim.fn.executable("python3") == 1 and "python3" or "python"
  end
  local cmd = { py, toolkit_dir .. "/scripts/editor_tool.py" }
  for _, a in ipairs(args or {}) do
    cmd[#cmd + 1] = a
  end
  return cmd
end

local function decode(result)
  local raw = vim.trim(result.stdout or "")
  local ok, data = pcall(vim.json.decode, raw)
  if ok and type(data) == "table" then
    return data
  end
  return { ok = result.code == 0, output = raw ~= "" and raw or vim.trim(result.stderr or "") }
end

local function run_tool_json(args)
  local ok, obj = pcall(vim.system, tool_command(args), { text = true, env = { PYTHONUTF8 = "1" } })
  if not ok or not obj then
    return { ok = false, output = tostring(obj) }
  end
  local ok_wait, result = pcall(function() return obj:wait() end)
  if not ok_wait or not result then
    return { ok = false, output = tostring(result) }
  end
  return decode(result)
end

local function run_tool_async(args, done)
  local ok, err = pcall(vim.system, tool_command(args), { text = true, env = { PYTHONUTF8 = "1" } },
    vim.schedule_wrap(function(result) done(decode(result)) end))
  if not ok then
    done({ ok = false, output = tostring(err) })
  end
end

local function run_tool_text(args, stdin_text)
  local ok, obj = pcall(vim.system, tool_command(args), {
    text = true, stdin = stdin_text, env = { PYTHONUTF8 = "1" },
  })
  if not ok or not obj then
    vim.notify("Beancount: " .. tostring(obj), vim.log.levels.ERROR)
    return
  end
  local ok_wait, result = pcall(function() return obj:wait() end)
  if not ok_wait or not result or result.code ~= 0 then
    local msg = result and vim.trim(result.stderr or result.stdout or "") or tostring(result)
    vim.notify("Beancount: " .. msg, vim.log.levels.ERROR)
    return
  end
  return result.stdout or ""
end

local function file_key(file)
  local norm = vim.fs.normalize(vim.uv.fs_realpath(file) or file)
  return vim.fn.has("win32") == 1 and norm:lower() or norm
end

local function remember_index(file, data)
  if not data.accounts then
    return
  end
  index_cache[file_key(file)] = data
  for _, item in ipairs(data.files or {}) do
    index_cache[file_key(item.path)] = data
  end
end

local function get_index(refresh)
  local file = current_file()
  local cached = index_cache[file_key(file)]
  if cached and not refresh then
    return cached
  end
  local data = run_tool_json({ "index", "--file", file })
  remember_index(file, data)
  return data
end

local function warm_index(file)
  local key = file_key(file)
  if index_cache[key] or pending[key] then
    return
  end
  pending[key] = true
  local generation = index_generation
  run_tool_async({ "index", "--file", file }, function(data)
    pending[key] = nil
    if generation == index_generation then
      remember_index(file, data)
    end
  end)
end

local function invalidate_index()
  index_cache = {}
  index_generation = index_generation + 1
end

local function ensure_writable()
  if vim.bo.readonly or not vim.bo.modifiable then
    vim.notify("当前处于只读模式，请先按 ;i 切换到编辑模式", vim.log.levels.WARN)
    return false
  end
  return true
end

local function account_at_cursor()
  local line = vim.api.nvim_get_current_line()
  local col = vim.api.nvim_win_get_cursor(0)[2] + 1
  local first_match = nil
  local pos = 1
  while true do
    local s, e = line:find("[A-Z][A-Za-z0-9_-]*:[A-Za-z0-9:_-]+", pos)
    if not s then
      break
    end
    local tok = line:sub(s, e)
    if tok:match("^Assets:") or tok:match("^Liabilities:") or tok:match("^Equity:")
      or tok:match("^Income:") or tok:match("^Expenses:") then
      if not first_match then
        first_match = tok
      end
      if col >= s and col <= e then
        return tok
      end
    end
    pos = e + 1
  end
  return first_match
end

function M.complete(findstart, base)
  local line = vim.api.nvim_get_current_line()
  local col = vim.api.nvim_win_get_cursor(0)[2]
  local prefix = line:sub(1, col)
  if findstart == 1 then
    local start = prefix:find("[#^%w:_.-]+$")
    return start and (start - 1) or -2
  end
  local file = current_file()
  local idx = index_cache[file_key(file)]
  if not idx then
    warm_index(file)
    return {}
  end
  local results = {}
  local low = base:lower()
  if base:sub(1, 1) == "#" then
    local needle = low:sub(2)
    for _, t in ipairs(idx.tags or {}) do
      if needle == "" or t:lower():find(needle, 1, true) then
        results[#results + 1] = { word = "#" .. t, menu = "[Tag]" }
      end
    end
    return results
  elseif base:sub(1, 1) == "^" then
    local needle = low:sub(2)
    for _, lk in ipairs(idx.links or {}) do
      if needle == "" or lk:lower():find(needle, 1, true) then
        results[#results + 1] = { word = "^" .. lk, menu = "[Link]" }
      end
    end
    return results
  elseif prefix:match("%-?[%d,.]+%s+[%w._-]*$") then
    for _, cur in ipairs(idx.currencies or {}) do
      if low == "" or cur:lower():find(low, 1, true) then
        results[#results + 1] = { word = cur, menu = "[Currency]" }
      end
    end
    return results
  end
  for _, a in ipairs(idx.accounts or {}) do
    if not a.closed then
      local desc = (a.flux_label and a.flux_label ~= "") and a.flux_label or (a.label or "")
      if low == "" or a.name:lower():find(low, 1, true) or desc:lower():find(low, 1, true) then
        local curs = (a.currencies and #a.currencies > 0) and ("[" .. table.concat(a.currencies, ",") .. "] ") or ""
        results[#results + 1] = { word = a.name, menu = curs .. desc }
      end
    end
  end
  return results
end

_G.ReadingBeancountComplete = M.complete

function M.align(line1, line2)
  if not ensure_writable() then
    return
  end
  local bufnr = vim.api.nvim_get_current_buf()
  local total = vim.api.nvim_buf_line_count(bufnr)
  local s = math.max(1, line1 or 1)
  local e = math.min(total, line2 or total)
  local orig_lines = vim.api.nvim_buf_get_lines(bufnr, s - 1, e, false)
  local orig_text = table.concat(orig_lines, "\n") .. "\n"
  local aligned = run_tool_text({ "align", "--file", current_file() }, orig_text)
  if not aligned then
    return
  end
  if aligned == orig_text then
    vim.notify("Beancount 金额已对齐（无需修改）", vim.log.levels.INFO)
    return
  end
  local new_lines = vim.split(aligned:gsub("\n$", ""), "\n", { plain = true })
  local cursor = vim.api.nvim_win_get_cursor(0)
  vim.api.nvim_buf_set_lines(bufnr, s - 1, e, false, new_lines)
  local max_line = vim.api.nvim_buf_line_count(bufnr)
  vim.api.nvim_win_set_cursor(0, { math.min(cursor[1], max_line), cursor[2] })
  vim.notify("已按 Bills 规范对齐（col 72/74）", vim.log.levels.INFO)
end

function M.insert_account()
  if not ensure_writable() then
    return
  end
  local idx = get_index(true)
  if not idx or not idx.accounts then
    return
  end
  local items = {}
  for _, a in ipairs(idx.accounts) do
    if not a.closed then
      local desc = (a.flux_label and a.flux_label ~= "") and a.flux_label or (a.label or "")
      local curs = (a.currencies and #a.currencies > 0) and ("[" .. table.concat(a.currencies, ",") .. "]") or ""
      local label = string.format("%-38s  %-9s  %s", a.name, curs, desc)
      items[#items + 1] = { label = vim.trim(label), account = a.name }
    end
  end
  local target_win = vim.api.nvim_get_current_win()
  local target_buf = vim.api.nvim_get_current_buf()
  vim.ui.select(items, {
    prompt = "插入 Beancount 账户:",
    format_item = function(item) return item.label end,
  }, function(choice)
    if not choice then
      return
    end
    vim.schedule(function()
      if not vim.api.nvim_win_is_valid(target_win) or not vim.api.nvim_buf_is_valid(target_buf) then
        return
      end
      if vim.bo[target_buf].readonly or not vim.bo[target_buf].modifiable then
        vim.notify("当前处于只读模式，请先按 ;i 切换到编辑模式", vim.log.levels.WARN)
        return
      end
      local pos = vim.api.nvim_win_get_cursor(target_win)
      local row, col = pos[1] - 1, pos[2]
      local line = vim.api.nvim_buf_get_lines(target_buf, row, row + 1, false)[1] or ""
      if line == "" then
        local text = "    " .. choice.account .. "  "
        vim.api.nvim_buf_set_lines(target_buf, row, row + 1, false, { text })
        vim.api.nvim_win_set_cursor(target_win, { row + 1, #text })
      else
        -- Advance past full UTF-8 codepoint at cursor so CJK characters are never split mid-sequence.
        local next_col = vim.fn.matchend(line, ".", col)
        local insert_at = (next_col and next_col > col) and math.min(next_col, #line) or math.min(col + 1, #line)
        vim.api.nvim_buf_set_text(target_buf, row, insert_at, row, insert_at, { choice.account })
        vim.api.nvim_win_set_cursor(target_win, { row + 1, insert_at + #choice.account })
      end
    end)
  end)
end

function M.new_transaction()
  if not ensure_writable() then
    return
  end
  local data = run_tool_json({ "new-tx", "--file", current_file() })
  if not data or not data.lines then
    return
  end
  local bufnr = vim.api.nvim_get_current_buf()
  local cur_line = vim.api.nvim_win_get_cursor(0)[1]
  local total = vim.api.nvim_buf_line_count(bufnr)
  local insert_lines = {}
  if not (total == 1 and vim.api.nvim_buf_get_lines(bufnr, 0, 1, false)[1] == "") then
    insert_lines[#insert_lines + 1] = ""
    insert_lines[#insert_lines + 1] = ""
  end
  local head_offset = #insert_lines + 1
  for _, ln in ipairs(data.lines) do
    insert_lines[#insert_lines + 1] = ln
  end
  vim.api.nvim_buf_set_lines(bufnr, cur_line, cur_line, false, insert_lines)
  local target_row = cur_line + head_offset
  local head_text = vim.api.nvim_buf_get_lines(bufnr, target_row - 1, target_row, false)[1] or ""
  local qcol = head_text:find('"') or 1
  vim.api.nvim_win_set_cursor(0, { target_row, qcol })
  vim.notify("已插入规范交易模板（光标已定位到 Payee）", vim.log.levels.INFO)
end

function M.toggle_flag()
  if not ensure_writable() then
    return
  end
  local cur = vim.api.nvim_win_get_cursor(0)[1]
  for row = cur, 1, -1 do
    local line = vim.api.nvim_buf_get_lines(0, row - 1, row, false)[1] or ""
    local pre, flag, rest = line:match("^(%d%d%d%d%-%d%d%-%d%d%s+)([*!])(%s.*)$")
    if pre and flag then
      local next_flag = flag == "*" and "!" or "*"
      vim.api.nvim_buf_set_lines(0, row - 1, row, false, { pre .. next_flag .. rest })
      vim.notify("交易状态已切换为：" .. (next_flag == "*" and "* (已核实)" or "! (待核实)"), vim.log.levels.INFO)
      return
    end
  end
  vim.notify("未找到当前交易头", vim.log.levels.WARN)
end

function M.goto_definition()
  local acct = account_at_cursor()
  if not acct then
    vim.notify("光标处未找到 Beancount 账户名", vim.log.levels.WARN)
    return
  end
  local def
  for _, item in ipairs(get_index(false).accounts or {}) do
    if item.name == acct then
      def = item
      break
    end
  end
  if not def or not def.file or vim.fn.filereadable(def.file) ~= 1 then
    vim.notify("未找到账户定义：" .. acct, vim.log.levels.WARN)
    return
  end
  vim.cmd("normal! m'")
  vim.cmd.edit(vim.fn.fnameescape(def.file))
  if def.line then
    vim.api.nvim_win_set_cursor(0, { def.line, 0 })
    vim.cmd("normal! zz")
  end
end

function M.hover()
  local acct = account_at_cursor()
  if not acct then
    vim.notify("光标处未找到 Beancount 账户名", vim.log.levels.WARN)
    return
  end
  local data = run_tool_json({ "hover", "--file", current_file(), "--account", acct })
  if not data or not data.lines then
    return
  end
  vim.lsp.util.open_floating_preview(data.lines, "markdown", {
    border = "rounded",
    focus_id = "beancount_hover",
    max_width = 76,
  })
end

function M.next_tx()
  local pos = vim.fn.search("^\\d\\{4}-\\d\\{2}-\\d\\{2}\\s\\+[*!]", "W")
  if pos == 0 then
    vim.notify("已到达最后一笔交易", vim.log.levels.INFO)
  end
end

function M.prev_tx()
  local pos = vim.fn.search("^\\d\\{4}-\\d\\{2}-\\d\\{2}\\s\\+[*!]", "bW")
  if pos == 0 then
    vim.notify("已到达第一笔交易", vim.log.levels.INFO)
  end
end

function M.open_main()
  local idx = get_index(false)
  if idx and idx.main_bean and vim.fn.filereadable(idx.main_bean) == 1 then
    vim.cmd.edit(vim.fn.fnameescape(idx.main_bean))
  else
    vim.notify("未找到 main.bean", vim.log.levels.WARN)
  end
end

function M.open_prices()
  local idx = get_index(false)
  local fx = idx and idx.root and (idx.root .. "/prices/fx.bean") or nil
  if fx and vim.fn.filereadable(fx) == 1 then
    vim.cmd.edit(vim.fn.fnameescape(fx))
  else
    vim.notify("未找到 prices/fx.bean", vim.log.levels.WARN)
  end
end

function M.open_file()
  local idx = get_index(true)
  if not idx or not idx.files or #idx.files == 0 then
    vim.notify("未找到账本文件", vim.log.levels.WARN)
    return
  end
  local target_win = vim.api.nvim_get_current_win()
  vim.ui.select(idx.files, {
    prompt = "打开账本文件:",
    format_item = function(item) return string.format("%s  %s", item.group, item.rel) end,
  }, function(choice)
    if choice and choice.path and vim.fn.filereadable(choice.path) == 1 then
      vim.schedule(function()
        if vim.api.nvim_win_is_valid(target_win) then
          vim.api.nvim_set_current_win(target_win)
        end
        vim.cmd.edit(vim.fn.fnameescape(choice.path))
      end)
    end
  end)
end

local function show_scratch(title, text)
  local buf = vim.api.nvim_create_buf(false, true)
  vim.bo[buf].bufhidden = "wipe"
  vim.bo[buf].filetype = "markdown"
  local lines = vim.split("# " .. title .. "\n\n" .. (text or ""), "\n", { plain = true })
  vim.api.nvim_buf_set_lines(buf, 0, -1, false, lines)
  vim.bo[buf].modifiable = false
  vim.bo[buf].readonly = true
  vim.cmd("botright split")
  vim.api.nvim_win_set_buf(0, buf)
  vim.api.nvim_win_set_height(0, math.min(22, math.max(10, #lines + 2)))
  vim.keymap.set("n", "q", "<Cmd>close<CR>", { buffer = buf, silent = true, nowait = true })
  vim.keymap.set("n", "<Esc>", "<Cmd>close<CR>", { buffer = buf, silent = true, nowait = true })
end

function M.check()
  vim.notify("正在校验 Beancount 账本", vim.log.levels.INFO)
  run_tool_async({ "check", "--file", current_file() }, function(result)
    local items = {}
    for _, d in ipairs(result.diagnostics or {}) do
      items[#items + 1] = { filename = d.file, lnum = d.line, text = d.message }
    end
    vim.fn.setqflist({}, " ", { title = "Beancount Check", items = items })
    show_scratch("Beancount Check", result.output or "")
  end)
end

function M.summary()
  vim.notify("正在计算月度财务简报...", vim.log.levels.INFO)
  run_tool_async({ "summary", "--file", current_file(), "--format", "markdown" }, function(result)
    show_scratch("Bills Monthly Summary", result.output or "")
  end)
end

function M.update_fx()
  vim.notify("正在拉取最新汇率...", vim.log.levels.INFO)
  run_tool_async({ "update-fx", "--file", current_file() }, function(res)
    invalidate_index()
    show_scratch("Beancount FX", (res and res.output) or "")
  end)
end

function M.fava()
  local res = run_tool_json({ "fava", "--file", current_file() })
  if not res or not res.ok then
    vim.notify("Fava 启动失败：" .. ((res and res.error) or "未知错误"), vim.log.levels.ERROR)
    return
  end
  local open_url = function()
    if vim.ui and vim.ui.open then
      vim.ui.open(res.url)
    end
  end
  if res.already_running then
    open_url()
    vim.notify("Fava 已在运行：" .. res.url, vim.log.levels.INFO)
  else
    vim.notify("正在启动 Fava (" .. res.url .. ")，约 2 秒后自动打开浏览器...", vim.log.levels.INFO)
    vim.defer_fn(open_url, 2000)
  end
end

function M.setup_buffer(bufnr)
  bufnr = bufnr or vim.api.nvim_get_current_buf()
  if vim.b[bufnr].reading_beancount_ready then
    return
  end
  vim.b[bufnr].reading_beancount_ready = true
  vim.bo[bufnr].tabstop = 4
  vim.bo[bufnr].shiftwidth = 4
  vim.bo[bufnr].softtabstop = 4
  vim.bo[bufnr].expandtab = true
  vim.bo[bufnr].commentstring = "; %s"
  vim.bo[bufnr].textwidth = 0
  vim.bo[bufnr].omnifunc = "v:lua.ReadingBeancountComplete"
  _G.ReadingBeancountComplete = M.complete

  local group = vim.api.nvim_create_augroup("ReadingBeancount", { clear = false })
  vim.api.nvim_create_autocmd("InsertEnter", {
    group = group, buffer = bufnr,
    callback = function(event)
      if vim.bo[event.buf].filetype == "beancount" and vim.bo[event.buf].modifiable then
        warm_index(current_file())
      end
    end,
  })
  vim.api.nvim_create_autocmd("BufWritePost", { group = group, buffer = bufnr, callback = invalidate_index })

  local o = function(desc) return { buffer = bufnr, silent = true, desc = desc } end
  vim.keymap.set("n", ",=", function() M.align() end, o("Beancount: 对齐金额 (col 72)"))
  vim.keymap.set("x", ",=", function()
    local l1 = vim.fn.line("v")
    local l2 = vim.fn.line(".")
    if l1 > l2 then l1, l2 = l2, l1 end
    vim.api.nvim_feedkeys(vim.api.nvim_replace_termcodes("<Esc>", true, false, true), "n", false)
    vim.schedule(function() M.align(l1, l2) end)
  end, o("Beancount: 对齐选区金额"))
  vim.keymap.set("n", ",a", M.insert_account, o("Beancount: 插入活跃账户"))
  vim.keymap.set("n", ",n", M.new_transaction, o("Beancount: 新建规范交易"))
  vim.keymap.set("n", ",t", M.toggle_flag, o("Beancount: 切换 * / ! 状态"))
  vim.keymap.set("n", ",c", M.check, o("Beancount: 校验与人民币估值"))
  vim.keymap.set("n", ",b", M.summary, o("Beancount: 本月财务简报"))
  vim.keymap.set("n", ",x", M.update_fx, o("Beancount: 拉取最新汇率"))
  vim.keymap.set("n", ",f", M.fava, o("Beancount: 打开 Fava 看板"))
  vim.keymap.set("n", ",k", M.hover, o("Beancount: 账户余额与流水"))
  vim.keymap.set("n", ",g", M.goto_definition, o("Beancount: 跳转账户定义"))
  vim.keymap.set("n", ",d", M.goto_definition, o("Beancount: 跳转账户定义"))
  vim.keymap.set("n", ",j", M.next_tx, o("Beancount: 下一笔交易"))
  vim.keymap.set("n", ",J", M.prev_tx, o("Beancount: 上一笔交易"))
  vim.keymap.set("n", ",m", M.open_main, o("Beancount: 打开 main.bean"))
  vim.keymap.set("n", ",p", M.open_prices, o("Beancount: 打开 prices/fx.bean"))
  vim.keymap.set("n", ",o", M.open_file, o("Beancount: 切换账本文件"))
  vim.keymap.set("n", "gd", M.goto_definition, o("Beancount: 跳转账户定义"))
  vim.keymap.set("n", "K", M.hover, o("Beancount: 账户余额与流水"))
  vim.keymap.set("n", "]t", M.next_tx, o("Beancount: 下一笔交易"))
  vim.keymap.set("n", "[t", M.prev_tx, o("Beancount: 上一笔交易"))

  local ok_wk, wk = pcall(require, "which-key")
  if ok_wk and wk.add then
    wk.add({
      { ",", group = "Beancount / 账本", buffer = bufnr },
    })
  end
end

-- Register project-local runtimepath (syntax), filetype detection, and buffer setup.
if not vim.g.bills_beancount_loaded then
  vim.g.bills_beancount_loaded = true
  vim.opt.rtp:prepend(editor_dir)
  vim.filetype.add({
    extension = { bean = "beancount", beancount = "beancount" },
  })
  local grp = vim.api.nvim_create_augroup("BillsBeancountProject", { clear = true })
  vim.api.nvim_create_autocmd("FileType", {
    group = grp,
    pattern = "beancount",
    callback = function(ev)
      vim.wo.wrap = false
      M.setup_buffer(ev.buf)
    end,
  })
  -- Upgrade currently open .bean/.beancount buffers immediately.
  for _, buf in ipairs(vim.api.nvim_list_bufs()) do
    if vim.api.nvim_buf_is_loaded(buf) then
      local name = vim.api.nvim_buf_get_name(buf)
      if name:match("%.bean$") or name:match("%.beancount$") then
        vim.bo[buf].filetype = "beancount"
        M.setup_buffer(buf)
      end
    end
  end
end

return M
