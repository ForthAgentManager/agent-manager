@echo off
setlocal
cd /d "%~dp0"

set "CASE=%AGENT_DISPATCH_MOCK_CASE%"
if not defined CASE set "CASE=terra_ok"

if not defined AGENT_DISPATCH_PACKET (
    >&2 echo AGENT_DISPATCH_PACKET missing
    exit /b 2
)

if /I "%CASE%"=="queued" (
    echo {"ok": false, "lane": null, "model": null, "status": "queued", "word_source": null, "validation": null, "decision": {"action": "queue"}}
    exit /b 4
)

if /I "%CASE%"=="handback" (
    echo {"ok": false, "lane": null, "model": null, "status": "handed_back", "word_source": null, "validation": null, "decision": {"action": "handback_to_coordinator"}}
    exit /b 5
)

if /I "%CASE%"=="check_fail" (
    echo {"ok": false, "lane": "terra", "model": "gpt-6.1-terra", "status": "checks_failed", "word_source": ": agt-square dup + ;", "validation": {"checks_passed": false}, "decision": {"chosen": "terra"}}
    exit /b 1
)

echo {"ok": true, "lane": "terra", "model": "gpt-6.1-terra", "status": "completed", "word_source": ": agt-square ( n -- n^2 ) dup * ;", "validation": {"checks_passed": true, "staged_only": true, "escalated_from": "local.forth"}, "decision": {"chosen": "terra"}}
exit /b 0
