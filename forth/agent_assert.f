\ ============================================================================
\ agent_assert.f -- assertion vocabulary shared by the sandbox validator and
\ the parent agent.
\
\ Loaded by agent_context.f (in the fresh validator process, before a candidate)
\ and by agent.f (in the parent, before the accumulated skill library). A
\ generated candidate proves itself by defining ': agent-selftest ( -- )' that
\ calls these words on concrete inputs; the sentinel runs it and requires the
\ fail counter to be zero. No word here executes anything at top level.
\
\ A failing assertion PRINTS the check number and the offending values. That
\ output is captured by agent.f as the sandbox diagnostics and replayed into the
\ next round's prompt, so the model is told what its code actually produced
\ instead of only that something failed. Without it a deterministic model at a
\ low temperature re-emits the identical wrong answer every round.
\ ============================================================================

variable ag-selftest-fails   0 ag-selftest-fails !
variable ag-selftest-checks  0 ag-selftest-checks !

: ag-selftest-reset ( -- )
    0 ag-selftest-fails !  0 ag-selftest-checks ! ;

: ag-count-check ( -- )  1 ag-selftest-checks +! ;
: ag-count-fail  ( -- )  1 ag-selftest-fails +! ;

\ Diagnostics are prefixed so agent.f's classifier sees an explicit failure and
\ the model sees which of its checks broke.
: ag-fail-head ( -- )  cr ." ASSERTION FAILED at check " ag-selftest-checks @ . ;

\ integer assertions ---------------------------------------------------------
: assert-true ( f -- )
    ag-count-check
    0= if
        ag-count-fail
        ag-fail-head ." (assert-true): flag was 0, expected non-zero" cr
    then ;

: assert-false ( f -- )
    ag-count-check
    dup if
        ag-count-fail
        ag-fail-head ." (assert-false): flag was " . ." , expected 0" cr
    else drop then ;

\ Prints left <> right in source order: with the ' result expected assert= '
\ convention used by the tasks, the left value is what the candidate computed
\ and the right value is the literal it expected.
: assert= ( a b -- )
    ag-count-check
    2dup <> if
        ag-count-fail
        ag-fail-head ." (assert=): " swap . ." <> " . cr
    else 2drop then ;

\ float assertion: fails unless |a-b| < eps -----------------------------------
\ f~ consumes all three floats, so the values cannot be reported without float
\ stack juggling; the check number still localizes the failure.
: fassert~ ( -- ) ( F: a b eps -- )
    ag-count-check
    f~ 0= if
        ag-count-fail
        ag-fail-head ." (fassert~): values differ by more than eps" cr
    then ;
