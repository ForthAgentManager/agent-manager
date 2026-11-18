@echo off
setlocal
set "JDIR=."
if defined AGENT_JOB_DIR set "JDIR=%AGENT_JOB_DIR%"
>"%JDIR%\agent_reply.txt" echo : agt-independent dup * ;
>>"%JDIR%\agent_reply.txt" echo : agent-selftest 3 agt-independent 9 assert= ;
>"%JDIR%\agent_stderr.txt" type nul
exit /b 0
