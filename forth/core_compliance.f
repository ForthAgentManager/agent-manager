\ ============================================================================
\ core_compliance.f -- remaining portable Core interfaces and environment
\ ============================================================================

32 constant bl

: find  ( c-addr -- c-addr 0 | xt 1 | xt -1 )
    dup >r count (find)
    dup 0= if
        drop 2drop r> 0
    else
        r> drop
    then ;

create word-buffer 256 allot
: word  ( char "ccc<char>" -- c-addr )
    parse 255 min dup >r
    word-buffer 1+ swap cmove
    r> word-buffer c!
    word-buffer ;

: (environment-name=)  ( ca u ca2 u2 -- flag )  (string-ci=) ;

: environment?  { ca u -- false | i*x true }
    ca u s" /COUNTED-STRING" (environment-name=) if 255 true exit then
    ca u s" /HOLD" (environment-name=) if 256 true exit then
    ca u s" /PAD" (environment-name=) if 256 true exit then
    ca u s" ADDRESS-UNIT-BITS" (environment-name=) if 8 true exit then
    ca u s" MAX-CHAR" (environment-name=) if 255 true exit then
    ca u s" MAX-N" (environment-name=) if 9223372036854775807 true exit then
    ca u s" MAX-U" (environment-name=) if -1 true exit then
    ca u s" MAX-D" (environment-name=) if -1 9223372036854775807 true exit then
    ca u s" MAX-UD" (environment-name=) if -1 -1 true exit then
    ca u s" STACK-CELLS" (environment-name=) if 8192 true exit then
    ca u s" RETURN-STACK-CELLS" (environment-name=) if 8192 true exit then
    ca u s" FLOATING-STACK" (environment-name=) if 256 true exit then
    ca u s" MAX-FLOAT" (environment-name=) if 1.7976931348623157e308 true exit then
    ca u s" FLOORED" (environment-name=) if true true exit then
    ca u s" #LOCALS" (environment-name=) if 32 true exit then
    ca u s" WORDLISTS" (environment-name=) if 16 true exit then

    ca u s" CORE" (environment-name=) if true true exit then
    ca u s" CORE-EXT" (environment-name=) if true true exit then
    ca u s" BLOCK" (environment-name=) if true true exit then
    ca u s" BLOCK-EXT" (environment-name=) if true true exit then
    ca u s" DOUBLE" (environment-name=) if true true exit then
    ca u s" DOUBLE-EXT" (environment-name=) if true true exit then
    ca u s" EXCEPTION" (environment-name=) if true true exit then
    ca u s" EXCEPTION-EXT" (environment-name=) if true true exit then
    ca u s" FACILITY" (environment-name=) if true true exit then
    ca u s" FACILITY-EXT" (environment-name=) if true true exit then
    ca u s" FILE" (environment-name=) if true true exit then
    ca u s" FILE-EXT" (environment-name=) if true true exit then
    ca u s" FLOATING" (environment-name=) if true true exit then
    ca u s" FLOATING-EXT" (environment-name=) if true true exit then
    ca u s" LOCALS" (environment-name=) if true true exit then
    ca u s" LOCALS-EXT" (environment-name=) if true true exit then
    ca u s" MEMORY-ALLOC" (environment-name=) if true true exit then
    ca u s" MEMORY-ALLOC-EXT" (environment-name=) if true true exit then
    ca u s" SEARCH-ORDER" (environment-name=) if true true exit then
    ca u s" SEARCH-ORDER-EXT" (environment-name=) if true true exit then
    ca u s" STRING" (environment-name=) if true true exit then
    ca u s" STRING-EXT" (environment-name=) if true true exit then
    ca u s" TOOLS" (environment-name=) if true true exit then
    ca u s" TOOLS-EXT" (environment-name=) if true true exit then
    ca u s" XCHAR" (environment-name=) if true true exit then
    ca u s" XCHAR-EXT" (environment-name=) if true true exit then

    ca u s" XCHAR-ENCODING" (environment-name=) if s" UTF-8" true exit then
    ca u s" MAX-XCHAR" (environment-name=) if max-xchar true exit then
    ca u s" XCHAR-MAXMEM" (environment-name=) if xchar-maxmem true exit then
    false ;
