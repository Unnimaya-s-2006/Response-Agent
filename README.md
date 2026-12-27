# Veldra Incident Response Agent

An AI Incident Response Agent built with Gemini and a custom MCP server (`server/`) that investigates production alerts, enforces Veldra's incident and change policies in code, and applies safe fixes without breaking production.

## Architecture
`engineer -> agent/core.py (MCP client) <-- stdio --> server/mcp_server.py (+ server/policy.py) -> data/backend.py -> data/work/ops.db`

- **MCP Server (`server/mcp_server.py`):** Wraps `data/backend.py` over stdio and enforces hard policy gates via `server/policy.py` (roster check, exact-match approval verification, change freeze check for non-Sev 1 incidents, no duplicate incidents, no resolving incidents).
- **Agent (`agent/core.py`, `agent/prompts.py`):** Connects over stdio, forwards `VELDRA_DB`, `VELDRA_AUDIT_LOG`, and `VELDRA_NOW` to the server subprocess, and keeps per-session history for multi-turn conversations.
- **Runners:** `chat.py` (interactive CLI) and `run_tasks.py` (batch runner for `data/score.py`).

## Setup & Run
1. Install dependencies:
   ```bash
   pip install -r requirements.txt