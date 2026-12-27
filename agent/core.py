"""Core Gemini + MCP stdio agent for Veldra Incident Response."""
from __future__ import annotations

import asyncio
import os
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

# In-memory conversation history per session_id
_SESSIONS: dict[str, list[types.Content]] = {}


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
    if t == "integer":
        return types.Schema(type=types.Type.INTEGER, description=schema.get("description"))
    if t == "number":
        return types.Schema(type=types.Type.NUMBER, description=schema.get("description"))
    if t == "boolean":
        return types.Schema(type=types.Type.BOOLEAN, description=schema.get("description"))
    return types.Schema(type=types.Type.STRING, description=schema.get("description"))


async def _run_turn_async(session_id: str, user_id: str, text: str) -> str:
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY is not set. Add it to .env or your environment.")
    model_name = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")
    client = genai.Client(api_key=api_key)

    history = _SESSIONS.setdefault(session_id, [])
    history.append(
        types.Content(
            role="user",
            parts=[types.Part.from_text(text=f"[user={user_id}] {text}")],
        )
    )

    server_params = StdioServerParameters(
        command=sys.executable,
        args=[str(SERVER_SCRIPT)],
        env=_mcp_env(),
    )

    async with stdio_client(server_params) as (read, write):
        async with ClientSession(read, write) as mcp_session:
            await mcp_session.initialize()
            listed = await mcp_session.list_tools()

            decls = [
                types.FunctionDeclaration(
                    name=tool.name,
                    description=tool.description or "",
                    parameters=_json_schema_to_genai(tool.inputSchema),
                )
                for tool in listed.tools
            ]
            config = types.GenerateContentConfig(
                system_instruction=SYSTEM_PROMPT,
                tools=[types.Tool(function_declarations=decls)],
                temperature=0.0,
            )
            for _ in range(MAX_TOOL_TURNS):
                response = None
                for attempt in range(5):
                    try:
                        response = client.models.generate_content(
                            model=model_name,
                            contents=history,
                            config=config,
                        )
                        break
                    except errors.APIError as exc:
                        if exc.code in (429, 500, 503) and attempt < 4:
                            time.sleep(15 * (attempt + 1))
                            continue
                        raise
                
                candidate = response.candidates[0]
                model_content = candidate.content
                history.append(model_content)

                fn_calls = [p.function_call for p in (model_content.parts or []) if p.function_call]
                if not fn_calls:
                    reply = "".join(p.text for p in (model_content.parts or []) if p.text).strip()
                    return reply or "(no response)"

                tool_parts: list[types.Part] = []
                for call in fn_calls:
                    args = dict(call.args) if call.args else {}
                    res = await mcp_session.call_tool(call.name, args)
                    output_text = "\n".join(
                        c.text for c in res.content if getattr(c, "type", None) == "text"
                    )
                    tool_parts.append(
                        types.Part.from_function_response(
                            name=call.name,
                            response={"result": output_text},
                        )
                    )
                history.append(types.Content(role="user", parts=tool_parts))

    return "I reached the maximum number of tool calls while investigating. Please narrow the request."


def respond(session_id: str, user: str, text: str) -> str:
    """Synchronous entry point used by run_tasks.py and chat.py."""
    return asyncio.run(_run_turn_async(session_id, user, text))