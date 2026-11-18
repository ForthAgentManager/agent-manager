\ ============================================================================
\ boot.f -- high-level bootstrap for MASM Forth64
\ Loaded automatically at cold start when present in the working directory.
\ ( 41 = ')' above; comments could not exist until \ and ( were defined )
\ ============================================================================

8 constant cell
: cell+  cell + ;
: 2!        ( x1 x2 a -- )  swap over ! cell+ ! ;
: 2@        ( a -- x1 x2 )  dup cell+ @ swap @ ;
: 2,        ( x1 x2 -- )    , , ;
: 2constant ( x1 x2 "name" -- )  create 2, does> 2@ ;
: 2variable ( "name" -- )         create 0 0 2, ;
: 2dup   over over ;
: 2drop  drop drop ;
: nip    swap drop ;
: tuck   swap over ;
: ?dup   dup if dup then ;
: mod    /mod drop ;
: /      /mod nip ;
: abs    dup 0< if negate then ;
: min    2dup > if swap then drop ;
: max    2dup < if swap then drop ;

\ --- standard vocabulary the agent reliably reaches for ---------------------
\ Measured 2026-07-21: generated candidates repeatedly failed with undefined-word
\ on <=, >=, 2* and true. Warning the model off them in the prompt did not stop
\ it -- they are too deeply ingrained as standard Forth. Defining them here is
\ the cheaper and more honest fix: extend the language to meet the idiom rather
\ than document its absence. BOUNDS makes a DO index BE the byte address, which
\ is the standard remedy for carrying a base pointer as loop state.
-1 constant true
0  constant false
: <=     > 0= ;
: >=     < 0= ;
: 2*     2 * ;
: bounds ( ca u -- limit start )  over + swap ;

\ ['] -- compile the xt of the next word as a literal. LITERAL here is IMMEDIATE,
\ so the usual ": ['] ' postpone literal ;" is not available (no POSTPONE either);
\ compiling LIT's xt followed by the value does the same job. Compile-only, but
\ it says so rather than silently scribbling at HERE when used interpretively.
' lit constant lit-xt
: ['] ( "name" -- )
    '  state @ if  lit-xt , ,
    else  drop ." ['] is compile-only -- use ' outside a definition" cr  then ;
    immediate compile-only

\ Standard parsing and compiler-extension words.
: char       ( "name" -- char )  parse-name drop c@ ;
: [char]     ( "name" -- )       char lit-xt , , ;
    immediate compile-only
: [compile]  ( "name" -- )       ' compile, ;
    immediate compile-only

\ POSTPONE distinguishes normal and immediate compilation semantics using the
\ flag returned by (FIND).  Normal words compile "LIT xt COMPILE,"; immediate
\ words compile their XT directly so they execute when the postponing word runs.
: postpone  ( "name" -- )
    parse-name (find)
    dup 0= if
        drop ." POSTPONE undefined: " type cr abort
    then
    0< if
        lit-xt , , ['] compile, ,
    else
        ,
    then ;
    immediate compile-only

: .(  ( parse text through right-paren -- )  41 parse type ; immediate

\ Headerless definitions and RECURSE are kernel primitives.  VALUE data carries
\ a type tag so TO can select ! or 2! for both Core-Ext VALUE and Double 2VALUE.
1447119943 constant value-tag
844256343  constant 2value-tag
1179403585 constant fvalue-tag

: value   ( x "name" -- )  create value-tag , , does> cell+ @ ;
: 2value  ( x1 x2 "name" -- )
    create 2value-tag , 2, does> cell+ 2@ ;
: 2+!     ( d a -- )  dup >r 2@ d+ r> 2! ;
: to      ( x "name" -- )
    ' dup (local?) if drop (local!,) exit then
    >body
    dup @ value-tag = if
        cell+ state @ if  lit-xt , , ['] ! ,  else ! then
        exit
    then
    dup @ 2value-tag = if
        cell+ state @ if  lit-xt , , ['] 2! ,  else 2! then
        exit
    then
    dup @ fvalue-tag = if
        cell+ state @ if  lit-xt , , ['] f! ,  else f! then
        exit
    then
    ." TO target is not a VALUE" cr abort ;
    immediate
: +to     ( x "name" -- )
    ' dup (local?) if drop (local+!,) exit then
    >body
    dup @ value-tag = if
        cell+ state @ if  lit-xt , , ['] +! ,  else +! then
        exit
    then
    dup @ 2value-tag = if
        cell+ state @ if  lit-xt , , ['] 2+! ,  else 2+! then
        exit
    then
    ." +TO target is not a VALUE" cr abort ;
    immediate

: defer   ( "name" -- )  create ['] abort , does> @ execute ;
: defer@  ( defer-xt -- action-xt )  >body @ ;
: defer!  ( action-xt defer-xt -- )  >body ! ;
: is      ( action-xt "defer-name" -- )
    ' state @ if  lit-xt , , ['] defer! ,  else defer! then ;
    immediate
: action-of  ( "defer-name" -- action-xt )
    ' state @ if  lit-xt , , ['] defer@ ,  else defer@ then ;
    immediate

: buffer: ( u "name" -- )  create allot ;

\ Traditional named vocabularies use their data-field cell as the wordlist head.
: vocabulary  ( "name" -- )  create 0 , does> (set-first) ;

\ MARKER records its own header address and predecessor.  Executing it rewinds
\ both DP and LATEST, removing the marker itself and every newer definition.
: marker  ( "name" -- )
    create latest @ dup , @ ,
    does> dup @ dp ! cell+ @ latest ! ;

\ CASE keeps only a count on the data stack; typed IF/ELSE origins remain on the
\ kernel's separate compiler-control stack and ENDCASE resolves each one.
: case     0 ; immediate compile-only
: of       1+ >r postpone over postpone = postpone if postpone drop r> ;
    immediate compile-only
: endof    postpone else ; immediate compile-only
: endcase  postpone drop
    begin dup while postpone then 1- repeat drop ;
    immediate compile-only

: abort"  postpone s" postpone (abort") ;
    immediate compile-only

\ EACH-BYTE -- iterate a buffer and hand each byte to XT ( b -- ). Owns the
\ zero-length guard and the loop, so a caller carries no loop state at all:
\   0 total !  ['] add-it  ( ca u ) each-byte  total @
\ Measured 2026-07-21: candidates that got the loop body right still failed on
\ the u=0 branch and on stack cleanup after the loop. This removes both.
\ Not re-entrant -- EB-XT is a single cell, so do not nest EACH-BYTE.
variable eb-xt
: each-byte ( ca u xt -- )
    eb-xt !
    dup 0 > if  bounds do  i c@ eb-xt @ execute  loop
    else  2drop  then ;        \ 0> is not defined this early in boot.f
: spaces begin dup 0 > while space 1- repeat drop ;
: hex     16 base ! ;
: decimal 10 base ! ;

\ ---------------------------------------------------------------------------
\ Pictured numeric output (single-cell)
\ ---------------------------------------------------------------------------
variable hld
: pad   here 256 + ;
: <#    pad hld ! ;
: hold  hld @ 1- dup hld ! c! ;
: holds ( ca u -- )
    begin dup while 1- 2dup + c@ hold repeat 2drop ;
: #     base @ (ud/mod) rot dup 9 > if 7 + then 48 + hold ;
: #s    begin # 2dup or 0= until ;
: #>    2drop hld @ pad over - ;
: sign  0< if 45 hold then ;

: u.    0 <# #s #> type space ;
: .     dup >r abs 0 <# #s r> sign #> type space ;
: u.r   ( u width -- )
    >r 0 <# #s #> r> over - spaces type ;
: .r    ( n width -- )
    >r dup >r abs 0 <# #s r> sign #> r> over - spaces type ;
: ?     @ . ;
: $.    type ;                  \ print string ( ca u -- )

\ .s -- display stack bottom..top
: .s
  depth dup 0= if drop exit then
  sp@ over cells + swap 0 do dup @ . cell - loop drop ;

\ ---------------------------------------------------------------------------
\ Extended core (needed by foop.f / tensor.f and general programming)
\ NOTE: DO..LOOP runs the body when limit=start (no ?DO); guard zero counts.
\ ---------------------------------------------------------------------------
: <>     = 0= ;
: 0>     0 > ;
: 2swap  ( a b c d -- c d a b )  rot >r rot r> ;
: 2over  ( a b c d -- a b c d a b )  >r >r 2dup r> r> 2swap ;
: 2rot   ( a b c d e f -- c d e f a b )  2>r 2swap 2r> 2swap ;
: count  ( ca -- ca+1 u )  dup 1+ swap c@ ;
: aligned ( a -- a' )  7 + -8 and ;

\ Remaining Double-Number comparisons and selectors build on the checked
\ two-cell primitives in doubles.asm.
: d0<>  ( d -- f )       d0= 0= ;
: d0>   ( d -- f )       2dup d0= >r d0< 0= r> 0= and ;
: d<>   ( d1 d2 -- f )   d= 0= ;
: d>    ( d1 d2 -- f )   2swap d< ;
: d<=   ( d1 d2 -- f )   d> 0= ;
: d>=   ( d1 d2 -- f )   d< 0= ;
: dmin  ( d1 d2 -- d )   2over 2over d< if 2drop else 2swap 2drop then ;
: dmax  ( d1 d2 -- d )   2over 2over d< if 2swap 2drop else 2drop then ;

\ erase -- zero u bytes at addr (safe for u=0)
: erase  ( addr u -- )
  begin dup 0> while
    >r 0 over c! 1+ r> 1-
  repeat 2drop ;

\ fill -- set u bytes at addr to c (safe for u=0)
: fill  ( addr u c -- )
  -rot                          ( c addr u )
  begin dup 0> while
    >r 2dup c! 1+ r> 1-
  repeat 2drop drop ;

\ cmove -- copy u bytes low-to-high (safe for u=0)
: cmove  ( src dst u -- )
  begin dup 0> while
    1- >r
    over c@ over c!
    1+ swap 1+ swap r>
  repeat drop 2drop ;

\ s= -- exact string compare (case-sensitive)
: s=  ( ca1 u1 ca2 u2 -- f )
  rot over = 0= if drop 2drop 0 exit then   ( ca1 ca2 u )
  begin dup 0> while
    >r
    over c@ over c@ <> if r> drop 2drop 0 exit then
    1+ swap 1+ swap r> 1-
  repeat drop 2drop -1 ;

\ fail -- print an error message and abort (stacks reset, next line continues)
: fail  ( ca u -- )  cr ." ERROR: " type cr abort ;

\ ---------------------------------------------------------------------------
\ Forth-2012 {: ... :} locals (13.6.2.1725), built on the standard (LOCAL)
\ compiler primitive.  Names before | are initialised from the data stack,
\ names between | and the end are vals initialised to zero, and anything after
\ -- is a comment.  (LOCALS-ENTER) fills every slot it declares from the stack,
\ so each val is supplied by compiling a 0 literal just ahead of the frame.
\ ---------------------------------------------------------------------------
variable (brace-vals)
variable (brace-mode)               \ 0 = args, 1 = vals, 2 = trailing comment

: (brace-token)  ( c-addr u -- done? )
    2dup s" :}" s= if 2drop true exit then
    (brace-mode) @ 2 = if 2drop false exit then
    2dup s" --" s= if 2drop 2 (brace-mode) ! false exit then
    2dup s" |"  s= if 2drop 1 (brace-mode) ! false exit then
    (brace-mode) @ if 1 (brace-vals) +! then
    (local) false ;

: {:  ( "name ... :}" -- )
    (locals-brace)
    0 (brace-vals) !  0 (brace-mode) !
    begin
        parse-name dup 0= if
            2drop s" unterminated {: locals declaration" fail
        then
        (brace-token)
    until
    (brace-vals) @ 0 ?do 0 lit-xt , , loop
    0 0 (local) ;
    immediate compile-only

\ Compile the live dictionary into a self-contained executable.  The startup
\ XT must be a colon definition; it is invoked with empty stacks and the
\ process exits automatically when it returns.
: turnkey  ( xt ca u -- )
  (save-exe) 0= if s" TURNKEY could not write executable" fail then ;

\ ---------------------------------------------------------------------------
\ Floating point: conveniences + output (primitives live in floats.asm)
\ Literals like 3.14, -2.5e-3, 1e6 work in interpret and compile state.
\ ---------------------------------------------------------------------------
: fliteral  ( F: r -- )  (FLIT,) ; immediate compile-only
: f,        ( F: r -- )  here 8 allot f! ;
: fvariable ( "name" -- )  create 0 , 0 , ;
: fconstant ( F: r -- ) ( "name" -- )  create f, does> f@ ;
: f<>   ( F: a b -- ) ( -- f )  f= 0= ;
: f0>   ( F: r -- ) ( -- f )    fnegate f0< ;
: fmin  ( F: a b -- min )  fover fover f< if fdrop else fswap fdrop then ;
: fmax  ( F: a b -- max )  fover fover f< if fswap fdrop else fdrop then ;
: f**   ( F: x y -- x^y )  fswap fln f* fexp ;   \ x must be > 0
: f~    ( F: a b eps -- ) ( -- f )  frot frot f- fabs fswap f< ;

\ --- F. / FS. -- decimal output ---------------------------------------------
\ PRECISION significant digits (1..15, default 7). NaN/Inf print as such.
variable fp-precision   7 fp-precision !
variable fexp10
create fdigbuf 20 allot

\ handle sign + specials; -1 = fully printed, 0 = |r| left on the FP stack
: (f.pre)  ( -- f ) ( F: r -- |r| | )
    fclass
    dup 7 and 1 = if drop fdrop ." NaN " -1 exit then   \ (sign of a NaN is noise)
    dup 8 and if 45 emit then
    7 and
    dup 2 = if drop fdrop ." Inf " -1 exit then
    dup 3 = if drop fdrop ." 0. " -1 exit then
    drop fabs 0 ;

\ scale |r| into [1,10); decimal exponent -> fexp10
: (fnorm)  ( F: r -- r' )
    0 fexp10 !
    begin fdup 10e0 f< 0= while 10e0 f/ 1 fexp10 +! repeat
    begin fdup 1e0 f<     while 10e0 f* -1 fexp10 +! repeat ;

\ extract n ascii digits into fdigbuf, leave the remainder scaled to [0,10)
: (fdigits)  ( n -- ) ( F: v -- rem )
    0 do
        fdup ftrunc                 ( F: v tv )
        fdup f>s 48 + fdigbuf i + c!
        f- 10e0 f*
    loop ;

\ increment digit n-1 with ripple; 1 = carried past the front (all were 9)
: (fdig-carry)  ( n -- carry )
    1-
    begin dup 0 < 0= while
        fdigbuf over + dup c@ 1+    ( i addr d' )
        dup 58 < if swap c! drop 0 exit then
        drop 48 swap c!
        1-
    repeat drop 1 ;

\ round the digit string by the remainder; may bump fexp10
: (fdig-round)  ( n -- ) ( F: rem -- )
    5e0 f< 0= if
        (fdig-carry) if 49 fdigbuf c! 1 fexp10 +! then
    else drop then ;

: (fdig-last)  ( n -- n' )          \ trim trailing zero digits (keep >= 1)
    begin
        dup 1 > if fdigbuf over 1- + c@ 48 = else 0 then
    while 1- repeat ;

: (f.digs)  ( start end -- )        \ emit digit range [start,end)
    2dup < 0= if 2drop exit then
    swap do fdigbuf i + c@ emit loop ;

: (f.zeros) ( n -- )  begin dup 0> while 48 emit 1- repeat drop ;

: (f.fix+)  ( n k -- )              \ fixed, k >= 0:  ddd.ddd
    1+                              ( n id )
    2dup < if
        over 0 swap (f.digs)
        over - (f.zeros) drop
        46 emit
    else
        dup 0 swap (f.digs)
        46 emit
        swap (fdig-last) over max   ( id end )
        2dup < if (f.digs) else 2drop then
    then
    32 emit ;

: (f.fix-)  ( n k -- )              \ fixed, -4 <= k < 0:  0.000ddd
    48 emit 46 emit
    negate 1- (f.zeros)
    (fdig-last) 0 swap (f.digs)
    32 emit ;

: (f.sci)   ( n k -- )              \ scientific:  d.ddde+kk
    swap
    fdigbuf c@ emit 46 emit
    (fdig-last)
    dup 1 > if 1 swap (f.digs) else drop then
    101 emit
    dup 0 < if 45 emit negate else 43 emit then u. ;

: (f.body)  ( -- n k )
    (fnorm)
    fp-precision @ 1 max 15 min
    dup (fdigits)
    dup (fdig-round)
    fexp10 @ ;

: f.   ( F: r -- )
    (f.pre) if exit then
    (f.body)                        ( n k )
    dup 15 < over -5 > and if
        dup 0 < if (f.fix-) else (f.fix+) then
    else (f.sci) then ;

: fs.  ( F: r -- )                  \ always scientific
    (f.pre) if exit then
    (f.body) (f.sci) ;

: f.s  ( -- )                       \ show the FP stack, bottom .. top
    fdepth ?dup 0= if exit then
    0 do fs0 i 1+ 8 * - f@ f. loop ;

3.141592653589793 fconstant pi

\ --- remaining standard Floating-Point and extension words ------------------

\ >FLOAT accepts a wider syntax than the text interpreter's float literals: no
\ '.' or exponent marker is required, the marker may be E, e, D or d, a signed
\ exponent may follow the significand with no marker at all (1+1 is 10e), and a
\ string of blanks represents zero (Forth-2012 12.6.1.0558).  Rewrite the string
\ into the form FNUMBER? accepts and reuse the kernel's x87 conversion, so a
\ converted string and the same source typed as a literal round identically.
create (>float-buf) 264 allot
variable (>float-len)
variable (>float-exp)               \ exponent marker already emitted
variable (>float-dot)               \ '.' already emitted

: (>float-blank?)  ( c-addr u -- flag )
    0 ?do
        dup c@ 32 <> if drop false unloop exit then
        1+
    loop drop true ;

: (>float-emit)  ( char -- )
    (>float-buf) (>float-len) @ + c!
    1 (>float-len) +! ;

: (>float-put)  ( char index -- )
    >r
    dup [char] E = over [char] e = or
    over [char] D = or over [char] d = or
    (>float-exp) @ 0= and if
        drop [char] e (>float-emit) 1 (>float-exp) !
        r> drop exit
    then
    dup [char] . = if
        1 (>float-dot) ! (>float-emit) r> drop exit
    then
    \ a sign anywhere but the first character opens the exponent
    dup [char] + = over [char] - = or
    r> 0> and (>float-exp) @ 0= and if
        [char] e (>float-emit) 1 (>float-exp) !
    then
    (>float-emit) ;

: >float  ( c-addr u -- flag ) ( F: -- r | )
    2dup (>float-blank?) if 2drop 0e0 true exit then
    256 over u< if 2drop false exit then
    0 (>float-len) !  0 (>float-exp) !  0 (>float-dot) !
    0 ?do  dup i + c@ i (>float-put)  loop  drop
    \ FNUMBER? still requires a marker, so supply one for bare digit strings
    (>float-exp) @ (>float-dot) @ or 0= if [char] e (>float-emit) then
    (>float-buf) (>float-len) @ fnumber?
    dup 0= if >r 2drop r> then ;

\ x86 permits double access at ordinary cell-aligned addresses.
: faligned   aligned ;
: falign     align ;
: floats     8 * ;
: float+     8 + ;
: sfaligned  aligned ;
: sfalign    align ;
: sfloats    4 * ;
: sfloat+    4 + ;
: dfaligned  aligned ;
: dfalign    align ;
: dfloats    8 * ;
: dfloat+    8 + ;

: df@  f@ ;
: df!  f! ;

: fvalue  ( F: r -- ) ( "name" -- )
    create fvalue-tag , f,
    does> cell+ f@ ;

: precision      ( -- u )  fp-precision @ ;
: set-precision  ( u -- )  1 max 15 min fp-precision ! ;

variable represent-sign
: represent  ( c-addr u -- n sign valid ) ( F: r -- )
    fclass
    dup 8 and 0= 0= represent-sign !
    7 and
    dup 1 = over 2 = or if
        drop fdrop 63 fill
        0 represent-sign @ false exit
    then
    3 = if
        fdrop 48 fill
        0 represent-sign @ true exit
    then
    fabs (fnorm)
    dup 0= if
        5e0 f< if 0 else 1 then >r
        2drop
        fexp10 @ 1+ r> +
        represent-sign @ true exit
    then
    dup (fdigits)
    dup (fdig-round)
    fdigbuf -rot cmove
    fexp10 @ 1+ represent-sign @ true ;

: fexpm1  fexp 1e0 f- ;
: flnp1   1e0 f+ fln ;
: fsincos fdup fsin fswap fcos ;
: ftan    fsincos f/ ;
: fsinh   fdup fexp fswap fnegate fexp f- 2e0 f/ ;
: fcosh   fdup fexp fswap fnegate fexp f+ 2e0 f/ ;
: ftanh   fdup fsinh fswap fcosh f/ ;
: fasin   fdup fdup f* 1e0 fswap f- fsqrt f/ fatan ;
: facos   fasin fnegate pi 2e0 f/ f+ ;
: fasinh  fdup fdup f* 1e0 f+ fsqrt f+ fln ;
: facosh  fdup fdup f* 1e0 f- fsqrt f+ fln ;
: fatanh  fdup 1e0 f+ fswap fnegate 1e0 f+ f/ fln 2e0 f/ ;

2.302585092994046 fconstant ln10
: flog   fln ln10 f/ ;
: falog  ln10 f* fexp ;
: fe.    fs. ;

fvariable f-near-epsilon
fvariable f-near-a
fvariable f-near-b
: f~  ( F: r1 r2 r3 -- ) ( -- flag )
    fdup f0= if fdrop (fexact=) exit then
    fdup f0> if
        frot frot f- fabs fswap f< exit
    then
    fabs f-near-epsilon f!
    fdup f-near-b f!
    fover f-near-a f!
    f- fabs
    f-near-a f@ fabs
    f-near-b f@ fabs f+
    f-near-epsilon f@ f* f< ;

\ ---------------------------------------------------------------------------
\ Concrete stack-shaped vocabulary
\ ---------------------------------------------------------------------------
\ Measured 2026-07-21 (benchmark/heldout/RESULTS-2026-07-21.md): adding standard
\ words the agent reaches for eliminated an entire undefined-word failure class,
\ while a higher-order combinator (each-byte) created a new one. So this batch is
\ deliberately all CONCRETE and stack-shaped -- every word takes and returns
\ plain values. Placed late so everything below the basics is already defined.

\ comparisons
: 0<>    0= 0= ;
: 0<=    0 > 0= ;
: 0>=    0 < 0= ;
: u>     swap u< ;
: within ( n lo hi -- f )  over - >r - r> u< ;   \ true when lo <= n < hi

\ stack
: 3dup   ( a b c -- a b c a b c )  dup 2over rot ;
: 2nip   ( a b c d -- c d )        2swap 2drop ;
: 2tuck  ( a b c d -- c d a b c d ) 2swap 2over ;

\ arithmetic -- M* supplies the full 64-by-64 product for */ and */MOD.
: */mod  ( a b c -- rem quot )  >r m* r> fm/mod ;
: */     ( a b c -- n )         */mod nip ;

\ address arithmetic
: char+  1+ ;
: chars  ;              \ one char is one byte here
: cell-  cell - ;

\ memory / strings
: blank  ( ca u -- )       32 fill ;
: c@+    ( ca -- ca+1 c )  dup 1+ swap c@ ;
: -trailing ( ca u -- ca u2 )
    begin dup 0 > if 2dup 1- + c@ 32 = else 0 then
    while 1- repeat ;

\ variable helpers
: on     ( a -- )  -1 swap ! ;
: off    ( a -- )   0 swap ! ;

\ ---------------------------------------------------------------------------
\ Records: named fields over one base address
\ ---------------------------------------------------------------------------
\ Measured 2026-07-21: 74% of the agent's failures are invalid addresses, and it
\ solves words carrying ONE value across a loop but none carrying two or more.
\ A record collapses many pieces of state into a single base address -- the case
\ it already handles -- with the rest reached by name. Standard Forth-2012 shape:
\
\   0 field: p-src  field: p-pos  field: p-tok  field: p-acc  constant /parser
\   create parser /parser allot
\   parser p-pos @        \ fetch          parser p-pos ! \ store
\
\ +FIELD is the general form; FIELD: is the cell-sized shorthand. Each accessor
\ is a plain ( addr -- addr' ) word, so this stays concrete and stack-shaped --
\ the kind of abstraction that measured well, unlike xt-taking combinators.
: +field ( offset size "name" -- offset+size )
    create over , +
    does> @ + ;
: field: ( offset "name" -- offset+cell )  aligned cell +field ;
: cfield: ( offset "name" -- offset+char )  1 +field ;
: ffield:   ( offset "name" -- offset+float )   8 +field ;
: sffield:  ( offset "name" -- offset+sfloats ) 4 +field ;
: dffield:  ( offset "name" -- offset+dfloats ) 8 +field ;

\ Both concise de-facto and standard-style structure declarations are offered:
\   struct field: x field: y end-struct /point
\   begin-structure /point field: x field: y end-structure
: struct       ( -- offset )  0 ;
: end-struct   ( offset "name" -- )  constant ;
: begin-structure ( "name" -- size-cell 0 )
    create here 0 , 0
    does> @ ;
: end-structure ( size-cell offset -- )  swap ! ;

\ ---------------------------------------------------------------------------
\ Facility extension special keys (10.6.2).  EKEY reads a byte from standard
\ input, so it cannot report these yet; the ids are defined regardless -- each
\ distinct from the others and from every value EKEY>CHAR accepts -- so that
\ key-handling code compiles and compares correctly and EKEY>FKEY already
\ performs the mapping.  Base ids sit just above the character range and the
\ three modifier masks are single bits well clear of it, so a modified key ORs
\ together and stays unique.
\ ---------------------------------------------------------------------------
256 constant k-left
257 constant k-right
258 constant k-up
259 constant k-down
260 constant k-home
261 constant k-end
262 constant k-prior
263 constant k-next
264 constant k-insert
265 constant k-delete
266 constant k-f1
267 constant k-f2
268 constant k-f3
269 constant k-f4
270 constant k-f5
271 constant k-f6
272 constant k-f7
273 constant k-f8
274 constant k-f9
275 constant k-f10
276 constant k-f11
277 constant k-f12

65536  constant k-shift-mask
131072 constant k-ctrl-mask
262144 constant k-alt-mask

: ekey>fkey  ( x -- u flag )
    dup  k-shift-mask k-ctrl-mask or k-alt-mask or invert and
    dup 256 >= swap 278 < and ;

\ GUI event kinds returned by GUI-EVENT ( -- hwnd type a b c true | false ).
\ These mirror the GUI_EV_* equates in gui.asm; gui_test.f asserts the pairing
\ end to end so the two cannot drift.  A key event reports the K-* id above in
\ a and the modifier mask in b, so a can be handed straight to EKEY>FKEY.
1 constant gui-ev-key-down
2 constant gui-ev-key-up
3 constant gui-ev-char
4 constant gui-ev-mouse-move
5 constant gui-ev-mouse-down
6 constant gui-ev-mouse-up
7 constant gui-ev-resize
8 constant gui-ev-close

\ ---------------------------------------------------------------------------
\ File inclusion + module loaders (INCLUDED is the kernel primitive)
\ ---------------------------------------------------------------------------
: include  ( "name" -- )  parse-name included ;   \ e.g.  include foop

\ REQUIRE / REQUIRED identify a source file by the name used to load it, and a
\ file already loaded by INCLUDE or INCLUDED counts as loaded (11.6.2.1714), so
\ all four register.  Names are packed end to end as counted strings.  The name
\ is registered before the file is read, which is what breaks a require cycle.
create (req-names) 4096 allot
variable (req-end)

: (req-known?)  ( c-addr u -- flag )
    0
    begin dup (req-end) @ u< while
        >r 2dup r@ (req-names) + count
        s= if r> drop 2drop true exit then
        r> dup (req-names) + c@ 1+ +
    repeat
    drop 2drop false ;

: (req-remember)  ( c-addr u -- )
    2dup (req-known?)            if 2drop exit then
    dup 255 u>                   if 2drop exit then
    dup 1+ (req-end) @ + 4096 u> if 2drop exit then
    dup (req-names) (req-end) @ + c!
    dup >r
    (req-names) (req-end) @ + 1+
    swap cmove
    r> 1+ (req-end) +! ;

' included constant (included-prim)
: included  ( c-addr u -- )  2dup (req-remember) (included-prim) execute ;
: include   ( "name" -- )    parse-name included ;
: required  ( c-addr u -- )  2dup (req-known?) if 2drop exit then included ;
: require   ( "name" -- )    parse-name required ;

\ Traditional 1KiB block-source support. BLOCK/BUFFER are kernel primitives
\ backed by the bounded in-memory block device in blocks.asm.
: load  ( block# -- )
    blk @ >r dup blk ! block 1024 (block-evaluate)
    r> blk ! ;
: thru  ( first last -- )
    1+ swap ?do i load loop ;
: list  ( block# -- )
    dup scr ! block 1024 type cr ;

\ load FOOP + the whole tensor stack (CPU + GPU) from the REPL with one word.
\ INCLUDED is synchronous, so each dependency finishes before the next starts.
\ Dependencies are therefore listed in normal execution order.
\ Loads fine without a GPU: gpu-init just reports it and gpu? stays false.
: tensors  ( -- )
    s" foop.f"         included
    s" tensor.f"       included
    s" tensor_ops.f"   included
    s" tensor_float.f" included
    s" opencl.f"       included
    s" tensor_gpu.f"   included ;

\ ---------------------------------------------------------------------------
\ WORDS -- walk the dictionary; header: link | flags | length | name...
\ ---------------------------------------------------------------------------
: words
  latest @
  begin dup while
    dup cell + dup 1+ c@ swap 2 + swap type space
    @
  repeat drop cr ;

\ ---------------------------------------------------------------------------
\ Programming tools
\ ---------------------------------------------------------------------------
: dump  ( addr u -- )
    base @ >r hex
    bounds ?do i c@ 2 u.r space loop cr
    r> base ! ;

: see  ( "name" -- )
    ' dup ." XT: " .
    >name dup 0= if drop ." <anonymous>" cr exit then
    ." NAME: "
    dup cell + dup 1+ c@ swap 2 + swap type drop cr ;

: forget  ( "name" -- )  ' >name (forget-name) ;

\ ---------------------------------------------------------------------------
\ Forth-2012 String and String Extensions word sets
\ ---------------------------------------------------------------------------

: /string  ( c-addr1 u1 n -- c-addr2 u2 )
    >r swap r@ + swap r> - ;

: cmove>  { src dst u -- }
    begin u 0> while
        -1 +to u
        src u + c@ dst u + c!
    repeat ;

: move   ( src dst u -- )
    >r 2dup u< if r> cmove> else r> cmove then ;

: compare  { a u b v -- n }
    u v min 0 ?do
        a i + c@ b i + c@ -
        dup if 0< if -1 else 1 then unloop exit then
        drop
    loop
    u v = if 0 else u v < if -1 else 1 then then ;

: search  { hay hu needle nu -- ca u flag }
    nu 0= if hay hu true exit then
    hu nu < if hay hu false exit then
    hu nu - 1+ 0 ?do
        hay i + nu needle nu compare 0= if
            hay i + hu i - true unloop exit
        then
    loop
    hay hu false ;

: sliteral  ( c-addr u -- )
    ['] (s") ,
    dup ,
    bounds ?do i c@ c, loop
    align ;
    immediate compile-only

\ The substitution namespace is deliberately separate from the Forth
\ dictionary. Names are ASCII-case-insensitive, matching normal word lookup.
64  constant substitution-max
64  constant substitution-name-size
256 constant substitution-text-size

variable substitution-count
create substitution-name-lengths substitution-max cells allot
create substitution-text-lengths substitution-max cells allot
create substitution-names substitution-max substitution-name-size * allot
create substitution-texts substitution-max substitution-text-size * allot

: (substitution-name)  ( index -- c-addr )
    substitution-name-size * substitution-names + ;
: (substitution-text)  ( index -- c-addr )
    substitution-text-size * substitution-texts + ;
: (ascii-upper)  ( c -- c' )
    dup 97 123 within if 32 - then ;
: (string-ci=)  { a u b v -- flag }
    u v <> if false exit then
    u 0 ?do
        a i + c@ (ascii-upper)
        b i + c@ (ascii-upper) <> if false unloop exit then
    loop
    true ;
: (contains-percent?)  { ca u -- flag }
    u 0 ?do ca i + c@ 37 = if true unloop exit then loop false ;
: (substitution-find)  { ca u -- index }
    substitution-count @ 0 ?do
        substitution-name-lengths i cells + @ u = if
            ca u i (substitution-name) u (string-ci=) if
                i unloop exit
            then
        then
    loop
    -1 ;

: replaces  { text tlen name nlen -- }
    state @ if -14 throw then
    nlen 0= nlen substitution-name-size u< 0= or if -18 throw then
    tlen substitution-text-size u< 0= if -18 throw then
    name nlen (contains-percent?) if -24 throw then
    name nlen (substitution-find)
    dup -1 = if
        drop substitution-count @
        dup substitution-max >= if drop -18 throw then
        dup 1+ substitution-count !
    then
    >r
    nlen substitution-name-lengths r@ cells + !
    tlen substitution-text-lengths r@ cells + !
    name r@ (substitution-name) nlen move
    text r@ (substitution-text) tlen move
    r> drop ;

variable sub-source
variable sub-source-length
variable sub-destination
variable sub-capacity
variable sub-source-position
variable sub-destination-position
variable sub-count
variable sub-end

: (sub-putc)  ( c -- )
    sub-destination-position @ sub-capacity @ >= if drop -18 throw then
    sub-destination @ sub-destination-position @ + c!
    1 sub-destination-position +! ;

: (sub-put)  ( c-addr u -- )
    bounds ?do i c@ (sub-putc) loop ;

: (find-percent)  { ca start limit -- index }
    limit start ?do ca i + c@ 37 = if i unloop exit then loop -1 ;

: (substitute-run)  ( -- )
    begin sub-source-position @ sub-source-length @ < while
        sub-source @ sub-source-position @ + c@ 37 <> if
            sub-source @ sub-source-position @ + c@ (sub-putc)
            1 sub-source-position +!
        else
            sub-source @
            sub-source-position @ 1+
            sub-source-length @ (find-percent)
            dup sub-end !
            -1 = if
                37 (sub-putc)
                1 sub-source-position +!
            else
                sub-end @ sub-source-position @ 1+ = if
                    37 (sub-putc)
                else
                    sub-source @ sub-source-position @ 1+ +
                    sub-end @ sub-source-position @ - 1-
                    (substitution-find)
                    dup 0< if
                        drop
                        sub-source @ sub-source-position @ +
                        sub-end @ sub-source-position @ - 1+ (sub-put)
                    else
                        dup (substitution-text)
                        swap cells substitution-text-lengths + @
                        (sub-put)
                        1 sub-count +!
                    then
                then
                sub-end @ 1+ sub-source-position !
            then
        then
    repeat ;

variable sub-copy                   \ private source copy when the buffers alias

\ True when the source and destination buffers share any byte.  Writing the
\ result into the source would then destroy input not yet read -- which is what
\ made the overlapping cases in the official stringtest come out wrong.
: (sub-overlap?)  { src slen dst capacity -- flag }
    src slen + dst u>  dst capacity + src u>  and ;

: substitute  { src slen dst capacity -- dst u n }
    0 sub-copy !
    slen 0> src slen dst capacity (sub-overlap?) and if
        \ Forth-2012 leaves overlapping buffers to the system.  Take a private
        \ copy of the source (slen bytes, not the whole destination) so the
        \ substitution still runs instead of being refused.
        slen allocate if drop dst 0 -59 exit then
        dup sub-copy !  dup src swap slen move
        sub-source !
    else
        src sub-source !
    then
    slen sub-source-length !
    dst sub-destination !
    capacity sub-capacity !
    0 sub-source-position !
    0 sub-destination-position !
    0 sub-count !
    ['] (substitute-run) catch ?dup if
        sub-destination @ sub-destination-position @ rot
    else
        sub-destination @ sub-destination-position @ sub-count @
    then
    sub-copy @ ?dup if free drop 0 sub-copy ! then ;

: unescape  { src u dst -- dst u2 }
    dst
    src u bounds ?do
        i c@ 37 = if 37 over c! 1+ then
        i c@ over c! 1+
    loop
    dst - dst swap ;

\ The UTF-8 Extended-Character word set is kept in its own source unit because
\ it is independently useful, but is part of every normal cold-start image.
include xchar

\ Private/public namespaces are layered over the completed Search-Order set.
include modules

\ Allocation-backed lists, stacks, queues, maps, and hash tables.
include collections

\ Cooperative callback tasks scheduled by PAUSE.
include tasking

\ FFI convenience for void C functions; typed integer/double return variants
\ are native CALLPROC-D and CALLPROC-F words.
: callproc-void  ( arg1 .. argn n fn -- )  callproc drop ;

\ Final-stage interpreter hook and default $FF / %101 / 0x / 0b / 0o literals.
include recognizers

\ Complex and quaternion arithmetic complements the existing tensor stack.
include math_ext

\ Streaming JSON validation/tokenization and bounded emission.
include json

\ Compact dependency-free regular-expression matching.
include regex

\ XML validation and bounded escaping.
include xml

\ Optional persistent backing files for the standard Block buffers.
include block_file

\ W^X CODE definitions and compact x86 assembler vocabulary.
include assembler

\ Forth-2012 Programming-Tools conditional compilation.
include programming_tools

\ Remaining Core interfaces and standard ENVIRONMENT? queries.
include core_compliance
