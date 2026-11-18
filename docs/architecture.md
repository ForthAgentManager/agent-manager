# Architecture

```
 you / an AI agent
        |
   forth.exe agent  --- agent_sidecar.cmd / agent_server.ps1 ---> local model (Ollama or llama.cpp)
        |  (fresh forth.exe validates each candidate word)
        v
   forth/skills/manifest.f   (learned, tested words)

   python -m dispatch  (manager/)  --- packet --> route --> lane --> worker CLI or local model
        |                                  |
     ledger + pools (quota state)       checks, scope diff, review
```

- **Forth64** is a single `forth.exe`. At start it loads `boot.f` from its own folder, which loads the libraries listed in `forth/`. `forth.exe agent` then loads `agent.f` and friends.
- **The agent** works through files in the current folder (the handshake is deliberately simple): prompt out, reply in, candidate extracted, candidate checked by a child `forth.exe`. Retries replay the diagnostics.
- **The sidecar** is the model adapter. `agent_server.ps1` talks to any OpenAI-compatible server; `agent_sidecar.cmd` falls back to `llama-cli`. Mock sidecars (`agent_*mock.cmd`) make the tests deterministic.
- **The Manager** turns a packet (see [json-formats.md](json-formats.md)) into a routing decision using `lanes.json` (lanes, pools, 22 routes by work shape), the host profile and recorded history, then launches the chosen adapter (`manager/dispatch/adapters/`). Every attempt is appended to a ledger; quota state lives in a pools file; both under `<state_root>\.dispatch`.
- The agent can escalate to the Manager (`agent-dispatch-cmd!`); a recursion guard stops a worker from dispatching further workers.
