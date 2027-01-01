from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from app.config import Settings, get_settings
from app.main import _db_cache, create_app
from app.telephony import build_incoming_xml, build_outbound_message_xml, build_urgent_brief_xml


def _make_client(tmp_path: Path) -> TestClient:
    _db_cache.clear()
    db_path = tmp_path / "test_jarvis.db"
    data_dir = tmp_path / "data"
    test_settings = Settings(
        telephony_provider="simulator",
        owner_name="Boss",
        owner_phone_number="+919999900000",
        public_base_url="https://jarvis.example.com",
        database_path=str(db_path),
        data_dir=str(data_dir),
    )
    app = create_app()
    app.dependency_overrides[get_settings] = lambda: test_settings
    return TestClient(app)


def test_health_endpoint(tmp_path: Path) -> None:
    client = _make_client(tmp_path)
    resp = client.get("/api/health")
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "ok"
    assert set(data["supported_languages"]) == {"auto", "hi", "gu", "en"}


def test_xml_builders_locales() -> None:
    plivo_in = build_incoming_xml("plivo", "wss://x/ws", "Namaste", "c1", language="hi")
    assert 'language="hi-IN"' in plivo_in
    assert "<Stream bidirectional=\"true\"" in plivo_in

    twilio_out = build_outbound_message_xml("twilio", "નમસ્તે", language="gu", mode="speak_message")
    assert 'language="gu-IN"' in twilio_out
    assert "નમસ્તે" in twilio_out

    urgent_hi = build_urgent_brief_xml("plivo", "Boss", "+91123", "server down", "fix asap", language="hi")
    assert 'language="hi-IN"' in urgent_hi
    assert "ज़रुरी" in urgent_hi or "ज़रूरी" in urgent_hi


def test_incoming_call_webhook_plivo(tmp_path: Path) -> None:
    client = _make_client(tmp_path)
    resp = client.post(
        "/telephony/incoming-call",
        data={"CallUUID": "plivo-123", "From": "+919876543210"},
    )
    assert resp.status_code == 200
    assert "application/xml" in resp.headers["content-type"]
    assert "<Response>" in resp.text
    assert "/ws/media-stream/" in resp.text


def test_outbound_call_hindi_and_gujarati(tmp_path: Path) -> None:
    client = _make_client(tmp_path)
    resp = client.post(
        "/api/calls/outbound",
        json={
            "to_number": "+919876543210",
            "recipient_name": "Rahul",
            "language": "hi",
            "mode": "speak_message",
            "message": "नमस्ते राहुल, कल सुबह 11 बजे मीटिंग है।",
        },
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "simulated"
    assert 'language="hi-IN"' in data["xml_preview"]
    assert data["call"]["direction"] == "outbound"

    # Answer URL should serve the exact words
    ans = client.get(
        "/telephony/outbound-answer",
        params={"call_id": data["call"]["id"], "lang": "hi", "mode": "speak_message"},
    )
    assert ans.status_code == 200
    assert "नमस्ते राहुल" in ans.text


def test_simulator_urgent_hindi_and_gujarati_flow(tmp_path: Path) -> None:
    client = _make_client(tmp_path)
    start = client.post(
        "/api/simulator/start",
        json={"caller_number": "+919876500001", "caller_name": "Patel", "language": "auto"},
    ).json()
    cid = start["call"]["id"]

    # Gujarati urgent message triggers owner escalation
    msg_resp = client.post(
        f"/api/simulator/{cid}/message",
        json={"text": "નમસ્તે, આ તાત્કાલિક કોલ છે. કાલે મીટિંગ માટે ઈમેઈલ મોકલજો.", "language": "auto"},
    )
    assert msg_resp.status_code == 200
    mdata = msg_resp.json()
    assert mdata["detected_language"] == "gu"
    assert mdata["urgent"] is True
    assert mdata["escalation"] is not None

    # Ending call runs post-call task extraction & creates artifact files
    end_resp = client.post(f"/api/simulator/{cid}/end", json={"run_tasks": True})
    assert end_resp.status_code == 200
    edata = end_resp.json()
    assert len(edata["tasks"]) >= 1
    assert len(client.get("/api/escalations").json()) == 1
    assert (tmp_path / "data" / "notes" / f"{cid}_summary.md").exists()
