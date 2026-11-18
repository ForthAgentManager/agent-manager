\ ============================================================================
\ agent_real_test.f -- opt-in acceptance test for the installed llama.cpp model
\ Load: forth.exe agent agent_real_test <nul
\ Not part of run_tests.bat: it is nondeterministic and loads a multi-GB model.
\ ============================================================================

cr ." === Real Forth Agent Acceptance ===" cr

: agent-real-required ( f -- )
    0= if s" real model acceptance failed" fail then ;

: agent-real-schedule ( f -- )
    if
        s" agent_real_verify.f" included
    else
        s" real model did not produce a valid candidate" fail
    then ;

variable agent-real-generated
agent-use-llama  3 agent-max-rounds !
s" Define exactly one word named agent-square ( n -- n-squared ). Use DUP and *; do not define or run anything else." agent-run agent-real-generated !
\ INCLUDED switches input files between source lines. By this line the queued
\ candidate has loaded, so it is safe to queue the semantic verifier.
agent-real-generated @ agent-real-schedule
