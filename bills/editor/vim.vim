" Self-contained Beancount / Bills workflow for Vim.
" Loaded automatically by EditorProfiles' generic project-local loader.

if exists('g:bills_beancount_loaded')
  finish
endif
let g:bills_beancount_loaded = 1

let s:editor_dir = expand('<sfile>:p:h')
let s:toolkit_dir = fnamemodify(s:editor_dir, ':h')
let s:bills_root = get(g:, 'bills_ledger_root', empty($BILLS_ROOT) ? expand('~/Nexus/Bills') : expand($BILLS_ROOT))
execute 'set runtimepath^=' . escape(s:editor_dir, ' ,\')

let s:index_cache = {}
let s:pending = {}
let s:index_generation = 0
let s:hover_popup = -1

function! s:tool_cmd(args) abort
  let py = s:toolkit_dir . (has('win32') ? '/.venv/Scripts/python.exe' : '/.venv/bin/python')
  if !executable(py)
    let py = executable('python3') ? 'python3' : 'python'
  endif
  return [py, s:toolkit_dir . '/scripts/editor_tool.py'] + a:args
endfunction

function! s:current_file() abort
  let f = expand('%:p')
  return empty(f) ? (s:bills_root . '/main.bean') : f
endfunction

function! s:run_tool(args, ...) abort
  let stdin_text = a:0 >= 1 ? a:1 : ''
  let cmd = s:tool_cmd(a:args)
  return empty(stdin_text) ? reading#run_argv(cmd) : reading#run_argv(cmd, stdin_text)
endfunction

function! s:run_json(args) abort
  let [out, code] = s:run_tool(a:args)
  let trimmed = trim(out)
  if empty(trimmed)
    return {'ok': code == 0, 'code': code, 'output': ''}
  endif
  try
    return json_decode(trimmed)
  catch
    return {'ok': code == 0, 'code': code, 'output': trimmed}
  endtry
endfunction

function! s:collect_output(state, channel, text) abort
  let a:state.output .= a:text
endfunction

function! s:finish_tool(state, callback, channel) abort
  let raw = trim(a:state.output)
  try
    let data = json_decode(raw)
  catch
    let data = {'ok': v:false, 'output': raw}
  endtry
  call call(a:callback, [data])
endfunction

function! s:run_async(args, Callback) abort
  let state = {'output': ''}
  let job = job_start(s:tool_cmd(a:args), {
        \ 'in_io': 'null', 'err_io': 'out', 'out_mode': 'raw',
        \ 'env': {'PYTHONUTF8': '1'},
        \ 'out_cb': function('s:collect_output', [state]),
        \ 'close_cb': function('s:finish_tool', [state, a:Callback]),
        \ })
  if job_status(job) ==# 'fail'
    call call(a:Callback, [{'ok': v:false, 'output': '无法启动 Beancount 工具'}])
  endif
endfunction

function! s:key(file) abort
  let k = substitute(resolve(fnamemodify(a:file, ':p')), '\', '/', 'g')
  return has('win32') ? tolower(k) : k
endfunction

function! s:remember_index(file, data) abort
  if type(a:data) != v:t_dict || !has_key(a:data, 'accounts') | return | endif
  let s:index_cache[s:key(a:file)] = a:data
  for entry in get(a:data, 'files', [])
    let s:index_cache[s:key(entry.path)] = a:data
  endfor
endfunction

function! s:get_index(refresh) abort
  let file = s:current_file()
  let key = s:key(file)
  if !a:refresh && has_key(s:index_cache, key)
    return s:index_cache[key]
  endif
  let data = s:run_json(['index', '--file', file])
  call s:remember_index(file, data)
  return data
endfunction

function! s:index_done(key, generation, data) abort
  if has_key(s:pending, a:key) | call remove(s:pending, a:key) | endif
  if a:generation == s:index_generation
    call s:remember_index(a:key, a:data)
  endif
endfunction

function! BillsBeancount_warm_index() abort
  let file = s:current_file()
  let key = s:key(file)
  if has_key(s:index_cache, key) || has_key(s:pending, key) | return | endif
  let s:pending[key] = 1
  call s:run_async(['index', '--file', file], function('s:index_done', [key, s:index_generation]))
endfunction

function! s:ensure_writable() abort
  if &l:readonly || !&l:modifiable
    echohl WarningMsg | echom '当前处于只读模式，请先按 ;i 切换到编辑模式' | echohl None
    return 0
  endif
  return 1
endfunction

function! s:account_at_cursor() abort
  let line = getline('.')
  let col = col('.') - 1
  let pat = '\v<(Assets|Liabilities|Equity|Income|Expenses):[A-Za-z0-9:_-]+'
  let first = ''
  let pos = 0
  while 1
    let m = matchstrpos(line, pat, pos)
    if m[1] < 0 | break | endif
    if empty(first) | let first = m[0] | endif
    if col >= m[1] && col <= m[2]
      return m[0]
    endif
    let pos = m[2]
  endwhile
  return first
endfunction

function! BillsBeancount_complete(findstart, base) abort
  let line = getline('.')
  let col = col('.') - 1
  let prefix = strpart(line, 0, col)
  if a:findstart
    let idx = match(prefix, '[#^A-Za-z0-9:_.-]\+$')
    return idx >= 0 ? idx : -2
  endif
  let data = get(s:index_cache, s:key(s:current_file()), {})
  if empty(data)
    call BillsBeancount_warm_index()
    return []
  endif
  let res = []
  let low = tolower(a:base)
  if a:base =~# '^#'
    let needle = strpart(low, 1)
    for t in get(data, 'tags', [])
      if empty(needle) || stridx(tolower(t), needle) >= 0
        call add(res, {'word': '#' . t, 'menu': '[Tag]'})
      endif
    endfor
    return res
  elseif a:base =~# '^\^'
    let needle = strpart(low, 1)
    for lk in get(data, 'links', [])
      if empty(needle) || stridx(tolower(lk), needle) >= 0
        call add(res, {'word': '^' . lk, 'menu': '[Link]'})
      endif
    endfor
    return res
  elseif prefix =~# '-\=[0-9,.]\+\s\+[A-Za-z0-9._-]*$'
    for cur in get(data, 'currencies', [])
      if empty(low) || stridx(tolower(cur), low) >= 0
        call add(res, {'word': cur, 'menu': '[Currency]'})
      endif
    endfor
    return res
  endif
  for a in get(data, 'accounts', [])
    if get(a, 'closed', v:false) | continue | endif
    let name = get(a, 'name', '')
    let desc = !empty(get(a, 'flux_label', '')) ? a.flux_label : get(a, 'label', '')
    if empty(low) || stridx(tolower(name), low) >= 0 || stridx(tolower(desc), low) >= 0
      let curs = !empty(get(a, 'currencies', [])) ? '[' . join(a.currencies, ',') . '] ' : ''
      call add(res, {'word': name, 'menu': curs . desc})
    endif
  endfor
  return res
endfunction

function! BillsBeancount_align(line1, line2) abort
  if !s:ensure_writable() | return | endif
  let s = max([1, a:line1])
  let e = min([line('$'), a:line2])
  let orig_lines = getline(s, e)
  let orig_text = join(orig_lines, "\n") . "\n"
  let [aligned, code] = s:run_tool(['align', '--file', s:current_file()], orig_text)
  if code != 0
    echohl ErrorMsg | echom 'beancount_tool 对齐失败：' . trim(aligned) | echohl None
    return
  endif
  if aligned ==# orig_text
    echom 'Beancount 金额已对齐（无需修改）'
    return
  endif
  let save_pos = getcurpos()
  let new_lines = split(substitute(aligned, '\n$', '', ''), "\n", 1)
  call setline(s, new_lines)
  if len(new_lines) < len(orig_lines)
    silent execute (s + len(new_lines)) . ',' . e . 'delete _'
  endif
  call setpos('.', save_pos)
  echom '已按 Bills 规范对齐（col 72/74）'
endfunction

function! s:insert_account_choice(line) abort
  let acct = trim(split(a:line, "\t")[0])
  if empty(acct) | return | endif
  let cur = getline('.')
  if empty(trim(cur))
    call setline('.', '    ' . acct . '  ')
    call cursor(line('.'), strlen('    ' . acct . '  ') + 1)
  else
    let byte_start = col('.') - 1
    let split_at = byte_start + strlen(matchstr(cur, '.', byte_start))
    let updated = strpart(cur, 0, split_at) . acct . strpart(cur, split_at)
    call setline('.', updated)
    call cursor(line('.'), split_at + strlen(acct))
  endif
endfunction

function! BillsBeancount_insert_account() abort
  if !s:ensure_writable() | return | endif
  let data = s:get_index(1)
  let rows = []
  for a in get(data, 'accounts', [])
    if get(a, 'closed', v:false) | continue | endif
    let name = get(a, 'name', '')
    let desc = !empty(get(a, 'flux_label', '')) ? a.flux_label : get(a, 'label', '')
    let curs = !empty(get(a, 'currencies', [])) ? '[' . join(a.currencies, ',') . ']' : ''
    call add(rows, name . "\t" . printf('%-38s  %-9s  %s', name, curs, desc))
  endfor
  if empty(rows)
    echom '未找到活跃账户'
    return
  endif
  if exists('*fzf#run')
    call fzf#run(fzf#wrap({
          \ 'source': rows,
          \ 'sink': function('s:insert_account_choice'),
          \ 'options': ['--prompt', '账户 > ', '--delimiter', "\t", '--with-nth', '2..'],
          \ }))
  else
    let labels = ['选择 Beancount 账户:'] + map(copy(rows), {i, v -> (i + 1) . '. ' . split(v, "\t")[1]})
    let idx = inputlist(labels)
    if idx > 0 && idx <= len(rows)
      call s:insert_account_choice(rows[idx - 1])
    endif
  endif
endfunction

function! BillsBeancount_new_transaction() abort
  if !s:ensure_writable() | return | endif
  let data = s:run_json(['new-tx', '--file', s:current_file()])
  let lines = get(data, 'lines', [])
  if empty(lines) | return | endif
  let cur = line('.')
  let prefix = (line('$') == 1 && empty(getline(1))) ? [] : ['', '']
  call append(cur, prefix + lines)
  let head_line = cur + len(prefix) + 1
  let qpos = stridx(getline(head_line), '"')
  call cursor(head_line, qpos >= 0 ? qpos + 2 : 1)
  echom '已插入规范交易模板（光标已定位到 Payee）'
endfunction

function! BillsBeancount_toggle_flag() abort
  if !s:ensure_writable() | return | endif
  let row = line('.')
  while row >= 1
    let txt = getline(row)
    let m = matchlist(txt, '^\(\d\{4}-\d\{2}-\d\{2}\s\+\)\([*!]\)\(\s.*\)$')
    if !empty(m)
      let nxt = m[2] ==# '*' ? '!' : '*'
      call setline(row, m[1] . nxt . m[3])
      echom '交易状态已切换为：' . (nxt ==# '*' ? '* (已核实)' : '! (待核实)')
      return
    endif
    let row -= 1
  endwhile
  echohl WarningMsg | echom '未找到当前交易头' | echohl None
endfunction

function! BillsBeancount_goto_definition() abort
  let acct = s:account_at_cursor()
  if empty(acct)
    echohl WarningMsg | echom '光标处未找到 Beancount 账户名' | echohl None
    return
  endif
  let accounts = get(s:get_index(0), 'accounts', [])
  let def = get(filter(copy(accounts), {_, item -> item.name ==# acct}), 0, {})
  let target = get(def, 'file', '')
  if empty(target) || !filereadable(target)
    echohl WarningMsg | echom '未找到账户定义：' . acct | echohl None
    return
  endif
  normal! m'
  execute 'edit ' . fnameescape(target)
  let lnum = get(def, 'line', 1)
  call cursor(lnum, 1)
  normal! zz
endfunction

function! BillsBeancount_hover() abort
  let acct = s:account_at_cursor()
  if empty(acct)
    echohl WarningMsg | echom '光标处未找到 Beancount 账户名' | echohl None
    return
  endif
  let data = s:run_json(['hover', '--file', s:current_file(), '--account', acct])
  let lines = get(data, 'lines', [])
  if empty(lines) | return | endif
  if exists('*popup_atcursor')
    if s:hover_popup > 0 | silent! call popup_close(s:hover_popup) | endif
    let s:hover_popup = popup_atcursor(lines, {
          \ 'padding': [0, 1, 0, 1],
          \ 'border': [1, 1, 1, 1],
          \ 'borderchars': get(g:, 'reading_popup_borderchars', ['─', '│', '─', '│', '╭', '╮', '╯', '╰']),
          \ 'highlight': 'NormalFloat',
          \ 'borderhighlight': ['ReadingPopupBorder'],
          \ 'moved': 'any',
          \ 'maxwidth': 76,
          \ })
  else
    for ln in lines | echom ln | endfor
  endif
endfunction

function! BillsBeancount_next_tx() abort
  if search('^\d\{4}-\d\{2}-\d\{2}\s\+[*!]', 'W') == 0
    echom '已到达最后一笔交易'
  endif
endfunction

function! BillsBeancount_prev_tx() abort
  if search('^\d\{4}-\d\{2}-\d\{2}\s\+[*!]', 'bW') == 0
    echom '已到达第一笔交易'
  endif
endfunction

function! BillsBeancount_open_main() abort
  let data = s:get_index(0)
  let target = get(data, 'main_bean', '')
  if !empty(target) && filereadable(target)
    execute 'edit ' . fnameescape(target)
  else
    echohl WarningMsg | echom '未找到 main.bean' | echohl None
  endif
endfunction

function! BillsBeancount_open_prices() abort
  let data = s:get_index(0)
  let fx = !empty(get(data, 'root', '')) ? data.root . '/prices/fx.bean' : ''
  if !empty(fx) && filereadable(fx)
    execute 'edit ' . fnameescape(fx)
  else
    echohl WarningMsg | echom '未找到 prices/fx.bean' | echohl None
  endif
endfunction

function! s:open_file_choice(line) abort
  let path = trim(split(a:line, "\t")[0])
  if !empty(path) && filereadable(path)
    execute 'edit ' . fnameescape(path)
  endif
endfunction

function! BillsBeancount_open_file() abort
  let data = s:get_index(1)
  let rows = []
  for f in get(data, 'files', [])
    call add(rows, f.path . "\t" . printf('%s  %s', f.group, f.rel))
  endfor
  if empty(rows)
    echohl WarningMsg | echom '未找到账本文件' | echohl None
    return
  endif
  if exists('*fzf#run')
    call fzf#run(fzf#wrap({
          \ 'source': rows,
          \ 'sink': function('s:open_file_choice'),
          \ 'options': ['--prompt', '账本文件 > ', '--delimiter', "\t", '--with-nth', '2..'],
          \ }))
  else
    let labels = ['打开账本文件:'] + map(copy(rows), {i, v -> (i + 1) . '. ' . split(v, "\t")[1]})
    let idx = inputlist(labels)
    if idx > 0 && idx <= len(rows)
      call s:open_file_choice(rows[idx - 1])
    endif
  endif
endfunction

function! s:show_scratch(title, text) abort
  botright new
  setlocal buftype=nofile bufhidden=wipe noswapfile filetype=markdown
  let lines = ['# ' . a:title, ''] + split(a:text, "\n", 1)
  call setline(1, lines)
  setlocal nomodifiable readonly
  execute 'resize ' . min([22, max([10, len(lines) + 2])])
  nnoremap <silent><buffer><nowait> q <Cmd>close<CR>
  if has('gui_running')
    nnoremap <silent><buffer><nowait> <Esc> <Cmd>close<CR>
  endif
endfunction

function! s:show_check(result) abort
  let items = map(copy(get(a:result, 'diagnostics', [])),
        \ {_, d -> {'filename': d.file, 'lnum': d.line, 'text': d.message}})
  call setqflist([], ' ', {'title': 'Beancount Check', 'items': items})
  call s:show_scratch('Beancount Check', get(a:result, 'output', ''))
endfunction

function! BillsBeancount_check() abort
  echom '正在校验 Beancount 账本'
  call s:run_async(['check', '--file', s:current_file()], function('s:show_check'))
endfunction

function! s:show_summary(result) abort
  call s:show_scratch('Bills Monthly Summary', get(a:result, 'output', ''))
endfunction

function! BillsBeancount_summary() abort
  echom '正在计算月度财务简报...'
  call s:run_async(['summary', '--file', s:current_file(), '--format', 'markdown'], function('s:show_summary'))
endfunction

function! s:show_fx(result) abort
  call BillsBeancount_invalidate_cache()
  call s:show_scratch('Beancount FX', get(a:result, 'output', ''))
endfunction

function! BillsBeancount_update_fx() abort
  echom '正在拉取最新汇率...'
  call s:run_async(['update-fx', '--file', s:current_file()], function('s:show_fx'))
endfunction

function! s:open_browser(url) abort
  if has('macunix')
    call job_start(['open', a:url], {'in_io': 'null', 'out_io': 'null', 'err_io': 'null'})
  elseif has('win32')
    call job_start(['rundll32.exe', 'url.dll,FileProtocolHandler', a:url], {'in_io': 'null', 'out_io': 'null', 'err_io': 'null'})
  else
    call job_start(['xdg-open', a:url], {'in_io': 'null', 'out_io': 'null', 'err_io': 'null'})
  endif
endfunction

function! BillsBeancount_fava() abort
  let res = s:run_json(['fava', '--file', s:current_file()])
  if !get(res, 'ok', v:false)
    echohl ErrorMsg | echom 'Fava 启动失败：' . get(res, 'error', '未知错误') | echohl None
    return
  endif
  let url = get(res, 'url', 'http://127.0.0.1:5000')
  if get(res, 'already_running', v:false)
    call s:open_browser(url)
    echom 'Fava 已在运行：' . url
  else
    echom '正在启动 Fava (' . url . ')，约 2 秒后自动打开浏览器...'
    call timer_start(2000, {-> s:open_browser(url)})
  endif
endfunction

function! BillsBeancount_invalidate_cache() abort
  let s:index_cache = {}
  let s:index_generation += 1
endfunction

function! BillsBeancount_setup_buffer() abort
  if exists('b:bills_beancount_ready') | return | endif
  let b:bills_beancount_ready = 1

  setlocal tabstop=4 shiftwidth=4 softtabstop=4 expandtab
  setlocal comments=b:; commentstring=;\ %s
  setlocal nowrap foldmethod=manual textwidth=0
  setlocal omnifunc=BillsBeancount_complete

  nnoremap <silent><buffer> ,= <Cmd>call BillsBeancount_align(1, line('$'))<CR>
  xnoremap <silent><buffer> ,= :<C-u>call BillsBeancount_align(line("'<"), line("'>"))<CR>
  nnoremap <silent><buffer> ,a <Cmd>call BillsBeancount_insert_account()<CR>
  nnoremap <silent><buffer> ,n <Cmd>call BillsBeancount_new_transaction()<CR>
  nnoremap <silent><buffer> ,t <Cmd>call BillsBeancount_toggle_flag()<CR>
  nnoremap <silent><buffer> ,c <Cmd>call BillsBeancount_check()<CR>
  nnoremap <silent><buffer> ,b <Cmd>call BillsBeancount_summary()<CR>
  nnoremap <silent><buffer> ,x <Cmd>call BillsBeancount_update_fx()<CR>
  nnoremap <silent><buffer> ,f <Cmd>call BillsBeancount_fava()<CR>
  nnoremap <silent><buffer> ,k <Cmd>call BillsBeancount_hover()<CR>
  nnoremap <silent><buffer> ,g <Cmd>call BillsBeancount_goto_definition()<CR>
  nnoremap <silent><buffer> ,d <Cmd>call BillsBeancount_goto_definition()<CR>
  nnoremap <silent><buffer> ,j <Cmd>call BillsBeancount_next_tx()<CR>
  nnoremap <silent><buffer> ,J <Cmd>call BillsBeancount_prev_tx()<CR>
  nnoremap <silent><buffer> ,m <Cmd>call BillsBeancount_open_main()<CR>
  nnoremap <silent><buffer> ,p <Cmd>call BillsBeancount_open_prices()<CR>
  nnoremap <silent><buffer> ,o <Cmd>call BillsBeancount_open_file()<CR>
  nnoremap <silent><buffer> gd <Cmd>call BillsBeancount_goto_definition()<CR>
  nnoremap <silent><buffer> K  <Cmd>call BillsBeancount_hover()<CR>
  nnoremap <silent><buffer> ]t <Cmd>call BillsBeancount_next_tx()<CR>
  nnoremap <silent><buffer> [t <Cmd>call BillsBeancount_prev_tx()<CR>

  augroup BillsBeancountBuf
    autocmd! * <buffer>
    autocmd InsertEnter <buffer> if &l:filetype ==# 'beancount' && &l:modifiable | call BillsBeancount_warm_index() | endif
    autocmd BufWritePost <buffer> call BillsBeancount_invalidate_cache()
  augroup END
endfunction

augroup BillsBeancountProject
  autocmd!
  autocmd BufNewFile,BufRead *.bean,*.beancount setfiletype beancount
  autocmd FileType beancount call BillsBeancount_setup_buffer()
augroup END

if expand('%:e') =~# '^\%(bean\|beancount\)$'
  setfiletype beancount
  call BillsBeancount_setup_buffer()
endif
