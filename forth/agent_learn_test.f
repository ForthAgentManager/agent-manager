\ ============================================================================
\ agent_learn_test.f -- deterministic suite for the self-learning agent
\ (skill-name extraction, persistence, dedup, and prompt-level compounding).
\ Load: forth.exe agent agent_learn_test <nul
\
\ Persistence is isolated into a skills_test\ tree this suite owns and cleans
\ up, so it never touches the real skills\ library. The end-to-end step uses
\ agent_learn_mock.cmd (no real model), so this belongs in run_tests.bat.
\ ============================================================================

cr ." === Forth Agent Learning Suite ===" cr

variable alt-fails  0 alt-fails !
variable alt-count  0 alt-count !
variable alt-mlen
17 constant ALT-EXPECTED
: alt-chk ( f ca u -- )
    1 alt-count +!  type ."  : "
    if ." PASS" else ." FAIL <<<<" 1 alt-fails +! then cr ;

\ --- L1: skill name derived from the first colon definition ------------------
\ ag-name! copies the name out of the transient S" buffer (as ag-remember does),
\ so the following S" used for the expected value cannot alias the result.
s" : learn-double ( n -- n2 ) 2 * ;" ag-skill-name ag-name!
ag-name$ s" learn-double" s=  S" L1.1 skill name from first colon def" alt-chk
s" create b 8 allot  variable v  : sb+ ( ca u -- ) 2drop ;" ag-skill-name ag-name!
ag-name$ s" sb+" s=           S" L1.2 skips create/variable to first colon" alt-chk

\ --- isolate persistence into skills_test and start from a clean manifest ----
s" skills_test" ag-skills!
ag-ensure-skills
ag-manifestpath ag-skpath$ ag-delete-file drop
ag-catalogpath  ag-skpath$ ag-delete-file drop
s" skills_test\learn-double.f" ag-delete-file drop
ag-ensure-skills

ag-manifestpath ag-skpath$ ag-file-exists?
                              S" L2.1 ensure-skills creates a manifest" alt-chk
ag-manifestpath ag-skpath$ ag-io AG-IOMAX ag-read-file ag-io + 1- c@ 10 =
                              S" L2.2 fresh manifest ends in a newline" alt-chk

\ --- L3: end-to-end mock -> validated, persisted, and loaded live ------------
s" cmd.exe /d /c .\agent_learn_mock.cmd" agent-sidecar!
-1 agent-persist !  3 agent-max-rounds !
s" define learn-double" agent-run
                              S" L3.1 mock candidate validates and loads" alt-chk
5 learn-double 10 =
                              S" L3.2 learned word runs in the parent" alt-chk

\ --- L4: the skill file was written with the code ----------------------------
s" skills_test\learn-double.f" ag-io AG-IOMAX ag-read-file 0>
                              S" L4.1 skill file written" alt-chk
s" skills_test\learn-double.f" ag-io AG-IOMAX ag-read-file ag-io swap
    s" learn-double" ag-contains?
                              S" L4.2 skill file holds the code" alt-chk

\ --- L5: manifest lists it, and re-remembering does not duplicate it ---------
ag-manifestpath ag-skpath$ ag-io AG-IOMAX ag-read-file ag-io swap
    s" learn-double.f" ag-contains?
                              S" L5.1 manifest lists the skill" alt-chk
ag-manifestpath ag-skpath$ ag-io AG-IOMAX ag-read-file alt-mlen !
ag-remember-candidate
ag-manifestpath ag-skpath$ ag-io AG-IOMAX ag-read-file alt-mlen @ =
                              S" L5.2 re-remembering does not grow the manifest" alt-chk

\ --- L6: the learning log recorded the skill ---------------------------------
ag-catalogpath ag-skpath$ ag-io AG-IOMAX ag-read-file ag-io swap
    s" learn-double" ag-contains?
                              S" L6.1 catalog records the skill" alt-chk

\ --- L7: compounding -- the learned word appears in the next prompt ----------
s" define learn-quad using learn-double" ag-task!  0 ag-errlen !  ag-build-prompt
ag-prompt ag-plen @ s" learn-double" ag-contains?
                              S" L7.1 learned skill appears in the next prompt" alt-chk
s" x" s" agent_candidate.f" ag-write-file
                              S" L7.2 reusable candidate file is not locked" alt-chk

\ --- L8: rejection diagnostics carry the values the model needs ---------------
\ A failing assertion must name the check and print the offending values, and
\ the classifier must reject that text. Without both, a low-temperature model
\ gets no signal and re-emits the identical wrong candidate every round.
: alt-io! ( ca u -- )  dup ag-iolen !  ag-io swap cmove ;

ag-selftest-reset  3 3 assert=
ag-selftest-fails @ 0= ag-selftest-checks @ 1 = and
                              S" L8.1 passing assert= counts a check, not a fail" alt-chk
cr ." (the next ASSERTION FAILED line is expected -- L8.2 exercises it)" cr
ag-selftest-reset  7 3 assert=
ag-selftest-fails @ 1 = ag-selftest-checks @ 1 = and
                              S" L8.2 failing assert= counts a fail and reports values" alt-chk
ag-selftest-reset

s" AGENT-CANDIDATE-OK ASSERTION FAILED at check 1 (assert=): 1 <> 3" alt-io!
ag-check-clean? 0=
                              S" L8.3 assertion diagnostics are classified as a rejection" alt-chk
s" AGENT-CANDIDATE-OK ERROR: agent-selftest left 1 value(s) on the data stack" alt-io!
ag-check-clean? 0=
                              S" L8.4 dirty-stack diagnostics are classified as a rejection" alt-chk

\ --- cleanup -----------------------------------------------------------------
s" skills_test\learn-double.f" ag-delete-file drop
ag-manifestpath ag-skpath$ ag-delete-file drop
ag-catalogpath  ag-skpath$ ag-delete-file drop
s" agent_prompt.txt"    ag-delete-file drop
s" agent_reply.txt"     ag-delete-file drop
s" agent_stderr.txt"    ag-delete-file drop
s" agent_candidate.f"   ag-delete-file drop
s" agent_check.txt"     ag-delete-file drop

: alt-summary ( -- )
    cr alt-count @ ALT-EXPECTED <> if
        ." *** ONLY " alt-count @ . ." OF " ALT-EXPECTED . ." CHECKS RAN - FAIL <<<<" cr exit then
    alt-fails @ 0= if ." ALL AGENT LEARNING TESTS PASSED"
    else ." *** " alt-fails @ . ." AGENT LEARNING TEST(S) FAILED" then cr ;
alt-summary
