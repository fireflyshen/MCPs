;;; emacs.el --- Self-contained Beancount / Bills Emacs config -*- lexical-binding: t; -*-

;;; Commentary:
;; Project-local Emacs configuration for the Bills ledger repository.
;; Loaded on demand by EditorProfiles' generic project-local loader when opening
;; any file inside this repository.  Zero hardcoding in EditorProfiles.
;;
;; Keybindings in `beancount-mode' (local leader `,` in Evil normal/motion):
;;   ,=  Align postings/open/balance/price to col 72/74
;;   ,a  Insert active account (with Chinese flux_label)
;;   ,n  Insert canonical Bills transaction skeleton
;;   ,t  Toggle `*` (cleared) <-> `!` (pending)
;;   ,c  Check ledger + Mark-to-Market CNY net worth
;;   ,b  Monthly financial summary (`[`/`]` to switch months)
;;   ,x  Fetch latest FX rates
;;   ,f  Launch Fava web UI
;;   ,k / K   Hover account balance & recent 5 postings
;;   ,g / gd  Jump to account definition
;;   ,j / ]t  Next transaction   |   ,J / [t  Previous transaction
;;   ,m  main.bean  |  ,p  prices/fx.bean  |  ,M  current month  |  ,o  switch file

;;; Code:

(require 'cl-lib)
(require 'seq)
(require 'subr-x)

(defvar beancount-mode-map)
(defvar beancount-transaction-indent)
(defvar beancount-number-alignment-column)
(defvar reading--return-marker)
(defvar reading-hover-functions)
(defvar markdown-hide-markup)
(declare-function evil-define-key* "evil-core")
(declare-function evil-local-set-key "evil")
(declare-function evil-motion-state "evil")
(declare-function which-key-add-keymap-based-replacements "which-key")
(declare-function markdown-view-mode "markdown-mode")

(defvar bills-editor-root
  (file-name-as-directory (expand-file-name (or (getenv "BILLS_ROOT") "~/Nexus/Bills")))
  "Root directory of the Bills ledger repository.")

(defconst bills-toolkit-dir
  (file-name-directory
   (directory-file-name
    (file-name-directory (file-truename (or load-file-name buffer-file-name)))))
  "Installed Bills MCP runtime directory holding `.venv' and `scripts/'.")

(defvar bills-beancount--index-cache (make-hash-table :test #'equal))
(defvar bills-beancount--pending (make-hash-table :test #'equal))
(defvar bills-beancount--index-generation 0)
(defvar-local bills-beancount--summary-month nil)

(defface bills-beancount-negative-amount
  '((t :inherit error :weight semi-bold))
  "Face for negative Beancount posting amounts."
  :group 'beancount)

(defun bills-beancount--tool-cmd (args)
  "Build command list running `scripts/editor_tool.py' from installed Bills MCP runtime."
  (let* ((rel (if (eq system-type 'windows-nt) ".venv/Scripts/python.exe" ".venv/bin/python"))
         (venv-py (expand-file-name rel bills-toolkit-dir))
         (py (if (file-executable-p venv-py) venv-py (or (executable-find "python3") "python")))
         (script (expand-file-name "scripts/editor_tool.py" bills-toolkit-dir)))
    (append (list py script) args)))

(defun bills-beancount--run-json (args &optional stdin-text)
  "Run `editor_tool.py' with ARGS and optional STDIN-TEXT; return parsed alist."
  (let ((cmd (bills-beancount--tool-cmd args)))
    (with-temp-buffer
      (when stdin-text (insert stdin-text))
      (let ((status (apply #'call-process-region
                           (point-min) (point-max)
                           (car cmd) t t nil (cdr cmd))))
        (goto-char (point-min))
        (let ((raw (string-trim (buffer-string))))
          (if (string-empty-p raw)
              (list (cons 'ok (zerop status)) (cons 'code status))
            (or (ignore-errors
                  (json-parse-string raw :object-type 'alist :array-type 'list))
                (list (cons 'ok (zerop status)) (cons 'output raw)))))))))

(defun bills-beancount--run-text (args stdin-text)
  "Pipe STDIN-TEXT through `editor_tool.py' with ARGS; return stdout string."
  (let ((cmd (bills-beancount--tool-cmd args)))
    (with-temp-buffer
      (insert stdin-text)
      (let ((status (apply #'call-process-region
                           (point-min) (point-max)
                           (car cmd) t t nil (cdr cmd))))
        (unless (zerop status)
          (user-error "editor_tool.py 执行失败：%s" (string-trim (buffer-string))))
        (buffer-string)))))

(defun bills-beancount--run-async (args callback)
  "Run `editor_tool.py' asynchronously and pass parsed JSON to CALLBACK."
  (let* ((cmd (bills-beancount--tool-cmd args))
         (output (generate-new-buffer " *bills-beancount-tool*")))
    (condition-case err
        (make-process
         :name "bills-beancount-tool" :buffer output :noquery t :connection-type 'pipe
         :coding 'utf-8 :command cmd
         :sentinel
         (lambda (process _event)
           (when (memq (process-status process) '(exit signal failed))
             (unwind-protect
                 (when (buffer-live-p output)
                   (let ((raw (with-current-buffer output (buffer-string))))
                     (funcall callback
                              (or (ignore-errors
                                    (json-parse-string raw :object-type 'alist :array-type 'list))
                                  (list (cons 'output raw))))))
               (when (buffer-live-p output) (kill-buffer output))))))
      (error
       (kill-buffer output)
       (funcall callback (list (cons 'output (error-message-string err))))))))

(defun bills-beancount--current-file ()
  "Return current file path or `main.bean' under `bills-editor-root'."
  (or buffer-file-name (expand-file-name "main.bean" bills-editor-root)))

(defun bills-beancount--remember-index (file data)
  "Cache ledger index DATA under FILE and all included files."
  (when (assq 'accounts data)
    (puthash file data bills-beancount--index-cache)
    (dolist (entry (alist-get 'files data))
      (puthash (alist-get 'path entry) data bills-beancount--index-cache))))

(defun bills-beancount--index (&optional refresh)
  "Return parsed ledger index, refreshing when REFRESH is non-nil."
  (let* ((file (bills-beancount--current-file))
         (cached (unless refresh (gethash file bills-beancount--index-cache))))
    (or cached
        (let ((data (bills-beancount--run-json (list "index" "--file" file))))
          (bills-beancount--remember-index file data)
          data))))

(defun bills-beancount--warm-index ()
  "Warm ledger index asynchronously on first insert."
  (let ((file (bills-beancount--current-file))
        (generation bills-beancount--index-generation))
    (unless (or (file-remote-p file)
                (gethash file bills-beancount--pending)
                (gethash file bills-beancount--index-cache))
      (puthash file t bills-beancount--pending)
      (condition-case nil
          (bills-beancount--run-async
           (list "index" "--file" file)
           (lambda (data)
             (remhash file bills-beancount--pending)
             (when (= generation bills-beancount--index-generation)
               (bills-beancount--remember-index file data))))
        (error (remhash file bills-beancount--pending))))))

(defun bills-beancount--invalidate-cache ()
  "Clear cached index after saving a ledger file."
  (clrhash bills-beancount--index-cache)
  (cl-incf bills-beancount--index-generation))

(defun bills-beancount--ensure-writable ()
  "Abort cleanly if buffer is read-only."
  (when buffer-read-only
    (user-error "当前处于只读模式，请先按 ;i 切换到编辑模式")))

(defun bills-beancount--account-at-point ()
  "Return Beancount account name at point or on current line."
  (save-excursion
    (let ((bol (line-beginning-position))
          (eol (line-end-position))
          (pt (point))
          (re "\\<\\(?:Assets\\|Liabilities\\|Equity\\|Income\\|Expenses\\):[A-Za-z0-9:_-]+"))
      (goto-char bol)
      (let (found)
        (while (and (not found) (re-search-forward re eol t))
          (when (and (<= (match-beginning 0) pt) (<= pt (match-end 0)))
            (setq found (match-string-no-properties 0))))
        (unless found
          (goto-char bol)
          (when (re-search-forward re eol t)
            (setq found (match-string-no-properties 0))))
        found))))

(defun bills-beancount--match-negative-amount (limit)
  "Match negative posting amount outside strings/comments through LIMIT."
  (catch 'found
    (while (re-search-forward
            "[ \t]+\\(-[0-9,]+\\(?:\\.[0-9]+\\)?\\)[ \t]+[A-Z][A-Z0-9._-]*\\b" limit t)
      (unless (save-excursion (save-match-data (nth 8 (syntax-ppss (match-beginning 1)))))
        (throw 'found t)))
    nil))

(defun bills-beancount-capf ()
  "Completion-at-point for accounts, tags, links, and currencies."
  (let* ((pt (point))
         (line-prefix (buffer-substring-no-properties (line-beginning-position) pt))
         (kind
          (cond
           ((string-match "#\\([A-Za-z0-9_.-]*\\)\\'" line-prefix) 'tags)
           ((string-match "\\^\\([A-Za-z0-9_.-]*\\)\\'" line-prefix) 'links)
           ((string-match "-?[0-9,.]+[ \t]+\\([A-Za-z0-9._-]*\\)\\'" line-prefix) 'currencies)
           ((string-match "\\(?:^[ \t]+\\(?:[*!][ \t]+\\)?\\|^[0-9-]+ [a-z]+ \\)\\([A-Za-z0-9:_-]*\\)\\'" line-prefix) 'accounts)))
         (start (and kind (- pt (length (match-string 1 line-prefix)))))
         (idx (and kind (gethash (bills-beancount--current-file) bills-beancount--index-cache))))
    (cond
     ((not kind) nil)
     ((not idx) (bills-beancount--warm-index) nil)
     ((not (eq kind 'accounts)) (list start pt (alist-get kind idx) :exclusive 'no))
     (t
      (let ((names nil)
            (labels (make-hash-table :test #'equal)))
        (dolist (account (alist-get 'accounts idx))
          (unless (eq (alist-get 'closed account) t)
            (let* ((name (alist-get 'name account))
                   (label (alist-get 'flux_label account)))
              (push name names)
              (puthash name (if (string-empty-p (or label ""))
                                (or (alist-get 'label account) "")
                              label)
                       labels))))
        (list start pt (nreverse names) :exclusive 'no :annotation-function
              (lambda (name)
                (let ((label (gethash name labels "")))
                  (unless (string-empty-p label) (concat "  " label))))))))))

(defun bills-beancount-align (&optional beg end)
  "Align Beancount amounts & currencies to Bills col 72/74."
  (interactive (if (use-region-p) (list (region-beginning) (region-end)) (list nil nil)))
  (bills-beancount--ensure-writable)
  (let* ((use-reg (and beg end))
         (from (if use-reg (save-excursion (goto-char beg) (line-beginning-position)) (point-min)))
         (to (if use-reg (save-excursion (goto-char end) (if (bolp) (point) (line-end-position))) (point-max)))
         (orig (buffer-substring-no-properties from to))
         (aligned (bills-beancount--run-text (list "align" "--file" (bills-beancount--current-file)) orig))
         (final (if (and (not (string-suffix-p "\n" orig)) (string-suffix-p "\n" aligned))
                    (substring aligned 0 -1)
                  aligned)))
    (if (string= orig final)
        (message "Beancount 金额已对齐（无需修改）")
      (let ((line (line-number-at-pos))
            (col (current-column)))
        (delete-region from to)
        (goto-char from)
        (insert final)
        (goto-char (point-min))
        (forward-line (1- line))
        (move-to-column col)
        (message "已按 Bills 规范对齐（col 72/74）")))))

(defun bills-beancount-insert-account ()
  "Pick an active account (with Chinese flux_label) and insert at point."
  (interactive)
  (bills-beancount--ensure-writable)
  (let* ((idx (bills-beancount--index t))
         (active (seq-filter (lambda (a) (not (eq (alist-get 'closed a) t))) (alist-get 'accounts idx)))
         (items (mapcar (lambda (a)
                          (let* ((name (alist-get 'name a))
                                 (desc (or (let ((f (alist-get 'flux_label a)))
                                             (and (stringp f) (not (string-empty-p f)) f))
                                           (alist-get 'label a)
                                           ""))
                                 (curs (mapconcat #'identity (alist-get 'currencies a) ","))
                                 (label (string-join
                                         (delq nil
                                               (list (format "%-38s" name)
                                                     (unless (string-empty-p curs) (format "[%s]" curs))
                                                     (unless (string-empty-p desc) desc)))
                                         "  ")))
                            (cons label name)))
                        active))
         (picked (completing-read "插入 Beancount 账户: " (mapcar #'car items) nil t))
         (acct (cdr (assoc picked items))))
    (when acct (insert acct))))

(defun bills-beancount-new-transaction ()
  "Insert a new canonical Bills transaction skeleton below point."
  (interactive)
  (bills-beancount--ensure-writable)
  (let* ((data (bills-beancount--run-json (list "new-tx" "--file" (bills-beancount--current-file))))
         (text (alist-get 'text data)))
    (unless (and (stringp text) (not (string-empty-p text)))
      (user-error "无法生成交易模板"))
    (end-of-line)
    (let ((prefix (cond
                   ((= (point-min) (point-max)) "")
                   ((looking-back "\n\n\n" (max (point-min) (- (point) 3))) "")
                   ((looking-back "\n\n" (max (point-min) (- (point) 2))) "\n")
                   ((looking-back "\n" (max (point-min) (- (point) 1))) "\n\n")
                   (t "\n\n\n"))))
      (insert prefix)
      (let ((start (point)))
        (insert text)
        (goto-char start)
        (when (search-forward "\"" (line-end-position) t)
          (message "已插入规范交易模板（光标已定位到 Payee）"))))))

(defun bills-beancount-toggle-flag ()
  "Toggle `*` (cleared) <-> `!` (pending) on current transaction header."
  (interactive)
  (bills-beancount--ensure-writable)
  (save-excursion
    (end-of-line)
    (unless (re-search-backward "^\\([0-9]\\{4\\}-[0-9]\\{2\\}-[0-9]\\{2\\}[ \t]+\\)\\([*!]\\)\\([ \t]\\)" nil t)
      (user-error "未找到当前交易头"))
    (let ((next (if (string= (match-string 2) "*") "!" "*")))
      (replace-match (concat (match-string 1) next (match-string 3)) t t)
      (message "交易状态已切换为：%s" (if (string= next "*") "* (已核实)" "! (待核实)")))))

(defun bills-beancount-goto-definition ()
  "Jump to the `open` directive of the Beancount account under point."
  (interactive)
  (let* ((acct (or (bills-beancount--account-at-point)
                   (user-error "光标处未找到 Beancount 账户名")))
         (def (seq-find (lambda (item) (equal (alist-get 'name item) acct))
                        (alist-get 'accounts (bills-beancount--index))))
         (file (alist-get 'file def))
         (line (alist-get 'line def)))
    (unless (and (stringp file) (file-readable-p file))
      (user-error "未找到账户定义：%s" acct))
    (let ((origin (point-marker)))
      (find-file file)
      (when (integerp line)
        (goto-char (point-min))
        (forward-line (1- line))
        (recenter))
      (setq-local reading--return-marker origin))))

(defun bills-beancount-hover ()
  "Display live balance and recent 5 postings for account under point."
  (interactive)
  (let* ((acct (or (bills-beancount--account-at-point)
                   (user-error "光标处未找到 Beancount 账户名")))
         (data (bills-beancount--run-json
                (list "hover" "--file" (bills-beancount--current-file) "--account" acct)))
         (lines (alist-get 'lines data))
         (buf (get-buffer-create "*Beancount Account*")))
    (with-current-buffer buf
      (special-mode)
      (let ((inhibit-read-only t))
        (erase-buffer)
        (insert (string-join lines "\n") "\n"))
      (goto-char (point-min)))
    (display-buffer-in-side-window buf '((side . bottom) (window-height . 0.28)))))

(defun bills-beancount--hover-hook ()
  "Hook for `reading-hover-functions' when in `beancount-mode'."
  (when (derived-mode-p 'beancount-mode)
    (bills-beancount-hover)
    t))

(defun bills-beancount-next-tx ()
  "Jump to next Beancount transaction."
  (interactive)
  (let ((start (point)))
    (forward-line 1)
    (if (re-search-forward "^[0-9]\\{4\\}-[0-9]\\{2\\}-[0-9]\\{2\\}[ \t]+[*!]" nil t)
        (beginning-of-line)
      (goto-char start)
      (message "已到达最后一笔交易"))))

(defun bills-beancount-prev-tx ()
  "Jump to previous Beancount transaction."
  (interactive)
  (let ((start (point)))
    (beginning-of-line)
    (if (re-search-backward "^[0-9]\\{4\\}-[0-9]\\{2\\}-[0-9]\\{2\\}[ \t]+[*!]" nil t)
        (beginning-of-line)
      (goto-char start)
      (message "已到达第一笔交易"))))

(defun bills-beancount-open-main ()
  "Open `main.bean'."
  (interactive)
  (find-file (expand-file-name "main.bean" bills-editor-root)))

(defun bills-beancount-open-prices ()
  "Open `prices/fx.bean'."
  (interactive)
  (find-file (expand-file-name "prices/fx.bean" bills-editor-root)))

(defun bills-beancount-open-current-month ()
  "Open the current month's journal file at the end."
  (interactive)
  (let* ((ym (format-time-string "%Y-%m"))
         (year (substring ym 0 4))
         (monthly (expand-file-name (format "journal/%s/%s.bean" year ym) bills-editor-root)))
    (find-file (if (file-readable-p monthly) monthly (expand-file-name "main.bean" bills-editor-root)))
    (goto-char (point-max))))

(defun bills-beancount-open-file ()
  "Fuzzy-switch between ledger files."
  (interactive)
  (let* ((idx (bills-beancount--index t))
         (files (alist-get 'files idx))
         (items (mapcar (lambda (f)
                          (cons (format "%-4s  %s" (alist-get 'group f) (alist-get 'rel f))
                                (alist-get 'path f)))
                        files))
         (picked (completing-read "打开账本文件: " (mapcar #'car items) nil t))
         (target (cdr (assoc picked items))))
    (when (and target (file-readable-p target))
      (find-file target))))

(defun bills-beancount--available-months ()
  "Return sorted `YYYY-MM' list under `journal/'."
  (let* ((jdir (expand-file-name "journal" bills-editor-root))
         (files (and (file-directory-p jdir)
                     (directory-files-recursively jdir "^[0-9]\\{4\\}-[0-9]\\{2\\}\\.bean\\'")))
         (months (mapcar #'file-name-base files)))
    (sort (delete-dups months) #'string<)))

(defun bills-beancount--latest-month ()
  "Return latest available month or current calendar month."
  (or (car (last (bills-beancount--available-months)))
      (format-time-string "%Y-%m")))

(defun bills-beancount--shift-month (ym delta)
  "Shift `YYYY-MM' YM by DELTA months."
  (when (and (stringp ym) (string-match "^\\([0-9]\\{4\\}\\)-\\([0-9]\\{2\\}\\)$" ym))
    (let* ((y (string-to-number (match-string 1 ym)))
           (m (string-to-number (match-string 2 ym)))
           (idx (+ (* y 12) (1- m) delta))
           (ny (/ idx 12))
           (nm (1+ (% idx 12))))
      (when (< nm 1)
        (setq ny (1- ny) nm (+ nm 12)))
      (format "%04d-%02d" ny nm))))

(defun bills-beancount--show-view (buf-name title text &optional markdown-p month)
  "Render Bills view BUF-NAME with TITLE, TEXT, and single-key navigation."
  (let ((buf (get-buffer-create buf-name)))
    (with-current-buffer buf
      (if (and markdown-p (fboundp 'markdown-view-mode))
          (progn
            (markdown-view-mode)
            (setq-local markdown-hide-markup t))
        (special-mode))
      (setq-local bills-beancount--summary-month month
                  line-spacing 0.22)
      (display-line-numbers-mode -1)
      (let ((inhibit-read-only t))
        (erase-buffer)
        (if markdown-p
            (insert "\n" (string-trim-right text) "\n")
          (insert "\n" (propertize title 'face 'bold) "\n\n" (string-trim-right text) "\n"))
        (insert "\n────────────────────────────────────────────────────────────\n"
                (if markdown-p
                    "  [ 上月  ·  ] 下月  ·  e 本月账本  ·  c 校验  ·  x 汇率  ·  r 刷新  ·  q 退出\n"
                  "  e 本月账本  ·  b 月报  ·  c 校验  ·  x 汇率  ·  q 退出\n")))
      (setq buffer-read-only t)
      (when (fboundp 'evil-motion-state) (evil-motion-state))
      (dolist (binding `((,(kbd "q") . quit-window)
                         (,(kbd "<escape>") . quit-window)
                         (,(kbd "e") . bills-beancount-open-current-month)
                         (,(kbd "b") . bills-beancount-summary)
                         (,(kbd "c") . bills-beancount-check)
                         (,(kbd "x") . bills-beancount-update-fx)
                         (,(kbd "[") . bills-beancount-prev-month)
                         (,(kbd "]") . bills-beancount-next-month)
                         (,(kbd "r") . ,(if markdown-p
                                            (lambda () (interactive) (bills-beancount-summary bills-beancount--summary-month))
                                          #'bills-beancount-check))))
        (local-set-key (car binding) (cdr binding))
        (when (fboundp 'evil-local-set-key)
          (evil-local-set-key 'motion (car binding) (cdr binding))
          (evil-local-set-key 'normal (car binding) (cdr binding))))
      (goto-char (point-min)))
    (pop-to-buffer buf)))

(defun bills-beancount-check ()
  "Validate ledger via `beancount-tool check' (using Bills `.venv')."
  (interactive)
  (message "正在校验 Bills 账本...")
  (bills-beancount--run-async
   (list "check" "--file" (bills-beancount--current-file))
   (lambda (res)
     (bills-beancount--show-view "*Bills Check*" "Bills 账本校验" (or (alist-get 'output res) "")))))

(defun bills-beancount-summary (&optional month)
  "Show monthly financial summary for MONTH (default latest)."
  (interactive)
  (let ((ym (or month (bills-beancount--latest-month))))
    (message "正在计算 %s 财务简报..." ym)
    (bills-beancount--run-async
     (list "summary" "--file" (bills-beancount--current-file) "--month" ym "--format" "markdown")
     (lambda (res)
       (bills-beancount--show-view "*Bills Summary*" (format "财务简报 · %s" ym)
                                   (or (alist-get 'output res) "") t ym)))))

(defun bills-beancount-prev-month ()
  "Switch `*Bills Summary*' to previous month."
  (interactive)
  (let* ((cur (or bills-beancount--summary-month (bills-beancount--latest-month)))
         (avail (bills-beancount--available-months))
         (pos (cl-position cur avail :test #'equal))
         (target (if (and pos (> pos 0))
                     (nth (1- pos) avail)
                   (bills-beancount--shift-month cur -1))))
    (bills-beancount-summary target)))

(defun bills-beancount-next-month ()
  "Switch `*Bills Summary*' to next month."
  (interactive)
  (let* ((cur (or bills-beancount--summary-month (bills-beancount--latest-month)))
         (avail (bills-beancount--available-months))
         (latest (or (car (last avail)) cur))
         (pos (cl-position cur avail :test #'equal)))
    (if (or (equal cur latest) (and pos (= pos (1- (length avail)))))
        (message "已是最新账单月份（%s）" latest)
      (bills-beancount-summary (if pos (nth (1+ pos) avail) (bills-beancount--shift-month cur 1))))))

(defun bills-beancount-update-fx ()
  "Fetch latest FX rates via `beancount-tool update-fx'."
  (interactive)
  (message "正在拉取最新汇率...")
  (bills-beancount--run-async
   (list "update-fx" "--file" (bills-beancount--current-file))
   (lambda (res)
     (bills-beancount--invalidate-cache)
     (bills-beancount--show-view "*Bills FX*" "Bills 外币汇率" (or (alist-get 'output res) "")))))

(defun bills-beancount-fava ()
  "Launch Fava web dashboard for this ledger."
  (interactive)
  (let* ((res (bills-beancount--run-json (list "fava" "--file" (bills-beancount--current-file))))
         (ok (eq (alist-get 'ok res) t))
         (url (alist-get 'url res))
         (already (eq (alist-get 'already_running res) t)))
    (unless ok
      (user-error "Fava 启动失败：%s" (or (alist-get 'error res) "未知错误")))
    (if already
        (progn (browse-url url) (message "Fava 已在运行：%s" url))
      (message "正在启动 Fava（%s），约 2 秒后自动打开浏览器..." url)
      (run-at-time 2.0 nil #'browse-url url))))

(defvar bills-beancount-map (make-sparse-keymap)
  "Local `,` leader map for Bills Beancount files.")

(dolist (binding `(("=" . bills-beancount-align)
                   ("a" . bills-beancount-insert-account)
                   ("n" . bills-beancount-new-transaction)
                   ("t" . bills-beancount-toggle-flag)
                   ("c" . bills-beancount-check)
                   ("b" . bills-beancount-summary)
                   ("x" . bills-beancount-update-fx)
                   ("f" . bills-beancount-fava)
                   ("k" . bills-beancount-hover)
                   ("g" . bills-beancount-goto-definition)
                   ("d" . bills-beancount-goto-definition)
                   ("j" . bills-beancount-next-tx)
                   ("J" . bills-beancount-prev-tx)
                   ("m" . bills-beancount-open-main)
                   ("M" . bills-beancount-open-current-month)
                   ("p" . bills-beancount-open-prices)
                   ("o" . bills-beancount-open-file)
                   ("q" . ignore)
                   ("<escape>" . ignore)))
  (define-key bills-beancount-map (kbd (car binding)) (cdr binding)))

(with-eval-after-load 'which-key
  (which-key-add-keymap-based-replacements bills-beancount-map
    "=" "对齐金额 (col 72)"
    "a" "插入活跃账户"
    "n" "新建规范交易"
    "t" "切换 * / ! 状态"
    "c" "校验与人民币估值"
    "b" "本月财务简报"
    "x" "拉取最新汇率"
    "f" "打开 Fava 看板"
    "k" "悬浮账户信息与余额"
    "g" "跳转账户定义"
    "d" "跳转账户定义"
    "j" "下一笔交易"
    "J" "上一笔交易"
    "m" "打开 main.bean"
    "M" "打开本月账本"
    "p" "打开 prices/fx.bean"
    "o" "切换账本文件"))

(defun bills-beancount--mode-setup ()
  "Configure indentation, completion, styling, and keys in `beancount-mode'."
  (setq-local tab-width 4
              indent-tabs-mode nil
              beancount-transaction-indent 4
              beancount-number-alignment-column 72
              line-spacing 0.18
              truncate-lines t)
  (when (facep 'beancount-metadata)
    (face-remap-add-relative 'beancount-metadata :inherit 'shadow :height 0.88))
  (add-hook 'completion-at-point-functions #'bills-beancount-capf nil t)
  (add-hook 'after-save-hook #'bills-beancount--invalidate-cache nil t)
  (add-hook 'evil-insert-state-entry-hook #'bills-beancount--warm-index nil t)
  (font-lock-add-keywords nil
                          '((bills-beancount--match-negative-amount
                             (1 'bills-beancount-negative-amount prepend)))
                          'append))

(defun bills-beancount--activate-mode ()
  "Wire `beancount-mode' keymaps, hooks, and file associations."
  (when (locate-library "beancount")
    (autoload 'beancount-mode "beancount" nil t)
    (add-to-list 'auto-mode-alist '("\\.bean\\(?:count\\)?\\'" . beancount-mode)))
  (setq beancount-transaction-indent 4
        beancount-number-alignment-column 72)
  (with-eval-after-load 'beancount
    (with-eval-after-load 'evil
      (evil-define-key* '(normal motion) beancount-mode-map
        (kbd ",") bills-beancount-map
        (kbd "gd") #'bills-beancount-goto-definition
        (kbd "K") #'bills-beancount-hover
        (kbd "]t") #'bills-beancount-next-tx
        (kbd "[t") #'bills-beancount-prev-tx)
      (evil-define-key* 'visual beancount-mode-map
        (kbd ",=") #'bills-beancount-align)))
  (add-hook 'beancount-mode-hook #'bills-beancount--mode-setup)
  (when (boundp 'reading-hover-functions)
    (add-hook 'reading-hover-functions #'bills-beancount--hover-hook))
  ;; If current buffer was opened as fundamental-mode before this loader ran, upgrade it.
  (when (and buffer-file-name
             (string-match-p "\\.bean\\(?:count\\)?\\'" buffer-file-name)
             (not (derived-mode-p 'beancount-mode))
             (locate-library "beancount"))
    (beancount-mode)))

(bills-beancount--activate-mode)

(provide 'bills-editor)
;;; emacs.el ends here
