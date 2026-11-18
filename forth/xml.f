\ xml.f -- bounded XML well-formedness validator and escaping writer

64 constant xml-max-depth
variable xml-source
variable xml-length
variable xml-position
variable xml-depth
variable xml-root-seen
create xml-name-addresses xml-max-depth cells allot
create xml-name-lengths   xml-max-depth cells allot

: (xml-space?)
    dup 32 = if drop true exit then
    dup 9 = if drop true exit then
    dup 10 = if drop true exit then 13 = ;
: (xml-letter?)
    dup 65 >= over 90 <= and if drop true exit then
    dup 97 >= swap 122 <= and ;
: (xml-name-start?)
    dup (xml-letter?) if drop true exit then
    dup 95 = if drop true exit then
    dup 58 = if drop true exit then 128 >= ;
: (xml-name-char?)
    dup (xml-name-start?) if drop true exit then
    dup 48 >= over 57 <= and if drop true exit then
    dup 45 = if drop true exit then 46 = ;
: (xml-hex?)
    dup 48 >= over 57 <= and if drop true exit then
    (ascii-upper) dup 65 >= swap 70 <= and ;

: (xml-at?)  { ca u -- flag }
    xml-length @ xml-position @ - u < if false exit then
    xml-source @ xml-position @ + u ca u compare 0= ;

: (xml-skip-space)
    begin
        xml-position @ xml-length @ < if
            xml-source @ xml-position @ + c@ (xml-space?)
        else false then
    while 1 xml-position +! repeat ;

: (xml-name)
    { start char -- ca u true | false }
    xml-position @ xml-length @ >= if false exit then
    xml-source @ xml-position @ + c@ (xml-name-start?) 0= if false exit then
    xml-position @ to start
    1 xml-position +!
    begin
        xml-position @ xml-length @ < if
            xml-source @ xml-position @ + c@ (xml-name-char?)
        else false then
    while 1 xml-position +! repeat
    xml-source @ start + xml-position @ start - true ;

: (xml-all-decimal?)  { ca u -- flag }
    u 0= if false exit then
    u 0 ?do ca i + c@ dup 48 < swap 57 > or if false unloop exit then loop
    true ;
: (xml-all-hex?)  { ca u -- flag }
    u 0= if false exit then
    u 0 ?do ca i + c@ (xml-hex?) 0= if false unloop exit then loop
    true ;

: (xml-entity-name?)  { ca u -- flag }
    ca u s" amp" compare 0= if true exit then
    ca u s" lt" compare 0= if true exit then
    ca u s" gt" compare 0= if true exit then
    ca u s" quot" compare 0= if true exit then
    ca u s" apos" compare 0= if true exit then
    u 2 < if false exit then
    ca c@ 35 <> if false exit then
    ca 1+ c@ (ascii-upper) 88 = if
        ca 2 + u 2 - (xml-all-hex?)
    else
        ca 1+ u 1- (xml-all-decimal?)
    then ;

: (xml-entity)
    { start finish -- flag }
    xml-source @ xml-position @ + c@ 38 <> if false exit then
    xml-position @ 1+ to start
    start to finish
    begin finish xml-length @ < while
        xml-source @ finish + c@ 59 = if
            xml-source @ start + finish start - (xml-entity-name?) 0=
            if false exit then
            finish 1+ xml-position !
            true exit
        then
        xml-source @ finish + c@ dup 32 <= swap 60 = or if false exit then
        finish 1+ to finish
    repeat false ;

: (xml-scan-until)  { ca u -- flag }
    begin xml-position @ xml-length @ < while
        ca u (xml-at?) if u xml-position +! true exit then
        1 xml-position +!
    repeat false ;

: (xml-quoted-value)
    { quote char -- flag }
    xml-position @ xml-length @ >= if false exit then
    xml-source @ xml-position @ + c@ to quote
    quote 34 <> quote 39 <> and if false exit then
    1 xml-position +!
    begin xml-position @ xml-length @ < while
        xml-source @ xml-position @ + c@ to char
        char quote = if 1 xml-position +! true exit then
        char 60 = if false exit then
        char 38 = if
            0 0 (xml-entity) 0= if false exit then
        else
            1 xml-position +!
        then
    repeat false ;

: (xml-push-name)  { ca u -- flag }
    xml-depth @ xml-max-depth >= if false exit then
    ca xml-name-addresses xml-depth @ cells + !
    u xml-name-lengths xml-depth @ cells + !
    1 xml-depth +! true ;

: (xml-close-tag)
    { ca u expected-ca expected-u -- flag }
    2 xml-position +!
    0 0 (xml-name) 0= if false exit then
    to u to ca
    (xml-skip-space)
    s" >" (xml-at?) 0= if false exit then
    1 xml-position +!
    xml-depth @ 0= if false exit then
    xml-depth @ 1- dup cells xml-name-addresses + @ to expected-ca
    cells xml-name-lengths + @ to expected-u
    ca u expected-ca expected-u compare if false exit then
    -1 xml-depth +! true ;

: (xml-start-tag)
    { ca u char -- flag }
    1 xml-position +!
    0 0 (xml-name) 0= if false exit then
    to u to ca
    xml-depth @ 0= if
        xml-root-seen @ if false exit then
        true xml-root-seen !
    then
    begin
        (xml-skip-space)
        s" />" (xml-at?) if 2 xml-position +! true exit then
        s" >" (xml-at?) if
            1 xml-position +!
            ca u (xml-push-name) exit
        then
        0 0 (xml-name) 0= if false exit then 2drop
        (xml-skip-space)
        s" =" (xml-at?) 0= if false exit then
        1 xml-position +!
        (xml-skip-space)
        0 0 (xml-quoted-value) 0= if false exit then
    again ;

: (xml-markup)
    s" <!--" (xml-at?) if
        4 xml-position +! s" -->" (xml-scan-until) exit
    then
    s" <![CDATA[" (xml-at?) if
        xml-depth @ 0= if false exit then
        9 xml-position +! s" ]]>" (xml-scan-until) exit
    then
    s" <?" (xml-at?) if
        2 xml-position +! s" ?>" (xml-scan-until) exit
    then
    s" </" (xml-at?) if 0 0 0 0 (xml-close-tag) exit then
    s" <!" (xml-at?) if false exit then
    0 0 0 (xml-start-tag) ;

: (xml-valid?)  { ca u char -- flag }
    ca xml-source ! u xml-length ! 0 xml-position !
    0 xml-depth ! false xml-root-seen !
    begin xml-position @ xml-length @ < while
        xml-source @ xml-position @ + c@ to char
        char 60 = if
            (xml-markup) 0= if false exit then
        else
            xml-depth @ 0= if
                char (xml-space?) 0= if false exit then
                1 xml-position +!
            else
                char 38 = if
                    0 0 (xml-entity) 0= if false exit then
                else
                    1 xml-position +!
                then
            then
        then
    repeat
    xml-root-seen @ xml-depth @ 0= and ;

: xml-valid?  ( ca u -- flag )  0 (xml-valid?) ;

: xml-writer-init    json-writer-init ;
: xml-writer-result  json-writer-result ;
: xml-write-raw      json-write-raw ;

: (xml-write-escaped)  { ca u writer char -- }
    u 0 ?do
        ca i + c@ to char
        char 38 = if s" &amp;" writer xml-write-raw
        else char 60 = if s" &lt;" writer xml-write-raw
        else char 62 = if s" &gt;" writer xml-write-raw
        else char 34 = if s" &quot;" writer xml-write-raw
        else char 39 = if s" &apos;" writer xml-write-raw
        else char writer (json-putc)
        then then then then then
    loop ;

: xml-write-escaped  ( ca u writer -- )  0 (xml-write-escaped) ;
