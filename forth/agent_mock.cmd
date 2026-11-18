@echo off
setlocal
cd /d "%~dp0"
set "JDIR=."
if defined AGENT_JOB_DIR set "JDIR=%AGENT_JOB_DIR%"

REM Deterministic mock sidecar for agent_test.f. Round 1 defines agent-selftest
REM but references an unknown word, so it passes the parent pre-gate and is
REM rejected by the fresh-process validator; its diagnostics drive round 2,
REM which returns a correct fibonacci plus a passing self-test.

findstr /C:"Previous sandbox diagnostics:" "%JDIR%\agent_prompt.txt" >nul
if errorlevel 1 goto first_attempt

>"%JDIR%\agent_reply.txt" echo ```forth
>>"%JDIR%\agent_reply.txt" echo : agent-fibonacci ^( n -- f ^) 0 1 rot 0 do tuck + loop drop ;
>>"%JDIR%\agent_reply.txt" echo : agent-selftest ^( -- ^) 10 agent-fibonacci 55 assert= ;
>>"%JDIR%\agent_reply.txt" echo ```
>"%JDIR%\agent_stderr.txt" type nul
exit /b 0

:first_attempt
>"%JDIR%\agent_reply.txt" echo ```forth
>>"%JDIR%\agent_reply.txt" echo : agent-fibonacci ^( n -- f ^) THIS-WORD-DOES-NOT-EXIST ;
>>"%JDIR%\agent_reply.txt" echo : agent-selftest ^( -- ^) 10 agent-fibonacci 55 assert= ;
>>"%JDIR%\agent_reply.txt" echo ```
>"%JDIR%\agent_stderr.txt" type nul
exit /b 0
