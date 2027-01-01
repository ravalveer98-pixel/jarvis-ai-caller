from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Query, Request, WebSocket
from fastapi.responses import FileResponse, HTMLResponse, Response
from fastapi.staticfiles import StaticFiles

from app.ai_engine import analyze_transcript, generate_turn_reply, relay_live_voice_stream
from app.config import Settings, get_settings
from app.db import JarvisDB, utc_now
from app.models import (
    OutboundCallRequest,
    SimulateEndRequest,
    SimulateMessageRequest,
    SimulateStartRequest,
    TaskStatusUpdate,
)
from app.task_runner import execute_post_call_tasks
from app.telephony import (
    build_incoming_xml,
    build_outbound_message_xml,
    build_urgent_brief_xml,
    place_outbound_call,
    trigger_urgent_owner_call,
)

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"

_db_cache: dict[str, JarvisDB] = {}


def get_db(settings: Settings = Depends(get_settings)) -> JarvisDB:
    path = settings.database_path
    if path not in _db_cache:
        _db_cache[path] = JarvisDB(path)
    return _db_cache[path]


def create_app() -> FastAPI:
    app = FastAPI(title="Jarvis AI Call Assistant", version="0.2.0")

    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/", response_class=HTMLResponse)
    async def dashboard() -> Response:
        index_path = STATIC_DIR / "index.html"
        if index_path.exists():
            return FileResponse(index_path)
        return HTMLResponse("<h1>Jarvis AI Call Assistant</h1><p>Dashboard UI not found.</p>")

    @app.get("/api/health")
    async def health(settings: Settings = Depends(get_settings)) -> dict[str, Any]:
        return {
            "status": "ok",
            "app": settings.app_name,
            "provider": settings.telephony_provider,
            "active_ai": settings.active_ai_provider,
            "default_language": settings.default_language,
            "supported_languages": ["auto", "hi", "gu", "en"],
            "owner_name": settings.owner_name,
            "gemini_configured": settings.has_gemini_key,
            "openai_configured": settings.has_openai_key,
            "plivo_configured": settings.has_plivo_credentials,
            "twilio_configured": settings.has_twilio_credentials,
            "webhook_configured": bool(settings.work_webhook_url),
            "owner_phone_configured": bool(settings.owner_phone_number),
            "endpoints": {
                "incoming_call": f"{settings.public_base_url.rstrip('/')}/telephony/incoming-call",
                "outbound_answer": f"{settings.public_base_url.rstrip('/')}/telephony/outbound-answer",
                "call_status": f"{settings.public_base_url.rstrip('/')}/telephony/call-status",
                "media_stream": f"{settings.ws_base_url}/ws/media-stream",
            },
        }

    # --- Telephony webhooks (Plivo / Twilio) ---

    @app.api_route("/telephony/incoming-call", methods=["GET", "POST"])
    async def incoming_call(
        request: Request,
        settings: Settings = Depends(get_settings),
        db: JarvisDB = Depends(get_db),
    ) -> Response:
        form: dict[str, Any] = {}
        if request.method == "POST":
            try:
                form = dict(await request.form())
            except Exception:
                form = {}
        params = {**dict(request.query_params), **form}

        provider = settings.telephony_provider
        if "CallUUID" in params and provider == "simulator":
            provider = "plivo"
        elif "CallSid" in params and provider == "simulator":
            provider = "twilio"

        external_id = str(params.get("CallUUID") or params.get("CallSid") or "") or None
        caller_number = str(params.get("From") or params.get("caller") or "unknown")
        lang = str(params.get("lang") or settings.default_language)
        if lang not in ("auto", "hi", "gu", "en"):
            lang = "auto"

        call = db.create_call(
            provider=provider,
            caller_number=caller_number,
            external_call_id=external_id,
            direction="inbound",
            language=lang,
        )
        db.append_transcript(call["id"], "jarvis", settings.jarvis_greeting)

        stream_url = f"{settings.ws_base_url}/ws/media-stream/{call['id']}"
        xml = build_incoming_xml(
            provider=provider if provider in ("plivo", "twilio") else "plivo",
            stream_url=stream_url,
            greeting=settings.jarvis_greeting,
            call_id=call["id"],
            language=lang,
        )
        return Response(content=xml, media_type="application/xml")

    @app.api_route("/telephony/outbound-answer", methods=["GET", "POST"])
    async def outbound_answer(
        call_id: str = Query(default=""),
        lang: str = Query(default="hi"),
        mode: str = Query(default="speak_message"),
        settings: Settings = Depends(get_settings),
        db: JarvisDB = Depends(get_db),
    ) -> Response:
        call = db.get_call(call_id) if call_id else None
        message = (call or {}).get("script_message") or settings.jarvis_greeting
        provider = settings.telephony_provider if settings.telephony_provider in ("plivo", "twilio") else "plivo"
        safe_mode = "ai_conversation" if mode == "ai_conversation" else "speak_message"
        stream_url = f"{settings.ws_base_url}/ws/media-stream/{call_id}" if call_id else ""
        xml = build_outbound_message_xml(
            provider=provider,
            message=message,
            language=lang,
            mode=safe_mode,  # type: ignore[arg-type]
            stream_url=stream_url,
            call_id=call_id,
        )
        return Response(content=xml, media_type="application/xml")

    @app.api_route("/telephony/urgent-brief", methods=["GET", "POST"])
    async def urgent_brief(
        caller: str = Query(default="unknown"),
        reason: str = Query(default="Urgent matter"),
        summary: str = Query(default="Please check your Jarvis dashboard."),
        lang: str = Query(default="en"),
        settings: Settings = Depends(get_settings),
    ) -> Response:
        provider = settings.telephony_provider if settings.telephony_provider in ("plivo", "twilio") else "plivo"
        xml = build_urgent_brief_xml(
            provider=provider,
            owner_name=settings.owner_name,
            caller_number=caller,
            reason=reason,
            summary=summary,
            language=lang,
        )
        return Response(content=xml, media_type="application/xml")

    @app.post("/telephony/call-status")
    async def call_status(
        request: Request,
        settings: Settings = Depends(get_settings),
        db: JarvisDB = Depends(get_db),
    ) -> dict[str, Any]:
        try:
            form = dict(await request.form())
        except Exception:
            form = {}
        params = {**dict(request.query_params), **form}

        call_id = params.get("call_id")
        external_id = params.get("CallUUID") or params.get("CallSid")
        call = db.get_call(str(call_id)) if call_id else None
        if not call and external_id:
            call = db.find_call_by_external_id(str(external_id))
        if not call:
            return {"ok": False, "detail": "Call not found"}

        analysis = await analyze_transcript(settings, call["transcript"])
        call = db.update_call(
            call["id"],
            status="completed",
            urgency=analysis.urgency,
            urgency_reason=analysis.urgency_reason,
            summary=analysis.summary,
            sentiment=analysis.sentiment,
            ended_at=utc_now(),
        )
        if analysis.should_call_owner and not call["owner_notified"]:
            await trigger_urgent_owner_call(
                settings=settings,
                db=db,
                call_id=call["id"],
                caller_number=call["caller_number"],
                reason=analysis.urgency_reason or "Urgent call detected post-call",
                summary=analysis.summary,
                urgency=analysis.urgency,
                language=analysis.detected_language,
            )

        tasks = await execute_post_call_tasks(settings, db, call, analysis)
        return {"ok": True, "call_id": call["id"], "analysis": analysis.model_dump(), "tasks_created": len(tasks)}

    @app.websocket("/ws/media-stream/{call_id}")
    async def media_stream(
        websocket: WebSocket,
        call_id: str,
        settings: Settings = Depends(get_settings),
    ) -> None:
        await websocket.accept()
        db = get_db(settings)
        call = db.get_call(call_id)
        if not call:
            call = db.create_call(
                provider=settings.telephony_provider,
                caller_number="unknown",
                call_id=call_id,
                language=settings.default_language,
            )
        try:
            await relay_live_voice_stream(
                websocket=websocket,
                settings=settings,
                db=db,
                call_id=call["id"],
                caller_number=call["caller_number"],
                language=call.get("language") or settings.default_language,
                outbound_brief=call.get("script_message") or "",
            )
        finally:
            refreshed = db.get_call(call["id"])
            if refreshed and refreshed["status"] == "active":
                analysis = await analyze_transcript(settings, refreshed["transcript"])
                refreshed = db.update_call(
                    call["id"],
                    status="completed",
                    urgency=analysis.urgency,
                    urgency_reason=analysis.urgency_reason,
                    summary=analysis.summary,
                    sentiment=analysis.sentiment,
                    ended_at=utc_now(),
                )
                await execute_post_call_tasks(settings, db, refreshed, analysis)

    # --- Outbound Call Anyone API ("talk my words") ---

    @app.post("/api/calls/outbound")
    async def create_outbound_call(
        body: OutboundCallRequest,
        settings: Settings = Depends(get_settings),
        db: JarvisDB = Depends(get_db),
    ) -> dict[str, Any]:
        combined_message = body.message.strip()
        if body.custom_instructions.strip():
            combined_message = f"{combined_message}\nAdditional instruction: {body.custom_instructions.strip()}"

        result = await place_outbound_call(
            settings=settings,
            db=db,
            to_number=body.to_number.strip(),
            message=combined_message,
            recipient_name=body.recipient_name.strip(),
            language=body.language,
            mode=body.mode,
        )
        return result

    # --- Local Call Simulator API ---

    @app.post("/api/simulator/start")
    async def simulator_start(
        body: SimulateStartRequest,
        settings: Settings = Depends(get_settings),
        db: JarvisDB = Depends(get_db),
    ) -> dict[str, Any]:
        lang = body.language or settings.default_language
        greeting_map = {
            "hi": f"नमस्ते! मैं जार्विस बोल रहा हूँ, {settings.owner_name} का AI असिस्टेंट। मैं आपकी क्या मदद कर सकता हूँ?",
            "gu": f"નમસ્તે! હું જાર્વિસ બોલું છું, {settings.owner_name} નો AI આસિસ્ટન્ટ. હું તમારી શું મદદ કરી શકું?",
            "en": settings.jarvis_greeting,
            "auto": settings.jarvis_greeting,
        }
        greeting = greeting_map.get(lang, settings.jarvis_greeting)
        call = db.create_call(
            provider="simulator",
            caller_number=body.caller_number,
            caller_name=body.caller_name,
            direction="inbound",
            language=lang,
        )
        call = db.append_transcript(call["id"], "jarvis", greeting)
        return {"call": call, "greeting": greeting}

    @app.post("/api/simulator/{call_id}/message")
    async def simulator_message(
        call_id: str,
        body: SimulateMessageRequest,
        settings: Settings = Depends(get_settings),
        db: JarvisDB = Depends(get_db),
    ) -> dict[str, Any]:
        call = db.get_call(call_id)
        if not call:
            raise HTTPException(status_code=404, detail="Call not found")

        lang = body.language if body.language != "auto" else call.get("language", "auto")
        call = db.append_transcript(call_id, "caller", body.text)
        reply, is_urgent, urgency, reason, detected_lang = await generate_turn_reply(
            settings=settings,
            transcript=call["transcript"],
            latest_text=body.text,
            language=lang,
            outbound_brief=call.get("script_message", ""),
        )
        call = db.append_transcript(call_id, "jarvis", reply)
        if detected_lang and call.get("language") == "auto":
            call = db.update_call(call_id, language=detected_lang)

        escalation = None
        if is_urgent and not call["owner_notified"]:
            esc_result = await trigger_urgent_owner_call(
                settings=settings,
                db=db,
                call_id=call_id,
                caller_number=call["caller_number"],
                reason=reason,
                summary=body.text[:240],
                urgency=urgency,
                language=detected_lang,
            )
            escalation = esc_result.model_dump()
            call = db.get_call(call_id) or call

        return {
            "reply": reply,
            "detected_language": detected_lang,
            "urgent": is_urgent,
            "urgency": urgency,
            "escalation": escalation,
            "call": call,
        }

    @app.post("/api/simulator/{call_id}/end")
    async def simulator_end(
        call_id: str,
        body: SimulateEndRequest | None = None,
        settings: Settings = Depends(get_settings),
        db: JarvisDB = Depends(get_db),
    ) -> dict[str, Any]:
        call = db.get_call(call_id)
        if not call:
            raise HTTPException(status_code=404, detail="Call not found")

        analysis = await analyze_transcript(settings, call["transcript"])
        call = db.update_call(
            call_id,
            status="completed",
            urgency=analysis.urgency,
            urgency_reason=analysis.urgency_reason,
            summary=analysis.summary,
            sentiment=analysis.sentiment,
            language=analysis.detected_language,
            ended_at=utc_now(),
        )

        escalation = None
        if analysis.should_call_owner and not call["owner_notified"]:
            esc = await trigger_urgent_owner_call(
                settings=settings,
                db=db,
                call_id=call_id,
                caller_number=call["caller_number"],
                reason=analysis.urgency_reason or "Urgent matter detected",
                summary=analysis.summary,
                urgency=analysis.urgency,
                language=analysis.detected_language,
            )
            escalation = esc.model_dump()
            call = db.get_call(call_id) or call

        run_tasks = True if body is None else body.run_tasks
        tasks = await execute_post_call_tasks(settings, db, call, analysis) if run_tasks else []
        return {
            "call": call,
            "analysis": analysis.model_dump(),
            "escalation": escalation,
            "tasks": tasks,
        }

    # --- Dashboard REST API ---

    @app.get("/api/calls")
    async def list_calls(db: JarvisDB = Depends(get_db)) -> list[dict[str, Any]]:
        return db.list_calls()

    @app.get("/api/calls/{call_id}")
    async def get_call(call_id: str, db: JarvisDB = Depends(get_db)) -> dict[str, Any]:
        call = db.get_call(call_id)
        if not call:
            raise HTTPException(status_code=404, detail="Call not found")
        return call

    @app.get("/api/escalations")
    async def list_escalations(db: JarvisDB = Depends(get_db)) -> list[dict[str, Any]]:
        return db.list_escalations()

    @app.get("/api/tasks")
    async def list_tasks(
        call_id: str | None = Query(default=None),
        db: JarvisDB = Depends(get_db),
    ) -> list[dict[str, Any]]:
        return db.list_tasks(call_id=call_id)

    @app.patch("/api/tasks/{task_id}")
    async def update_task(
        task_id: str,
        body: TaskStatusUpdate,
        db: JarvisDB = Depends(get_db),
    ) -> dict[str, Any]:
        updated = db.update_task_status(task_id, body.status)
        if not updated:
            raise HTTPException(status_code=404, detail="Task not found")
        return updated

    @app.get("/api/artifacts/{task_id}")
    async def get_task_artifact(
        task_id: str,
        settings: Settings = Depends(get_settings),
        db: JarvisDB = Depends(get_db),
    ) -> dict[str, Any]:
        tasks = db.list_tasks(limit=200)
        task = next((t for t in tasks if t["id"] == task_id), None)
        if not task or not task.get("artifact_path"):
            raise HTTPException(status_code=404, detail="Artifact not found")
        artifact = Path(task["artifact_path"]).resolve()
        data_root = settings.data_path.resolve()
        if not artifact.is_relative_to(data_root) or not artifact.exists():
            raise HTTPException(status_code=404, detail="Artifact file unavailable")
        return {"path": str(artifact.relative_to(data_root)), "content": artifact.read_text(encoding="utf-8")}

    return app


app = create_app()
