\ ============================================================================
\ agent_test.f -- deterministic mock-sidecar suite for agent.f (suite [14/15])
\ Load: forth.exe agent agent_test <nul
\ ============================================================================

cr ." === Forth Agent Test Suite ===" cr

variable agt-fails  0 agt-fails !
variable agt-count  0 agt-count !
56 constant AGT-EXPECTED

0 agent-persist !          \ the mock suite must never write into skills\
: agt-chk ( f ca u -- )
    1 agt-count +!  type ."  : "
    if ." PASS" else ." FAIL <<<<" 1 agt-fails +! then cr ;

: agent-live-probe ( -- n ) 123 ;
: agt-write-sample ( -- f )
    s" roundtrip" s" agent_io_test.tmp" ag-write-file ;
: agt-write-dirty ( -- f )
    s" 1" s" agent_candidate.f" ag-write-file ;
: agt-write-runaway ( -- f )
    s" : agent-selftest ( -- ) 0 0 do loop ;" s" agent_candidate.f" ag-write-file ;
: agt-io+ ( ca u -- )
    dup >r  ag-io ag-iolen @ + swap cmove  r> ag-iolen +! ;
: agt-ioc ( c -- )
    ag-io ag-iolen @ + c!  1 ag-iolen +! ;
: agt-iocr ( -- )  13 agt-ioc 10 agt-ioc ;

\ T1: FFI + synchronous process runner
agent-ffi
ag-fn-createproc @ 0 <>       S" T1.1 CreateProcessA resolved" agt-chk
s" cmd.exe /d /c exit 7" ag-run-command
swap 7 = swap 0 <> and        S" T1.2 child exit code propagated" agt-chk
depth 0=                      S" T1.3 process stack clean" agt-chk

\ T2: binary-safe file round trip
agt-write-sample
                              S" T2.1 file write succeeds" agt-chk
s" agent_io_test.tmp" ag-io 32 ag-read-file 9 =
                              S" T2.2 file read length" agt-chk
s" agent_io_test.tmp" ag-io 32 ag-read-file
ag-io swap s" roundtrip" s=  S" T2.3 file contents round-trip" agt-chk
s" agent_io_test.tmp" ag-delete-file drop

\ T3: prompt is derived from runtime state, not a hand-written word list
s" prove the prompt" ag-task!  0 ag-errlen !  ag-build-prompt
ag-prompt ag-plen @ s" prove the prompt" ag-contains?
                              S" T3.1 prompt contains task" agt-chk
ag-prompt ag-plen @ s" agent-live-probe" ag-contains?
                              S" T3.2 prompt sees newly defined live word" agt-chk
ag-prompt ag-plen @ s" LIVE DICTIONARY WORDS" ag-contains?
                              S" T3.3 prompt labels live environment" agt-chk
ag-prompt ag-plen @ s" agent-selftest" ag-contains?
                              S" T3.5 prompt requires a self-test" agt-chk
ag-prompt ag-plen @ s" MASM Forth64, which uses 64-bit cells and addresses" ag-contains?
                              S" T3.6 prompt identifies Forth64 cells" agt-chk
ag-prompt ag-plen @ s" This Forth does NOT have pick, roll, char or [char]" ag-contains? 0=
                              S" T3.7 prompt does not deny supported words" agt-chk

\ Current llama-cli transcripts echo the request. Prove extraction chooses
\ the model's final fenced block rather than an example fence in that echo.
0 ag-iolen !
s" echoed request says ```forth" agt-io+ agt-iocr
s" not generated" agt-io+ agt-iocr
s" ```" agt-io+ agt-iocr
s" model answer follows" agt-io+ agt-iocr
s" ```forth" agt-io+ agt-iocr
s" : agt-picked 7 ;" agt-io+ agt-iocr
s" ```" agt-io+
ag-extract s" : agt-picked 7 ;" s=
                              S" T3.4 final fenced block wins" agt-chk

\ An installer worker must be able to leave a validated candidate staged,
\ without executing model-written top-level code in the coordinating process.
: agt-fibonacci-absent? ( -- f )
    s" agent-fibonacci" (find) if drop 0 else 2drop -1 then ;
agent-use-mock  3 agent-max-rounds !  0 agent-load-accepted !
s" define agent-fibonacci" agent-run
                              S" T4.0 staged candidate accepted" agt-chk
agt-fibonacci-absent?         S" T4.0b staged candidate was not loaded" agt-chk
-1 agent-load-accepted !

s" : generated HTTP-send ;" ag-network-word?
                              S" T3.8 mixed-case network word rejected" agt-chk
s" : generated dup * ;" ag-network-word? 0=
                              S" T3.9 ordinary Forth is allowed" agt-chk

s" : new-word 1 ; : DUP 2 ;" ag-shadowed-word?
                              S" T3.10 same-line live redefinition rejected" agt-chk
2drop
s" variable DUP" ag-shadowed-word?
                              S" T3.11 variable redefinition rejected" agt-chk
2drop
s" ( : DUP ) : safe-new 1 ;" ag-shadowed-word? 0=
                              S" T3.12 comments ignored by scanner" agt-chk
2drop

s\" s\" : DUP \" : safe-new 1 ;" ag-shadowed-word? 0=
                              S" T3.13 strings ignored by scanner" agt-chk
2drop

\ T4: first mock answer fails, diagnostics feed round 2, fixed code loads
agent-use-mock  3 agent-max-rounds !
s" define agent-fibonacci" agent-run drop
agent-success @ 0 <>          S" T4.1 retry workflow succeeds" agt-chk
agent-round @ 2 =             S" T4.2 invalid first answer requires round 2" agt-chk
ag-prompt ag-plen @ s" Previous sandbox diagnostics:" ag-contains?
                              S" T4.3 diagnostics fed back into prompt" agt-chk
' agent-fibonacci 0 <>        S" T4.4 validated definition loaded" agt-chk
10 agent-fibonacci 55 =       S" T4.5 loaded fibonacci works" agt-chk

\ Caller tests override the model's passing self-test and mode resets afterward.
s" cmd.exe /d /c .\agent_supplied_mock.cmd" agent-sidecar!
0 agent-load-accepted ! 3 agent-max-rounds !
s" define agt-independent" s" 3 agt-independent 999 assert=" agent-run-with-tests 0=
                              S" T4.6 supplied failing assertion rejects" agt-chk
ag-supplied-tests @ 0=       S" T4.7 supplied-test mode resets" agt-chk
3 agent-max-rounds !
s" define agt-independent" s" 3 agt-independent 9 assert=" agent-run-with-tests
                              S" T4.8 supplied passing assertion accepts" agt-chk
ag-prompt ag-plen @ s" caller supplies independent tests" ag-contains?
                              S" T4.9 prompt requests definitions only" agt-chk
-1 agent-load-accepted !

\ A model reply that redefines a live word names the conflict.
s" cmd.exe /d /c .\agent_shadow_mock.cmd" agent-sidecar!
1 agent-max-rounds !
s" define agt-shadow" agent-run 0=
ag-error ag-errlen @ s" DUP" ag-contains? and
                              S" T4.11 live redefinition rejected by name" agt-chk

\ A model reply with a network word is rejected before the sandbox runs.
s" cmd.exe /d /c .\agent_network_mock.cmd" agent-sidecar!
1 agent-max-rounds !
s" define network-attempt" agent-run 0=
ag-error ag-errlen @ s" forbidden network" ag-contains? and
                              S" T4.10 generated network word rejected" agt-chk
agent-use-mock  3 agent-max-rounds !

\ T5: a syntactically valid file that dirties a stack must still be rejected
agt-write-dirty drop
ag-run-sandbox agent-sand-ok ! agent-sand-exit !
ag-read-check drop
agent-sand-ok @ 0 <> agent-sand-exit @ 22 = and
                              S" T5.1 dirty candidate validator runs" agt-chk
ag-check-clean? 0=            S" T5.2 dirty candidate rejected" agt-chk

\ A nonterminating candidate must be killed and reported instead of hanging the
\ parent. Use a tiny test-only budget, then restore the production default.
agt-write-runaway
                              S" T5.3 runaway fixture write succeeds" agt-chk
100 agent-sandbox-timeout-ms !
ag-run-sandbox 2drop
ag-timed-out @ 0 <>           S" T5.4 runaway candidate times out" agt-chk
5000 agent-sandbox-timeout-ms !

\ T5b: each validator exit identifies a separate failure mode.
: agt-validator-code ( ca u expected -- f )
    >r s" agent_candidate.f" ag-write-file 0= if r> drop 0 exit then
    ag-run-sandbox agent-sand-ok ! agent-sand-exit !
    agent-sand-ok @ 0<> agent-sand-exit @ r> = and ;
s" : agent-selftest ;" 24 agt-validator-code S" T5.5 empty selftest rejected" agt-chk
s" missing-word : agent-selftest 1 assert-true ;" 25 agt-validator-code S" T5.6 load error rejected" agt-chk
s" : agent-selftest -1 throw ;" 20 agt-validator-code S" T5.7 throw rejected" agt-chk
s" : unrelated 1 ;" 23 agt-validator-code S" T5.8 missing selftest rejected" agt-chk
s" : agent-selftest 1 assert-true ;" 0 agt-validator-code S" T5.9 passing selftest accepted" agt-chk

s" agent_io_test.tmp" ag-delete-file drop
s" agent_prompt.txt" ag-delete-file drop
s" agent_reply.txt" ag-delete-file drop
s" agent_stderr.txt" ag-delete-file drop
s" agent_candidate.f" ag-delete-file drop
s" agent_check.txt" ag-delete-file drop

\ T7: P8 per-job directory isolation and dispatcher sidecar (staged-only)
0 0 s" WORKER_HUB_JOB" ag-setenv
0 0 s" DISPATCH_PACKET" ag-setenv

s" agt_job1" agent-job-id!
s" cmd.exe /d /c .\agent_supplied_mock.cmd" agent-sidecar!
3 agent-max-rounds !  0 agent-load-accepted !
s" define agt-independent" agent-run drop
agent-success @ 0<>
s" jobs\agt_job1\agent_prompt.txt" ag-file-exists? and
s" jobs\agt_job1\agent_reply.txt" ag-file-exists? and
s" jobs\agt_job1\agent_stderr.txt" ag-file-exists? and
s" jobs\agt_job1\agent_candidate.f" ag-file-exists? and
s" jobs\agt_job1\agent_check.txt" ag-file-exists? and
                              S" T7.1 per-job dir artifacts created" agt-chk
s" agent_prompt.txt" ag-file-exists? 0=
s" agent_candidate.f" ag-file-exists? 0= and
                              S" T7.2 root dir untouched when job dir set" agt-chk
-1 agent-load-accepted !  0 0 agent-job-dir!

\ T7.3-T7.7: agent-use-dispatch with mocked local->Terra escalation, staged-only
: agt-check-pkt ( -- f )
    s" jobs\agt_disp_ok\dispatch_packet.json" ag-io AG-IOMAX ag-read-file dup 0> if
        ag-io swap
        2dup s" 19" ag-contains? >r
        2dup s" forth_define" ag-contains? r> and >r
        2dup s" agt-square" ag-contains? r> and >r
             s" 5 agt-square 25 assert=" ag-contains? r> and
    else drop 0 then ;

: agt-check-cand ( ca u path-ca path-u -- f )
    ag-io AG-IOMAX ag-read-file dup 0> if
        ag-io swap 2swap ag-contains?
    else drop 2drop 0 then ;

: agt-not-live? ( ca u -- f )
    (find) if drop 0 else 2drop -1 then ;

s" agt_disp_ok" agent-job-id!  agent-use-dispatch
s" .\agent_dispatch_mock.cmd" agent-dispatch-cmd!
s" agt-square" agent-forth-name!  s" ( n -- n^2 )" agent-forth-effect!
s" terra_ok" s" AGENT_DISPATCH_MOCK_CASE" ag-setenv
s" define agt-square" s" 5 agt-square 25 assert=" agent-run-with-tests
0<>  agent-dispatch-exit @ 0= and  agent-dispatch-error? 0= and  agent-last-ok? 0<> and
                              S" T7.3 dispatch sidecar returns ok" agt-chk
agent-last-lane$ s" terra" ag-contains?
agent-last-model$ s" gpt-6.1-terra" ag-contains? and
                              S" T7.4 dispatch records lane and model" agt-chk
agt-check-pkt                 S" T7.5 dispatch packet shape 19 fields" agt-chk
s" : agt-square ( n -- n^2 ) dup * ;" s" jobs\agt_disp_ok\agent_candidate.f" agt-check-cand
                              S" T7.6 dispatch stages candidate word" agt-chk
s" agt-square" agt-not-live?
s" skills\agt-square.f" ag-file-exists? 0= and
                              S" T7.7 dispatch candidate is staged only" agt-chk

\ T7.8-T7.9: exit 4 (queued) and exit 5 (handback) = no word, not an error
s" agt_disp_q" agent-job-id!
s" jobs\agt_disp_q\agent_candidate.f" ag-delete-file drop
s" queued" s" AGENT_DISPATCH_MOCK_CASE" ag-setenv
s" define agt-square" agent-run 0=
agent-dispatch-exit @ 4 = and  agent-dispatch-error? 0= and
agent-status @ 0= and  agent-last-status$ s" queued" ag-contains? and
s" jobs\agt_disp_q\agent_candidate.f" ag-file-exists? 0= and
                              S" T7.8 dispatch exit 4 queued is no word not error" agt-chk

s" agt_disp_hb" agent-job-id!
s" jobs\agt_disp_hb\agent_candidate.f" ag-delete-file drop
s" handback" s" AGENT_DISPATCH_MOCK_CASE" ag-setenv
s" define agt-square" agent-run 0=
agent-dispatch-exit @ 5 = and  agent-dispatch-error? 0= and
agent-status @ 0= and  agent-last-status$ s" handed_back" ag-contains? and
s" jobs\agt_disp_hb\agent_candidate.f" ag-file-exists? 0= and
                              S" T7.9 dispatch exit 5 handback is no word not error" agt-chk

\ T7.10: exit 1 check failure flagged cleanly
s" agt_disp_cf" agent-job-id!
s" check_fail" s" AGENT_DISPATCH_MOCK_CASE" ag-setenv
s" define agt-square" agent-run 0=
agent-dispatch-exit @ 1 = and  agent-dispatch-error? 0<> and
agent-last-ok? 0= and  agent-last-status$ s" checks_failed" ag-contains? and
                              S" T7.10 dispatch exit 1 flagged cleanly" agt-chk

\ T7.11: recursion guard when WORKER_HUB_JOB is set
s" agt_disp_rec" agent-job-id!
s" parent-job-1" s" WORKER_HUB_JOB" ag-setenv
s" define agt-square" agent-run 0=
agent-dispatch-exit @ 3 = and  agent-dispatch-error? 0<> and
agent-last-status$ s" recursion_guard" ag-contains? and
                              S" T7.11 dispatch recursion guard exits 3" agt-chk
0 0 s" WORKER_HUB_JOB" ag-setenv
0 0 s" AGENT_DISPATCH_MOCK_CASE" ag-setenv

\ T7.12-T7.13: real worker-hub submit_packet schema + explicit mocked lane E2E
s" agt_disp_e2e" agent-job-id!
s" jobs\agt_disp_e2e\agent_candidate.f" ag-delete-file drop
s" py -3.11 -B .\agent_dispatch_hub_e2e.py" agent-dispatch-cmd!
s" agt-double" agent-forth-name!  s" ( n -- 2n )" agent-forth-effect!
s" define agt-double" s" 6 agt-double 12 assert=" agent-run-with-tests
0<>  agent-dispatch-exit @ 0= and  agent-last-lane$ s" terra" ag-contains? and
                              S" T7.12 packet passes worker-hub submit_packet e2e" agt-chk
s" : agt-double" s" jobs\agt_disp_e2e\agent_candidate.f" agt-check-cand
                              S" T7.13 worker-hub staged word recovered" agt-chk
0 0 agent-dispatch-cmd!  0 0 agent-forth-name!  0 0 agent-forth-effect!
0 0 agent-job-dir!  agent-use-llama

\ T6: final hygiene
depth 0=                      S" T6.1 data stack empty" agt-chk
fdepth 0=                     S" T6.2 float stack empty" agt-chk

: agt-summary ( -- )
    cr agt-count @ AGT-EXPECTED <> if
        ." *** ONLY " agt-count @ . ." OF " AGT-EXPECTED . ." CHECKS RAN - FAIL <<<<" cr exit then
    agt-fails @ 0= if ." ALL FORTH AGENT TESTS PASSED"
    else ." *** " agt-fails @ . ." FORTH AGENT TEST(S) FAILED" then cr ;
agt-summary
