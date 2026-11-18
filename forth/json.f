\ ============================================================================
\ json.f -- streaming JSON tokenizer, validator, and bounded emitter
\ ============================================================================

0  constant json-token-eof
1  constant json-token-object-begin
2  constant json-token-object-end
3  constant json-token-array-begin
4  constant json-token-array-end
5  constant json-token-colon
6  constant json-token-comma
7  constant json-token-string
8  constant json-token-number
9  constant json-token-true
10 constant json-token-false
11 constant json-token-null
-1 constant json-token-error

\ Reader state: source | length | position
: json-reader-init  { ca u reader -- }
    ca reader !
    u reader cell+ !
    0 reader 2 cells + ! ;

: (json-space?)  ( c -- flag )
    dup 32 = over 9 = or over 10 = or swap 13 = or ;

: (json-delimiter?)  ( c -- flag )
    dup (json-space?) if drop true exit then
    dup 123 = over 125 = or over 91 = or over 93 = or
    over 58 = or swap 44 = or ;

: (json-digit?)  ( c -- flag )  48 58 within ;

: (json-number-valid*)  { ca u position -- flag }
    u 0= if false exit then
    ca position + c@ 45 = if
        1 +to position
        position u >= if false exit then
    then
    ca position + c@ 48 = if
        1 +to position
        position u < if ca position + c@ (json-digit?) if false exit then then
    else
        ca position + c@ dup 49 58 within 0= if drop false exit then drop
        begin
            position u < if ca position + c@ (json-digit?) else false then
        while
            1 +to position
        repeat
    then
    position u < if ca position + c@ 46 = if
        1 +to position
        position u >= if false exit then
        ca position + c@ (json-digit?) 0= if false exit then
        begin
            position u < if ca position + c@ (json-digit?) else false then
        while
            1 +to position
        repeat
    then then
    position u < if
        ca position + c@ (ascii-upper) 69 = if
            1 +to position
            position u < if
                ca position + c@ dup 43 = swap 45 = or if 1 +to position then
            then
            position u >= if false exit then
            ca position + c@ (json-digit?) 0= if false exit then
            begin
                position u < if ca position + c@ (json-digit?) else false then
            while
                1 +to position
            repeat
        then
    then
    position u = ;

: (json-number-valid?)  ( ca u -- flag )  0 (json-number-valid*) ;

: (json-hex?)  ( c -- flag )
    (digit-value) if 16 < else false then ;

: (json-next)
    { reader ca length position start char escaped -- token-ca token-u type }
    reader @ to ca
    reader cell+ @ to length
    reader 2 cells + @ to position
    begin
        position length < if ca position + c@ (json-space?) else false then
    while
        1 +to position
    repeat
    position length >= if
        position reader 2 cells + !
        ca length + 0 json-token-eof exit
    then
    position to start
    ca position + c@ to char
    1 +to position

    char 123 = if position reader 2 cells + ! ca start + 1 json-token-object-begin exit then
    char 125 = if position reader 2 cells + ! ca start + 1 json-token-object-end exit then
    char 91  = if position reader 2 cells + ! ca start + 1 json-token-array-begin exit then
    char 93  = if position reader 2 cells + ! ca start + 1 json-token-array-end exit then
    char 58  = if position reader 2 cells + ! ca start + 1 json-token-colon exit then
    char 44  = if position reader 2 cells + ! ca start + 1 json-token-comma exit then

    char 34 = if
        position to start
        begin position length < while
            ca position + c@ to char
            char 34 = if
                position start -
                1 +to position
                position reader 2 cells + !
                ca start + swap json-token-string exit
            then
            char 32 u< if
                length reader 2 cells + !
                ca position + 1 json-token-error exit
            then
            char 92 = if
                1 +to position
                position length >= if
                    length reader 2 cells + !
                    ca start + length start - json-token-error exit
                then
                ca position + c@ dup 117 = if
                    drop
                    position 4 + length >= if
                        length reader 2 cells + !
                        ca start + length start - json-token-error exit
                    then
                    4 0 ?do
                        ca position 1+ i + + c@ (json-hex?) 0= if
                            length reader 2 cells + !
                            ca start + length start - json-token-error unloop exit
                        then
                    loop
                    4 +to position
                else
                    dup 34 = over 92 = or over 47 = or
                    over 98 = or over 102 = or over 110 = or
                    over 114 = or swap 116 = or 0= if
                        length reader 2 cells + !
                        ca start + length start - json-token-error exit
                    then
                then
            then
            1 +to position
        repeat
        length reader 2 cells + !
        ca start + length start - json-token-error exit
    then

    begin
        position length < if
            ca position + c@ (json-delimiter?) 0=
        else false then
    while
        1 +to position
    repeat
    position reader 2 cells + !
    ca start + position start -
    2dup s" true" compare 0= if json-token-true exit then
    2dup s" false" compare 0= if json-token-false exit then
    2dup s" null" compare 0= if json-token-null exit then
    2dup (json-number-valid?) if json-token-number exit then
    json-token-error ;

: json-next  ( reader -- token-ca token-u type )
    0 0 0 0 0 0 (json-next) ;

: json-peek-type  { reader -- type }
    reader 2 cells + @ >r
    reader json-next nip nip
    r> reader 2 cells + ! ;

: (json-value?)  { reader -- flag }
    reader json-next
    case
        json-token-string of 2drop true endof
        json-token-number of 2drop true endof
        json-token-true   of 2drop true endof
        json-token-false  of 2drop true endof
        json-token-null   of 2drop true endof
        json-token-array-begin of
            2drop
            reader json-peek-type json-token-array-end = if
                reader json-next drop 2drop true exit
            then
            begin
                reader recurse 0= if false exit then
                reader json-next
                dup json-token-array-end = if drop 2drop true exit then
                json-token-comma <> if 2drop false exit then
                2drop
            again
        endof
        json-token-object-begin of
            2drop
            reader json-peek-type json-token-object-end = if
                reader json-next drop 2drop true exit
            then
            begin
                reader json-next
                json-token-string <> if 2drop false exit then
                2drop
                reader json-next
                json-token-colon <> if 2drop false exit then
                2drop
                reader recurse 0= if false exit then
                reader json-next
                dup json-token-object-end = if drop 2drop true exit then
                json-token-comma <> if 2drop false exit then
                2drop
            again
        endof
        2drop false swap
    endcase ;

create json-validation-reader 3 cells allot
: json-valid?  ( ca u -- flag )
    json-validation-reader json-reader-init
    json-validation-reader (json-value?) 0= if false exit then
    json-validation-reader json-next
    json-token-eof = >r 2drop r> ;

\ Writer state: destination | capacity | used | ior
: json-writer-init  { ca capacity writer -- }
    ca writer !
    capacity writer cell+ !
    0 writer 2 cells + !
    0 writer 3 cells + ! ;

: (json-putc)  { char writer -- }
    writer 3 cells + @ if exit then
    writer 2 cells + @ writer cell+ @ >= if
        -18 writer 3 cells + ! exit
    then
    char writer @ writer 2 cells + @ + c!
    1 writer 2 cells + +! ;

: json-write-raw  { ca u writer -- }
    u 0 ?do ca i + c@ writer (json-putc) loop ;

: (json-hex-digit)  ( u -- c )
    15 and dup 9 > if 7 + then 48 + ;

: json-write-string  { ca u writer -- }
    34 writer (json-putc)
    u 0 ?do
        ca i + c@ dup
        34 = if
            drop 92 writer (json-putc) 34 writer (json-putc)
        else dup 92 = if
            drop 92 writer (json-putc) 92 writer (json-putc)
        else dup 8 = if
            drop 92 writer (json-putc) 98 writer (json-putc)
        else dup 9 = if
            drop 92 writer (json-putc) 116 writer (json-putc)
        else dup 10 = if
            drop 92 writer (json-putc) 110 writer (json-putc)
        else dup 12 = if
            drop 92 writer (json-putc) 102 writer (json-putc)
        else dup 13 = if
            drop 92 writer (json-putc) 114 writer (json-putc)
        else dup 32 u< if
            92 writer (json-putc) 117 writer (json-putc)
            48 writer (json-putc) 48 writer (json-putc)
            dup 4 rshift (json-hex-digit) writer (json-putc)
            (json-hex-digit) writer (json-putc)
        else
            writer (json-putc)
        then then then then then then then then
    loop
    34 writer (json-putc) ;

: json-writer-result  ( writer -- ca u ior )
    dup @
    over 2 cells + @
    rot 3 cells + @ ;

: json-object-begin  ( writer -- )  123 swap (json-putc) ;
: json-object-end    ( writer -- )  125 swap (json-putc) ;
: json-array-begin   ( writer -- )  91 swap (json-putc) ;
: json-array-end     ( writer -- )  93 swap (json-putc) ;
: json-colon         ( writer -- )  58 swap (json-putc) ;
: json-comma         ( writer -- )  44 swap (json-putc) ;
: json-write-true    ( writer -- )  s" true" rot json-write-raw ;
: json-write-false   ( writer -- )  s" false" rot json-write-raw ;
: json-write-null    ( writer -- )  s" null" rot json-write-raw ;
\ Bounded JSON string decoder. Input is the token contents without quotes.
\ ior: 0 success, 1 malformed escape/control/surrogate, 2 destination full.
: (json-hex4*) { a v c -- cp ok }
    4 0 do
        a i + c@ to c
        c 48 58 within if c 48 -
        else c 65 71 within if c 65 - 10 +
        else c 97 103 within if c 97 - 10 +
        else 0 0 unloop exit then then then
        v 16 * + to v
    loop v -1 ;
: (json-hex4) ( ca -- cp ok ) 0 0 (json-hex4*) ;

: (json-utf8) { cp dst cap o -- o2 ior }
    cp 128 < if
        o 1+ cap > if o 2 exit then
        cp dst o + c! o 1+ 0 exit
    then
    cp 2048 < if
        o 2 + cap > if o 2 exit then
        cp 6 rshift 192 or dst o + c!
        cp 63 and 128 or dst o 1+ + c!
        o 2 + 0 exit
    then
    cp 65536 < if
        o 3 + cap > if o 2 exit then
        cp 12 rshift 224 or dst o + c!
        cp 6 rshift 63 and 128 or dst o 1+ + c!
        cp 63 and 128 or dst o 2 + + c!
        o 3 + 0 exit
    then
    o 4 + cap > if o 2 exit then
    cp 18 rshift 240 or dst o + c!
    cp 12 rshift 63 and 128 or dst o 1+ + c!
    cp 6 rshift 63 and 128 or dst o 2 + + c!
    cp 63 and 128 or dst o 3 + + c!
    o 4 + 0 ;

: (json-string>*) { src n dst cap i o cp lo ch -- written ior }
    begin i n < while
        src i + c@ to ch 1 +to i
        ch 92 = if
            i n >= if o 1 exit then
            src i + c@ to ch 1 +to i
            ch 117 = if
                i 4 + n > if o 1 exit then
                src i + (json-hex4) 0= if drop o 1 exit then to cp
                4 +to i
                cp 55296 56320 within if
                    i 6 + n > if o 1 exit then
                    src i + c@ 92 <> src i 1+ + c@ 117 <> or if o 1 exit then
                    src i 2 + + (json-hex4) 0= if drop o 1 exit then to lo
                    lo 56320 57344 within 0= if o 1 exit then
                    6 +to i
                    cp 55296 - 1024 * lo 56320 - + 65536 + to cp
                else
                    cp 56320 57344 within if o 1 exit then
                then
                cp dst cap o (json-utf8) dup if exit then drop to o
            else
                ch 34 = ch 92 = or ch 47 = or if ch to cp
                else ch 98 = if 8 to cp
                else ch 102 = if 12 to cp
                else ch 110 = if 10 to cp
                else ch 114 = if 13 to cp
                else ch 116 = if 9 to cp
                else o 1 exit then then then then then then
                o cap >= if o 2 exit then
                cp dst o + c! 1 +to o
            then
        else
            ch 32 u< if o 1 exit then
            o cap >= if o 2 exit then
            ch dst o + c! 1 +to o
        then
    repeat o 0 ;
: json-string> ( val-ca val-u dest cap -- n ior )
    0 0 0 0 0 (json-string>*) ;
\ Path lookup uses a bounded scratch reader and key buffer; not reentrant.
\ json-find ior: 0 success, 1 malformed input/path, 2 missing, 3 key too long.
create json-find-reader 3 cells allot
create json-find-key 1024 allot
: (json-index*) { a n i v d -- index ok }
    n 0= n 9 > or if 0 0 exit then
    begin i n < while
        a i + c@ to d
        d 48 58 within 0= if 0 0 exit then
        v 10 * d 48 - + to v 1 +to i
    repeat v -1 ;
: (json-index) ( ca u -- index ok ) 0 0 0 (json-index*) ;
: (json-step*) { src n key kn kind ka ku va vu ty start match index count -- ca u type ior }
    src n json-find-reader json-reader-init
    json-find-reader json-next to kind 2drop
    kind json-token-object-begin = if
        json-find-reader json-peek-type json-token-object-end = if 0 0 0 2 exit then
        begin
            json-find-reader json-next drop to ku to ka
            ka ku json-find-key 1024 json-string> dup if
                2 = if drop 0 0 0 3 exit then drop 0 0 0 1 exit
            then drop
            json-find-key swap key kn s= to match
            json-find-reader json-next drop 2drop
            json-find-reader 2 cells + @ to start
            json-find-reader json-next to ty to vu to va
            start json-find-reader 2 cells + !
            json-find-reader (json-value?) 0= if 0 0 0 1 exit then
            match if
                ty json-token-object-begin = ty json-token-array-begin = or if
                    src json-find-reader 2 cells + @ + va - to vu
                then
                va vu ty 0 exit
            then
            json-find-reader json-next to ty 2drop
            ty json-token-object-end = if 0 0 0 2 exit then
        again
    then
    kind json-token-array-begin = if
        key kn (json-index) 0= if drop 0 0 0 1 exit then to index
        json-find-reader json-peek-type json-token-array-end = if 0 0 0 2 exit then
        0 to count
        begin
            json-find-reader 2 cells + @ to start
            json-find-reader json-next to ty to vu to va
            start json-find-reader 2 cells + !
            json-find-reader (json-value?) 0= if 0 0 0 1 exit then
            count index = if
                ty json-token-object-begin = ty json-token-array-begin = or if
                    src json-find-reader 2 cells + @ + va - to vu
                then
                va vu ty 0 exit
            then
            1 +to count
            json-find-reader json-next to ty 2drop
            ty json-token-array-end = if 0 0 0 2 exit then
        again
    then
    0 0 0 2 ;
: (json-step) ( src n key kn -- ca u type ior )
    0 0 0 0 0 0 0 0 0 0 (json-step*) ;
: (json-find*) { src n path pn i start ca u ty err -- val-ca val-u type ior }
    src n json-valid? 0= if 0 0 0 1 exit then
    pn 0= if 0 0 0 1 exit then
    src to ca n to u
    begin i pn < while
        i to start
        begin i pn < if path i + c@ 46 <> else 0 then while 1 +to i repeat
        i start = if 0 0 0 1 exit then
        ca u path start + i start - (json-step) to err to ty to u to ca
        err if 0 0 0 err exit then
        i pn < if 1 +to i i pn = if 0 0 0 1 exit then then
    repeat ca u ty 0 ;
: json-find ( ca u path-ca path-u -- val-ca val-u type ior )
    0 0 0 0 0 0 (json-find*) ;
\ Walk one complete array. Callback receives ( val-ca val-u type -- ).
\ The callback may call json-find; nested json-each calls are not reentrant.
create json-each-reader 3 cells allot
: (json-each*) { src n xt start ca u ty -- }
    src n json-valid? 0= if s" json-each: malformed JSON" fail then
    src n json-each-reader json-reader-init
    json-each-reader json-next to ty 2drop
    ty json-token-array-begin <> if s" json-each: expected array" fail then
    json-each-reader json-peek-type json-token-array-end = if exit then
    begin
        json-each-reader 2 cells + @ to start
        json-each-reader json-next to ty to u to ca
        start json-each-reader 2 cells + !
        json-each-reader (json-value?) 0= if s" json-each: malformed value" fail then
        ty json-token-object-begin = ty json-token-array-begin = or if
            src json-each-reader 2 cells + @ + ca - to u
        then
        ca u ty xt execute
        json-each-reader json-next to ty 2drop
        ty json-token-array-end = if exit then
    again ;
: json-each ( ca u xt -- ) 0 0 0 0 (json-each*) ;
