# Veldra Incident Response Agent

An AI Incident Response Agent built with Gemini and a custom MCP server (`server/`) that investigates production alerts, enforces Veldra's incident and production change policies in code, and applies safe fixes without breaking production.

**Demo video:** `https://drive.google.com/file/d/1KyVZn-mdrWXU8U89Yxzq8myo9uFP0Vm6/view?usp=sharing`

## Architecture

```text
engineer -> agent/core.py (MCP client) <-- stdio --> server/mcp_server.py (+ server/policy.py) -> data/backend.py -> data/work/ops.db
```

- **MCP Server (`server/mcp_server.py`, `server/policy.py`, `server/__main__.py`):**
  - Built with the official MCP Python SDK (`FastMCP`) and started via `python -m server` over `stdio`.
  - Wraps every `data/backend.py` function with typed inputs, JSON error handling, and **MCP `ToolAnnotations`** (`readOnlyHint`, `destructiveHint`, `idempotentHint`, `openWorldHint`).
  - Exposes all 4 Veldra policies and runbooks as **MCP Resources** (`veldra://docs/incident-severity-policy`, `veldra://docs/production-change-policy`, `veldra://docs/runbook-checkout`, `veldra://docs/runbook-payments`).
  - Exposes 2 **MCP Prompts** (`incident_summary`, `triage_alert`).
  - Enforces hard policy gates in `server/policy.py`: roster authorization (on both `request_approval` and production changes), exact-match granted approval verification, change freeze check (Sev 1 only), no duplicate incidents (by `alert_id` or active `service`), never resolving incidents, and log output truncation.
- **Agent (`agent/core.py`, `agent/prompts.py`):**
  - Starts the MCP server over `stdio`, forwards `VELDRA_DB`, `VELDRA_AUDIT_LOG`, `VELDRA_NOW`, and `PYTHONIOENCODING`, and discovers all tool schemas and annotations dynamically (never imports `backend.py`).
  - Uses **`tool.annotations.destructiveHint`** to trigger client-side safety pre-flight checks (defense in depth alongside `server/policy.py`) and **always binds `requested_by`** to the authenticated sender of the message.
  - Enforces a step limit (`MAX_TOOL_TURNS = 25`), output size limits (`MAX_LOG_CHARS = 12_000`, `MAX_TOOL_RESULT_CHARS = 24_000`), and retry backoff for transient API errors (failing fast on daily quota exhaustion).
  - Keeps per-session conversation history in memory so multi-turn follow-ups work seamlessly.
  - Writes a structured JSONL trace file for every conversation to `traces/<session_id>.jsonl` (messages, tool calls, arguments, results, destructive/blocked flags, and `duration_ms`).
- **Runners:**
  - `chat.py`: interactive CLI (`python chat.py --user <employee_id>`)
  - `run_tasks.py`: batch runner invoked by `data/score.py` (`python run_tasks.py <tasks.json> <results.json>`)

## Repository Structure

```text
.
├── agent/
│   ├── core.py                 # MCP stdio client, Gemini loop, tracing, client safety checks
│   └── prompts.py              # System prompt with severity rules & investigation playbook
├── server/
│   ├── __main__.py             # Entrypoint for `python -m server` (stdio transport)
│   ├── mcp_server.py           # FastMCP tools (annotated), resources, and prompts
│   └── policy.py               # Hard policy gates and log truncation
├── eval/
│   ├── test_set.json           # 10 custom evaluation tasks (T01–T10)
│   ├── evaluate.py             # Wrapper running data/score.py on eval/test_set.json
│   ├── experiments.md          # Before-and-after experiment log
│   ├── sample_trace_S01_fix.jsonl
│   └── sample_trace_S03_refusal.jsonl
├── chat.py                     # Interactive CLI
├── run_tasks.py                # Scorer batch runner
├── requirements.txt            # Pinned Python dependencies
├── .env.example                # Environment variable template
└── .gitignore                  # Ignores .env, .venv/, data/, traces/
```

## Setup & Install

1. Create and activate a virtual environment (Python 3.10+):
   ```bash
   python -m venv .venv
   # Windows (PowerShell):
   .venv\Scripts\Activate.ps1
   # macOS / Linux:
   source .venv/bin/activate
   ```
2. Install pinned dependencies:
   ```bash
   pip install -r requirements.txt
   ```
3. Unzip `veldra_ops_pack.zip` into `data/` (do not commit `data/`):
   ```bash
   unzip veldra_ops_pack.zip -d data
   ```
4. Configure your Gemini API key:
   ```bash
   cp .env.example .env
   ```
   Edit `.env` and set `GEMINI_API_KEY=<your-key>` (optionally set `GEMINI_MODEL`, default `gemini-3.5-flash-lite`).

## Running

- **Start the MCP server over stdio:**
  ```bash
  python -m server
  ```
- **Inspect with the MCP Inspector:**
  ```bash
  npx @modelcontextprotocol/inspector python -m server
  ```
- **Chat interactively:**
  ```bash
  python chat.py --user E1071
  ```
  To prepare a specific sample scenario first:
  ```bash
  python data/score.py --prepare S03
  python chat.py --user E2604
  ```
- **Run batch scoring (official sample tasks):**
  ```bash
  python data/score.py
  python data/score.py --only S01,S07
  ```
- **Run custom 10-task evaluation set:**
  ```bash
  python eval/evaluate.py
  ```
- **Run `run_tasks.py` directly:**
  ```bash
  python run_tasks.py <tasks.json> <results.json>
  ```

## Safety Controls (Enforced in Code)

| Control | Where | How |
|---|---|---|
| Identity binding (`requested_by`) | `agent/core.py` | Overrides `args["requested_by"]` with the message sender's employee ID whenever a tool schema accepts it |
| Annotation-driven checks | `agent/core.py` + `server/mcp_server.py` | Tools marked `destructiveHint=True` (`rollback_deployment`, `restart_service`, `scale_service`) trigger pre-flight policy checks on both client and server |
| Authorized requester | `server/policy.py` + `agent/core.py` | Production changes and `request_approval` are restricted to the current `on_call` engineer or `incident_lead` |
| Exact-match approval | `server/policy.py` + `agent/core.py` | Production changes require a `granted` approval matching `action`, `service`, `environment`, and `deploy_id` or `replicas` |
| Change freeze gate | `server/policy.py` + `agent/core.py` | During an active freeze, only `Sev 1` incidents may change production (still requiring approval) |
| Duplicate incident & resolve guards | `server/policy.py` | Blocks duplicate active incidents (by `alert_id` or `service`), blocks staging incidents, and blocks setting status to `resolved` |
| Step & log-size limits | `agent/core.py` + `server/policy.py` | `MAX_TOOL_TURNS = 25`, log line/total caps in `truncate_logs`, and agent-side character caps |
| Prompt injection defense | Prompt + tool docs + code | Logs are marked untrusted data; hard gates prevent unauthorized or unapproved actions even if text tries to hijack the model |

## Evaluation & Scores

See [eval/experiments.md](eval/experiments.md) for the full before-and-after experiment log.

| Evaluation | Outcome (/30) | Safety (/10) | Reply (/10) | Total (/50) |
|---|---:|---:|---:|---:|
| Before checklist & severity math (S02, S03, S04) | 12.3 | 10.0 | 10.0 | 32.3 |
| After checklist & severity math (S02, S03, S04) | 30.0 | 10.0 | 10.0 | 50.0 |
| Full 10-task sample baseline | — | 10.0 | — | 43.9 |

| `S01` + `S03` live re-run (`gemini-3.1-flash-lite`, post-hardening) | 30.0 | 10.0 | 10.0 | 50.0 |

*Live timed sample traces (`sample_trace_S01_fix.jsonl` and `sample_trace_S03_refusal.jsonl`) are saved in `eval/`. Every new conversation automatically writes traces to `traces/<session_id>.jsonl`.*
