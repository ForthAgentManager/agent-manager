@echo off
setlocal
cd /d "%~dp0"

REM Deterministic mock sidecar for agent_learn_test.f. Always returns a small,
REM self-verifying word (learn-double = 2*) with a passing self-test, so the
REM learning/persistence path can be tested without the real model.

>agent_reply.txt echo ```forth
>>agent_reply.txt echo : learn-double ^( n -- n2 ^) 2 * ;
>>agent_reply.txt echo : agent-selftest ^( -- ^) 5 learn-double 10 assert= 0 learn-double 0 assert= ;
>>agent_reply.txt echo ```
>agent_stderr.txt type nul
exit /b 0
