"""
OpenAI-compatible endpoint so Open WebUI can chat with the Acme agent.

Open WebUI -> this file (/v1/chat/completions) -> agent.ask() -> Gemini + MCP server.
Start the MCP server first, then:  python agent/webui.py   (port 8100)

Refunds: the server asks for approval mid-call. A chat page can't answer that live,
so the call is declined, the reply says what needs approval, and typing "approve"
re-runs the previous question with approval granted.
"""

import json
import os
import time

import httpx2
import uvicorn
from mcp.client import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.types import ElicitResult
from google.genai import types
from starlette.applications import Starlette
from starlette.responses import JSONResponse, StreamingResponse
from starlette.routing import Route

from agent.agent import MODEL, URL, ask, make_llm

ROLE = os.getenv("WEBUI_ROLE", "agent")  # "viewer" for read-only
MARK = "⚠️ **Approval needed:**"
generate = make_llm()


def text_of(message) -> str:
    c = message["content"]
    return c if isinstance(c, str) else "".join(p.get("text", "") for p in c)  # Open WebUI may send parts


async def run(messages: list) -> str:
    """Answer the last user message, given the earlier text-only turns."""
    *past, last = messages
    question, approve = text_of(last), False
    if question.strip().lower() == "approve" and past and MARK in text_of(past[-1]):
        question, approve, past = text_of(past[-2]), True, past[:-2]  # re-run the question that needed approval
    history = [types.Content(role="model" if m["role"] == "assistant" else "user",
                             parts=[types.Part(text=text_of(m).split(MARK)[0])]) for m in past if m["role"] != "system"]

    needed = []

    async def decide(context, params):
        needed.append(params.message)
        return ElicitResult(action="accept", content={"approve": approve})

    headers = {"Authorization": f"Bearer {os.environ[f'MCP_{ROLE.upper()}_KEY']}"}
    async with httpx2.AsyncClient(headers=headers) as http:
        async with Client(streamable_http_client(URL, http_client=http), elicitation_callback=decide) as client:
            answer = (await ask(generate, client, history, question))["answer"]
    if needed and not approve:
        answer = f"{MARK} {needed[-1]}\n\nReply **approve** to confirm."  # drop the model's "declined" wording
    return answer


async def models(request):
    return JSONResponse({"object": "list", "data": [{"id": "acme-agent", "object": "model", "owned_by": "acme"}]})


async def chat(request):
    body = await request.json()
    try:
        answer = await run(body["messages"])
    except Exception as exc:  # show the failure in the chat instead of a blank error
        answer = f"Error: {exc}"
    base = {"id": "chatcmpl-acme", "created": int(time.time()), "model": "acme-agent"}
    if not body.get("stream"):
        return JSONResponse({**base, "object": "chat.completion", "usage": {},
                             "choices": [{"index": 0, "finish_reason": "stop",
                                          "message": {"role": "assistant", "content": answer}}]})

    def sse():  # ponytail: one chunk, not token streaming; the agent loop only has the final text
        for delta, reason in (({"role": "assistant", "content": answer}, None), ({}, "stop")):
            chunk = {**base, "object": "chat.completion.chunk",
                     "choices": [{"index": 0, "delta": delta, "finish_reason": reason}]}
            yield f"data: {json.dumps(chunk)}\n\n"
        yield "data: [DONE]\n\n"

    return StreamingResponse(sse(), media_type="text/event-stream")


app = Starlette(routes=[Route("/v1/models", models), Route("/v1/chat/completions", chat, methods=["POST"])])

if __name__ == "__main__":
    print(f"Acme agent for Open WebUI: role={ROLE}, model={MODEL}")
    uvicorn.run(app, host=os.getenv("WEBUI_HOST", "127.0.0.1"), port=8100)
