from __future__ import annotations

import asyncio
import json
import re
from typing import Any

import httpx
from fastapi import WebSocket

from app.config import Settings
from app.db import JarvisDB
from app.models import ActionItem, CallAnalysis, LanguageCode, UrgencyLevel
from app.telephony import trigger_urgent_owner_call

URGENT_KEYWORDS = (
    # English
    "urgent",
    "emergency",
    "asap",
    "immediately",
    "server down",
    "outage",
    "production down",
    "hospital",
    "accident",
    "critical",
    "fire",
    "security breach",
    "hacked",
    "help right now",
    # Hindi / Hinglish
    "जरूरी",
    "ज़रूरी",
    "अर्जेंट",
    "आपातकाल",
    "इमरजेंसी",
    "एक्सीडेंट",
    "अस्पताल",
    "तुरंत",
    "jaldi",
    "zaruri",
    "jaruri",
    "turant",
    # Gujarati / Roman Gujarati
    "તાત્કાલિક",
    "જરૂરી",
    "ઈમરજન્સી",
    "હોસ્પિટલ",
    "અકસ્માત",
    "તાત્કાલિક કોલ",
    "tatkalik",
    "jaroori",
)

EMAIL_KEYWORDS = ("email", "mail", "send proposal", "invoice", "quote", "ईमेल", "मेल", "ઈમેઈલ")
MEETING_KEYWORDS = (
    "meeting",
    "schedule",
    "appointment",
    "calendar",
    "call back",
    "callback",
    "tomorrow",
    "मीटिंग",
    "मुलाकात",
    "कल",
    "મીટિંગ",
    "મિટિંગ",
    "કાલે",
)
MESSAGE_KEYWORDS = ("whatsapp", "text", "sms", "message", "मैसेज", "संदेश", "મેસેજ", "સંદેશો")

LANGUAGE_INSTRUCTIONS: dict[str, str] = {
    "hi": "Always speak naturally in Hindi (Devanagari script or conversational Hinglish if appropriate).",
    "gu": "Always speak naturally in Gujarati (ગુજરાતી script).",
    "en": "Always speak naturally in clear English.",
    "auto": (
        "Detect the caller's language automatically. "
        "Support Hindi (हिन्दी), Gujarati (ગુજરાતી), and English fluently. "
        "Always reply in the same language the caller uses."
    ),
}


def detect_language(text: str, preferred: LanguageCode = "auto") -> str:
    if preferred in ("hi", "gu", "en"):
        return preferred
    # Unicode script detection
    if re.search(r"[\u0A80-\u0AFF]", text):
        return "gu"
    if re.search(r"[\u0900-\u097F]", text):
        return "hi"
    lower = text.lower()
    if any(w in lower for w in ("namaste", "kaise", "zaruri", "jaruri", "baat", "bhej", "kal", "haan", "nahi")):
        return "hi"
    if any(w in lower for w in ("kem cho", "majama", "tatkalik", "aaje", "kale", "varta", "tamne", "hu")):
        return "gu"
    return "en"


def build_system_prompt(
    settings: Settings,
    language: LanguageCode = "auto",
    outbound_brief: str = "",
) -> str:
    lang_rule = LANGUAGE_INSTRUCTIONS.get(language, LANGUAGE_INSTRUCTIONS["auto"])
    base = (
        f"You are Jarvis, the personal AI phone assistant for {settings.owner_name}. "
        f"{lang_rule} "
        "Speak politely, clearly, and concisely—like a real executive assistant on a phone call. "
        "Always find out: (1) who is calling, (2) why they are calling, (3) whether it is urgent, "
        "and (4) any action items or follow-up work needed. "
        "If the matter is urgent or an emergency (outage, medical/family emergency, critical deadline, "
        "security incident, or caller insists it is urgent), immediately call the `escalate_urgent_call` tool. "
        "If the caller asks for specific work or follow-up (emails, meetings, reminders, notes), "
        "call `log_action_item` and reassure them you'll handle it right after the call."
    )
    if outbound_brief:
        base += (
            f"\n\nOUTBOUND CALL MISSION: {settings.owner_name} asked you to call this person "
            f"and convey the following exact message/instructions:\n\"{outbound_brief}\"\n"
            "Politely introduce yourself as Jarvis calling on behalf of "
            f"{settings.owner_name}, deliver this message clearly, listen to their reply, "
            "and confirm any next steps."
        )
    return base


def realtime_tools_schema() -> list[dict[str, Any]]:
    return [
        {
            "type": "function",
            "name": "escalate_urgent_call",
            "description": (
                "Immediately trigger an urgent outbound call alert to the owner "
                "when the caller reports an urgent issue or emergency."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "reason": {"type": "string", "description": "Short reason why the call is urgent"},
                    "summary": {"type": "string", "description": "1-2 sentence brief for the owner"},
                    "urgency_level": {"type": "string", "enum": ["high", "critical"]},
                },
                "required": ["reason", "summary", "urgency_level"],
            },
        },
        {
            "type": "function",
            "name": "log_action_item",
            "description": "Record a task or work item requested by the caller to handle after the call.",
            "parameters": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "details": {"type": "string"},
                    "category": {
                        "type": "string",
                        "enum": ["reminder", "note", "email_draft", "message_draft", "webhook", "follow_up"],
                    },
                    "due_date": {"type": "string"},
                },
                "required": ["title", "details", "category"],
            },
        },
    ]


def _detect_urgency(text: str) -> tuple[bool, UrgencyLevel, str]:
    lower = text.lower()
    critical_terms = (
        "emergency",
        "hospital",
        "accident",
        "fire",
        "security breach",
        "hacked",
        "production down",
        "server down",
        "आपातकाल",
        "इमरजेंसी",
        "एक्सीडेंट",
        "अस्पताल",
        "ઈમરજન્સી",
        "હોસ્પિટલ",
        "અકસ્માત",
    )
    for kw in critical_terms:
        if kw in lower or kw in text:
            return True, "critical", f"Critical keyword detected: '{kw}'"
    for kw in URGENT_KEYWORDS:
        if kw in lower or kw in text:
            return True, "high", f"Urgency keyword detected: '{kw}'"
    return False, "normal", ""


def _extract_action_items_rule_based(transcript: list[dict[str, Any]]) -> list[ActionItem]:
    caller_lines = [m["text"] for m in transcript if m.get("role") == "caller"]
    joined = " ".join(caller_lines)
    lower = joined.lower()
    items: list[ActionItem] = []

    for line in caller_lines:
        l_low = line.lower()
        if any(k in l_low or k in line for k in EMAIL_KEYWORDS):
            items.append(
                ActionItem(
                    title="Draft follow-up email",
                    details=line,
                    category="email_draft",
                    priority="high" if any(u in l_low or u in line for u in URGENT_KEYWORDS) else "normal",
                )
            )
        elif any(k in l_low or k in line for k in MEETING_KEYWORDS):
            items.append(
                ActionItem(
                    title="Schedule follow-up / callback",
                    details=line,
                    category="reminder",
                    priority="high" if any(u in l_low or u in line for u in URGENT_KEYWORDS) else "normal",
                )
            )
        elif any(k in l_low or k in line for k in MESSAGE_KEYWORDS):
            items.append(
                ActionItem(
                    title="Draft message reply",
                    details=line,
                    category="message_draft",
                    priority="normal",
                )
            )

    if not items and joined.strip():
        items.append(
            ActionItem(
                title="Review call note",
                details=joined[:500],
                category="note",
                priority="high" if any(u in lower or u in joined for u in URGENT_KEYWORDS) else "normal",
            )
        )

    seen: set[tuple[str, str]] = set()
    unique: list[ActionItem] = []
    for item in items:
        key = (item.category, item.details[:120])
        if key not in seen:
            seen.add(key)
            unique.append(item)
    return unique


async def _call_gemini_generate(
    settings: Settings,
    system_prompt: str,
    contents: list[dict[str, Any]],
    json_mode: bool = False,
    temperature: float = 0.4,
    max_tokens: int = 240,
) -> str | None:
    if not settings.has_gemini_key:
        return None
    url = (
        f"https://generativelanguage.googleapis.com/v1beta/models/"
        f"{settings.gemini_model}:generateContent"
    )
    gen_config: dict[str, Any] = {
        "temperature": temperature,
        "maxOutputTokens": max_tokens,
    }
    if json_mode:
        gen_config["responseMimeType"] = "application/json"

    payload: dict[str, Any] = {
        "systemInstruction": {"parts": [{"text": system_prompt}]},
        "contents": contents,
        "generationConfig": gen_config,
    }
    try:
        async with httpx.AsyncClient(timeout=25.0) as client:
            resp = await client.post(
                url,
                params={"key": settings.gemini_api_key},
                json=payload,
            )
            if resp.is_success:
                data = resp.json()
                candidates = data.get("candidates") or []
                if candidates:
                    parts = candidates[0].get("content", {}).get("parts") or []
                    if parts and "text" in parts[0]:
                        return str(parts[0]["text"]).strip()
    except Exception:
        return None
    return None


async def generate_turn_reply(
    settings: Settings,
    transcript: list[dict[str, Any]],
    latest_text: str,
    language: LanguageCode = "auto",
    outbound_brief: str = "",
) -> tuple[str, bool, UrgencyLevel, str, str]:
    """Generate Jarvis's spoken reply (Gemini primary, OpenAI secondary, multilingual fallback)."""
    detected_lang = detect_language(latest_text, language)
    is_urgent, urgency, reason = _detect_urgency(latest_text)
    system_prompt = build_system_prompt(settings, language=language, outbound_brief=outbound_brief)

    # 1. Primary: Google Gemini
    if settings.has_gemini_key:
        contents: list[dict[str, Any]] = []
        for m in transcript[-12:]:
            if m["role"] in ("caller", "jarvis"):
                contents.append(
                    {
                        "role": "user" if m["role"] == "caller" else "model",
                        "parts": [{"text": m["text"]}],
                    }
                )
        contents.append({"role": "user", "parts": [{"text": latest_text}]})
        reply = await _call_gemini_generate(settings, system_prompt, contents, max_tokens=180)
        if reply:
            return reply, is_urgent, urgency, reason, detected_lang

    # 2. Secondary: OpenAI
    if settings.has_openai_key:
        try:
            messages = [{"role": "system", "content": system_prompt}]
            for m in transcript[-12:]:
                if m["role"] in ("caller", "jarvis"):
                    role = "user" if m["role"] == "caller" else "assistant"
                    messages.append({"role": role, "content": m["text"]})
            messages.append({"role": "user", "content": latest_text})

            async with httpx.AsyncClient(timeout=20.0) as client:
                resp = await client.post(
                    "https://api.openai.com/v1/chat/completions",
                    headers={"Authorization": f"Bearer {settings.openai_api_key}"},
                    json={
                        "model": settings.openai_chat_model,
                        "messages": messages,
                        "temperature": 0.4,
                        "max_tokens": 160,
                    },
                )
                if resp.is_success:
                    reply = resp.json()["choices"][0]["message"]["content"].strip()
                    return reply, is_urgent, urgency, reason, detected_lang
        except Exception:
            pass

    # 3. Built-in multilingual fallback (Hindi / Gujarati / English)
    lower = latest_text.lower()
    if detected_lang == "hi":
        if is_urgent:
            reply = (
                f"समझ गया, यह बहुत ज़रूरी लग रहा है ({reason})। "
                f"मैं अभी {settings.owner_name} को तुरंत कॉल करके जानकारी दे रहा हूँ। "
                "कृपया कोई अतिरिक्त जानकारी या कॉलबैक नंबर बताइए।"
            )
        elif any(k in lower or k in latest_text for k in MEETING_KEYWORDS):
            reply = (
                f"ठीक है, मैंने {settings.owner_name} के लिए मीटिंग/रिमाइंडर नोट कर लिया है। "
                "कौन-सा समय आपके लिए ठीक रहेगा?"
            )
        elif any(k in lower or k in latest_text for k in EMAIL_KEYWORDS):
            reply = (
                f"जी बिल्कुल, कॉल के बाद मैं {settings.owner_name} के लिए ईमेल ड्राफ्ट तैयार कर दूँगा। "
                "क्या कुछ और जोड़ना है?"
            )
        else:
            reply = (
                f"जी, मैंने आपकी बात नोट कर ली है। मैं {settings.owner_name} को बता दूँगा। "
                "क्या यह ज़रूरी है, या कोई काम मेरे लिए है?"
            )
    elif detected_lang == "gu":
        if is_urgent:
            reply = (
                f"સમજી ગયો, આ ખૂબ તાત્કાલિક લાગે છે ({reason}). "
                f"હું અત્યારે જ {settings.owner_name} ને તાત્કાલિક કોલ કરીને જાણ કરું છું. "
                "કૃપા કરીને તમારો કોલબેક નંબર અથવા વધુ માહિતી આપશો?"
            )
        elif any(k in lower or k in latest_text for k in MEETING_KEYWORDS):
            reply = (
                f"બરાબર, મેં {settings.owner_name} માટે મીટિંગ/રિમાઇન્ડર નોંધી લીધું છે. "
                "તમારા માટે કયો સમય અનુકૂળ રહેશે?"
            )
        elif any(k in lower or k in latest_text for k in EMAIL_KEYWORDS):
            reply = (
                f"ચોક્કસ, કોલ પૂરો થયા પછી હું {settings.owner_name} માટે ઈમેઈલ ડ્રાફ્ટ તૈયાર કરી દઈશ. "
                "બીજું કંઈ ઉમેરવું છે?"
            )
        else:
            reply = (
                f"જી, મેં તમારી વાત નોંધી લીધી છે. હું {settings.owner_name} ને જણાવી દઈશ. "
                "શું આ તાત્કાલિક છે, કે બીજું કોઈ કામ છે?"
            )
    else:
        if is_urgent:
            reply = (
                f"Understood—this sounds urgent ({reason.lower()}). "
                f"I'm placing an immediate alert call to {settings.owner_name} right now with your summary. "
                "Could you also share your callback number or any extra details I should log?"
            )
        elif any(k in lower for k in MEETING_KEYWORDS):
            reply = (
                f"Got it, I've noted your scheduling request for {settings.owner_name}. "
                "I'll log a reminder right after this call. What time works best for you?"
            )
        elif any(k in lower for k in EMAIL_KEYWORDS):
            reply = (
                "Sure thing—I'll prepare that email draft right after we hang up "
                f"so {settings.owner_name} can review and send it. Anything else I should include?"
            )
        elif any(k in lower for k in ("bye", "thank you", "thanks", "that's all", "nothing else")):
            reply = (
                f"Thanks for calling! I'll summarize everything and handle the follow-up tasks for {settings.owner_name}. "
                "Have a great day."
            )
        else:
            reply = (
                f"Got it, thanks for letting me know. I'm taking notes for {settings.owner_name}. "
                "Is this urgent, or is there a specific task you'd like me to handle after the call?"
            )

    return reply, is_urgent, urgency, reason, detected_lang


async def analyze_transcript(settings: Settings, transcript: list[dict[str, Any]]) -> CallAnalysis:
    """Summarize completed call (Gemini primary, OpenAI secondary, deterministic fallback)."""
    if not transcript:
        return CallAnalysis(
            summary="No conversation recorded.",
            urgency="low",
            sentiment="neutral",
            detected_language="en",
            action_items=[],
        )

    formatted = "\n".join(f"{m['role'].upper()}: {m['text']}" for m in transcript)
    analysis_prompt = (
        "Analyze this phone call transcript (it may be in Hindi, Gujarati, Hinglish, or English) "
        "and return strict JSON with keys: "
        '{"summary": str, "urgency": "low|normal|high|critical", '
        '"urgency_reason": str, "should_call_owner": bool, "sentiment": str, '
        '"detected_language": "hi|gu|en", '
        '"action_items": [{"title": str, "details": str, '
        '"category": "reminder|note|email_draft|message_draft|webhook|follow_up", '
        '"due_date": str|null, "priority": "low|normal|high"}]}.'
    )

    if settings.has_gemini_key:
        raw = await _call_gemini_generate(
            settings=settings,
            system_prompt=analysis_prompt,
            contents=[{"role": "user", "parts": [{"text": formatted}]}],
            json_mode=True,
            temperature=0.1,
            max_tokens=600,
        )
        if raw:
            try:
                return CallAnalysis.model_validate(json.loads(raw))
            except Exception:
                pass

    if settings.has_openai_key:
        try:
            async with httpx.AsyncClient(timeout=25.0) as client:
                resp = await client.post(
                    "https://api.openai.com/v1/chat/completions",
                    headers={"Authorization": f"Bearer {settings.openai_api_key}"},
                    json={
                        "model": settings.openai_chat_model,
                        "messages": [
                            {"role": "system", "content": analysis_prompt},
                            {"role": "user", "content": formatted},
                        ],
                        "response_format": {"type": "json_object"},
                        "temperature": 0.2,
                    },
                )
                if resp.is_success:
                    raw = resp.json()["choices"][0]["message"]["content"]
                    return CallAnalysis.model_validate(json.loads(raw))
        except Exception:
            pass

    caller_text = " ".join(m["text"] for m in transcript if m.get("role") == "caller")
    detected_lang = detect_language(caller_text, "auto")
    is_urgent, urgency, reason = _detect_urgency(caller_text)
    if not is_urgent and len(caller_text) < 20:
        urgency = "low"

    snippet = re.sub(r"\s+", " ", caller_text).strip()
    summary = (
        f"Caller said: {snippet[:260]}{'...' if len(snippet) > 260 else ''}"
        if snippet
        else "Call ended without caller speech."
    )
    return CallAnalysis(
        summary=summary,
        urgency=urgency,
        urgency_reason=reason,
        should_call_owner=is_urgent,
        sentiment="urgent" if is_urgent else "neutral",
        detected_language=detected_lang,
        action_items=_extract_action_items_rule_based(transcript),
    )


async def relay_live_voice_stream(
    websocket: WebSocket,
    settings: Settings,
    db: JarvisDB,
    call_id: str,
    caller_number: str,
    language: LanguageCode = "auto",
    outbound_brief: str = "",
) -> None:
    """Route live call audio WebSocket to Gemini Live API (primary) or OpenAI Realtime API."""
    if settings.has_gemini_key:
        await _relay_gemini_live(
            websocket=websocket,
            settings=settings,
            db=db,
            call_id=call_id,
            caller_number=caller_number,
            language=language,
            outbound_brief=outbound_brief,
        )
        return
    if settings.has_openai_key:
        await _relay_openai_realtime(
            websocket=websocket,
            settings=settings,
            db=db,
            call_id=call_id,
            caller_number=caller_number,
            language=language,
            outbound_brief=outbound_brief,
        )
        return
    await websocket.send_json(
        {
            "event": "error",
            "message": "Set GEMINI_API_KEY (recommended) or OPENAI_API_KEY in .env for live voice calls.",
        }
    )
    await websocket.close(code=1011)


async def _relay_gemini_live(
    websocket: WebSocket,
    settings: Settings,
    db: JarvisDB,
    call_id: str,
    caller_number: str,
    language: LanguageCode = "auto",
    outbound_brief: str = "",
) -> None:
    """Bidirectional bridge between Telephony Media Stream and Google Gemini Live API."""
    import websockets

    gemini_ws_url = (
        "wss://generativelanguage.googleapis.com/ws/"
        "google.ai.generativelanguage.v1alpha.GenerativeService.BidiGenerateContent"
        f"?key={settings.gemini_api_key}"
    )
    stream_sid: str | None = None
    provider = settings.telephony_provider

    setup_payload = {
        "setup": {
            "model": f"models/{settings.gemini_live_model}",
            "generationConfig": {
                "responseModalities": ["AUDIO"],
                "speechConfig": {
                    "voiceConfig": {
                        "prebuiltVoiceConfig": {"voiceName": settings.gemini_voice}
                    }
                },
            },
            "systemInstruction": {
                "parts": [
                    {
                        "text": build_system_prompt(
                            settings, language=language, outbound_brief=outbound_brief
                        )
                    }
                ]
            },
            "tools": [
                {
                    "functionDeclarations": [
                        {
                            "name": t["name"],
                            "description": t["description"],
                            "parameters": t["parameters"],
                        }
                        for t in realtime_tools_schema()
                    ]
                }
            ],
        }
    }

    async with websockets.connect(gemini_ws_url) as gemini_ws:
        await gemini_ws.send(json.dumps(setup_payload))

        async def from_telephony() -> None:
            nonlocal stream_sid
            async for raw_msg in websocket.iter_text():
                data = json.loads(raw_msg)
                event = data.get("event")
                if event == "start":
                    start_info = data.get("start", {})
                    stream_sid = start_info.get("streamSid") or start_info.get("streamId")
                elif event == "media":
                    payload = data.get("media", {}).get("payload")
                    if payload:
                        await gemini_ws.send(
                            json.dumps(
                                {
                                    "realtimeInput": {
                                        "mediaChunks": [
                                            {"mimeType": "audio/pcm;rate=8000", "data": payload}
                                        ]
                                    }
                                }
                            )
                        )
                elif event == "stop":
                    break

        async def from_gemini() -> None:
            async for raw_msg in gemini_ws:
                event = json.loads(raw_msg)
                server_content = event.get("serverContent")
                if server_content:
                    model_turn = server_content.get("modelTurn", {})
                    for part in model_turn.get("parts", []):
                        inline = part.get("inlineData")
                        if inline and inline.get("data"):
                            if provider == "plivo":
                                await websocket.send_json(
                                    {
                                        "event": "playAudio",
                                        "media": {
                                            "contentType": "audio/x-mulaw",
                                            "sampleRate": 8000,
                                            "payload": inline["data"],
                                        },
                                    }
                                )
                            else:
                                msg: dict[str, Any] = {
                                    "event": "media",
                                    "media": {"payload": inline["data"]},
                                }
                                if stream_sid:
                                    msg["streamSid"] = stream_sid
                                await websocket.send_json(msg)
                        if part.get("text"):
                            db.append_transcript(call_id, "jarvis", part["text"].strip())

                tool_call = event.get("toolCall")
                if tool_call:
                    responses = []
                    for fc in tool_call.get("functionCalls", []):
                        name = fc.get("name")
                        args = fc.get("args") or {}
                        result_payload: dict[str, Any] = {"ok": True}
                        if name == "escalate_urgent_call":
                            esc = await trigger_urgent_owner_call(
                                settings=settings,
                                db=db,
                                call_id=call_id,
                                caller_number=caller_number,
                                reason=args.get("reason", "Urgent caller request"),
                                summary=args.get("summary", "Caller requested urgent attention."),
                                urgency=args.get("urgency_level", "high"),
                                language=language if language in ("hi", "gu", "en") else "en",
                            )
                            result_payload = {"ok": True, "escalation_status": esc.status}
                        elif name == "log_action_item":
                            task = db.create_task(
                                call_id=call_id,
                                title=args.get("title", "Call follow-up"),
                                details=args.get("details", ""),
                                category=args.get("category", "follow_up"),
                                due_date=args.get("due_date"),
                                priority="normal",
                                status="pending",
                            )
                            result_payload = {"ok": True, "task_id": task["id"]}
                        responses.append(
                            {
                                "id": fc.get("id"),
                                "name": name,
                                "response": result_payload,
                            }
                        )
                    await gemini_ws.send(json.dumps({"toolResponse": {"functionResponses": responses}}))

        await asyncio.gather(from_telephony(), from_gemini(), return_exceptions=True)


async def _relay_openai_realtime(
    websocket: WebSocket,
    settings: Settings,
    db: JarvisDB,
    call_id: str,
    caller_number: str,
    language: LanguageCode = "auto",
    outbound_brief: str = "",
) -> None:
    """Bidirectional audio bridge between Plivo/Twilio Media Stream and OpenAI Realtime API."""
    import websockets

    realtime_url = f"wss://api.openai.com/v1/realtime?model={settings.openai_realtime_model}"
    headers = {
        "Authorization": f"Bearer {settings.openai_api_key}",
        "OpenAI-Beta": "realtime=v1",
    }
    stream_sid: str | None = None
    provider = settings.telephony_provider

    async with websockets.connect(realtime_url, additional_headers=headers) as openai_ws:
        await openai_ws.send(
            json.dumps(
                {
                    "type": "session.update",
                    "session": {
                        "turn_detection": {"type": "server_vad"},
                        "input_audio_format": "g711_ulaw",
                        "output_audio_format": "g711_ulaw",
                        "voice": settings.openai_voice,
                        "instructions": build_system_prompt(
                            settings, language=language, outbound_brief=outbound_brief
                        ),
                        "modalities": ["text", "audio"],
                        "input_audio_transcription": {"model": "whisper-1"},
                        "tools": realtime_tools_schema(),
                    },
                }
            )
        )

        async def from_telephony() -> None:
            nonlocal stream_sid
            async for raw_msg in websocket.iter_text():
                data = json.loads(raw_msg)
                event = data.get("event")
                if event == "start":
                    start_info = data.get("start", {})
                    stream_sid = start_info.get("streamSid") or start_info.get("streamId")
                elif event == "media":
                    payload = data.get("media", {}).get("payload")
                    if payload:
                        await openai_ws.send(
                            json.dumps({"type": "input_audio_buffer.append", "audio": payload})
                        )
                elif event == "stop":
                    break

        async def from_openai() -> None:
            async for raw_msg in openai_ws:
                event = json.loads(raw_msg)
                etype = event.get("type")

                if etype == "response.audio.delta" and event.get("delta"):
                    if provider == "plivo":
                        await websocket.send_json(
                            {
                                "event": "playAudio",
                                "media": {
                                    "contentType": "audio/x-mulaw",
                                    "sampleRate": 8000,
                                    "payload": event["delta"],
                                },
                            }
                        )
                    else:
                        msg: dict[str, Any] = {
                            "event": "media",
                            "media": {"payload": event["delta"]},
                        }
                        if stream_sid:
                            msg["streamSid"] = stream_sid
                        await websocket.send_json(msg)

                elif etype == "conversation.item.input_audio_transcription.completed":
                    text = (event.get("transcript") or "").strip()
                    if text:
                        db.append_transcript(call_id, "caller", text)

                elif etype == "response.audio_transcript.done":
                    text = (event.get("transcript") or "").strip()
                    if text:
                        db.append_transcript(call_id, "jarvis", text)

                elif etype == "response.function_call_arguments.done":
                    name = event.get("name")
                    fn_call_id = event.get("call_id")
                    args = json.loads(event.get("arguments") or "{}")
                    result_payload: dict[str, Any] = {"ok": True}

                    if name == "escalate_urgent_call":
                        esc = await trigger_urgent_owner_call(
                            settings=settings,
                            db=db,
                            call_id=call_id,
                            caller_number=caller_number,
                            reason=args.get("reason", "Urgent caller request"),
                            summary=args.get("summary", "Caller requested urgent attention."),
                            urgency=args.get("urgency_level", "high"),
                            language=language if language in ("hi", "gu", "en") else "en",
                        )
                        result_payload = {"ok": True, "escalation_status": esc.status}

                    elif name == "log_action_item":
                        task = db.create_task(
                            call_id=call_id,
                            title=args.get("title", "Call follow-up"),
                            details=args.get("details", ""),
                            category=args.get("category", "follow_up"),
                            due_date=args.get("due_date"),
                            priority="normal",
                            status="pending",
                        )
                        result_payload = {"ok": True, "task_id": task["id"]}

                    await openai_ws.send(
                        json.dumps(
                            {
                                "type": "conversation.item.create",
                                "item": {
                                    "type": "function_call_output",
                                    "call_id": fn_call_id,
                                    "output": json.dumps(result_payload),
                                },
                            }
                        )
                    )
                    await openai_ws.send(json.dumps({"type": "response.create"}))

        await asyncio.gather(from_telephony(), from_openai(), return_exceptions=True)
