from __future__ import annotations

from typing import Any, Literal
from pydantic import BaseModel, Field


UrgencyLevel = Literal["low", "normal", "high", "critical"]
LanguageCode = Literal["auto", "en", "hi", "gu"]
OutboundMode = Literal["speak_message", "ai_conversation"]
TaskCategory = Literal["reminder", "note", "email_draft", "message_draft", "webhook", "follow_up"]
TaskStatus = Literal["pending", "completed", "failed", "dispatched"]


class TranscriptMessage(BaseModel):
    role: Literal["caller", "jarvis", "system"]
    text: str
    timestamp: str


class ActionItem(BaseModel):
    title: str
    details: str = ""
    category: TaskCategory = "follow_up"
    due_date: str | None = None
    priority: Literal["low", "normal", "high"] = "normal"


class CallAnalysis(BaseModel):
    summary: str
    urgency: UrgencyLevel = "normal"
    urgency_reason: str = ""
    should_call_owner: bool = False
    sentiment: str = "neutral"
    detected_language: str = "en"
    action_items: list[ActionItem] = Field(default_factory=list)


class SimulateStartRequest(BaseModel):
    caller_number: str = "+919876543210"
    caller_name: str = "Test Caller"
    language: LanguageCode = "auto"


class SimulateMessageRequest(BaseModel):
    text: str = Field(..., min_length=1, max_length=2000)
    language: LanguageCode = "auto"


class SimulateEndRequest(BaseModel):
    run_tasks: bool = True


class OutboundCallRequest(BaseModel):
    to_number: str = Field(..., min_length=5, max_length=24, description="Phone number in E.164 format, e.g. +919876543210")
    recipient_name: str = ""
    message: str = Field(..., min_length=1, max_length=1500, description="Exact words to speak or instructions for Jarvis")
    language: LanguageCode = "hi"
    mode: OutboundMode = "speak_message"
    custom_instructions: str = ""


class TaskStatusUpdate(BaseModel):
    status: TaskStatus


class EscalationResult(BaseModel):
    id: str
    call_id: str
    provider: str
    owner_number: str
    caller_number: str
    reason: str
    summary: str
    urgency: UrgencyLevel
    status: str
    external_call_id: str | None = None
    details: dict[str, Any] = Field(default_factory=dict)
