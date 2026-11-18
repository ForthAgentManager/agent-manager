\ ============================================================================
\ collections.f -- allocation-backed generic cell collections
\
\ Lists/stacks and queues store arbitrary cells. HASH-/MAP- words implement an
\ open-addressed cell-key/cell-value table with linear probing and tombstones.
\ Constructors return ( object ior ); mutators return an ior or success flag as
\ documented below. Every object owns its allocations and has a matching FREE.
\ ============================================================================

\ --- hash map ----------------------------------------------------------------
\ map: capacity | count | entries-address
\ entry: key | value | state (0 empty, 1 occupied, 2 tombstone)

: (map-entry)  ( map index -- entry )
    swap 2 cells + @ swap 3 cells * + ;

: (map-index)  ( key map -- index )
    dup @ >r drop
    2654435761 * r> u/mod drop ;

: (map-new)  { capacity map entries -- map ior }
    3 cells allocate dup if nip 0 swap exit then
    drop to map
    capacity 3 cells * allocate dup if
        nip
        map free drop
        0 swap exit
    then
    drop to entries
    entries capacity 3 cells * erase
    capacity map !
    0 map cell+ !
    entries map 2 cells + !
    map 0 ;

: map-new  ( capacity -- map ior )
    8 max 0 0 (map-new) ;

: map-capacity  ( map -- u )  @ ;
: map-count     ( map -- u )  cell+ @ ;

: (map-store-at)  { value key map index -- }
    map index (map-entry) >r
    key r@ !
    value r@ cell+ !
    1 r> 2 cells + !
    1 map cell+ +! ;

: (map-put-probe)
    { value key map index candidate entry state -- flag }
    map @ 0 ?do
        map index (map-entry) to entry
        entry 2 cells + @ to state
        state 0= if
            candidate 0< if index else candidate then to index
            value key map index (map-store-at)
            true unloop exit
        then
        state 1 = if
            entry @ key = if
                value entry cell+ !
                true unloop exit
            then
        else
            candidate 0< if index to candidate then
        then
        index 1+ dup map @ = if drop 0 then to index
    loop
    candidate 0< if false exit then
    value key map candidate (map-store-at)
    true ;

: map-put  { value key map -- flag }
    value key map key map (map-index) -1 0 0 (map-put-probe) ;

: (map-get-probe)  { key map index entry state -- value true | false }
    map @ 0 ?do
        map index (map-entry) to entry
        entry 2 cells + @ to state
        state 0= if false unloop exit then
        state 1 = if
            entry @ key = if entry cell+ @ true unloop exit then
        then
        index 1+ dup map @ = if drop 0 then to index
    loop
    false ;

: map-get  { key map -- value true | false }
    key map key map (map-index) 0 0 (map-get-probe) ;

: (map-remove-probe)  { key map index entry state -- flag }
    map @ 0 ?do
        map index (map-entry) to entry
        entry 2 cells + @ to state
        state 0= if false unloop exit then
        state 1 = if
            entry @ key = if
                2 entry 2 cells + !
                -1 map cell+ +!
                true unloop exit
            then
        then
        index 1+ dup map @ = if drop 0 then to index
    loop
    false ;

: map-remove  { key map -- flag }
    key map key map (map-index) 0 0 (map-remove-probe) ;

: map-clear  ( map -- )
    dup 2 cells + @
    over @ 3 cells * erase
    0 swap cell+ ! ;

: map-free  ( map -- ior )
    dup 2 cells + @ free
    dup if nip exit then
    drop free ;

\ Conventional hash-table spellings.
: hash-new       map-new ;
: hash-put       map-put ;
: hash-get       map-get ;
: hash-remove    map-remove ;
: hash-count     map-count ;
: hash-capacity  map-capacity ;
: hash-clear     map-clear ;
: hash-free      map-free ;

\ --- singly-linked list / LIFO stack ----------------------------------------
\ list: head | count; node: value | next

: list-new  ( -- list ior )
    2 cells allocate
    dup if exit then
    drop dup 2 cells erase 0 ;

: list-count  ( list -- u )  cell+ @ ;

: (list-push)  { value list node -- ior }
    2 cells allocate dup if nip exit then
    drop to node
    value node !
    list @ node cell+ !
    node list !
    1 list cell+ +!
    0 ;

: list-push  ( value list -- ior )  0 (list-push) ;

: (list-pop)  { list node value -- value true | false }
    list @ to node
    node 0= if false exit then
    node @ to value
    node cell+ @ list !
    -1 list cell+ +!
    node free drop
    value true ;

: list-pop  ( list -- value true | false )  0 0 (list-pop) ;

: list-peek  ( list -- value true | false )
    @ dup if @ true else drop false then ;

: list-free  ( list -- ior )
    begin
        dup list-pop if drop false else true then
    until
    free ;

: stack-new    list-new ;
: stack-depth  list-count ;
: stack-push   list-push ;
: stack-pop    list-pop ;
: stack-peek   list-peek ;
: stack-free   list-free ;

\ --- FIFO queue --------------------------------------------------------------
\ queue: head | tail | count; node: value | next

: queue-new  ( -- queue ior )
    3 cells allocate
    dup if exit then
    drop dup 3 cells erase 0 ;

: queue-count  ( queue -- u )  2 cells + @ ;

: (queue-put)  { value queue node -- ior }
    2 cells allocate dup if nip exit then
    drop to node
    value node !
    0 node cell+ !
    queue cell+ @ dup if
        node swap cell+ !
    else
        drop node queue !
    then
    node queue cell+ !
    1 queue 2 cells + +!
    0 ;

: queue-put  ( value queue -- ior )  0 (queue-put) ;

: (queue-get)  { queue node value -- value true | false }
    queue @ to node
    node 0= if false exit then
    node @ to value
    node cell+ @ dup queue !
    0= if 0 queue cell+ ! then
    -1 queue 2 cells + +!
    node free drop
    value true ;

: queue-get  ( queue -- value true | false )  0 0 (queue-get) ;

: queue-peek  ( queue -- value true | false )
    @ dup if @ true else drop false then ;

: queue-free  ( queue -- ior )
    begin
        dup queue-get if drop false else true then
    until
    free ;
