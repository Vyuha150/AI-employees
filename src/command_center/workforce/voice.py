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
import threading
import time
from contextlib import asynccontextmanager
from typing import Any, Callable
from xml.sax.saxutils import escape

from .channels import live_model, parse_whatsapp_webhook, verify_meta_signature, verify_signed
from .models import Channel

log = logging.getLogger("command_center.workforce.voice")


SILENCE_SECONDS = 8.0                                  # quiet after the assistant has finished speaking
SILENCE_PROMPTS = (                                    # what the model is told each time; then the call is ended
    "(The client has been silent. In one short sentence, ask whether they can hear you.)",
    "(The client is still silent. Say you will try again another time, say goodbye, and call end_call.)",
)


def prewarm() -> None:
    """Load the speech libraries and the voice-detection model once, before the first call. They take
    seconds to import; left to the first call, the client hears silence after picking up."""
    started = time.monotonic()
    try:
        from pipecat.audio.turn.smart_turn import local_smart_turn_v3  # noqa: F401
        from pipecat.audio.vad.silero import SileroVADAnalyzer
        from pipecat.pipeline import pipeline, worker  # noqa: F401
        from pipecat.processors.aggregators import llm_response_universal  # noqa: F401
        from pipecat.runner import utils  # noqa: F401
        from pipecat.serializers import plivo  # noqa: F401
        from pipecat.services.google.gemini_live import llm  # noqa: F401
        from pipecat.transports.websocket import fastapi  # noqa: F401
        from pipecat.workers import runner  # noqa: F401
        SileroVADAnalyzer()
    except Exception:                                  # calls still work, the first one is just slower
        log.warning("voice libraries could not be loaded ahead of the first call", exc_info=True)
        return
    log.info("voice libraries ready", extra={"seconds": round(time.monotonic() - started, 1)})


def create_voice_app(get_workforce: Callable[[], Any], env: dict[str, str] | None = None) -> Any:
    from fastapi import FastAPI, Request, WebSocket
    from fastapi.responses import PlainTextResponse, Response

    env = dict(os.environ if env is None else env)

    @asynccontextmanager
    async def lifespan(_app: Any) -> Any:
        _app.state.prewarm = threading.Thread(target=prewarm, name="voice-prewarm", daemon=True)
        _app.state.prewarm.start()                     # in the background: the API is up at once
        yield

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)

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
        if not wf().ctx.settings.whatsapp_enabled:
            return Response(status_code=404)
        q = request.query_params
        token = wf().ctx.channels.whatsapp_verify_token
        if token and q.get("hub.mode") == "subscribe" and q.get("hub.verify_token") == token:
            return PlainTextResponse(q.get("hub.challenge") or "")
        return Response(status_code=403)

    @app.post("/webhooks/whatsapp")
    async def wa_receive(request: Request) -> Response:
        if not wf().ctx.settings.whatsapp_enabled:
            return Response(status_code=404)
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


def _after_goodbye_filter() -> Any:
    """Sits after the model. Once the call is ending, anything said after the goodbye is dropped: the model
    otherwise adds lines such as "The call has now ended". If it had not spoken yet, the goodbye still goes out."""
    from pipecat.frames.frames import InputTextRawFrame, InterruptionFrame, TTSAudioRawFrame, TTSTextFrame
    from pipecat.processors.frame_processor import FrameProcessor

    class AfterGoodbyeFilter(FrameProcessor):
        def __init__(self) -> None:
            super().__init__()
            self.spoke = False                         # the assistant has spoken since the client last did
            self.muted = False

        def call_is_ending(self) -> None:
            self.muted = self.spoke

        async def process_frame(self, frame: Any, direction: Any) -> None:
            await super().process_frame(frame, direction)
            if isinstance(frame, InterruptionFrame):
                self.spoke = False
            elif isinstance(frame, InputTextRawFrame):
                return                                 # our own note to the model, not something that was said
            elif isinstance(frame, (TTSAudioRawFrame, TTSTextFrame)):
                if self.muted:
                    return
                self.spoke = True
            await self.push_frame(frame, direction)

    return AfterGoodbyeFilter()


class CallSession:
    """Everything one phone conversation needs, built before any audio flows (and testable without a call)."""

    def __init__(self, websocket: Any, call_id: str, call_data: dict[str, Any], brief: dict[str, Any],
                 env: dict[str, str]):
        from pipecat.adapters.llm.schemas.function_schema import FunctionSchema
        from pipecat.adapters.llm.schemas.tools_schema import ToolsSchema
        from pipecat.audio.vad.silero import SileroVADAnalyzer
        from pipecat.frames.frames import (
            EndWorkerFrame,
            FunctionCallResultProperties,
            InputTextRawFrame,
            LLMRunFrame,
        )
        from pipecat.pipeline.pipeline import Pipeline
        from pipecat.pipeline.worker import PipelineParams, PipelineWorker
        from pipecat.processors.aggregators.llm_context import LLMContext
        from pipecat.processors.aggregators.llm_response_universal import (
            LLMContextAggregatorPair,
            LLMUserAggregatorParams,
        )
        from pipecat.serializers.plivo import PlivoFrameSerializer
        from pipecat.services.google.gemini_live.llm import GeminiLiveLLMService
        from pipecat.transports.websocket.fastapi import FastAPIWebsocketParams, FastAPIWebsocketTransport
        from pipecat.workers.runner import WorkerRunner

        self.call_id, self.brief = call_id, brief
        self.transcript: list[dict[str, str]] = []
        self._end_frame = EndWorkerFrame
        auth_id, auth_token = env.get("PLIVO_AUTH_ID") or None, env.get("PLIVO_AUTH_TOKEN") or None
        serializer = PlivoFrameSerializer(
            stream_id=call_data["stream_id"], call_id=call_data.get("call_id"), auth_id=auth_id, auth_token=auth_token,
            # hanging up through Plivo's API needs the account keys; without them the stream just closes
            params=PlivoFrameSerializer.InputParams(auto_hang_up=bool(auth_id and auth_token)))
        self.transport = FastAPIWebsocketTransport(websocket, FastAPIWebsocketParams(
            audio_in_enabled=True, audio_out_enabled=True, add_wav_header=False, serializer=serializer,
            session_timeout=brief["max_call_seconds"] + 30))

        self.after_goodbye = _after_goodbye_filter()
        self.quiet_times = 0

        async def end_call(params: Any) -> None:
            self.after_goodbye.call_is_ending()
            # run_llm=False: the goodbye was already said; speaking again would repeat it
            await params.result_callback({"status": "ending"},
                                         properties=FunctionCallResultProperties(run_llm=False))
            await asyncio.sleep(2.5)                           # let the goodbye finish playing
            await params.llm.push_frame(EndWorkerFrame(reason="assistant ended the call"))

        self.tools = ToolsSchema(standard_tools=[FunctionSchema(
            name="end_call", description="End the phone call after saying goodbye.", properties={}, required=[],
            handler=end_call)])
        self.llm = GeminiLiveLLMService(
            api_key=env.get("GEMINI_API_KEY", ""), tools=self.tools,
            settings=GeminiLiveLLMService.Settings(
                model=live_model(env),
                voice=env.get("GEMINI_LIVE_VOICE") or "Aoede",
                system_instruction=brief["system_instruction"]))
        self.context = LLMContext()
        self.user_agg, self.assistant_agg = LLMContextAggregatorPair(
            self.context, user_params=LLMUserAggregatorParams(
                vad_analyzer=SileroVADAnalyzer(), user_idle_timeout=SILENCE_SECONDS))
        self.pipeline = Pipeline([self.transport.input(), self.user_agg, self.llm, self.after_goodbye,
                                  self.transport.output(), self.assistant_agg])
        self.worker = PipelineWorker(self.pipeline, params=PipelineParams(
            audio_in_sample_rate=8000, audio_out_sample_rate=8000, enable_usage_metrics=True))
        self.runner = WorkerRunner(handle_sigint=False)

        @self.user_agg.event_handler("on_user_turn_message_added")
        async def _user(aggregator: Any, message: Any) -> None:
            self.quiet_times = 0
            self.add_turn("client", message)

        @self.user_agg.event_handler("on_user_turn_idle")
        async def _quiet(aggregator: Any) -> None:
            self.quiet_times += 1
            if self.quiet_times > len(SILENCE_PROMPTS):
                await self.worker.queue_frames([EndWorkerFrame(reason="the client stayed silent")])
                return
            await self.worker.queue_frames([InputTextRawFrame(text=SILENCE_PROMPTS[self.quiet_times - 1])])

        @self.assistant_agg.event_handler("on_assistant_turn_stopped")
        async def _assistant(aggregator: Any, message: Any) -> None:
            self.add_turn("assistant", message)

        @self.transport.event_handler("on_client_connected")
        async def _connected(t: Any, client: Any) -> None:
            self.context.add_message({"role": "developer", "content": brief["greeting"]})
            await self.worker.queue_frames([LLMRunFrame()])

        @self.transport.event_handler("on_client_disconnected")
        async def _disconnected(t: Any, client: Any) -> None:
            await self.runner.cancel()

    def add_turn(self, role: str, message: Any) -> None:
        content = getattr(message, "content", None)
        if isinstance(message, dict):
            content = message.get("content")
        if isinstance(content, list):                          # multi-part messages: keep the text parts
            content = " ".join(str(p.get("text", "")) for p in content if isinstance(p, dict))
        if content and str(content).strip():
            self.transcript.append({"role": role, "text": str(content).strip()})

    async def run(self) -> None:
        async def time_limit() -> None:
            await asyncio.sleep(self.brief["max_call_seconds"])
            log.info("call time limit reached", extra={"call_id": self.call_id})
            await self.worker.queue_frames([self._end_frame(reason="time limit")])

        await self.runner.add_workers(self.worker)
        limiter = asyncio.create_task(time_limit())
        try:
            await self.runner.run()
        finally:
            limiter.cancel()


async def run_call(websocket: Any, call_id: str, workforce: Any, env: dict[str, str]) -> None:
    """One phone conversation: Plivo audio <-> Gemini Live, with a transcript for the client caller."""
    from pipecat.runner.utils import parse_telephony_websocket

    started = time.monotonic()
    session: CallSession | None = None
    try:
        brief = await asyncio.to_thread(workforce.outreach.call_brief, call_id)
        _, call_data = await parse_telephony_websocket(websocket)
        session = CallSession(websocket, call_id, call_data, brief, env)
        await session.run()
    finally:
        # always hand over what was said, even if the bot crashed mid-call
        await asyncio.to_thread(workforce.outreach.call_finished, call_id, session.transcript if session else [],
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
