\ assembler.f -- source interface and compact x86 emitter vocabulary

: code  ( "name" -- )
    state @ if -14 throw then
    parse-name dup 0= if 2drop -16 throw then
    (header) smudge
    (asm-start) throw , ;

: end-code  ( -- )
    asm-mode >r
    (asm-end) throw
    r> 1 = if smudge then ;

: abort-code  ( -- )
    (asm-abort) throw
    latest @ (forget-name) ;

vocabulary assembler
also assembler definitions

: b,       ( byte -- )  (asm-c,) ;
: l,       ( cell -- )  (asm-,) ;
: rel32,   ( target -- )  asm-here 4 + - l, ;
: call,    ( target -- )  232 b, rel32, ;
: jmp,     ( target -- )  233 b, rel32, ;
: nop,     ( -- )  144 b, ;

0 constant eax  1 constant ecx  2 constant edx  3 constant ebx
4 constant esp  5 constant ebp  6 constant esi  7 constant edi

: push-reg,  ( reg -- )  80 + b, ;
: pop-reg,   ( reg -- )  88 + b, ;
: mov-imm,   ( imm reg -- )  184 + b, l, ;

\ Forth-engine helpers: RDI is the downward-growing 64-bit data-stack pointer.
: lit,  ( x -- )
    72 b, 131 b, 239 b, 8 b,            \ sub rdi,8
    72 b, 199 b, 7 b, l, ;              \ mov qword ptr [rdi],imm32
: pop-eax,  ( -- )
    72 b, 139 b, 7 b,                   \ mov rax,[rdi]
    72 b, 131 b, 199 b, 8 b, ;          \ add rdi,8
: push-eax,  ( -- )
    72 b, 131 b, 239 b, 8 b,            \ sub rdi,8
    72 b, 137 b, 7 b, ;                 \ mov [rdi],rax
: created-cell-eax,  ( -- )
    72 b, 139 b, 67 b, 16 b, ;          \ mov rax,[rbx+16]
: add-eax-imm,  ( n -- )  72 b, 5 b, l, ;
: sub-eax-imm,  ( n -- )  72 b, 45 b, l, ;
: neg-eax,      ( -- )   72 b, 247 b, 216 b, ;

previous
forth-wordlist set-current
