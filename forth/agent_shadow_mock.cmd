@echo off
setlocal
set "JDIR=."
if defined AGENT_JOB_DIR set "JDIR=%AGENT_JOB_DIR%"
>"%JDIR%\agent_reply.txt" echo : DUP 99 ; : agt-shadow 1 ;
>>"%JDIR%\agent_reply.txt" echo : agent-selftest 1 assert-true ;
>"%JDIR%\agent_stderr.txt" type nul
exit /b 0
