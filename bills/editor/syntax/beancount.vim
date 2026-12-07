" Beancount syntax shared by Vim and Neovim. Each rule stays on one line.
if exists('b:current_syntax')
  finish
endif

syntax case match
syntax match beanComment ';.*$'
syntax region beanString start='"' skip='\\.' end='"' oneline contained
syntax match beanCurrency '\<[A-Z][A-Z0-9._-]*\>' contained
syntax match beanAmount '[+-]\?\d[0-9,]*\%(\.\d\+\)\?' contained nextgroup=beanCurrency skipwhite
syntax match BeanNegativeAmount '-\d[0-9,]*\%(\.\d\+\)\?' contained nextgroup=beanCurrency skipwhite
syntax match beanAccount '\<[[:upper:]][[:alnum:]-]*\%(:[[:alnum:]_-]\+\)\+' contained
syntax match beanTag '#[[:alnum:]_.-]\+' contained
syntax match beanLink '\^[[:alnum:]_.-]\+' contained
syntax match beanFlag '[*!]\ze\s' contained
syntax match beanPriceOp '@@\?' contained

syntax match beanDate '^\d\{4}-\d\{2}-\d\{2}\>' skipwhite nextgroup=beanDirective,beanTxn
syntax region beanDirective matchgroup=beanKeyword start='\%(open\|close\|commodity\|balance\|price\|pad\|event\|query\|note\|document\|custom\)\>' end='$' oneline contained
      \ contains=beanAccount,beanCurrency,beanString,beanAmount,BeanNegativeAmount,beanComment,beanTag,beanLink
syntax region beanTxn matchgroup=beanFlag start='\%(txn\>\|[*!&#?%PSTCURM]\ze\%(\s\|$\)\)' end='$' oneline contained
      \ contains=beanString,beanComment,beanTag,beanLink
syntax region beanPreamble matchgroup=beanKeyword start='^\%(option\|plugin\|include\|pushtag\|poptag\|pushmeta\|popmeta\)\>' end='$' oneline
      \ contains=beanString,beanComment,beanTag
syntax region beanPosting start='^\s\+\ze\%([*!]\s\+\)\?[[:upper:]][[:alnum:]-]*:' end='$' oneline
      \ contains=beanFlag,beanAccount,beanAmount,BeanNegativeAmount,beanCurrency,beanComment,beanCost,beanPriceOp
syntax region beanMetaLine matchgroup=beanMeta start='^\s\+[a-z][a-zA-Z0-9_-]*:\ze\%(\s\|$\)' end='$' oneline
      \ contains=beanString,beanComment,beanAmount,BeanNegativeAmount
syntax region beanCost start='{{\?' end='}}\?' oneline contained
      \ contains=beanAmount,BeanNegativeAmount,beanCurrency,beanString

highlight default link beanKeyword Keyword
highlight default link beanDate Comment
highlight default link beanString String
highlight default link beanComment Comment
highlight default link beanAccount Type
highlight default link beanAmount Number
highlight default link beanCurrency Number
highlight default link BeanNegativeAmount ErrorMsg
highlight default link beanCost Comment
highlight default link beanPriceOp Operator
highlight default link beanTag Comment
highlight default link beanLink Underlined
highlight default link beanMeta Comment
highlight default link beanFlag WarningMsg

let b:current_syntax = 'beancount'
