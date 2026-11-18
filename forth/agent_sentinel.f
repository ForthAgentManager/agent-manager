\ agent_sentinel.f -- loaded after agent_candidate.f in the fresh validator.
\ Runs the candidate's self-test and prints exactly one machine-readable
\ verdict line that agent.f's AG-CHECK-CLEAN? classifies.
\
\ (FIND) ( ca u -- xt 1 | xt -1 | ca u 0 ) locates AGENT-SELFTEST without ever
\ triggering the interpreter's unknown-word abort, so a candidate that forgot
\ to define it is reported cleanly rather than crashing the validator.
\
\ Rejections name the specific condition -- failed assertions, a dirty data
\ stack, or a dirty float stack -- and report the counts and leftover values.
\ A single conflated "selftest failed or left a stack mismatched" gave the model no
\ way to tell a wrong result from a stack-effect bug, so retries repeated the
\ same candidate verbatim.

variable ag-sent-depth
variable ag-sent-fdepth

: ag-report-fails ( -- )
    cr ." ERROR: agent-selftest failed " ag-selftest-fails @ .
    ." of " ag-selftest-checks @ . ." assertion check(s)" cr ;

\ .s prints the values without consuming them, so the leftovers stay intact.
: ag-report-stack ( -- )
    cr ." ERROR: agent-selftest left " ag-sent-depth @ .
    ." value(s) on the data stack, expected 0; bottom-to-top: " .s cr ;

: ag-report-fstack ( -- )
    cr ." ERROR: agent-selftest left " ag-sent-fdepth @ .
    ." value(s) on the float stack, expected 0" cr ;

: (agent-sentinel) ( -- )
    s" ag-ctx-errors" (find) if execute @ if
        cr ." ERROR: validator environment failed to load" cr 26 (bye) then
    else 2drop then
    #ERRORS @ if
        cr ." ERROR: candidate or environment load failed" cr
        25 (bye)
    then
    \ depth must be read FIRST: any flag pushed before it inflates the count.
    depth ag-sent-depth !  fdepth ag-sent-fdepth !
    ag-sent-depth @ ag-sent-fdepth @ or if
        cr ." ERROR: candidate left a stack dirty before selftest -- "
        ag-sent-depth @ . ." data value(s), " ag-sent-fdepth @ . ." float value(s)"
        cr 22 (bye)
    then
    ag-selftest-reset
    s" agent-selftest" (find) if          ( xt )
        catch if cr ." ERROR: agent-selftest threw" cr 20 (bye) then
        depth ag-sent-depth !  fdepth ag-sent-fdepth !
        ag-selftest-checks @ 0= if cr ." ERROR: agent-selftest ran no assertions" cr 24 (bye) then
        ag-selftest-fails @ ag-sent-depth @ or ag-sent-fdepth @ or 0= if
            cr ." AGENT-CANDIDATE-OK" cr 0 (bye)
        else
            \ At least one counter is non-zero here, so at least one ERROR: line
            \ is always emitted for agent.f to classify and feed back.
            ag-selftest-fails @ if ag-report-fails  then
            ag-sent-depth @     if ag-report-stack  then
            ag-sent-fdepth @    if ag-report-fstack then
            ag-selftest-fails @ if 20 (bye) then 21 (bye)
        then
    else                                  ( ca u )
        2drop
        cr ." ERROR: candidate did not define agent-selftest" cr 23 (bye)
    then ;
(agent-sentinel)
