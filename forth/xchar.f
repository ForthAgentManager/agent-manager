\ ============================================================================
\ xchar.f -- Forth-2012 Extended-Character word set, UTF-8 implementation
\
\ The kernel's ordinary character and file words operate on primitive bytes.
\ These words add Unicode scalar values ("xchars") and strict UTF-8 traversal.
\ Malformed, incomplete, overlong, surrogate, and out-of-range encodings THROW
\ -77.  The non-standard UTF8-* helpers provide convenient non-throwing tests.
\ ============================================================================

1114111 constant max-xchar
4       constant xchar-maxmem
65533   constant utf8-replacement
-77     constant malformed-xchar

: xchar-valid?  ( xc -- f )
    dup 1114112 u<
    swap 55296 57344 within 0= and ;

: utf8-cont?  ( c -- f )  128 192 within ;

: (utf8-lead-size)  ( c -- u )
    dup 128 u< if drop 1 exit then
    dup 194 224 within if drop 2 exit then
    dup 224 240 within if drop 3 exit then
        240 245 within if 4 else 0 then ;

: xc-size  ( xchar -- u )
    dup xchar-valid? 0= if malformed-xchar throw then
    dup 128 u< if drop 1 exit then
    dup 2048 u< if drop 2 exit then
    dup 65536 u< if drop 3 exit then
    drop 4 ;

\ Decode exactly one scalar while never reading beyond CA U.
: (utf8-decode)  { ca u -- xchar count }
    u 0= if malformed-xchar throw then
    ca c@ dup 128 u< if 1 exit then

    dup 194 224 within if
        u 2 < if drop malformed-xchar throw then
        ca 1+ c@ dup utf8-cont? 0= if 2drop malformed-xchar throw then
        63 and swap 31 and 6 lshift or 2 exit
    then

    dup 224 240 within if
        u 3 < if drop malformed-xchar throw then
        ca 1+ c@ dup utf8-cont? 0= if 2drop malformed-xchar throw then
        over 224 = over 160 u< and if 2drop malformed-xchar throw then
        over 237 = over 160 u< 0= and if 2drop malformed-xchar throw then
        ca 2 + c@ dup utf8-cont? 0= if drop 2drop malformed-xchar throw then
        63 and
        swap 63 and 6 lshift or
        swap 15 and 12 lshift or
        dup xchar-valid? 0= if drop malformed-xchar throw then
        3 exit
    then

    dup 240 245 within if
        u 4 < if drop malformed-xchar throw then
        ca 1+ c@ dup utf8-cont? 0= if 2drop malformed-xchar throw then
        over 240 = over 144 u< and if 2drop malformed-xchar throw then
        over 244 = over 144 u< 0= and if 2drop malformed-xchar throw then
        ca 2 + c@ dup utf8-cont? 0= if drop 2drop malformed-xchar throw then
        ca 3 + c@ dup utf8-cont? 0= if drop 2drop 2drop malformed-xchar throw then
        63 and
        swap 63 and 6 lshift or
        swap 63 and 12 lshift or
        swap 7 and 18 lshift or
        dup xchar-valid? 0= if drop malformed-xchar throw then
        4 exit
    then

    drop malformed-xchar throw ;

: x-size  ( xc-addr u1 -- u2 )  (utf8-decode) nip ;

: xc@+  ( xc-addr -- xc-addr' xchar )
    dup 4 (utf8-decode) swap >r + r> ;

: xchar+  ( xc-addr -- xc-addr' )
    dup 4 (utf8-decode) nip + ;

: xchar-  ( xc-addr -- xc-addr' )
    begin 1- dup c@ 192 and 128 <> until ;

: xc!+  { xchar ca -- ca' }
    xchar xchar-valid? 0= if malformed-xchar throw then
    xchar 128 u< if
        xchar ca c! ca 1+ exit
    then
    xchar 2048 u< if
        xchar 6 rshift 192 or ca c!
        xchar 63 and 128 or ca 1+ c!
        ca 2 + exit
    then
    xchar 65536 u< if
        xchar 12 rshift 224 or ca c!
        xchar 6 rshift 63 and 128 or ca 1+ c!
        xchar 63 and 128 or ca 2 + c!
        ca 3 + exit
    then
    xchar 18 rshift 240 or ca c!
    xchar 12 rshift 63 and 128 or ca 1+ c!
    xchar 6 rshift 63 and 128 or ca 2 + c!
    xchar 63 and 128 or ca 3 + c!
    ca 4 + ;

: xc!+?  { xchar ca u -- ca' u' flag }
    xchar xc-size dup u u> if
        drop ca u false
    else
        >r xchar ca xc!+ u r> - true
    then ;

: xc,  ( xchar -- )
    dup xc-size dup allot here swap - xc!+ drop ;

: +x/string  ( xc-addr1 u1 -- xc-addr2 u2 )
    2dup x-size /string ;

: x\string-  ( xc-addr u -- xc-addr u' )
    2dup + xchar- nip over - ;

\ Remove an incomplete final xchar without examining bytes beyond the buffer.
: -trailing-garbage  ( xc-addr u1 -- xc-addr u2 )
    dup 0= if exit then
    2dup + xchar- dup c@ (utf8-lead-size) >r >r
    2dup + r> - dup r> =
    if drop else - then ;

\ Common terminal-cell widths.  Combining/default-ignorable characters are
\ zero-width; common East Asian and emoji ranges are double-width.
: xc-width  ( xchar -- n )
    dup 0= if drop 0 exit then
    dup 32 u< if drop 0 exit then
    dup 127 160 within if drop 0 exit then

    dup 768 880 within if drop 0 exit then
    dup 6832 6912 within if drop 0 exit then
    dup 7616 7680 within if drop 0 exit then
    dup 8400 8448 within if drop 0 exit then
    dup 65024 65040 within if drop 0 exit then
    dup 65056 65072 within if drop 0 exit then
    dup 8203 8208 within if drop 0 exit then
    dup 8234 8239 within if drop 0 exit then
    dup 8288 8304 within if drop 0 exit then
    dup 65279 = if drop 0 exit then

    dup 4352 4608 within if drop 2 exit then
    dup 9001 = over 9002 = or if drop 2 exit then
    dup 11904 42128 within if drop 2 exit then
    dup 44032 55204 within if drop 2 exit then
    dup 63744 64256 within if drop 2 exit then
    dup 65040 65056 within if drop 2 exit then
    dup 65072 65136 within if drop 2 exit then
    dup 65280 65377 within if drop 2 exit then
    dup 65504 65511 within if drop 2 exit then
    dup 127744 129792 within if drop 2 exit then
    dup 131072 262142 within if drop 2 exit then
    drop 1 ;

: x-width  { ca u -- n }
    0
    begin u 0> while
        ca u (utf8-decode) >r xc-width +
        r@ +to ca
        r> negate +to u
    repeat ;

create xholdbuf 4 allot
: xhold  ( xchar -- )
    xholdbuf dup >r xc!+ r> - xholdbuf swap holds ;

create xkeybuf 4 allot
: (xkey-rest)  { first -- xchar }
    first xkeybuf c!
    first (utf8-lead-size) dup 0= if drop malformed-xchar throw then
    dup 1- 0 ?do key xkeybuf i 1+ + c! loop
    xkeybuf swap (utf8-decode) drop ;

: xkey   ( -- xchar )  key (xkey-rest) ;
: xkey?  ( -- flag )   key? ;
: xemit  ( xchar -- )
    xholdbuf dup >r xc!+ r@ - r> swap type ;

\ This system's EKEY event is one primitive input byte.  ASCII events map
\ directly; a multibyte UTF-8 sequence is intentionally consumed through XKEY.
: ekey>xchar  ( x -- xchar true | x false )
    dup 128 u< if true else false then ;

\ Extended versions of CHAR and [CHAR] decode the first xchar in the token.
: char    ( "name" -- xchar )  parse-name drop xc@+ nip ;
: [char]  ( "name" -- )        char lit-xt , , ;
    immediate compile-only

\ Non-standard but practical bounded helpers for application code.
: (utf8-scan)  { ca u -- count }
    0
    begin u 0> while
        ca u (utf8-decode) nip
        dup +to ca
        negate +to u
        1+
    repeat ;

: utf8-length  ( ca u -- count | -1 )
    ['] (utf8-scan) catch
    dup if drop 2drop -1 else drop then ;

: utf8-valid?  ( ca u -- flag )  utf8-length 0>= ;

: utf8-decode  { ca u -- ca' u' xchar flag }
    ca u ['] (utf8-decode) catch
    dup if
        drop 2drop
        u 0> if ca 1+ u 1- else ca u then
        utf8-replacement false
    else
        drop
        >r ca r@ + u r> - rot true
    then ;

: utf8-encode  ( xchar ca u -- ca' u' flag )  xc!+? ;
