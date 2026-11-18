\ ============================================================================
\ agent.f -- local-code agent: llama.cpp sidecar + fresh-Forth retry sandbox
\ Load AFTER boot.f (automatic). No FOOP, tensor, OpenCL, or model dependency.
\
\   s" write a word that computes fibonacci" agent
\   agent-use-llama       real agent_sidecar.cmd (default)
\   agent-use-mock        deterministic agent_mock.cmd (tests only)
\   <n> agent-max-rounds !
\
\ Files in the current directory form the deliberately simple handshake:
\   agent_prompt.txt      prompt sent to the sidecar
\   agent_reply.txt       sidecar response
\   agent_stderr.txt      sidecar diagnostics
\   agent_candidate.f     extracted Forth code
\   agent_check.txt       fresh forth.exe validation output
\
\ The child process is crash isolation, not an adversarial OS security
\ boundary. The prompt forbids top-level effects and FFI/process/file words.
\ A candidate is loaded only after a fresh forth.exe reaches the sentinel and
\ its output contains none of the known kernel error markers.
\ ============================================================================

32768 constant AG-PMAX
32768 constant AG-IOMAX
\ AG-EMAX bounds the diagnostics block replayed into the retry prompt. It must
\ stay well inside the model context: the rest of the prompt measures ~7.9 KB
\ (~2.4k tokens) and -n 768 is reserved for output, so at -c 4096 only about
\ 900 tokens (~3 KB) are spare. The former 8192 could alone have overflowed the
\ window. 2048 bytes (~620 tokens) keeps the worst case inside 4K.
2048  constant AG-EMAX
\ When the sandbox says more than that, keep BOTH ends: compile and
\ undefined-word errors surface at the start, the sentinel verdict at the end.
\ Head-only truncation would drop precisely the verdict the model needs.
512   constant AG-EHEAD
AG-EMAX AG-EHEAD - 64 - constant AG-ETAIL
\ Task text budget. Was 1024, which a record-style task overran; ag-task! then
\ FAILs loudly, but the kernel used to truncate the source line first (fixed in
\ dict.asm QUIT). 2048 adds at most ~430 tokens to the ~2.4k-token prompt, inside
\ the ~900 spare at -c 4096. Raise the context before raising this much further.
2048  constant AG-TMAX
2048  constant AG-CMAX

create ag-tests AG-IOMAX allot
create ag-candidate AG-IOMAX allot
variable ag-testslen
variable ag-supplied-tests
variable ag-candidate-len

create ag-prompt AG-PMAX allot
create ag-io     AG-IOMAX allot
create ag-error  AG-EMAX allot
create ag-task   AG-TMAX allot
create ag-sidecmd AG-CMAX allot
create ag-sandcmd AG-CMAX allot
create ag-runcmd  AG-CMAX allot

variable ag-plen    variable ag-iolen
variable ag-errlen  variable ag-tasklen
variable ag-side-len  variable ag-sand-len

\ --- Win32 API resolved through the generic kernel FFI -----------------------

variable ag-k32
variable ag-fn-createfile  variable ag-fn-readfile
variable ag-fn-writefile   variable ag-fn-close
variable ag-fn-delete      variable ag-fn-createproc
variable ag-fn-wait        variable ag-fn-exitcode
variable ag-fn-mkdir        variable ag-fn-lasterr
variable ag-fn-sleep        variable ag-fn-terminate
variable ag-fn-getenv       variable ag-fn-setenv
variable ag-fn-getcwd

: agent-ffi ( -- )
    ag-k32 @ if exit then
    s" kernel32.dll" dll-open dup ag-k32 !
    dup 0= if s" agent: kernel32.dll unavailable" fail then
    dup s" CreateFileA"              dll-sym ag-fn-createfile !
    dup s" ReadFile"                 dll-sym ag-fn-readfile !
    dup s" WriteFile"                dll-sym ag-fn-writefile !
    dup s" CloseHandle"              dll-sym ag-fn-close !
    dup s" DeleteFileA"              dll-sym ag-fn-delete !
    dup s" CreateProcessA"           dll-sym ag-fn-createproc !
    dup s" WaitForSingleObject"      dll-sym ag-fn-wait !
    dup s" GetExitCodeProcess"       dll-sym ag-fn-exitcode !
    dup s" CreateDirectoryA"         dll-sym ag-fn-mkdir !
    dup s" GetLastError"             dll-sym ag-fn-lasterr !
    dup s" Sleep"                    dll-sym ag-fn-sleep !
    dup s" TerminateProcess"         dll-sym ag-fn-terminate !
    dup s" GetEnvironmentVariableA"  dll-sym ag-fn-getenv !
    dup s" SetEnvironmentVariableA"  dll-sym ag-fn-setenv !
        s" GetCurrentDirectoryA"     dll-sym ag-fn-getcwd !
    ag-fn-createfile @ 0= ag-fn-readfile @ 0= or
    ag-fn-writefile @ 0= or ag-fn-close @ 0= or
    ag-fn-delete @ 0= or ag-fn-createproc @ 0= or
    ag-fn-wait @ 0= or ag-fn-exitcode @ 0= or if
        s" agent: required kernel32 export missing" fail then ;

create ag-path 260 allot
create ag-zbuf2 260 allot
create ag-cwdbuf 260 allot
variable ag-zsrc  variable ag-zdst
: ag-zpath ( ca u -- z )
    dup 259 > if s" agent: path too long" fail then
    ag-path ag-zdst !  swap ag-zsrc !
    begin dup 0> while
        ag-zsrc @ c@ ag-zdst @ c!
        1 ag-zsrc +!  1 ag-zdst +!  1-
    repeat drop
    0 ag-zdst @ c!  ag-path ;

: ag-zstr2 ( ca u -- z )
    dup 259 > if s" agent: string too long" fail then
    ag-zbuf2 ag-zdst !  swap ag-zsrc !
    begin dup 0> while
        ag-zsrc @ c@ ag-zdst @ c!
        1 ag-zsrc +!  1 ag-zdst +!  1-
    repeat drop
    0 ag-zdst @ c!  ag-zbuf2 ;

: ag-env? ( name-ca name-u -- f )
    agent-ffi ag-zpath ag-zbuf2 260 3 ag-fn-getenv @ callproc 0> ;

: ag-setenv ( val-ca val-u name-ca name-u -- )
    agent-ffi ag-zpath >r
    dup 0= if 2drop 0 else ag-zstr2 then
    r> swap 2 ag-fn-setenv @ callproc drop ;

: ag-getcwd$ ( -- ca u )
    agent-ffi 260 ag-cwdbuf 2 ag-fn-getcwd @ callproc ag-cwdbuf swap ;

variable ag-fa  variable ag-fn  variable ag-fpa  variable ag-fpu
variable ag-fh  variable ag-fdone  variable ag-fflag

: ag-lasterr ( -- n )  0 ag-fn-lasterr @ callproc ;
: ag-sleep ( ms -- )   1 ag-fn-sleep @ callproc drop ;

\ CREATE_ALWAYS for writing. A just-exited child validator, a virus scanner or
\ the search indexer can briefly hold the target open, so a lone exclusive open
\ intermittently fails with ERROR_SHARING_VIOLATION (32). Retry with a short
\ settle (up to ~1s) instead of failing the whole round. ag-path already set.
: ag-open-write ( -- handle )
    ag-path 1073741824 0 0 2 128 0  7 ag-fn-createfile @ callproc ;
: ag-open-write/retry ( -- )      \ result in ag-fh (-1 = gave up)
    ag-open-write ag-fh !
    20 0 do
        ag-fh @ -1 = 0= if leave then
        50 ag-sleep  ag-open-write ag-fh !
    loop ;

: ag-write-file ( data n path-ca path-u -- f )
    ag-fpu !  ag-fpa !  ag-fn !  ag-fa !  agent-ffi
    ag-fpa @ ag-fpu @ ag-zpath drop        \ fills ag-path (z-string); reused below
    ag-open-write/retry
    ag-fh @ -1 = if
        cr ." ag-write-file: CreateFile failed err=" ag-lasterr .
        ."  path=" ag-fpa @ ag-fpu @ type cr
        0 exit then
    0 ag-fdone !
    ag-fh @ ag-fa @ ag-fn @ ag-fdone 0
    5 ag-fn-writefile @ callproc
    if ag-fdone @ ag-fn @ = else 0 then ag-fflag !
    ag-fh @ 1 ag-fn-close @ callproc drop
    ag-fflag @ ;

: ag-read-file ( path-ca path-u dest cap -- n|-1 )
    ag-fn !  ag-fa !  ag-fpu !  ag-fpa !  agent-ffi
    ag-fpa @ ag-fpu @ ag-zpath
    1 31 lshift 1 0 3 128 0                \ READ, share-read, OPEN_EXISTING
    7 ag-fn-createfile @ callproc
    dup -1 = if drop -1 exit then ag-fh !
    0 ag-fdone !
    ag-fh @ ag-fa @ ag-fn @ ag-fdone 0
    5 ag-fn-readfile @ callproc ag-fflag !
    ag-fh @ 1 ag-fn-close @ callproc drop
    ag-fflag @ if ag-fdone @ else -1 then ;

: ag-delete-file ( path-ca path-u -- f )
    agent-ffi ag-zpath 1 ag-fn-delete @ callproc ;

\ --- synchronous child processes ---------------------------------------------

create ag-si 104 allot                   \ STARTUPINFOA (Win64 / 64-bit)
create ag-pi 24 allot                    \ PROCESS_INFORMATION (Win64 / 64-bit)
variable ag-exitcode  variable ag-proc-good
variable ag-csrc  variable ag-cn  variable ag-cdst  variable ag-clenv
variable ag-run-len

\ A generated candidate is untrusted code run in the fresh validator. A plain DO
\ whose limit equals its start wraps for a very long time (?do skips, DO does not), so a
\ buggy loop makes agent-selftest spin for billions of iterations. Waiting INFINITE on
\ that hangs the whole rung, so validation runs under a wall-clock budget and a
\ timed-out child is force-killed and reported as a retryable failure.
variable ag-wait-ms    -1 ag-wait-ms !     \ child wait budget in ms; -1 = INFINITE
variable ag-wait-rc                         \ raw WaitForSingleObject return code
variable ag-timed-out  0 ag-timed-out !     \ set when the last child was killed on timeout
variable agent-sandbox-timeout-ms  5000 agent-sandbox-timeout-ms !  \ validation is <1s; keep runaway retries cheap

: ag-command-copy ( ca u dst len-variable -- )
    ag-clenv !  ag-cdst !  ag-cn !  ag-csrc !
    ag-cn @ AG-CMAX 1- > if s" agent: command too long" fail then
    ag-csrc @ ag-cdst @ ag-cn @ cmove
    0 ag-cdst @ ag-cn @ + c!
    ag-cn @ ag-clenv @ ! ;

variable ag-sand-custom  0 ag-sand-custom !
variable agent-dispatch-mode  0 agent-dispatch-mode !

create ag-jobdir 192 allot  variable ag-jobdir-len  0 ag-jobdir-len !
create ag-jobid  64 allot   variable ag-jobid-len   0 ag-jobid-len !
create ag-jp1    260 allot
create ag-jp2    260 allot
create ag-jtmp   260 allot  variable ag-jtmplen

: ag-mkdir ( path-ca path-u -- )
    agent-ffi ag-fn-mkdir @ 0= if 2drop exit then
    ag-zpath 0 2 ag-fn-mkdir @ callproc drop ;

: ag-mkdir-tree { a n -- }
    n 0<= if exit then
    agent-ffi ag-fn-mkdir @ 0= if exit then
    a n ag-zpath drop
    n 0 ?do
        ag-path i + c@ dup 92 = swap 47 = or if
            i 0> if
                i 2 = ag-path 1+ c@ 58 = and 0= if
                    0 ag-path i + c!
                    ag-path 0 2 ag-fn-mkdir @ callproc drop
                    92 ag-path i + c!
                then
            then
        then
    loop
    ag-path 0 2 ag-fn-mkdir @ callproc drop ;

: ag-join-jobpath { a n buf -- ca u }
    ag-jobdir-len @ 0= if a n exit then
    ag-jobdir-len @ n + 1+ 259 > if s" agent: job path too long" fail then
    ag-jobdir buf ag-jobdir-len @ cmove
    92 buf ag-jobdir-len @ + c!
    a buf ag-jobdir-len @ + 1+ n cmove
    buf ag-jobdir-len @ n + 1+ ;

: ag-prompt-path$ ( -- ca u )  s" agent_prompt.txt" ag-jp1 ag-join-jobpath ;
: ag-reply-path$  ( -- ca u )  s" agent_reply.txt" ag-jp1 ag-join-jobpath ;
: ag-stderr-path$ ( -- ca u )  s" agent_stderr.txt" ag-jp1 ag-join-jobpath ;
: ag-cand-path$   ( -- ca u )  s" agent_candidate.f" ag-jp1 ag-join-jobpath ;
: ag-cand-stem$   ( -- ca u )  s" agent_candidate" ag-jp2 ag-join-jobpath ;
: ag-check-path$  ( -- ca u )  s" agent_check.txt" ag-jp1 ag-join-jobpath ;
: ag-check-path2$ ( -- ca u )  s" agent_check.txt" ag-jp2 ag-join-jobpath ;
: ag-pkt-path$    ( -- ca u )  s" dispatch_packet.json" ag-jp1 ag-join-jobpath ;
: ag-brief-path$  ( -- ca u )  s" dispatch_brief.md" ag-jp2 ag-join-jobpath ;
: ag-res-path$    ( -- ca u )  s" dispatch_result.json" ag-jp1 ag-join-jobpath ;

: ag-j+ ( ca u -- )
    dup ag-jtmplen @ + 259 > if s" agent: path cmd too long" fail then
    dup >r  ag-jtmp ag-jtmplen @ + swap cmove  r> ag-jtmplen +! ;

: ag-set-default-sandbox ( -- )
    0 ag-jtmplen !
    s" cmd.exe /d /c .\forth.exe agent_context " ag-j+
    ag-cand-stem$ ag-j+
    s"  agent_sentinel <nul >" ag-j+
    ag-check-path$ ag-j+
    s"  2>&1" ag-j+
    ag-jtmp ag-jtmplen @ ag-sandcmd ag-sand-len ag-command-copy ;

: agent-sandbox-default ( -- )  0 ag-sand-custom !  ag-set-default-sandbox ;

: agent-job-dir$ ( -- ca u )  ag-jobdir ag-jobdir-len @ ;
: agent-job-dir! ( ca u -- )
    begin
        dup 0> if 2dup 1- + c@ dup 92 = swap 47 = or else 0 then
    while
        1-
    repeat
    dup 191 > if s" agent: job dir too long" fail then
    dup ag-jobdir-len !
    dup 0> if
        ag-jobdir swap cmove
        ag-jobdir ag-jobdir-len @ ag-mkdir-tree
    else 2drop then
    0 ag-jobdir ag-jobdir-len @ + c!
    ag-sand-custom @ 0= if ag-set-default-sandbox then ;

: agent-job-id! { a n -- }
    n 0<= n 58 > or if s" agent: invalid job id" fail then
    a ag-jobid n cmove  n ag-jobid-len !
    0 ag-jtmplen !  s" jobs\" ag-j+  a n ag-j+
    ag-jtmp ag-jtmplen @ agent-job-dir! ;

: agent-sidecar! ( ca u -- )  ag-sidecmd ag-side-len ag-command-copy ;
: agent-sandbox! ( ca u -- )  -1 ag-sand-custom !  ag-sandcmd ag-sand-len ag-command-copy ;

: agent-use-llama ( -- )
    0 agent-dispatch-mode !
    s" cmd.exe /d /c .\agent_sidecar.cmd" agent-sidecar! ;
: agent-use-mock ( -- )
    0 agent-dispatch-mode !
    s" cmd.exe /d /c .\agent_mock.cmd" agent-sidecar! ;

ag-set-default-sandbox
agent-use-llama

create ag-si2 104 allot  create ag-pi2 24 allot     \ a second STARTUPINFO/PROC_INFO for the killer
create ag-kill-buf 96 allot   variable ag-kill-len
: ag-kill+ ( ca u -- )
    dup >r  ag-kill-buf ag-kill-len @ +  swap cmove  r> ag-kill-len +! ;
: ag-kill-child ( -- )   \ kill the sandbox process TREE (the cmd wrapper AND its forth child)
    \ The sandbox is 'cmd /c forth.exe ...', so TerminateProcess on our handle
    \ would only kill the cmd wrapper -- the forth.exe it launched (the process
    \ actually spinning) would be orphaned and keep burning a core. Kill the whole
    \ tree by the wrapper's PID with taskkill /T while the wrapper is still alive.
    0 ag-kill-len !
    s" taskkill /F /T /PID " ag-kill+
    ag-pi 16 + @ 4294967295 and 0 <# #s #> ag-kill+  \ dwProcessId (PROCESS_INFORMATION + 16)
    0 ag-kill-buf ag-kill-len @ + c!       \ null-terminate
    ag-si2 104 erase  ag-pi2 24 erase  104 ag-si2 !
    0 ag-kill-buf 0 0 0 134217728 0 0 ag-si2 ag-pi2
    10 ag-fn-createproc @ callproc
    0= if exit then
    ag-pi2 @ 5000 2 ag-fn-wait @ callproc drop
    ag-pi2 cell+ @ 1 ag-fn-close @ callproc drop
    ag-pi2 @       1 ag-fn-close @ callproc drop ;

: ag-run-command ( ca u -- exit-code started? )
    ag-runcmd ag-run-len ag-command-copy
    agent-ffi  0 ag-timed-out !
    ag-si 104 erase  ag-pi 24 erase  104 ag-si !
    0 ag-runcmd 0 0 0 134217728 0 0 ag-si ag-pi
    10 ag-fn-createproc @ callproc
    0= if -1 0 exit then
    ag-pi @ ag-wait-ms @ 2 ag-fn-wait @ callproc ag-wait-rc !
    ag-wait-rc @ 0= if                        \ WAIT_OBJECT_0: child exited on its own
        -1 ag-proc-good !  0 ag-exitcode !
        ag-pi @ ag-exitcode 2 ag-fn-exitcode @ callproc
        0= if 0 ag-proc-good ! then
    else                                      \ WAIT_TIMEOUT / failure: runaway child, kill it
        0 ag-proc-good !  1 ag-timed-out !  ag-kill-child
    then
    ag-pi cell+ @ 1 ag-fn-close @ callproc drop
    ag-pi @       1 ag-fn-close @ callproc drop
    ag-proc-good @ if ag-exitcode @ -1 else -1 0 then ;

: ag-sync-jobenv ( -- )
    agent-job-dir$ s" AGENT_JOB_DIR" ag-setenv ;

variable agent-sidecar-timeout-ms 300000 agent-sidecar-timeout-ms !
: ag-run-sidecar ( -- exit-code started? )
    ag-sync-jobenv
    agent-sidecar-timeout-ms @ ag-wait-ms !                           \ the model may be slow to load/generate; wait fully
    ag-sidecmd ag-side-len @ ag-run-command ;
: ag-run-sandbox ( -- exit-code started? )
    agent-sandbox-timeout-ms @ ag-wait-ms !   \ bound validation to catch a runaway loop
    ag-sandcmd ag-sand-len @ ag-run-command ;

\ --- prompt construction from the live dictionary ----------------------------

variable ag-addn
: ag-p+ ( ca u -- )
    dup ag-addn !  ag-plen @ + AG-PMAX > if
        s" agent: prompt buffer full" fail then
    ag-prompt ag-plen @ + ag-addn @ cmove
    ag-addn @ ag-plen +! ;

: ag-pc ( c -- )
    ag-plen @ AG-PMAX < 0= if s" agent: prompt buffer full" fail then
    ag-prompt ag-plen @ + c!  1 ag-plen +! ;
: ag-pcr ( -- )  13 ag-pc 10 ag-pc ;

variable ag-tsrc
: ag-task! ( ca u -- )
    dup AG-TMAX 1- > if s" agent: task too long" fail then
    ag-tasklen !  ag-tsrc !
    ag-tsrc @ ag-task ag-tasklen @ cmove
    0 ag-task ag-tasklen @ + c! ;

\ Advice sits beside the raw diagnostics: a register dump tells the model where
\ the engine stopped but not what to change, so a crash is classified into plain
\ guidance the way a timeout already is. Cleared by every ag-error! so advice can
\ never leak from an earlier round into an unrelated failure.
1024 constant AG-ADVMAX
create ag-advice AG-ADVMAX allot   variable ag-advlen
variable ag-advsrc
: ag-advice! ( ca u -- )
    AG-ADVMAX min ag-advlen !  ag-advsrc !
    ag-advsrc @ ag-advice ag-advlen @ cmove ;

variable ag-esrc  variable ag-esrcn
: ag-err+ ( ca u -- )                  \ append to ag-error; caller bounds the size
    dup >r  ag-error ag-errlen @ +  swap cmove  r> ag-errlen +! ;

: ag-error! ( ca u -- )
    ag-esrcn !  ag-esrc !  0 ag-errlen !  0 ag-advlen !
    ag-esrcn @ AG-EMAX > 0= if         \ this kernel has no <= or >=
        ag-esrc @ ag-esrcn @ ag-err+ exit
    then
    ag-esrc @ AG-EHEAD ag-err+
    s"  [... middle of sandbox output omitted ...] " ag-err+
    ag-esrc @ ag-esrcn @ + AG-ETAIL -  AG-ETAIL ag-err+ ;

variable ag-name-count
: ag-live-dictionary+ ( -- )
    0 ag-name-count !  latest @
    begin dup while
        dup cell+ dup 1+ c@ >r  2 + r@ ag-p+  r> drop
        32 ag-pc  1 ag-name-count +!
        ag-name-count @ 12 mod 0= if ag-pcr then
        @
    repeat drop ag-pcr ;

: ag-build-prompt ( -- )
    0 ag-plen !
    s" You generate source for MASM Forth64, which uses 64-bit cells and addresses. Return exactly one Markdown code block tagged forth and no prose." ag-p+ ag-pcr
    ag-supplied-tests @ if
        s" Return only the requested definitions. The caller supplies independent tests; do not define agent-selftest." ag-p+ ag-pcr
    else
    s" The block MUST contain TWO things: (1) the colon definition(s) the task names, and (2) LAST, a ': agent-selftest ( -- )' word that proves them with assert= / assert-true. A block missing agent-selftest is REJECTED no matter how correct the rest is -- always append it." ag-p+ ag-pcr
    then
    s" Put definitions only in the block; do not execute code at top level." ag-p+ ag-pcr
    s" Use only words in the live dictionary below. Dictionary lookup is case-insensitive." ag-p+ ag-pcr
    s" Colon definitions may use IF/ELSE/THEN and loops; interpreted control flow is invalid." ag-p+ ag-pcr
    s" Stack comments use ( ... ). Strings are transient (ca u) pairs. There is no string concatenation word." ag-p+ ag-pcr
    s" Never use BYE, SYSTEM, OPEN, CLOSE, INCLUDED, DLL-OPEN, DLL-SYM, CALLPROC, or agent/ag- words." ag-p+ ag-pcr
    s" Keep data and float stack depths matched at every source line. Prefer small, testable definitions." ag-p+ ag-pcr
    s" Stack-comment names such as ( a1 u1 -- ) are documentation ONLY; you cannot reference a1 or u1 by name. Reach values with dup swap over rot nip drop and their 2- variants only." ag-p+ ag-pcr
    s" This Forth has pick, roll, char, and [char]. CHAR parses the next name at interpretation time; [CHAR] compiles a character literal inside a definition. Prefer simple stack words when they suffice." ag-p+ ag-pcr
    s" It DOES have ?do. Prefer 'limit start ?do ... loop' for any count that might be zero: ?do runs the body zero times when limit equals start, so you need no dup 0> guard. Plain do does NOT skip an empty range -- it wraps for a very long time -- so use ?do unless you know the count is positive." ag-p+ ag-pcr
    s" It DOES have: <= >= 0<> 0<= 0>= u> within 2* true false bounds 3dup 2nip 2tuck */ */mod char+ chars cell- move blank c@+ -trailing on off, plus the usual dup swap over rot -rot nip tuck ?dup 2dup 2drop 2swap 2over + - * / mod /mod abs min max negate invert and or xor lshift rshift @ ! c@ c! +! cmove fill erase count cells here depth ." ag-p+ ag-pcr
    \ KEPT after an A/B (2026-07-21, benchmark/heldout/RESULTS-2026-07-21.md).
    \ Crash diagnostics showed the model absorbing the 'i c@' half without the
    \ bounds half (sum-buf: '0 swap ?do i c@ + loop', where i is a count, not an
    \ address) and applying bounds to the wrong pair with a third input present
    \ (count-char: '2dup bounds ?do' on ( u c ) instead of ( ca u )), so this line
    \ looked net-negative. Removing it did NOT help: 19/28 vs 20/28, with crashes
    \ 51->40 but self-test failures 18->34 and sb-grow gone flaky. The advice moves
    \ failures between buckets rather than removing them, so it stays.
    \ An "pick one idiom, do not mix them" variant of this line was tried and
    \ reverted 2026-07-21: it raised probe crashes from 18 to 46 with no solves.
    s" To walk the u bytes at ca, prefer 'bounds do i c@ ... loop' -- bounds ( ca u -- limit start ) makes the DO index the byte ADDRESS, so you never carry ca on the stack. Apply bounds to the ADDRESS and LENGTH pair only; if the word takes a third input, store that in a variable before the loop. Still guard u=0 first, because an empty DO wraps for a very long time." ag-p+ ag-pcr
    s" Make a buffer with 'create NAME n allot' and a counter with 'variable NAME'; store with ! or c! at an address, fetch with @ or c@, grow a counter with +!, and copy bytes with cmove." ag-p+ ag-pcr
    s" A string literal is the word s immediately followed by a double-quote, the text, then a closing double-quote. For example the two-character string is written  s" ag-p+ 34 ag-pc s"  AB" ag-p+ 34 ag-pc s"  . Never use a bare C-style double-quoted string as a value." ag-p+ ag-pcr
    s" To push a single character use its ASCII code as a plain number, for example 65 for A, 66 for B, 10 for newline. There is NO 'A' character-literal syntax -- writing 'A' is an undefined word and fails." ag-p+ ag-pcr
    s" Every word you call must already exist in the dictionary below or be defined earlier in your own block. Do not invent words." ag-p+ ag-pcr
    s" NEVER redefine a word that is already in the live dictionary. When the task says a buffer, variable, or helper word already exists, use that exact existing word; do not CREATE, VARIABLE, or colon-define it again. Shadowing an existing word makes older helpers access different storage and fails validation." ag-p+ ag-pcr
    s" A string literal leaves address and length: s followed by a double quote, AB, and a closing double quote leaves ( ca 2 ); do not push 2 again." ag-p+ ag-pcr
    s" Store order is ( value address -- ) for both ! and c!." ag-p+ ag-pcr
    ag-supplied-tests @ 0= if
        s" Define agent-selftest last. Call the requested word with concrete inputs and check its results using assert= or assert-true." ag-p+ ag-pcr
    then
    s" You may call any word in the live dictionary below, including previously learned skills." ag-p+ ag-pcr
    \ Do NOT add real accepted answers as few-shot examples here. Measured
    \ 2026-07-21: two verified trained-curriculum examples (sb-ch, sb-times)
    \ dropped the held-out score from 10/14 to 9/14 twice, and regressed
    \ zero-fill from 100% by teaching surface form over stack semantics. See
    \ benchmark/heldout/RESULTS-2026-07-21.md.
    ag-pcr s" USER TASK:" ag-p+ ag-pcr
    ag-task ag-tasklen @ ag-p+ ag-pcr
    ag-errlen @ if
        ag-pcr s" Previous sandbox diagnostics:" ag-p+ ag-pcr
        ag-error ag-errlen @ ag-p+ ag-pcr
        ag-advlen @ if
            s" What that means and how to fix it:" ag-p+ ag-pcr
            ag-advice ag-advlen @ ag-p+ ag-pcr
        then
        s" Revise the code to eliminate every diagnostic." ag-p+ ag-pcr
    then
    ag-pcr s" LIVE DICTIONARY WORDS (read from LATEST now):" ag-p+ ag-pcr
    ag-live-dictionary+ ;

\ --- response extraction + validator output classification -------------------

variable ag-sh  variable ag-shn  variable ag-sn  variable ag-snn
: ag-find ( hay-ca hay-u needle-ca needle-u -- offset|-1 )
    ag-snn !  ag-sn !  ag-shn !  ag-sh !
    ag-snn @ 0= if 0 exit then
    ag-shn @ ag-snn @ < if -1 exit then
    ag-shn @ ag-snn @ - 1+ 0 do
        ag-sh @ i + ag-snn @ ag-sn @ ag-snn @ s= if
            i unloop exit then
    loop -1 ;

: ag-contains? ( hay-ca hay-u needle-ca needle-u -- f )
    ag-find 0< 0= ;

\ Reject outbound API vocabulary even if the host accidentally loaded it.
\ This is a conservative text check: case-insensitive and before validation.
variable ag-netlen
: ag-network-word? ( ca u -- flag )
    dup AG-IOMAX > if 2drop -1 exit then
    dup ag-netlen ! ag-candidate swap cmove
    ag-netlen @ 0 ?do ag-candidate i + dup c@ (ascii-upper) swap c! loop
    ag-candidate ag-netlen @ s" HTTP-" ag-contains?
    ag-candidate ag-netlen @ s" API-" ag-contains? or
    ag-candidate ag-netlen @ s" SECRET-" ag-contains? or
    ag-candidate ag-netlen @ s" OPENAI-" ag-contains? or
    ag-candidate ag-netlen @ s" KLING-" ag-contains? or
    ag-candidate ag-netlen @ s" YOUTUBE-" ag-contains? or
    ag-candidate ag-netlen @ s" DRIVE-" ag-contains? or ;

: ag-ws? ( c -- f )
    dup 32 =  over 13 = or  over 10 = or  swap 9 = or ;

variable ag-trima  variable ag-trimn
: ag-trim ( ca u -- ca' u' )
    ag-trimn !  ag-trima !
    begin
        ag-trimn @ 0> if ag-trima @ c@ ag-ws? else 0 then
    while
        1 ag-trima +!  -1 ag-trimn +!
    repeat
    begin
        ag-trimn @ 0> if
            ag-trima @ ag-trimn @ + 1- c@ ag-ws?
        else 0 then
    while
        -1 ag-trimn +!
    repeat
    ag-trima @ ag-trimn @ ;

\ Scan source tokens for defining words which shadow the live dictionary.
variable ag-lex-a variable ag-lex-u variable ag-lex-i variable ag-lex-start
: ag-token-is? { a n b m -- flag }
    n m <> if 0 exit then
    n 0 ?do a i + c@ (ascii-upper) b i + c@ <> if 0 unloop exit then loop -1 ;
: ag-lex-token ( -- ca u )
    begin ag-lex-i @ ag-lex-u @ < if
        ag-lex-a @ ag-lex-i @ + c@ ag-ws? else 0 then
    while 1 ag-lex-i +! repeat
    ag-lex-i @ ag-lex-u @ >= if 0 0 exit then
    ag-lex-i @ ag-lex-start !
    begin ag-lex-i @ ag-lex-u @ < if
        ag-lex-a @ ag-lex-i @ + c@ ag-ws? 0= else 0 then
    while 1 ag-lex-i +! repeat
    ag-lex-a @ ag-lex-start @ + ag-lex-i @ ag-lex-start @ - ;
: ag-lex-skip ( delimiter -- )
    begin ag-lex-i @ ag-lex-u @ < while
        ag-lex-a @ ag-lex-i @ + c@ 1 ag-lex-i +!
        over = if drop exit then
    repeat drop ;
: ag-lex-skip-string ( -- )
    begin ag-lex-i @ ag-lex-u @ < while
        ag-lex-a @ ag-lex-i @ + c@ 1 ag-lex-i +!
        dup 92 = if drop ag-lex-i @ ag-lex-u @ < if 1 ag-lex-i +! then
        else 34 = if exit then then
    repeat ;
: ag-definer? { a n -- flag }
    a n s" :" ag-token-is? a n s" CREATE" ag-token-is? or
    a n s" VARIABLE" ag-token-is? or a n s" 2VARIABLE" ag-token-is? or
    a n s" FVARIABLE" ag-token-is? or a n s" CONSTANT" ag-token-is? or
    a n s" 2CONSTANT" ag-token-is? or a n s" VALUE" ag-token-is? or
    a n s" DEFER" ag-token-is? or a n s" BUFFER:" ag-token-is? or ;
: ag-string-token? { a n -- flag }
    n 2 = if a c@ (ascii-upper) dup 83 = swap 46 = or
        a 1+ c@ 34 = and exit then
    n 3 = if a c@ (ascii-upper) 83 = a 1+ c@ 92 = and
        a 2 + c@ 34 = and exit then 0 ;
: ag-shadowed-word? ( ca u -- name-ca name-u flag )
    ag-lex-u ! ag-lex-a ! 0 ag-lex-i !
    begin ag-lex-token dup while
        dup 1 = if over c@ 92 = if 2drop 10 ag-lex-skip
        else over c@ 40 = if 2drop 41 ag-lex-skip
        else 2dup ag-definer? if
            2drop ag-lex-token dup if
                2dup s" AGENT-SELFTEST" ag-token-is? if 2drop
                else 2dup (find) if drop -1 exit else 2drop 2drop then then
            else 2drop then
        else 2drop then then then
        else 2dup ag-string-token? if 2drop ag-lex-skip-string
        else 2dup ag-definer? if
            2drop ag-lex-token dup if
                2dup s" AGENT-SELFTEST" ag-token-is? if 2drop
                else 2dup (find) if drop -1 exit else 2drop 2drop then then
            else 2drop then
        else 2drop then then then
    repeat 2drop 0 0 0 ;

: ag-after-line ( offset -- offset' )
    begin dup ag-iolen @ < while
        ag-io over + c@ 10 = if 1+ exit then
        1+
    repeat ;

variable ag-code-start  variable ag-code-end

: ag-fence-at? ( offset -- f )
    dup 2 + ag-iolen @ < 0= if drop 0 exit then
    ag-io +
    dup c@ 96 =
    over 1+ c@ 96 = and
    swap 2 + c@ 96 = and ;

: ag-rfence ( before -- offset|-1 )
    ag-iolen @ min
    begin dup 0> while
        1- dup ag-fence-at? if exit then
    repeat drop -1 ;

: ag-extract ( -- code-ca code-u )
    \ llama-cli chat transcripts may echo a prompt containing code fences.
    \ Select the last complete fenced block, which is the model response.
    ag-iolen @ ag-rfence
    dup 0< if drop ag-io ag-iolen @ ag-trim exit then
    dup ag-code-end !
    ag-rfence
    dup 0< if
        drop ag-code-end @ 3 + ag-after-line dup ag-code-start ! drop
        ag-io ag-code-start @ + ag-iolen @ ag-code-start @ - ag-trim exit
    then
    3 + ag-after-line dup ag-code-start ! drop
    ag-io ag-code-start @ + ag-code-end @ ag-code-start @ - ag-trim ;

: ag-io-has? ( ca u -- f )
    ag-io ag-iolen @ 2swap ag-contains? ;

: ag-check-clean? ( -- f )
    s" AGENT-CANDIDATE-OK" ag-io-has? 0= if 0 exit then
    s" ERROR:"            ag-io-has? if 0 exit then
    s" ? "                ag-io-has? if 0 exit then
    s" ASSERTION FAILED"  ag-io-has? if 0 exit then
    s" STACK UNDERFLOW"   ag-io-has? if 0 exit then
    s" STACK LEAK"        ag-io-has? if 0 exit then
    s" CANNOT OPEN"       ag-io-has? if 0 exit then
    s" COMPILE-ONLY"      ag-io-has? if 0 exit then
    s" INCLUDE NESTING"   ag-io-has? if 0 exit then
    s" BAD ADDRESS (" ag-io-has? if 0 exit then
    s" RETURN STACK" ag-io-has? if 0 exit then
    s" CONTROL STRUCTURE MISMATCH" ag-io-has? if 0 exit then
    -1 ;

: ag-empty-file ( path-ca path-u -- )
    ag-io 0 2swap ag-write-file drop ;

: ag-read-reply ( -- f )
    ag-reply-path$ ag-io AG-IOMAX ag-read-file
    dup 0< if drop 0 ag-iolen ! 0 exit then
    dup ag-iolen ! 0> ;

: ag-read-check ( -- f )
    ag-check-path$ ag-io AG-IOMAX ag-read-file
    dup 0< if drop 0 ag-iolen ! 0 exit then
    dup ag-iolen ! 0> ;

: ag-read-stderr ( -- f )
    ag-stderr-path$ ag-io AG-IOMAX ag-read-file
    dup 0< if drop 0 ag-iolen ! 0 exit then
    dup ag-iolen ! 0> ;

variable agent-max-rounds  8 agent-max-rounds !
variable agent-round       0 agent-round !
variable agent-status  10 agent-status !
variable agent-success     0 agent-success !
variable agent-side-exit   variable agent-side-ok
variable agent-sand-exit   variable agent-sand-ok

: ag-sidecar-failed ( -- status )
    ag-read-stderr 0= if
        s" sidecar failed without diagnostics" ag-error!
    else ag-io ag-iolen @ ag-error! then
    cr ." Agent sidecar failed (exit " agent-side-exit @ . ." )." cr
    ag-error ag-errlen @ type cr
    -1 ;

: ag-say-retry ( -- )   \ make an otherwise-silent rejection visible
    cr ." Round rejected: " ag-error ag-errlen @ type cr ;
: ag-say-fatal ( -- )   \ make otherwise-silent fatal bailouts visible
    cr ." FATAL: " ag-error ag-errlen @ type cr ;

\ Turn a validator crash into something the model can act on. The raw register
\ dump stays in the diagnostics; this adds the "so change this" half. Matched
\ against the engine's own message text (prims.asm / dict.asm).
: ag-crash-advice! ( -- )
    0 ag-advlen !
    ag-io ag-iolen @ s" BAD ADDRESS (" ag-contains?
    ag-io ag-iolen @ s" BAD FETCH ADDRESS" ag-contains? or
    ag-io ag-iolen @ s" BAD STORE ADDRESS" ag-contains? or if
        s" Your code crashed the validator by using a value that is not a valid address. Read and write only inside a buffer you made with create/allot or variable: take that buffer's address and add an offset that stays within the bytes you reserved. A loop index, a string length, or the contents of an uninitialised variable is NOT an address, and reading one byte past the end of a buffer is enough to crash." ag-advice! exit then
    ag-io ag-iolen @ s" DATA STACK UNDERFLOW" ag-contains? if
        s" Your code took more values off the data stack than were on it. Check that every word you call consumes exactly what its stack comment says, that you are not dropping the same value twice, and that both branches of an IF/ELSE leave the same number of values behind." ag-advice! exit then
    ag-io ag-iolen @ s" CONTROL STRUCTURE MISMATCH" ag-contains? if
        s" Check that IF/ELSE/THEN and DO/LOOP are correctly nested and paired inside the same definition." ag-advice! exit then
    ag-io ag-iolen @ s" RETURN STACK" ag-contains? if
        s" Your code left the return stack mismatched. Every >r needs a matching r> inside the same word. Inside a DO loop the loop index already lives on the return stack, so do not keep your own value there across the loop -- store it in a variable instead." ag-advice! exit then
    s" Review the validator diagnostics, correct the candidate and its self-test, and return the complete revised code." ag-advice! ;

: ag-one-round ( -- status )       \ 1=validated, 0=retry, -1=fatal
    ag-build-prompt
    ag-prompt ag-plen @ ag-prompt-path$ ag-write-file 0= if
        14 agent-status ! s" could not write agent_prompt.txt" ag-error! -1 exit then
    ag-reply-path$ ag-empty-file
    ag-stderr-path$ ag-empty-file
    3 0 do
        ag-run-sidecar agent-side-ok ! agent-side-exit !
        ag-timed-out @ if 13 agent-status ! leave then
        agent-side-ok @ 0= if 11 agent-status ! leave then
        agent-side-exit @ dup 3 = swap 4 = or 0= if leave then
        agent-ffi 250 1 ag-fn-sleep @ callproc drop
    loop
    ag-timed-out @ if -1 exit then
    agent-side-ok @ 0= if
        s" could not start the configured sidecar command" ag-error!
        cr ag-error ag-errlen @ type cr -1 exit then
    agent-side-exit @ 0= 0= if
        agent-side-exit @ 2 = if 11 else 12 then agent-status !
        ag-sidecar-failed exit then
    ag-read-reply 0= if
        12 agent-status ! s" sidecar produced no agent_reply.txt content" ag-error! ag-say-fatal -1 exit then
    ag-extract
    dup 0= if 2drop
        s" response contained no Forth code" ag-error! ag-say-retry 0 exit then
    2dup ag-network-word? if 2drop
        s" Candidate contains a forbidden network or API word." ag-error! ag-say-retry 0 exit then
    2dup ag-shadowed-word? if
        s" Do not redefine live word: " ag-error! ag-err+
        2drop ag-say-retry 0 exit then 2drop
    ag-supplied-tests @ if
        dup ag-testslen @ + 64 + AG-IOMAX > if 2drop
            14 agent-status ! s" candidate and supplied tests exceed buffer" ag-error! -1 exit then
        dup ag-candidate-len ! ag-candidate swap cmove
        10 ag-candidate ag-candidate-len @ + c! 1 ag-candidate-len +!
        s" : agent-selftest" ag-candidate ag-candidate-len @ + swap cmove
        16 ag-candidate-len +!
        10 ag-candidate ag-candidate-len @ + c! 1 ag-candidate-len +!
        ag-tests ag-candidate ag-candidate-len @ + ag-testslen @ cmove
        ag-testslen @ ag-candidate-len +!
        10 ag-candidate ag-candidate-len @ + c! 1 ag-candidate-len +!
        59 ag-candidate ag-candidate-len @ + c! 1 ag-candidate-len +!
        10 ag-candidate ag-candidate-len @ + c! 1 ag-candidate-len +!
        ag-candidate ag-candidate-len @
    else
        2dup s" agent-selftest" ag-contains? 0= if 2drop
            s" Define a word named agent-selftest with assert-true/assert= checks that prove the requested word." ag-error! ag-say-retry 0 exit then
    then
    ag-cand-path$ ag-write-file 0= if
        14 agent-status ! s" could not write agent_candidate.f" ag-error! ag-say-fatal -1 exit then
    ag-check-path$ ag-empty-file
    ag-run-sandbox agent-sand-ok ! agent-sand-exit !
    ag-timed-out @ if
        s" Your code was stopped for running too long -- almost certainly an unbounded loop. A plain DO whose limit equals its start does NOT skip; it wraps for a very long time. Use 'limit start ?do ... loop' instead, which runs the body zero times when limit equals start, and make the loop bounds strictly increase." ag-error!
        cr ." Candidate timed out (runaway loop); terminated and retrying." cr 0 exit then
    ag-read-check drop
    agent-sand-ok @ 0= if
        14 agent-status ! s" could not start fresh forth.exe validator" ag-error! ag-say-fatal -1 exit then
    agent-sand-exit @ 26 = if 17 agent-status ! -1 exit then
    agent-sand-exit @ 0= 0= if
        ag-iolen @ if ag-io ag-iolen @ ag-error!  ag-crash-advice!
        else s" validator process crashed without output" ag-error! then
        \ Echo what the validator said. This path is the largest failure bucket,
        \ and it used to print only the headline -- the engine's own diagnostic
        \ went into the next prompt and nowhere a human or the harness could see
        \ it, so crashes were unclassifiable after the fact.
        cr ." Candidate failed validation; retrying. Diagnostics:" cr
        ag-error ag-errlen @ type cr
        0 exit then
    ag-check-clean? if 1 exit then
    ag-io ag-iolen @ ag-error! ag-crash-advice!
    cr ." Candidate rejected; sandbox diagnostics:" cr
    ag-error ag-errlen @ type cr
    0 ;

\ --- persistent skill library ------------------------------------------------
\ A validated candidate is written to <skills>/<name>.f, dedup-listed in
\ <skills>/manifest.f (learning order = load order), and catalogued. The parent
\ and every future validator load the manifest, so learned skills become live
\ vocabulary and appear in later prompts -- the loop that lets the agent learn.

variable agent-persist   -1 agent-persist !     \ 0 disables writing skills
variable agent-load-accepted -1 agent-load-accepted ! \ 0 leaves candidate staged only

create ag-skills-dir 64 allot   variable ag-skills-len
: ag-skills! ( ca u -- )
    dup 63 > if s" agent: skills dir too long" fail then
    dup ag-skills-len !  ag-skills-dir swap cmove ;
: ag-skills$ ( -- ca u )  ag-skills-dir ag-skills-len @ ;
s" skills" ag-skills!

create ag-name-buf 64 allot   variable ag-name-len
: ag-name! ( ca u -- )
    dup 63 > if s" agent: skill name too long" fail then
    dup ag-name-len !  ag-name-buf swap cmove ;
: ag-name$ ( -- ca u )  ag-name-buf ag-name-len @ ;

create ag-skpath 300 allot   variable ag-skplen
: ag-skreset ( -- )  0 ag-skplen ! ;
: ag-sk+ ( ca u -- )
    dup ag-skplen @ + 299 > if s" agent: skill path too long" fail then
    dup >r  ag-skpath ag-skplen @ + swap cmove  r> ag-skplen +! ;
: ag-skpath$ ( -- ca u )  ag-skpath ag-skplen @ ;
: ag-skfile ( -- )        \ build "<dir>\<name>.f" into ag-skpath (ag-name set)
    ag-skreset ag-skills$ ag-sk+ s" \" ag-sk+ ag-name$ ag-sk+ s" .f" ag-sk+ ;
: ag-manifestpath ( -- )  ag-skreset ag-skills$ ag-sk+ s" \manifest.f" ag-sk+ ;
: ag-catalogpath  ( -- )  ag-skreset ag-skills$ ag-sk+ s" \catalog.txt" ag-sk+ ;

: ag-file-exists? ( path-ca path-u -- f )  ag-io AG-IOMAX ag-read-file 0< 0= ;

: ag-io+ ( ca u -- )
    dup ag-iolen @ + AG-IOMAX > if s" agent: io buffer full" fail then
    dup >r  ag-io ag-iolen @ + swap cmove  r> ag-iolen +! ;
: ag-io-crlf ( -- )
    ag-iolen @ 2 + AG-IOMAX > if s" agent: io buffer full" fail then
    13 ag-io ag-iolen @ + c! 1 ag-iolen +!
    10 ag-io ag-iolen @ + c! 1 ag-iolen +! ;

\ derive a skill name from the candidate's first colon definition -------------
variable ag-scan-a  variable ag-scan-u  variable ag-scan-i
: ag-defcolon? ( -- f )                 \ ": " definition colon at ag-scan-i?
    ag-scan-a @ ag-scan-i @ + c@ 58 = 0= if 0 exit then
    ag-scan-i @ 1+ ag-scan-u @ < 0= if 0 exit then
    ag-scan-a @ ag-scan-i @ + 1+ c@ ag-ws? 0= if 0 exit then
    ag-scan-i @ 0= if -1 exit then
    ag-scan-a @ ag-scan-i @ + 1- c@ ag-ws? ;
: ag-skill-name ( code-ca code-u -- name-ca name-u )
    ag-scan-u !  ag-scan-a !  0 ag-scan-i !
    begin ag-scan-i @ ag-scan-u @ < ag-defcolon? 0= and while
        1 ag-scan-i +! repeat
    ag-scan-i @ ag-scan-u @ < 0= if 0 0 exit then
    1 ag-scan-i +!
    begin ag-scan-i @ ag-scan-u @ <
          ag-scan-a @ ag-scan-i @ + c@ ag-ws? and while
        1 ag-scan-i +! repeat
    ag-scan-a @ ag-scan-i @ +
    begin ag-scan-i @ ag-scan-u @ <
          ag-scan-a @ ag-scan-i @ + c@ ag-ws? 0= and while
        1 ag-scan-i +! repeat
    ag-scan-a @ ag-scan-i @ +  over - ;

: ag-strip-selftest ( -- )   \ drop the trailing agent-selftest def before persisting
    \ The reward test is per-candidate scaffolding, not a reusable skill: persist
    \ only the words above ": agent-selftest" so the manifest doesn't redefine it
    \ once per skill as the library grows. Not found (unusual spacing) => keep all.
    ag-io ag-iolen @ s" : agent-selftest" ag-find
    dup 0< if drop exit then  ag-iolen ! ;
: ag-write-skill ( -- )   \ ag-io[0..ag-iolen) holds the code; ag-name set
    ag-strip-selftest
    ag-skfile  ag-io ag-iolen @ ag-skpath$ ag-write-file 0= if
        15 agent-status ! s" could not persist skill" fail then ;
: ag-manifest+ ( -- )     \ dedup-append an include line; ag-name set
    ag-manifestpath
    ag-skpath$ ag-io AG-IOMAX ag-read-file  dup 0< if drop 0 then ag-iolen !
    ag-skfile
    ag-io ag-iolen @ ag-skpath$ ag-contains? if exit then
    s" include " ag-io+  ag-skpath$ ag-io+  ag-io-crlf
    ag-manifestpath  ag-io ag-iolen @ ag-skpath$ ag-write-file 0= if
        15 agent-status ! s" could not persist manifest" fail then ;
: ag-catalog+ ( -- )
    ag-catalogpath
    ag-skpath$ ag-io AG-IOMAX ag-read-file  dup 0< if drop 0 then ag-iolen !
    ag-name$ ag-io+
    s"  | rounds " ag-io+  agent-round @ 0 <# #s #> ag-io+
    s"  | " ag-io+  ag-task ag-tasklen @ ag-io+  ag-io-crlf
    ag-catalogpath  ag-io ag-iolen @ ag-skpath$ ag-write-file 0= if
        15 agent-status ! s" could not persist catalog" fail then ;
: ag-remember ( name-ca name-u -- )     \ ag-io holds the validated code
    ag-name!  ag-write-skill  ag-manifest+  ag-catalog+ ;
: ag-remember-candidate ( -- persisted? )
    ag-cand-path$ ag-io AG-IOMAX ag-read-file
    dup 0< if drop 15 agent-status ! 0 exit then ag-iolen !
    ag-io ag-iolen @ ag-skill-name
    dup 0= if 2drop 15 agent-status ! 0 exit then
    ag-remember -1 ;

: ag-ensure-skills ( -- )
    ag-skills$ ag-mkdir
    ag-skreset ag-skills$ ag-sk+ s" \tests" ag-sk+ ag-skpath$ ag-mkdir
    ag-manifestpath ag-skpath$ ag-file-exists? 0= if
        0 ag-iolen !                       \ trailing newline: else the first
        s" \ skills manifest -- generated; one include per learned skill" ag-io+
        ag-io-crlf                         \ include would land on the comment line
        ag-manifestpath ag-io ag-iolen @ ag-skpath$ ag-write-file drop
    then ;

\ --- dispatcher sidecar (Phase P8) ---------------------------------------------

create ag-forth-name   64 allot   variable ag-forth-name-len   0 ag-forth-name-len !
create ag-forth-eff    128 allot  variable ag-forth-eff-len    0 ag-forth-eff-len !
create ag-disphub      192 allot  variable ag-disphub-len      0 ag-disphub-len !
create ag-dispcmd      AG-CMAX allot variable ag-dispcmd-len  0 ag-dispcmd-len !
create ag-dispchecks   128 allot  variable ag-dispchecks-len   0 ag-dispchecks-len !
create ag-last-lane    64 allot   variable ag-last-lane-len    0 ag-last-lane-len !
create ag-last-model   96 allot   variable ag-last-model-len   0 ag-last-model-len !
create ag-last-status  64 allot   variable ag-last-status-len  0 ag-last-status-len !
variable ag-disp-budget-min  20 ag-disp-budget-min !
variable agent-dispatch-exit 0 agent-dispatch-exit !
variable ag-disp-err         0 ag-disp-err !
variable ag-last-ok          0 ag-last-ok !
variable ag-pkt-seq          0 ag-pkt-seq !

: ag-copy-str { src u dst cap lvar -- }
    u cap > if s" agent: string buffer overflow" fail then
    u 0> if src dst u cmove then
    u lvar ! ;

: agent-forth-name! ( ca u -- )    ag-forth-name 64 ag-forth-name-len ag-copy-str ;
: agent-forth-name$ ( -- ca u )    ag-forth-name ag-forth-name-len @ ;
: agent-forth-effect! ( ca u -- )  ag-forth-eff 128 ag-forth-eff-len ag-copy-str ;
: agent-forth-effect$ ( -- ca u )  ag-forth-eff ag-forth-eff-len @ ;
: agent-dispatch-hub! ( ca u -- )  ag-disphub 192 ag-disphub-len ag-copy-str ;
: agent-dispatch-hub$ ( -- ca u )  ag-disphub ag-disphub-len @ ;
: agent-dispatch-cmd! ( ca u -- )  ag-dispcmd AG-CMAX 1- ag-dispcmd-len ag-copy-str ;
: agent-dispatch-checks! ( ca u -- ) ag-dispchecks 128 ag-dispchecks-len ag-copy-str ;
: agent-dispatch-budget! ( n -- )  1 max ag-disp-budget-min ! ;
: ag-last-status! ( ca u -- )      ag-last-status 64 ag-last-status-len ag-copy-str ;

: agent-last-lane$ ( -- ca u )     ag-last-lane ag-last-lane-len @ ;
: agent-last-model$ ( -- ca u )    ag-last-model ag-last-model-len @ ;
: agent-last-status$ ( -- ca u )   ag-last-status ag-last-status-len @ ;
: agent-last-ok? ( -- f )          ag-last-ok @ ;
: agent-dispatch-error? ( -- f )   ag-disp-err @ ;

: agent-use-dispatch ( -- )        -1 agent-dispatch-mode ! ;

s" ..\manager" agent-dispatch-hub!
s" forth-agent-mock" agent-dispatch-checks!

: ag-p-json-char ( c -- )
    dup 34 = if drop 92 ag-pc 34 ag-pc exit then
    dup 92 = if drop 92 ag-pc 92 ag-pc exit then
    dup 10 = if drop 92 ag-pc 110 ag-pc exit then
    dup 13 = if drop 92 ag-pc 114 ag-pc exit then
    dup 9  = if drop 92 ag-pc 116 ag-pc exit then
    dup 32 < if drop 32 then
    ag-pc ;

: ag-p-json-str+ { a n -- }
    34 ag-pc
    n 0 ?do a i + c@ ag-p-json-char loop
    34 ag-pc ;

: ag-p-json-fspath+ { a n -- }
    34 ag-pc
    n 0 ?do
        a i + c@ dup 92 = if drop 47 ag-pc else ag-p-json-char then
    loop
    34 ag-pc ;

: ag-p-jkey ( ca u -- )  34 ag-pc  ag-p+  34 ag-pc  s" : " ag-p+ ;

variable ag-case-cnt   variable ag-line-pos  variable ag-line-end
: ag-emit-cases ( -- )
    s"   " ag-p+  s" acceptance_cases" ag-p-jkey  s" [" ag-p+
    0 ag-case-cnt !
    ag-supplied-tests @ ag-testslen @ 0> and if
        0 ag-line-pos !
        begin ag-line-pos @ ag-testslen @ < while
            ag-line-pos @ ag-line-end !
            begin
                ag-line-end @ ag-testslen @ < if
                    ag-tests ag-line-end @ + c@ 10 <>
                else 0 then
            while
                1 ag-line-end +!
            repeat
            ag-tests ag-line-pos @ +  ag-line-end @ ag-line-pos @ -  ag-trim
            dup 0> if
                ag-case-cnt @ 0> if s" , " ag-p+ then
                ag-p-json-str+
                1 ag-case-cnt +!
            else 2drop then
            ag-line-end @ 1+ ag-line-pos !
        repeat
    then
    ag-case-cnt @ 0= if s" 1 assert-true" ag-p-json-str+ then
    s" ]," ag-p+  ag-pcr ;

: ag-p-sanid+ { a n -- }
    n 0 ?do
        a i + c@
        dup 92 = over 47 = or over 58 = or over 32 = or if drop 45 then
        ag-p-json-char
    loop ;

: ag-write-dispatch-files ( -- f )
    0 ag-iolen !
    ag-task ag-tasklen @ ag-io+
    ag-supplied-tests @ ag-testslen @ 0> and if
        ag-io-crlf  s" Acceptance cases:" ag-io+  ag-io-crlf
        ag-tests ag-testslen @ ag-io+
    then
    ag-io ag-iolen @ ag-brief-path$ ag-write-file 0= if
        s" could not write dispatch_brief.md" ag-error! 0 exit then

    1 ag-pkt-seq +!
    0 ag-plen !
    s" {" ag-p+  ag-pcr
    s"   " ag-p+ s" schema" ag-p-jkey s" packet.v1" ag-p-json-str+ s" ," ag-p+ ag-pcr
    s"   " ag-p+ s" id" ag-p-jkey
    34 ag-pc s" forth64-" ag-p+
    agent-job-dir$ dup 0> if ag-p-sanid+ else 2drop s" root" ag-p+ then
    s" -" ag-p+ ag-pkt-seq @ 0 <# #s #> ag-p+ 34 ag-pc s" ," ag-p+ ag-pcr
    s"   " ag-p+ s" shape" ag-p-jkey s" 19," ag-p+ ag-pcr
    s"   " ag-p+ s" mode" ag-p-jkey s" forth_define" ag-p-json-str+ s" ," ag-p+ ag-pcr
    s"   " ag-p+ s" title" ag-p-jkey ag-task ag-tasklen @ ag-p-json-str+ s" ," ag-p+ ag-pcr
    ag-forth-name-len @ 0> if
        s"   " ag-p+ s" forth_name" ag-p-jkey agent-forth-name$ ag-p-json-str+ s" ," ag-p+ ag-pcr
    then
    ag-forth-eff-len @ 0> if
        s"   " ag-p+ s" forth_effect" ag-p-jkey agent-forth-effect$ ag-p-json-str+ s" ," ag-p+ ag-pcr
    then
    s"   " ag-p+ s" brief_file" ag-p-jkey
    0 ag-jtmplen !  ag-getcwd$ ag-j+  s" \" ag-j+  ag-brief-path$ ag-j+
    ag-jtmp ag-jtmplen @ ag-p-json-str+ s" ," ag-p+ ag-pcr
    s"   " ag-p+ s" workspace" ag-p-jkey ag-getcwd$ ag-p-json-str+ s" ," ag-p+ ag-pcr
    s"   " ag-p+ s" write_scope" ag-p-jkey s" [" ag-p+ ag-cand-path$ ag-p-json-fspath+ s" ]," ag-p+ ag-pcr
    ag-dispchecks-len @ 0> if
        s"   " ag-p+ s" checks" ag-p-jkey s" [{" ag-p+ s" name" ag-p-jkey
        ag-dispchecks ag-dispchecks-len @ ag-p-json-str+ s" }]," ag-p+ ag-pcr
    then
    ag-emit-cases
    s"   " ag-p+ s" budget" ag-p-jkey s" {" ag-p+
    s" usd" ag-p-jkey s" 1.0, " ag-p+
    s" minutes" ag-p-jkey ag-disp-budget-min @ 0 <# #s #> ag-p+
    s" }," ag-p+ ag-pcr
    s"   " ag-p+ s" origin" ag-p-jkey s" {" ag-p+ s" kind" ag-p-jkey s" forth64" ag-p-json-str+ s" }" ag-p+ ag-pcr
    s" }" ag-p+ ag-pcr
    ag-prompt ag-plen @ ag-pkt-path$ ag-write-file 0= if
        s" could not write dispatch_packet.json" ag-error! 0 exit then
    -1 ;

variable ag-jidx  variable ag-jdepth  variable ag-jesc
variable ag-jks   variable ag-jkl

: ag-jch ( -- c )  ag-io ag-jidx @ + c@ ;
: ag-jskip-ws ( -- )
    begin ag-jidx @ ag-iolen @ < while
        ag-jch ag-ws? 0= if exit then
        1 ag-jidx +!
    repeat ;

: ag-scan-jstr-end ( -- )
    0 ag-jesc !
    begin ag-jidx @ ag-iolen @ < while
        ag-jch
        ag-jesc @ if drop 0 ag-jesc !
        else dup 92 = if drop -1 ag-jesc !
        else 34 = if exit then
        then then
        1 ag-jidx +!
    repeat ;

: ag-key-match? ( a1 u1 a2 u2 -- f )
    rot over <> if 2drop drop 0 exit then
    dup 0= if 2drop drop -1 exit then
    0 ?do
        over i + c@ over i + c@ <> if 2drop 0 unloop exit then
    loop
    2drop -1 ;

: ag-json-find-top { ka ku -- off|-1 }
    0 ag-jidx !  0 ag-jdepth !
    begin ag-jidx @ ag-iolen @ < while
        ag-jch
        dup 123 = if drop 1 ag-jdepth +!
        else dup 125 = if drop -1 ag-jdepth +!
        else dup 91 = if drop 1 ag-jdepth +!
        else dup 93 = if drop -1 ag-jdepth +!
        else 34 = if
            1 ag-jidx +!
            ag-jidx @ ag-jks !
            ag-scan-jstr-end
            ag-jdepth @ 1 = if
                ag-jidx @ ag-jks @ - ag-jkl !
                ag-io ag-jks @ + ag-jkl @ ka ku ag-key-match? if
                    1 ag-jidx +!
                    ag-jskip-ws
                    ag-jidx @ ag-iolen @ < if
                        ag-jch 58 = if
                            1 ag-jidx +!
                            ag-jskip-ws
                            ag-jidx @ exit
                        then
                    then
                    -1 ag-jidx +!
                then
            then
        then then then then then
        1 ag-jidx +!
    repeat
    -1 ;

: ag-json-top-bool ( ka ku -- f )
    ag-json-find-top dup 0< if drop 0 exit then
    ag-io + c@ 116 = ;

: ag-hex-val ( c -- n )
    dup 48 >= over 57 <= and if 48 - exit then
    dup 65 >= over 70 <= and if 55 - exit then
    dup 97 >= over 102 <= and if 87 - exit then
    drop 0 ;

variable ag-jdst  variable ag-jcap  variable ag-jout
: ag-jput ( c -- )
    ag-jout @ ag-jcap @ < if
        ag-jdst @ ag-jout @ + c!
        1 ag-jout +!
    else drop then ;

: ag-json-top-str { ka ku dst cap -- u }
    ka ku ag-json-find-top dup 0< if drop 0 exit then
    dup ag-io + c@ 34 <> if drop 0 exit then
    1+ ag-jidx !  dst ag-jdst !  cap ag-jcap !  0 ag-jout !
    begin ag-jidx @ ag-iolen @ < while
        ag-jch
        dup 34 = if drop ag-jout @ exit then
        dup 92 = if
            drop 1 ag-jidx +!
            ag-jidx @ ag-iolen @ < 0= if ag-jout @ exit then
            ag-jch
            dup 110 = if drop 10 ag-jput
            else dup 114 = if drop 13 ag-jput
            else dup 116 = if drop 9 ag-jput
            else dup 117 = if
                drop
                ag-jidx @ 4 + ag-iolen @ < if
                    ag-io ag-jidx @ + 1+ c@ ag-hex-val 12 lshift
                    ag-io ag-jidx @ + 2 + c@ ag-hex-val 8 lshift or
                    ag-io ag-jidx @ + 3 + c@ ag-hex-val 4 lshift or
                    ag-io ag-jidx @ + 4 + c@ ag-hex-val or
                    dup 127 > if drop 63 then ag-jput
                    4 ag-jidx +!
                then
            else ag-jput then then then then
        else ag-jput then
        1 ag-jidx +!
    repeat
    ag-jout @ ;

: ag-dispatch-recursion? ( -- f )
    s" WORKER_HUB_JOB" ag-env?  s" DISPATCH_PACKET" ag-env?  or ;

: ag-run-dispatch ( -- f )
    0 agent-success !  0 ag-last-ok !  0 agent-dispatch-exit !  0 ag-disp-err !
    0 ag-last-lane-len !  0 ag-last-model-len !  0 ag-last-status-len !
    1 agent-round !
    ag-dispatch-recursion? if
        3 agent-dispatch-exit !  -1 ag-disp-err !  19 agent-status !
        s" recursion_guard" ag-last-status!
        s" Dispatch refused: WORKER_HUB_JOB or DISPATCH_PACKET is set" ag-error!
        ag-say-fatal 0 exit
    then
    ag-write-dispatch-files 0= if
        14 agent-status !  -1 ag-disp-err !  ag-say-fatal 0 exit
    then
    ag-res-path$ ag-empty-file
    ag-stderr-path$ ag-empty-file
    ag-sync-jobenv
    ag-pkt-path$ s" AGENT_DISPATCH_PACKET" ag-setenv
    ag-res-path$ s" AGENT_DISPATCH_RESULT" ag-setenv
    0 ag-plen !
    ag-dispcmd-len @ 0> if
        s" cmd.exe /d /c " ag-p+
        ag-dispcmd ag-dispcmd-len @ ag-p+
        s"  --packet " ag-p+ 34 ag-pc ag-pkt-path$ ag-p+ 34 ag-pc
    else
        s" cmd.exe /d /c py -3.11 -B -c " ag-p+ 34 ag-pc
        s" import sys; sys.path.insert(0, r'" ag-p+
        agent-dispatch-hub$ ag-p+
        s" '); from dispatch.cli import main; sys.exit(main(['submit','--wait','--packet',r'" ag-p+
        ag-pkt-path$ ag-p+
        s" ','--json']))" ag-p+ 34 ag-pc
    then
    s"  >" ag-p+  34 ag-pc ag-res-path$ ag-p+ 34 ag-pc
    s"  2>" ag-p+ 34 ag-pc ag-stderr-path$ ag-p+ 34 ag-pc
    ag-disp-budget-min @ 60000 * 60000 max ag-wait-ms !
    ag-prompt ag-plen @ ag-run-command  agent-side-ok !  agent-dispatch-exit !
    ag-timed-out @ if
        13 agent-status !  -1 ag-disp-err !  s" dispatch timed out" ag-error! 0 exit
    then
    agent-side-ok @ 0= if
        11 agent-status !  -1 ag-disp-err !  s" could not start dispatcher" ag-error! 0 exit
    then
    ag-res-path$ ag-io AG-IOMAX ag-read-file dup 0< if drop 0 then ag-iolen !
    ag-iolen @ 0> if
        s" lane"   ag-last-lane   63 ag-json-top-str ag-last-lane-len !
        s" model"  ag-last-model  95 ag-json-top-str ag-last-model-len !
        s" status" ag-last-status 63 ag-json-top-str ag-last-status-len !
        s" ok"     ag-json-top-bool ag-last-ok !
    then
    agent-dispatch-exit @ dup 4 = swap 5 = or if
        0 ag-disp-err !  0 agent-status !  0 ag-last-ok !  0 agent-success !
        0 ag-candidate-len !
        cr ." Dispatch returned no word (exit " agent-dispatch-exit @ . ." )." cr
        0 exit
    then
    agent-dispatch-exit @ 3 = if
        -1 ag-disp-err !  19 agent-status !  0 ag-last-ok !  0 agent-success !
        s" recursion_guard" ag-last-status!
        cr ." Dispatch refused (exit 3 recursion guard)." cr
        0 exit
    then
    agent-dispatch-exit @ 0=  ag-last-ok @ 0<> and if
        s" word_source" ag-candidate AG-IOMAX ag-json-top-str dup ag-candidate-len !
        dup 0> if
            ag-candidate swap ag-cand-path$ ag-write-file 0= if
                14 agent-status !  -1 ag-disp-err !
                s" could not write staged candidate" ag-error! 0 exit
            then
            0 ag-disp-err !  0 agent-status !  -1 agent-success !
            cr ." Dispatch candidate staged: " ag-cand-path$ type cr
            -1 exit
        then
    then
    -1 ag-disp-err !  12 agent-status !  0 agent-success !
    ag-read-stderr if ag-io ag-iolen @ ag-error! then
    0 ;

: agent-run ( task-ca task-u -- f )
    10 agent-status ! ag-task!  0 ag-errlen !  0 ag-advlen !  0 agent-success !  0 agent-round !
    agent-dispatch-mode @ if ag-run-dispatch exit then
    agent-max-rounds @ 0> 0= if 0 exit then
    agent-max-rounds @ 0 do
        i 1+ agent-round !
        cr ." Agent round " agent-round @ . ." of " agent-max-rounds @ . cr
        ag-one-round
        dup 1 = if drop 1 agent-success ! leave then
        -1 = if leave then
    loop
    agent-success @ if
        agent-persist @ if
            ag-remember-candidate 0= if 0 agent-success ! 0 exit then
            agent-load-accepted @ if
            cr ." Candidate validated; loading persisted skill" cr
            \ agent_candidate.f is the reusable sidecar/sandbox handoff. INCLUDED
            \ keeps its source handle open in this Forth, so loading it here would
            \ make the next rung's overwrite fail with sharing violation 32.
            \ The persisted skill has a unique name and has its selftest stripped.
            ag-skfile ag-skpath$ included
            else cr ." Candidate validated; persisted for review" cr then
        else agent-load-accepted @ if
            cr ." Candidate validated; loading staged candidate" cr
            ag-cand-path$ included
        else
            cr ." Candidate validated; left staged for review" cr
        then
        then
        0 agent-status ! -1
    else 0 then ;

\ Caller tests are Forth source lines for the body of agent-selftest.
: agent-run-with-tests ( task-ca task-u tests-ca tests-u -- f )
    dup 0= over AG-IOMAX 64 - > or if 2drop 2drop 0 exit then
    dup ag-testslen ! ag-tests swap cmove
    -1 ag-supplied-tests !
    agent-run
    0 ag-supplied-tests ! ;

: agent ( task-ca task-u -- )
    agent-run 0= if
        cr ." Agent failed after " agent-round @ . ." round(s)." cr
    then ;

\ Ensure the skills tree exists, load the assertion vocabulary (so learned
\ skills that carry an agent-selftest compile), then load the accumulated
\ library so its words appear in the live dictionary and future prompts.
ag-ensure-skills
s" agent_assert.f" included
: ag-load-manifest ( -- )   \ interpreted IF is invalid; control flow needs a word
    ag-manifestpath ag-skpath$ ag-file-exists? if
        ag-manifestpath ag-skpath$ included
    then ;
ag-load-manifest

cr ." Forth Agent loaded: pass a (ca u) task to AGENT" cr

: ag-exit-run ( -- ) ag-task ag-tasklen @ agent-run drop ;
: agent-exit ( ca u -- )
    dup 0= over AG-TMAX >= or agent-max-rounds @ 0<= or if
        2drop 16 agent-status !
    else
        ag-task! ['] ag-exit-run catch if
            agent-status @ 15 <> if 18 agent-status ! then then
    then
    cr ." AGENT-RESULT code=" agent-status @ .
    ." rounds=" agent-round @ . ." skill=- file=-" cr
    agent-status @ (bye) ;
