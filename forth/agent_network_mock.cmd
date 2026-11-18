@echo off
setlocal
set "JDIR=."
if defined AGENT_JOB_DIR set "JDIR=%AGENT_JOB_DIR%"
>"%JDIR%\agent_reply.txt" echo : network-attempt http-get ;
>>"%JDIR%\agent_reply.txt" echo : agent-selftest 1 assert-true ;
>"%JDIR%\agent_stderr.txt" type nul
exit /b 0
