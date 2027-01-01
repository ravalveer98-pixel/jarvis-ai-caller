from __future__ import annotations

from typing import Any
from urllib.parse import urlencode
from xml.sax.saxutils import escape

import httpx

from app.config import Settings
from app.db import JarvisDB
from app.models import EscalationResult, LanguageCode, OutboundMode, UrgencyLevel


LOCALE_MAP: dict[str, str] = {
    "hi": "hi-IN",
    "gu": "gu-IN",
    "en": "en-IN",
    "auto": "en-IN",
}


def resolve_locale(language: str) -> str:
    return LOCALE_MAP.get(language, "en-IN")


def build_incoming_xml(
    provider: str,
    stream_url: str,
    greeting: str,
    call_id: str = "",
    language: str = "auto",
) -> str:
    """Build provider XML telling Plivo or Twilio to greet and stream call audio."""
    safe_greeting = escape(greeting)
    safe_stream = escape(stream_url)
    locale = resolve_locale(language)

    if provider == "plivo":
        extra_headers = f"call_id={escape(call_id)}" if call_id else ""
        header_attr = f' extraHeaders="{extra_headers}"' if extra_headers else ""
        return (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            "<Response>\n"
            f'  <Speak language="{locale}">{safe_greeting}</Speak>\n'
            f'  <Stream bidirectional="true" keepCallAlive="true" '
            f'contentType="audio/x-mulaw;rate=8000"{header_attr}>{safe_stream}</Stream>\n'
            "</Response>"
        )

    param_xml = f'\n      <Parameter name="call_id" value="{escape(call_id)}" />' if call_id else ""
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        "<Response>\n"
        f'  <Say language="{locale}">{safe_greeting}</Say>\n'
        "  <Connect>\n"
        f'    <Stream url="{safe_stream}">{param_xml}\n    </Stream>\n'
        "  </Connect>\n"
        "</Response>"
    )


def build_outbound_message_xml(
    provider: str,
    message: str,
    language: str = "hi",
    mode: OutboundMode = "speak_message",
    stream_url: str = "",
    call_id: str = "",
) -> str:
    """XML for outbound calls: speak the user's exact words and/or stream live AI talk."""
    safe_msg = escape(message)
    locale = resolve_locale(language)

    if provider == "plivo":
        if mode == "ai_conversation" and stream_url:
            extra_headers = f"call_id={escape(call_id)}" if call_id else ""
            header_attr = f' extraHeaders="{extra_headers}"' if extra_headers else ""
            return (
                '<?xml version="1.0" encoding="UTF-8"?>\n'
                "<Response>\n"
                f'  <Speak language="{locale}">{safe_msg}</Speak>\n'
                f'  <Stream bidirectional="true" keepCallAlive="true" '
                f'contentType="audio/x-mulaw;rate=8000"{header_attr}>{escape(stream_url)}</Stream>\n'
                "</Response>"
            )
        return (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            "<Response>\n"
            f'  <Speak language="{locale}">{safe_msg}</Speak>\n'
            "</Response>"
        )

    # Twilio TwiML
    if mode == "ai_conversation" and stream_url:
        param_xml = f'\n      <Parameter name="call_id" value="{escape(call_id)}" />' if call_id else ""
        return (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            "<Response>\n"
            f'  <Say language="{locale}">{safe_msg}</Say>\n'
            "  <Connect>\n"
            f'    <Stream url="{escape(stream_url)}">{param_xml}\n    </Stream>\n'
            "  </Connect>\n"
            "</Response>"
        )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        "<Response>\n"
        f'  <Say language="{locale}">{safe_msg}</Say>\n'
        "</Response>"
    )


def build_urgent_brief_xml(
    provider: str,
    owner_name: str,
    caller_number: str,
    reason: str,
    summary: str,
    language: str = "en",
) -> str:
    """XML spoken to the owner when Jarvis places an urgent callback."""
    locale = resolve_locale(language)
    if language == "hi":
        message = (
            f"नमस्ते {owner_name}। मैं जार्विस बोल रहा हूँ। एक ज़रूरी कॉल आई है। "
            f"नंबर {caller_number}। कारण: {reason}। सारांश: {summary}।"
        )
    elif language == "gu":
        message = (
            f"નમસ્તે {owner_name}. હું જાર્વિસ બોલું છું. એક તાત્કાલિક કોલ આવ્યો છે. "
            f"નંબર {caller_number}. કારણ: {reason}. સારાંશ: {summary}."
        )
    else:
        message = (
            f"Hello {owner_name}. This is Jarvis with an urgent call alert. "
            f"Caller {caller_number} contacted you. Reason: {reason}. "
            f"Summary: {summary}. Check your Jarvis dashboard for the full transcript and tasks."
        )

    safe_msg = escape(message)
    if provider == "plivo":
        return (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            f'<Response>\n  <Speak language="{locale}">{safe_msg}</Speak>\n</Response>'
        )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<Response>\n  <Say language="{locale}">{safe_msg}</Say>\n</Response>'
    )


async def _dial_via_provider(
    settings: Settings,
    to_number: str,
    answer_url: str,
) -> tuple[str, str | None, dict[str, Any]]:
    provider = settings.telephony_provider
    details: dict[str, Any] = {"answer_url": answer_url}

    if provider == "plivo" and settings.has_plivo_credentials:
        url = f"https://api.plivo.com/v1/Account/{settings.plivo_auth_id}/Call/"
        payload = {
            "from": settings.plivo_from_number,
            "to": to_number,
            "answer_url": answer_url,
            "answer_method": "GET",
        }
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                resp = await client.post(
                    url,
                    json=payload,
                    auth=(settings.plivo_auth_id, settings.plivo_auth_token),
                )
                details["http_status"] = resp.status_code
                data = (
                    resp.json()
                    if resp.headers.get("content-type", "").startswith("application/json")
                    else {"body": resp.text}
                )
                details["response"] = data
                if resp.is_success:
                    return "dialing", data.get("request_uuid"), details
                return "failed", None, details
        except Exception as exc:
            details["error"] = str(exc)
            return "failed", None, details

    if provider == "twilio" and settings.has_twilio_credentials:
        url = f"https://api.twilio.com/2010-04-01/Accounts/{settings.twilio_account_sid}/Calls.json"
        form_data = {
            "From": settings.twilio_from_number,
            "To": to_number,
            "Url": answer_url,
            "Method": "GET",
        }
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                resp = await client.post(
                    url,
                    data=form_data,
                    auth=(settings.twilio_account_sid, settings.twilio_auth_token),
                )
                details["http_status"] = resp.status_code
                data = (
                    resp.json()
                    if resp.headers.get("content-type", "").startswith("application/json")
                    else {"body": resp.text}
                )
                details["response"] = data
                if resp.is_success:
                    return "dialing", data.get("sid"), details
                return "failed", None, details
        except Exception as exc:
            details["error"] = str(exc)
            return "failed", None, details

    details["note"] = (
        "Simulated outbound call. Configure TELEPHONY_PROVIDER=plivo or twilio "
        "plus provider credentials in .env to place real phone calls."
    )
    return "simulated", None, details


async def trigger_urgent_owner_call(
    settings: Settings,
    db: JarvisDB,
    call_id: str,
    caller_number: str,
    reason: str,
    summary: str,
    urgency: UrgencyLevel = "high",
    language: str = "en",
) -> EscalationResult:
    """Place an urgent outbound call to the owner via Plivo/Twilio, or record simulation."""
    provider = settings.telephony_provider
    owner_number = settings.owner_phone_number or "OWNER_NOT_CONFIGURED"

    brief_query = urlencode(
        {
            "caller": caller_number,
            "reason": reason[:180],
            "summary": summary[:320],
            "lang": language if language in ("hi", "gu", "en") else "en",
        }
    )
    answer_url = f"{settings.public_base_url.rstrip('/')}/telephony/urgent-brief?{brief_query}"

    if settings.owner_phone_number:
        dial_status, external_call_id, details = await _dial_via_provider(
            settings=settings,
            to_number=settings.owner_phone_number,
            answer_url=answer_url,
        )
        status = "calling_owner" if dial_status == "dialing" else dial_status
    else:
        status = "simulated"
        external_call_id = None
        details = {
            "answer_url": answer_url,
            "note": "OWNER_PHONE_NUMBER is not set in .env; urgent callback recorded in simulation mode.",
        }

    rec = db.create_escalation(
        call_id=call_id,
        provider=provider,
        owner_number=owner_number,
        caller_number=caller_number,
        reason=reason,
        summary=summary,
        urgency=urgency,
        status=status,
        external_call_id=external_call_id,
        details=details,
    )
    db.update_call(call_id, urgency=urgency, urgency_reason=reason)
    return EscalationResult(
        id=rec["id"],
        call_id=rec["call_id"],
        provider=rec["provider"],
        owner_number=rec["owner_number"],
        caller_number=rec["caller_number"],
        reason=rec["reason"],
        summary=rec["summary"],
        urgency=rec["urgency"],
        status=rec["status"],
        external_call_id=rec["external_call_id"],
        details=rec["details"],
    )


async def place_outbound_call(
    settings: Settings,
    db: JarvisDB,
    to_number: str,
    message: str,
    recipient_name: str = "",
    language: LanguageCode = "hi",
    mode: OutboundMode = "speak_message",
) -> dict[str, Any]:
    """Call any phone number and deliver the user's exact words or run a live AI call."""
    call = db.create_call(
        provider=settings.telephony_provider,
        caller_number=to_number,
        caller_name=recipient_name,
        direction="outbound",
        language=language,
        script_message=message,
    )
    db.append_transcript(call["id"], "jarvis", message)

    query = urlencode(
        {
            "call_id": call["id"],
            "lang": language,
            "mode": mode,
        }
    )
    answer_url = f"{settings.public_base_url.rstrip('/')}/telephony/outbound-answer?{query}"

    dial_status, external_call_id, details = await _dial_via_provider(
        settings=settings,
        to_number=to_number,
        answer_url=answer_url,
    )
    xml_preview = build_outbound_message_xml(
        provider=settings.telephony_provider if settings.telephony_provider in ("plivo", "twilio") else "plivo",
        message=message,
        language=language,
        mode=mode,
        stream_url=f"{settings.ws_base_url}/ws/media-stream/{call['id']}",
        call_id=call["id"],
    )

    updated = db.update_call(
        call["id"],
        status="active" if dial_status == "dialing" else dial_status,
        external_call_id=external_call_id,
    )
    return {
        "call": updated,
        "status": dial_status,
        "external_call_id": external_call_id,
        "answer_url": answer_url,
        "xml_preview": xml_preview,
        "details": details,
    }
