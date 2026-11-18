\ programming_tools.f -- Forth-2012 conditional compilation tools

: (tool-defined?)  ( "name" -- flag )
    parse-name (find)
    dup if
        2drop true
    else
        drop 2drop false
    then ;

: [defined]    ( "name" -- flag )  (tool-defined?) ; immediate
: [undefined]  ( "name" -- flag )  (tool-defined?) 0= ; immediate

: (tool-token=)  ( ca1 u1 ca2 u2 -- flag )
    (string-ci=) ;

\ Skip to the matching [ELSE] or [THEN]. Nested conditionals are counted, and
\ an exhausted non-interactive source reports the standard unexpected-EOF code.
: (skip-bracketed)  { level -- }
    begin
        begin
            parse-name dup
        while
            2dup s" [IF]" (tool-token=) if
                2drop 1 +to level
            else
                2dup s" [ELSE]" (tool-token=) if
                    2drop
                    level 1 = if exit then
                else
                    2dup s" [THEN]" (tool-token=) if
                        2drop
                        level 1- to level
                        level 0= if exit then
                    else
                        2drop
                    then
                then
            then
        repeat
        2drop
        refill 0= if -39 throw then
    again ;

: [if]    ( flag -- )  0= if 1 (skip-bracketed) then ; immediate
: [else]  ( -- )       1 (skip-bracketed) ; immediate
: [then]  ( -- )       ; immediate

\ A synonym has its own header/name token but redirects both interpretation
\ and compilation behavior to the original definition.
: synonym  ( "newname" "oldname" -- )
    parse-name dup 0= if 2drop -16 throw then
    2>r
    parse-name dup 0= if 2drop 2r> 2drop -13 throw then
    (find)
    dup 0= if
        drop 2drop 2r> 2drop -13 throw
    then
    drop
    2r> (header)
    (synonym-body) ;

: (name-visible?)  ( nt -- flag )
    cell+ c@ 128 and 0= ;

: (traverse-names)  { callback nt -- }
    begin nt while
        nt (name-visible?) if
            nt callback execute 0= if exit then
        then
        nt @ to nt
    repeat ;

: traverse-wordlist  { callback wid -- }
    callback
    wid get-current = if latest @ else wid @ then
    (traverse-names) ;

\ The standard specifies selectors, not the contents of these wordlists.
\ ASSEMBLER is populated by assembler.f. EDITOR contains FORTH as an escape.
wordlist constant editor-wordlist
editor-wordlist set-current
synonym forth forth
forth-wordlist set-current
: editor  ( -- )  editor-wordlist (set-first) ;
