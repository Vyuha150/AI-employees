"""Phone and WhatsApp endpoints: the live voice bot (Plivo <-> Gemini Live) and the WhatsApp webhook.

Mounted next to the API by `ai-command-center serve` under /voice and /webhooks. Needs the `voice`
extra (pipecat-ai with google + websocket support, fastapi).

Call flow:
  1. the dialer asks Plivo to call the client, with signed answer/hangup URLs for this call;
  2. the client picks up -> Plivo POSTs /voice/plivo/answer -> we reply with <Stream> XML;
  3. Plivo opens the WebSocket /voice/plivo/ws and streams the call audio both ways;
  4. Pipecat runs Gemini Live on that audio (it listens, thinks and speaks), and keeps a transcript;
  5. the bot ends the call (end_call tool or time limit) -> the transcript goes to the client caller,
     which decides the outcome, hands interested clients to the telecaller and sends the follow-up;
  6. Plivo POSTs /voice/plivo/hangup with the final status (no answer / busy are decided here).

Environment: GEMINI_API_KEY, GEMINI_LIVE_MODEL (default models/gemini-3.8-live),
GEMINI_LIVE_VOICE (default Aoede), plus the Plivo / WhatsApp variables in channels.py.
"""

# no `from __future__ import annotations`: FastAPI reads the Request/WebSocket annotations at runtime

import asyncio
import json
import logging
import os
import time
from typing import Any, Callable
from xml.sax.saxutils import escape

from .channels import parse_whatsapp_webhook, verify_meta_signature, verify_signed
from .models import Channel

log = logging.getLogger("command_center.workforce.voice")


def create_voice_app(get_workforce: Callable[[], Any], env: dict[str, str] | None = None) -> Any:
    from fastapi import FastAPI, Request, WebSocket
    from fastapi.responses import PlainTextResponse, Response

    env = dict(os.environ if env is None else env)
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    def wf() -> Any:
        w = get_workforce()
        if w is None:
            raise RuntimeError("workforce agents are not enabled")
        return w

    def ok_sig(call_id: str | None, sig: str | None) -> bool:
        return bool(call_id) and verify_signed(wf().ctx.channels.webhook_secret, call_id, sig)

    # ------------------------------------------------------------------ Plivo
    @app.post("/voice/plivo/answer")
    async def answer(request: Request) -> Response:
        call_id, sig = request.query_params.get("call_id"), request.query_params.get("sig")
        if not ok_sig(call_id, sig):
            return Response(status_code=403)
        form = await request.form()
        await asyncio.to_thread(wf().outreach.call_answered, call_id, str(form.get("CallUUID") or "") or None)
        base = wf().ctx.channels.public_base_url or ""
        ws_url = base.replace("https://", "wss://").replace("http://", "ws://") + \
            f"/voice/plivo/ws?call_id={call_id}&sig={sig}"
        xml = ('<?xml version="1.0" encoding="UTF-8"?><Response>'
               '<Stream bidirectional="true" keepCallAlive="true" contentType="audio/x-mulaw;rate=8000">'
               f"{escape(ws_url)}</Stream></Response>")
        return Response(content=xml, media_type="application/xml")

    @app.post("/voice/plivo/hangup")
    async def hangup(request: Request) -> Response:
        call_id, sig = request.query_params.get("call_id"), request.query_params.get("sig")
        if not ok_sig(call_id, sig):
            return Response(status_code=403)
        form = await request.form()
        try:
            duration = int(float(form.get("Duration") or form.get("BillDuration") or 0))
        except ValueError:
            duration = None
        await asyncio.to_thread(wf().outreach.call_hangup, call_id, plivo_status=str(form.get("CallStatus") or ""),
                                duration_seconds=duration, hangup_cause=str(form.get("HangupCause") or "") or None)
        return Response(status_code=204)

    @app.websocket("/voice/plivo/ws")
    async def stream(websocket: WebSocket) -> None:
        call_id, sig = websocket.query_params.get("call_id"), websocket.query_params.get("sig")
        if not ok_sig(call_id, sig):
            await websocket.close(code=4403)
            return
        await websocket.accept()
        try:
            await run_call(websocket, call_id, wf(), env)
        except Exception:
            log.exception("voice bot failed", extra={"call_id": call_id})

    # ------------------------------------------------------------------ WhatsApp
    @app.get("/webhooks/whatsapp")
    async def wa_verify(request: Request) -> Response:
        q = request.query_params
        token = wf().ctx.channels.whatsapp_verify_token
        if token and q.get("hub.mode") == "subscribe" and q.get("hub.verify_token") == token:
            return PlainTextResponse(q.get("hub.challenge") or "")
        return Response(status_code=403)

    @app.post("/webhooks/whatsapp")
    async def wa_receive(request: Request) -> Response:
        secret = wf().ctx.channels.whatsapp_app_secret
        body = await request.body()
        if not secret or not verify_meta_signature(secret, body, request.headers.get("x-hub-signature-256")):
            return Response(status_code=403)
        try:
            payload = json.loads(body or b"{}")
        except json.JSONDecodeError:
            return Response(status_code=400)
        for m in parse_whatsapp_webhook(payload):
            try:
                await asyncio.to_thread(wf().receive, Channel.WHATSAPP, m["from"], m["text"], provider_id=m["id"] or None)
            except Exception:
                log.exception("whatsapp message handling failed")
        return Response(status_code=200)               # Meta retries anything else

    return app


async def run_call(websocket: Any, call_id: str, workforce: Any, env: dict[str, str]) -> None:
    """One phone conversation: Plivo audio <-> Gemini Live, with a transcript for the client caller."""
    from pipecat.adapters.llm.schemas.function_schema import FunctionSchema
    from pipecat.adapters.llm.schemas.tools_schema import ToolsSchema
    from pipecat.audio.vad.silero import SileroVADAnalyzer
    from pipecat.frames.frames import EndWorkerFrame, LLMRunFrame
    from pipecat.pipeline.pipeline import Pipeline
    from pipecat.pipeline.worker import PipelineParams, PipelineWorker
    from pipecat.processors.aggregators.llm_context import LLMContext
    from pipecat.processors.aggregators.llm_response_universal import (
        LLMContextAggregatorPair,
        LLMUserAggregatorParams,
    )
    from pipecat.runner.utils import parse_telephony_websocket
    from pipecat.serializers.plivo import PlivoFrameSerializer
    from pipecat.services.google.gemini_live.llm import GeminiLiveLLMService
    from pipecat.transports.websocket.fastapi import FastAPIWebsocketParams, FastAPIWebsocketTransport
    from pipecat.workers.runner import WorkerRunner

    brief = await asyncio.to_thread(workforce.outreach.call_brief, call_id)
    _, call_data = await parse_telephony_websocket(websocket)
    serializer = PlivoFrameSerializer(stream_id=call_data["stream_id"], call_id=call_data["call_id"],
                                      auth_id=env.get("PLIVO_AUTH_ID", ""), auth_token=env.get("PLIVO_AUTH_TOKEN", ""))
    transport = FastAPIWebsocketTransport(websocket, FastAPIWebsocketParams(
        audio_in_enabled=True, audio_out_enabled=True, add_wav_header=False, serializer=serializer,
        session_timeout=brief["max_call_seconds"] + 30))

    async def end_call(params: Any) -> None:
        await params.result_callback({"status": "ending"})
        await asyncio.sleep(2.5)                               # let the goodbye finish playing
        await params.llm.push_frame(EndWorkerFrame(reason="assistant ended the call"))

    tools = ToolsSchema(standard_tools=[FunctionSchema(
        name="end_call", description="End the phone call after saying goodbye.", properties={}, required=[],
        handler=end_call)])
    llm = GeminiLiveLLMService(
        api_key=env.get("GEMINI_API_KEY", ""), tools=tools,
        settings=GeminiLiveLLMService.Settings(
            model=env.get("GEMINI_LIVE_MODEL") or "models/gemini-3.8-live",
            voice=env.get("GEMINI_LIVE_VOICE") or "Aoede",
            system_instruction=brief["system_instruction"]))
    context = LLMContext()
    user_agg, assistant_agg = LLMContextAggregatorPair(
        context, user_params=LLMUserAggregatorParams(vad_analyzer=SileroVADAnalyzer()))
    pipeline = Pipeline([transport.input(), user_agg, llm, transport.output(), assistant_agg])
    worker = PipelineWorker(pipeline, params=PipelineParams(audio_in_sample_rate=8000, audio_out_sample_rate=8000,
                                                            enable_usage_metrics=True))
    runner = WorkerRunner(handle_sigint=False)
    transcript: list[dict[str, str]] = []
    started = time.monotonic()

    @user_agg.event_handler("on_user_turn_message_added")
    async def _user(aggregator: Any, message: Any) -> None:
        if getattr(message, "content", None):
            transcript.append({"role": "client", "text": str(message.content)})

    @assistant_agg.event_handler("on_assistant_turn_stopped")
    async def _assistant(aggregator: Any, message: Any) -> None:
        if getattr(message, "content", None):
            transcript.append({"role": "assistant", "text": str(message.content)})

    @transport.event_handler("on_client_connected")
    async def _connected(t: Any, client: Any) -> None:
        context.add_message({"role": "developer", "content": brief["greeting"]})
        await worker.queue_frames([LLMRunFrame()])

    @transport.event_handler("on_client_disconnected")
    async def _disconnected(t: Any, client: Any) -> None:
        await runner.cancel()

    async def time_limit() -> None:
        await asyncio.sleep(brief["max_call_seconds"])
        log.info("call time limit reached", extra={"call_id": call_id})
        await worker.queue_frames([EndWorkerFrame(reason="time limit")])

    await runner.add_workers(worker)
    limiter = asyncio.create_task(time_limit())
    try:
        await runner.run()
    finally:
        limiter.cancel()
        await asyncio.to_thread(workforce.outreach.call_finished, call_id, transcript,
                                duration_seconds=int(time.monotonic() - started))


def mount(api_app: Any, voice_app: Any, prefixes: tuple[str, ...] = ("/voice/", "/webhooks/")) -> Callable:
    """One ASGI app: /voice/* and /webhooks/* go to the voice app, everything else to the API."""
    async def app(scope: dict, receive: Any, send: Any) -> None:
        if scope["type"] in ("http", "websocket") and str(scope.get("path", "")).startswith(prefixes):
            await voice_app(scope, receive, send)
        elif scope["type"] == "lifespan" and voice_app is not None:
            await voice_app(scope, receive, send)
        else:
            await api_app(scope, receive, send)
    return app
