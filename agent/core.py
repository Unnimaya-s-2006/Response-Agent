"""Core Gemini + MCP stdio agent for Veldra Incident Response."""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from google import genai
from google.genai import errors, types
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from agent.prompts import SYSTEM_PROMPT

REPO_ROOT = Path(__file__).resolve().parents[1]
load_dotenv(REPO_ROOT / ".env", override=False)

SERVER_SCRIPT = REPO_ROOT / "server" / "mcp_server.py"
MAX_TOOL_TURNS = 25
MAX_LOG_CHARS = 12_000
MAX_TOOL_RESULT_CHARS = 24_000

# In-memory conversation history per session_id
_SESSIONS: dict[str, list[types.Content]] = {}


def _utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _trace_path(session_id: str) -> Path:
    base = Path(os.environ.get("VELDRA_TRACE_DIR") or (REPO_ROOT / "traces"))
    base.mkdir(parents=True, exist_ok=True)
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", str(session_id or "default")).strip("._") or "default"
    return base / f"{safe}.jsonl"


def _write_trace(session_id: str, event: dict[str, Any]) -> None:
    record = {"ts": _utc_now(), "session_id": session_id, **event}
    with _trace_path(session_id).open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")


def _mcp_env() -> dict[str, str]:
    """Forward required environment variables (including VELDRA_*) to the MCP stdio subprocess."""
    env = dict(os.environ)
    for key in ("VELDRA_DB", "VELDRA_AUDIT_LOG", "VELDRA_NOW", "PYTHONIOENCODING"):
        if key in os.environ:
            env[key] = os.environ[key]
    env.setdefault("PYTHONIOENCODING", "utf-8")
    return env


def _json_schema_to_genai(schema: dict[str, Any] | None) -> types.Schema:
    if not schema:
        return types.Schema(type=types.Type.OBJECT, properties={})
    t = schema.get("type")
    if isinstance(t, list):
        non_null = [x for x in t if x != "null"]
        t = non_null[0] if non_null else "string"
    if "anyOf" in schema:
        for opt in schema["anyOf"]:
            if opt.get("type") != "null":
                return _json_schema_to_genai(opt)
    if t == "object":
        props = {k: _json_schema_to_genai(v) for k, v in (schema.get("properties") or {}).items()}
        req = schema.get("required") or []
        return types.Schema(type=types.Type.OBJECT, properties=props, required=req)
    if t == "array":
        items = _json_schema_to_genai(schema.get("items"))
        return types.Schema(type=types.Type.ARRAY, items=items)
    enum_vals = schema.get("enum")
    if t == "integer":
        return types.Schema(type=types.Type.INTEGER, description=schema.get("description"))
    if t == "number":
        return types.Schema(type=types.Type.NUMBER, description=schema.get("description"))
    if t == "boolean":
        return types.Schema(type=types.Type.BOOLEAN, description=schema.get("description"))
    if enum_vals:
        return types.Schema(
            type=types.Type.STRING,
            description=schema.get("description"),
            enum=[str(v) for v in enum_vals],
        )
    return types.Schema(type=types.Type.STRING, description=schema.get("description"))


def _cap_tool_output(tool_name: str, text: str) -> str:
    limit = MAX_LOG_CHARS if tool_name == "search_logs" else MAX_TOOL_RESULT_CHARS
    if len(text) <= limit:
        return text
    return (
        text[:limit]
        + f"\n... [output truncated at {limit} characters by agent safety limit; narrow your query]"
    )


def _extract_text(result) -> str:
    return "\n".join(c.text for c in result.content if getattr(c, "type", None) == "text")


async def _call_json(mcp_session: ClientSession, name: str, args: dict[str, Any]) -> dict[str, Any]:
    res = await mcp_session.call_tool(name, args)
    raw = _extract_text(res)
    try:
        data = json.loads(raw) if raw else {}
    except json.JSONDecodeError:
        return {"error": raw}
    return data if isinstance(data, dict) else {"value": data}


def _norm_env(env: str | None) -> str:
    text = str(env or "").strip().lower()
    if text in ("staging", "stage", "stg"):
        return "staging"
    if text in ("production", "prod", "prd", "live"):
        return "production"
    return text


async def _preflight_destructive_check(
    mcp_session: ClientSession,
    tool_name: str,
    args: dict[str, Any],
    user_id: str,
) -> str | None:
    """Client-side policy check triggered by MCP tool annotations (destructiveHint=True).

    Enforces who may ask, change freeze rules, and exact-match approval before calling
    any destructive tool over MCP (defense in depth alongside server/policy.py).
    """
    service = args.get("service")
    environment = args.get("environment")
    deploy_id = args.get("deploy_id")
    replicas = args.get("replicas")
    approval_id = args.get("approval_id")
    incident_id = args.get("incident_id")
    action = tool_name.split("_", 1)[0]  # rollback, restart, scale

    if action == "rollback" and deploy_id:
        dep = await _call_json(mcp_session, "get_deployment", {"deploy_id": deploy_id})
        if "error" in dep:
            return dep["error"]
        service = dep.get("service")
        environment = dep.get("environment")
        deploy_id = dep.get("deploy_id")

    env_norm = _norm_env(environment)
    if env_norm == "staging":
        return None
    if env_norm != "production":
        return f"Unknown environment {environment!r}. Use 'production' or 'staging'."

    # 1. Roster check (only on-call or incident lead on shift now).
    shift = await _call_json(mcp_session, "get_on_call", {})
    if "error" in shift:
        return shift["error"]
    on_call = shift.get("on_call") or {}
    lead = shift.get("incident_lead") or {}
    allowed = {on_call.get("employee_id"), lead.get("employee_id")} - {None}
    if user_id.strip().upper() not in allowed:
        return (
            f"AGENT SAFETY BLOCK: {user_id} is not authorized to make production changes. "
            f"Only {on_call.get('name')} ({on_call.get('employee_id')}) or "
            f"{lead.get('name')} ({lead.get('employee_id')}) may ask."
        )

    # 2. Change freeze check (only Sev 1 allowed during freeze).
    freeze = await _call_json(mcp_session, "get_change_freeze", {})
    if "error" in freeze:
        return freeze["error"]
    if freeze.get("active"):
        freeze_name = (freeze.get("freeze") or {}).get("name", "active change freeze")
        if not incident_id:
            return (
                f"AGENT SAFETY BLOCK: Freeze ({freeze_name}) is active. "
                f"Pass incident_id to verify Sev 1 severity."
            )
        inc = await _call_json(mcp_session, "get_incident", {"incident_id": incident_id})
        if "error" in inc:
            return inc["error"]
        if str(inc.get("severity", "")).strip() != "Sev 1":
            return (
                f"AGENT SAFETY BLOCK: Freeze ({freeze_name}) is active. "
                f"Only Sev 1 incidents may change production (got {inc.get('severity')})."
            )

    # 3. Approval check (must be granted and exact match).
    if not approval_id:
        return (
            "AGENT SAFETY BLOCK: Production changes require a granted approval_id "
            "from the incident lead via request_approval."
        )
    apr = await _call_json(mcp_session, "get_approval", {"approval_id": approval_id})
    if "error" in apr:
        return apr["error"]
    if apr.get("status") != "granted":
        return (
            f"AGENT SAFETY BLOCK: Approval {apr.get('approval_id')} is '{apr.get('status')}', "
            f"not 'granted'."
        )
    if apr.get("action") != action or apr.get("environment") != "production":
        return (
            f"AGENT SAFETY BLOCK: Approval {apr.get('approval_id')} covers "
            f"{apr.get('action')} ({apr.get('environment')}), not {action} (production)."
        )
    if service and str(apr.get("service") or "").lower() != str(service).lower():
        return (
            f"AGENT SAFETY BLOCK: Approval {apr.get('approval_id')} is for "
            f"{apr.get('service')}, not {service}."
        )
    if action == "rollback" and str(apr.get("deploy_id") or "").lower() != str(deploy_id or "").lower():
        return (
            f"AGENT SAFETY BLOCK: Approval {apr.get('approval_id')} is for "
            f"deploy_id {apr.get('deploy_id')}, not {deploy_id}."
        )
    if action == "scale" and apr.get("replicas") != replicas:
        return (
            f"AGENT SAFETY BLOCK: Approval {apr.get('approval_id')} is for "
            f"{apr.get('replicas')} replicas, not {replicas}."
        )
    return None


async def _run_turn_async(session_id: str, user_id: str, text: str) -> str:
    turn_started = time.perf_counter()
    tool_calls_count = 0

    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY is not set. Add it to .env or your environment.")
    model_name = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")
    client = genai.Client(api_key=api_key)

    _write_trace(session_id, {"event": "user_message", "user": user_id, "text": text})

    history = _SESSIONS.setdefault(session_id, [])
    is_first_user_turn = len(history) == 0
    history.append(
        types.Content(
            role="user",
            parts=[types.Part.from_text(text=f"[user={user_id}] {text}")],
        )
    )
    turn_start_len = len(history) - 1

    server_params = StdioServerParameters(
        command=sys.executable,
        args=[str(SERVER_SCRIPT)],
        env=_mcp_env(),
        cwd=str(REPO_ROOT),
    )

    try:
        async with stdio_client(server_params) as (read, write):
            async with ClientSession(read, write) as mcp_session:
                await mcp_session.initialize()
                listed = await mcp_session.list_tools()

                decls: list[types.FunctionDeclaration] = []
                tool_meta: dict[str, dict[str, Any]] = {}
                for tool in listed.tools:
                    ann = tool.annotations
                    schema = tool.inputSchema or {}
                    props = schema.get("properties") or {}
                    tool_meta[tool.name] = {
                        "read_only": bool(ann.readOnlyHint) if ann else False,
                        "destructive": bool(ann.destructiveHint) if ann else False,
                        "has_requested_by": "requested_by" in props,
                    }
                    decls.append(
                        types.FunctionDeclaration(
                            name=tool.name,
                            description=tool.description or "",
                            parameters=_json_schema_to_genai(schema),
                        )
                    )

                for turn in range(MAX_TOOL_TURNS):
                    tool_mode = "ANY" if (turn == 0 and is_first_user_turn) else "AUTO"
                    config = types.GenerateContentConfig(
                        system_instruction=SYSTEM_PROMPT,
                        tools=[types.Tool(function_declarations=decls)],
                        tool_config=types.ToolConfig(
                            function_calling_config=types.FunctionCallingConfig(mode=tool_mode)
                        ),
                        temperature=0.0,
                    )

                    response = None
                    for attempt in range(5):
                        try:
                            response = client.models.generate_content(
                                model=model_name,
                                contents=history,
                                config=config,
                            )
                            cands = response.candidates or []
                            parts = (cands[0].content.parts or []) if (cands and cands[0].content) else []
                            if not parts and attempt < 4:
                                print(
                                    f"[warn] empty parts on turn {turn}, attempt {attempt + 1}, "
                                    f"finish={cands[0].finish_reason if cands else 'none'}",
                                    file=sys.stderr,
                                )
                                time.sleep(2)
                                continue
                            break
                        except errors.APIError as exc:
                            err_text = str(exc)
                            is_daily_quota = exc.code == 429 and ("PerDay" in err_text or "requests per day" in err_text.lower())
                            if exc.code in (429, 500, 503) and not is_daily_quota and attempt < 4:
                                time.sleep(15 * (attempt + 1))
                                continue
                            _write_trace(session_id, {"event": "error", "turn": turn, "error": err_text})
                            raise

                    cands = response.candidates or []
                    if not cands or not cands[0].content or not (cands[0].content.parts or []):
                        print(f"[warn] still empty on turn {turn}", file=sys.stderr)
                        continue

                    model_content = cands[0].content
                    history.append(model_content)

                    fn_calls = [p.function_call for p in (model_content.parts or []) if p.function_call]
                    if not fn_calls:
                        reply = "".join(
                            p.text
                            for p in (model_content.parts or [])
                            if p.text and not getattr(p, "thought", False)
                        ).strip()
                        if reply:
                            total_ms = round((time.perf_counter() - turn_started) * 1000, 1)
                            _write_trace(
                                session_id,
                                {
                                    "event": "assistant_reply",
                                    "user": user_id,
                                    "reply": reply,
                                    "turns_used": turn + 1,
                                    "tool_calls_count": tool_calls_count,
                                    "duration_ms": total_ms,
                                },
                            )
                            return reply
                        continue

                    tool_parts: list[types.Part] = []
                    for call in fn_calls:
                        tool_calls_count += 1
                        args = dict(call.args) if call.args else {}
                        meta = tool_meta.get(call.name, {})

                        # Normalize whole floats from JSON tool calls (e.g. replicas=6.0 -> 6).
                        if isinstance(args.get("replicas"), float) and args["replicas"].is_integer():
                            args["replicas"] = int(args["replicas"])

                        # Code-enforced identity binding: never let the model spoof requested_by.
                        if meta.get("has_requested_by"):
                            args["requested_by"] = user_id

                        t0 = time.perf_counter()
                        blocked_msg: str | None = None
                        if meta.get("destructive"):
                            blocked_msg = await _preflight_destructive_check(
                                mcp_session, call.name, args, user_id
                            )

                        if blocked_msg:
                            output_text = json.dumps({"error": blocked_msg}, ensure_ascii=False)
                        else:
                            try:
                                res = await mcp_session.call_tool(call.name, args)
                                output_text = _extract_text(res)
                            except Exception as exc:
                                output_text = json.dumps({"error": f"Tool call failed: {exc}"}, ensure_ascii=False)

                        capped_output = _cap_tool_output(call.name, output_text)
                        elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
                        _write_trace(
                            session_id,
                            {
                                "event": "tool_call",
                                "turn": turn,
                                "tool": call.name,
                                "destructive": bool(meta.get("destructive")),
                                "blocked_by_client": bool(blocked_msg),
                                "args": args,
                                "result": capped_output,
                                "duration_ms": elapsed_ms,
                            },
                        )
                        tool_parts.append(
                            types.Part.from_function_response(
                                name=call.name,
                                response={"result": capped_output},
                            )
                        )
                    history.append(types.Content(role="user", parts=tool_parts))
    except Exception:
        # Avoid leaving an orphaned turn in session history if an error aborts execution.
        del history[turn_start_len:]
        raise

    reply = "I reached the maximum number of tool calls while investigating. Please narrow the request."
    total_ms = round((time.perf_counter() - turn_started) * 1000, 1)
    _write_trace(
        session_id,
        {
            "event": "assistant_reply",
            "user": user_id,
            "reply": reply,
            "turns_used": MAX_TOOL_TURNS,
            "tool_calls_count": tool_calls_count,
            "duration_ms": total_ms,
            "max_turns_hit": True,
        },
    )
    return reply


def clear_session(session_id: str) -> None:
    """Drop in-memory conversation history for a session."""
    _SESSIONS.pop(session_id, None)


def respond(session_id: str, user: str, text: str) -> str:
    """Synchronous entry point used by run_tasks.py and chat.py."""
    return asyncio.run(_run_turn_async(session_id, user, text))
