\ ============================================================================
\ recognizers.f -- final-stage interpreter hook and prefixed integer literals
\
\ A recognizer has stack effect:
\     ( c-addr u -- x true | c-addr u false )
\ Successful values are interpreted or compiled exactly like ordinary integer
\ literals. RECOGNIZER! installs any application recognizer; chaining the old
\ recognizer gives an extensible literal pipeline.
\ ============================================================================

: (digit-value)  ( c -- u true | false )
    dup 48 58 within if 48 - true exit then
    (ascii-upper)
    dup 65 91 within if 55 - true exit then
    drop false ;

: (parse-unsigned-base)  { ca u radix accumulator -- n true | ca u false }
    u 0= if ca u false exit then
    u 0 ?do
        ca i + c@ (digit-value) if
            dup radix u< 0= if drop ca u false unloop exit then
            accumulator radix * + to accumulator
        else
            ca u false unloop exit
        then
    loop
    accumulator true ;

: (recognized-base)  { original length ca u radix negative -- lo hi true | ca u false }
    u 0= if original length false exit then
    ca c@ 45 = if
        true to negative
        1 +to ca  -1 +to u
    else
        ca c@ 43 = if 1 +to ca  -1 +to u then
    then
    u 0= if original length false exit then
    \ >NUMBER is the one full-width accumulator.  The old local single-cell
    \ accumulator silently sign-extended prefixed trailing-dot literals above
    \ 2^64.  Save/restore BASE because a recognizer must not leak its radix.
    base @ >r  radix base !
    0 0 ca u >number                       ( lo hi ca2 u2 )
    r> base !
    dup 0= if
        2drop
        negative if dnegate then
        true exit
    then
    2drop 2drop original length false ;

: (prefix-number?)  { original length ca u negative -- x true | ca u false }
    u 0= if original length false exit then

    \ Forth-2012 character notation is exactly three source characters.
    u 3 = if
        ca c@ 39 =
        \ The caller normalizes all recognizer successes as a double before
        \ selecting its single- or double-literal result.
        ca 2 + c@ 39 = and if ca 1+ c@ 0 true exit then
    then

    ca c@ 45 = if
        true to negative
        1 +to ca  -1 +to u
    else
        ca c@ 43 = if 1 +to ca  -1 +to u then
    then
    u 0= if original length false exit then

    ca c@ 35 = if
        original length ca 1+ u 1- 10 negative (recognized-base) exit
    then
    ca c@ 36 = if
        original length ca 1+ u 1- 16 negative (recognized-base) exit
    then
    ca c@ 37 = if
        original length ca 1+ u 1- 2 negative (recognized-base) exit
    then
    u 2 < if original length false exit then
    ca c@ 48 <> if original length false exit then
    ca 1+ c@ (ascii-upper)
    dup 88 = if
        drop original length ca 2 + u 2 - 16 negative (recognized-base) exit
    then
    dup 66 = if
        drop original length ca 2 + u 2 - 2 negative (recognized-base) exit
    then
    79 = if
        original length ca 2 + u 2 - 8 negative (recognized-base) exit
    then
    original length false ;

variable prefix-double?

: prefix-number?  { ca u -- x true | lo hi 2 | ca u false }
    false prefix-double? !
    u 0> if
        ca u 1- + c@ 46 = if true prefix-double? ! -1 +to u then
    then
    ca u ca u 0 (prefix-number?) if
        prefix-double? @ if
            2
        else
            d>s true
        then
    else
        2drop ca u false
    then ;

: recognize  ( ca u -- x true | ca u false )
    recognizer@ ?dup if execute else false then ;

' prefix-number? recognizer!
