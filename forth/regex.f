\ regex.f -- compact dependency-free byte regular expressions
\ Supports ^ $ . * + ? classes/ranges/negation, \d \s \w, and escapes.

: (rx-digit?)  dup 48 >= swap 57 <= and ;
: (rx-space?)
    dup 32 = if drop true exit then
    dup 9 = if drop true exit then
    dup 10 = if drop true exit then 13 = ;
: (rx-word?)
    dup (rx-digit?) if drop true exit then
    dup 65 >= over 90 <= and if drop true exit then
    dup 97 >= over 122 <= and if drop true exit then 95 = ;

: (rx-atom-length)
    { pattern length position escaped char -- atom-length }
    length 0= if 0 exit then
    pattern c@ 92 = if length 1 > if 2 else 1 then exit then
    pattern c@ 91 <> if 1 exit then
    1 to position false to escaped
    begin position length < while
        pattern position + c@ to char
        escaped if false to escaped else
            char 92 = if true to escaped else
                char 93 = if position 1+ exit then
            then
        then
        position 1+ to position
    repeat 1 ;

: (rx-class-member)
    { char class length negative found position first last -- flag }
    length 0= if false exit then
    class c@ 94 = if
        true to negative class 1+ to class length 1- to length
    then
    0 to position
    begin position length < while
        class position + c@ to first
        first 92 = position 1+ length < and if
            position 1+ to position
            class position + c@ to first
            char first = if true to found then
            position 1+ to position
        else
            position 2 + length < if
                class position 1+ + c@ 45 = if
                    class position 2 + + c@ to last
                    char first >= char last <= and if true to found then
                    position 3 + to position
                else
                    char first = if true to found then
                    position 1+ to position
                then
            else
                char first = if true to found then
                position 1+ to position
            then
        then
    repeat
    negative if found 0= else found then ;

: (rx-escaped-match?)  { char escape -- flag }
    escape 100 = if char (rx-digit?) exit then
    escape 68 = if char (rx-digit?) 0= exit then
    escape 115 = if char (rx-space?) exit then
    escape 83 = if char (rx-space?) 0= exit then
    escape 119 = if char (rx-word?) exit then
    escape 87 = if char (rx-word?) 0= exit then
    char escape = ;

: (rx-atom-match?)
    { char pattern length atom-length -- flag }
    length 0= if false exit then
    pattern c@ 46 = if true exit then
    pattern c@ 92 = if
        length 1 > if
            char pattern 1+ c@ (rx-escaped-match?)
        else char 92 = then
        exit
    then
    pattern c@ 91 = if
        pattern length 0 false 0 (rx-atom-length) to atom-length
        atom-length 2 < if false exit then
        char pattern 1+ atom-length 2 - false false 0 0 0
        (rx-class-member) exit
    then
    char pattern c@ = ;

: (rx-run-length)
    { text text-length pattern pattern-length count -- count }
    0 to count
    begin count text-length < while
        text count + c@ pattern pattern-length 0 (rx-atom-match?) 0=
        if count exit then
        count 1+ to count
    repeat count ;

: (rx-match-here)
    { text text-length pattern pattern-length require-end atom-length quantifier rest-pattern rest-length count minimum -- flag }
    pattern-length 0= if
        require-end if text-length 0= else true then exit
    then
    pattern c@ 36 = pattern-length 1 = and if text-length 0= exit then
    pattern pattern-length 0 false 0 (rx-atom-length) to atom-length
    atom-length 0= if false exit then
    0 to quantifier
    atom-length pattern-length < if
        pattern atom-length + c@ dup 42 = over 43 = or over 63 = or
        if to quantifier else drop then
    then
    pattern atom-length + to rest-pattern
    pattern-length atom-length - to rest-length
    quantifier if
        rest-pattern 1+ to rest-pattern rest-length 1- to rest-length
    then
    quantifier 0= if
        text-length 0= if false exit then
        text c@ pattern pattern-length 0 (rx-atom-match?) 0= if false exit then
        text 1+ text-length 1- rest-pattern rest-length require-end
        0 0 0 0 0 0 recurse exit
    then
    quantifier 63 = if
        text-length if
            text c@ pattern pattern-length 0 (rx-atom-match?) if
                text 1+ text-length 1- rest-pattern rest-length require-end
                0 0 0 0 0 0 recurse if true exit then
            then
        then
        text text-length rest-pattern rest-length require-end
        0 0 0 0 0 0 recurse exit
    then
    text text-length pattern pattern-length 0 (rx-run-length) to count
    quantifier 43 = if 1 else 0 then to minimum
    begin count minimum >= while
        text count + text-length count - rest-pattern rest-length require-end
        0 0 0 0 0 0 recurse if true exit then
        count 1- to count
    repeat false ;

: regex-prefix?  false 0 0 0 0 0 0 (rx-match-here) ;
: regex-full?    true 0 0 0 0 0 0 (rx-match-here) ;

: (regex-find)
    { text text-length pattern pattern-length position -- offset true | false }
    pattern-length if pattern c@ 94 = if
        text text-length pattern 1+ pattern-length 1-
        false 0 0 0 0 0 0 (rx-match-here)
        if 0 true else false then exit
    then then
    0 to position
    begin position text-length <= while
        text position + text-length position - pattern pattern-length
        false 0 0 0 0 0 0 (rx-match-here)
        if position true exit then
        position 1+ to position
    repeat false ;

: regex-find  0 (regex-find) ;
: regex-match?  regex-find if drop true else false then ;
