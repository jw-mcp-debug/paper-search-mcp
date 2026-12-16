#!/usr/bin/env python3
"""Check whether a chat model can drive paper-search-mcp as an agent.

Runs the loop that a LibreChat agent runs: the server's tools go to the model as
OpenAI-style functions (annotations dropped, as LibreChat drops them), every tool
call the model makes is executed against the MCP server, and its result goes
back to the model, until the model answers in text or the round limit is hit.

The report says what decides whether the model is usable for the research agent:
did it call tools at all, were the arguments valid against the schemas, did it
write tool calls as plain text instead (a common failure of open models behind
some providers), and did it end with an answer.

    export OPENROUTER_KEY=sk-or-...
    python scripts/test_model_agent.py --mcp https://<deployment>/mcp
    python scripts/test_model_agent.py --mcp stdio      # starts the server locally

Defaults to qwen/qwen3.8-27b:free on OpenRouter; --model and --base-url point it
at any other OpenAI-compatible endpoint (Ollama: --base-url
http://localhost:11434/v1 --model qwen3.8:27b, any non-empty key).

Exit code 0 means: at least one valid tool call, no tool call written as text,
and a final answer. Anything else exits 1.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
import time
from contextlib import asynccontextmanager
from typing import Any, Dict, List

import httpx
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamablehttp_client

DEFAULT_MODEL = "qwen/qwen3.8-27b:free"
DEFAULT_BASE_URL = "https://openrouter.ai/api/v1"
DEFAULT_PROMPT = (
    "Ich schreibe eine Bachelorarbeit über den Brandschutz von Brettsperrholz "
    "(cross-laminated timber). Finde zwei Fachbücher im BHT-Bibliothekskatalog und "
    "drei aktuelle Fachartikel. Nenne zu jedem Titel die Fundstelle."
)

# Tool calls that a model wrote into its text instead of the tool_calls field.
TEXT_TOOL_CALL = re.compile(r"<tool_call>|<function=|\"name\"\s*:\s*\"[a-z_]+\"\s*,\s*\"arguments\"", re.I)


@asynccontextmanager
async def mcp_session(target: str, enabled_tools: str | None):
    if target == "stdio":
        env = dict(os.environ)
        env.pop("PORT", None)  # PORT would switch the server to HTTP
        if enabled_tools:
            env["PAPER_SEARCH_MCP_ENABLED_TOOLS"] = enabled_tools
        params = StdioServerParameters(command=sys.executable, args=["-m", "paper_search_mcp.server"], env=env)
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                yield session
    else:
        async with streamablehttp_client(target, timeout=180, sse_read_timeout=600) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                yield session


def as_functions(tools) -> List[Dict[str, Any]]:
    return [
        {
            "type": "function",
            "function": {
                "name": tool.name,
                "description": tool.description or "",
                "parameters": tool.inputSchema or {"type": "object", "properties": {}},
            },
        }
        for tool in tools
    ]


def check_arguments(raw: str, schema: Dict[str, Any]) -> tuple[Dict[str, Any] | None, List[str]]:
    """Parse a tool call's arguments and list what is wrong with them."""
    try:
        args = json.loads(raw or "{}")
    except ValueError as exc:
        return None, [f"Argumente sind kein JSON: {exc}"]
    if not isinstance(args, dict):
        return None, ["Argumente sind kein JSON-Objekt"]
    problems = []
    properties = schema.get("properties", {})
    missing = [key for key in schema.get("required", []) if key not in args]
    unknown = [key for key in args if properties and key not in properties]
    if missing:
        problems.append(f"Pflichtfelder fehlen: {', '.join(missing)}")
    if unknown:
        problems.append(f"Unbekannte Felder: {', '.join(unknown)}")
    return args, problems


def chat(client: httpx.Client, base_url: str, payload: Dict[str, Any], retries: int) -> Dict[str, Any]:
    for attempt in range(retries + 1):
        response = client.post(f"{base_url.rstrip('/')}/chat/completions", json=payload)
        if response.status_code == 429 and attempt < retries:
            wait = int(response.headers.get("retry-after", 0) or 0) or 15 * (attempt + 1)
            print(f"  429 Rate-Limit, warte {wait}s …", file=sys.stderr)
            time.sleep(wait)
            continue
        if response.status_code >= 400:
            raise RuntimeError(f"HTTP {response.status_code}: {response.text[:500]}")
        body = response.json()
        if "error" in body:
            raise RuntimeError(f"API-Fehler: {json.dumps(body['error'], ensure_ascii=False)[:500]}")
        return body
    raise RuntimeError("Rate-Limit nicht abgeklungen")


async def run(args: argparse.Namespace) -> int:
    key = os.environ.get(args.key_env)
    if not key:
        print(f"{args.key_env} ist nicht gesetzt.", file=sys.stderr)
        return 2

    instructions = open(args.instructions, encoding="utf-8").read() if args.instructions else None
    messages: List[Dict[str, Any]] = ([{"role": "system", "content": instructions}] if instructions else [])
    messages.append({"role": "user", "content": args.prompt})

    calls: List[Dict[str, Any]] = []
    text_calls = 0
    final_text = None
    usage_total = {"prompt_tokens": 0, "completion_tokens": 0}

    headers = {"Authorization": f"Bearer {key}", "X-Title": "paper-search-mcp agent test"}
    async with mcp_session(args.mcp, args.enabled_tools) as session:
        tools = (await session.list_tools()).tools
        schemas = {tool.name: tool.inputSchema or {} for tool in tools}
        functions = as_functions(tools)
        print(f"MCP: {len(tools)} Tools · Modell: {args.model}")

        with httpx.Client(headers=headers, timeout=args.timeout) as client:
            for round_no in range(1, args.max_rounds + 1):
                body = chat(client, args.base_url, {
                    "model": args.model,
                    "messages": messages,
                    "tools": functions,
                    "tool_choice": "auto",
                }, args.retries)
                for k in usage_total:
                    usage_total[k] += (body.get("usage") or {}).get(k, 0) or 0
                message = body["choices"][0]["message"]
                content = message.get("content") or ""
                tool_calls = message.get("tool_calls") or []

                if TEXT_TOOL_CALL.search(content):
                    text_calls += 1
                    print(f"[{round_no}] Tool-Aufruf als Text statt im tool_calls-Feld:\n  {content[:300]}")

                if not tool_calls:
                    final_text = content
                    break

                messages.append({"role": "assistant", "content": content or None, "tool_calls": tool_calls})
                for call in tool_calls:
                    name = call["function"]["name"]
                    raw = call["function"].get("arguments") or "{}"
                    entry = {"round": round_no, "tool": name, "arguments": raw, "problems": []}
                    if name not in schemas:
                        entry["problems"].append("Tool existiert nicht")
                        result_text = f"Fehler: Tool {name} existiert nicht."
                    else:
                        parsed, entry["problems"] = check_arguments(raw, schemas[name])
                        if parsed is None:
                            result_text = "Fehler: " + "; ".join(entry["problems"])
                        else:
                            started = time.monotonic()
                            try:
                                result = await session.call_tool(name, parsed)
                                result_text = "".join(getattr(b, "text", "") for b in result.content)
                                entry["is_error"] = bool(getattr(result, "isError", False))
                            except Exception as exc:  # the model should see the failure, as in LibreChat
                                result_text = f"Fehler beim Tool-Aufruf: {exc}"
                                entry["is_error"] = True
                            entry["seconds"] = round(time.monotonic() - started, 1)
                    entry["result_chars"] = len(result_text)
                    calls.append(entry)
                    flag = "OK" if not entry["problems"] and not entry.get("is_error") else "PROBLEM"
                    print(f"[{round_no}] {flag} {name}({raw[:200]})"
                          + (f" — {'; '.join(entry['problems'])}" if entry["problems"] else "")
                          + (" — Tool meldete Fehler" if entry.get("is_error") else ""))
                    messages.append({"role": "tool", "tool_call_id": call["id"], "content": result_text})

    valid = [c for c in calls if not c["problems"]]
    print("\n=== Ergebnis ===")
    print(f"Tool-Aufrufe: {len(calls)} (gültig: {len(valid)}, fehlerhaft: {len(calls) - len(valid)})")
    print(f"Verwendete Tools: {', '.join(sorted({c['tool'] for c in calls})) or '—'}")
    print(f"Tool-Aufrufe als Text: {text_calls}")
    print(f"Tokens: {usage_total['prompt_tokens']} Prompt, {usage_total['completion_tokens']} Antwort")
    if final_text is None:
        print(f"Keine Schlussantwort nach {args.max_rounds} Runden.")
    else:
        print("Schlussantwort:\n" + final_text)

    if args.json:
        with open(args.json, "w", encoding="utf-8") as fh:
            json.dump({"model": args.model, "calls": calls, "text_tool_calls": text_calls,
                       "usage": usage_total, "final": final_text}, fh, ensure_ascii=False, indent=2)

    passed = bool(valid) and text_calls == 0 and bool(final_text)
    print("\nBESTANDEN" if passed else "\nNICHT BESTANDEN")
    return 0 if passed else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--mcp", required=True, help="MCP-URL (…/mcp) oder 'stdio' für einen lokalen Server")
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL)
    parser.add_argument("--key-env", default="OPENROUTER_KEY", help="Umgebungsvariable mit dem API-Schlüssel")
    parser.add_argument("--prompt", default=DEFAULT_PROMPT)
    parser.add_argument("--instructions", help="Datei mit den Agent-Anweisungen (Systemprompt), z. B. aus LibreChat")
    parser.add_argument("--enabled-tools", help="nur bei stdio: setzt PAPER_SEARCH_MCP_ENABLED_TOOLS")
    parser.add_argument("--max-rounds", type=int, default=8)
    parser.add_argument("--retries", type=int, default=3, help="Wiederholungen bei HTTP 429")
    parser.add_argument("--timeout", type=float, default=300)
    parser.add_argument("--json", help="Protokoll zusätzlich als JSON schreiben")
    return asyncio.run(run(parser.parse_args()))


if __name__ == "__main__":
    sys.exit(main())
