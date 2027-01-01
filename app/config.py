from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "Jarvis AI Call Assistant"
    host: str = "0.0.0.0"
    port: int = 8000
    public_base_url: str = "http://localhost:8000"

    telephony_provider: Literal["plivo", "twilio", "simulator"] = "simulator"

    owner_name: str = "Boss"
    owner_phone_number: str = ""
    default_language: Literal["auto", "en", "hi", "gu"] = "auto"
    jarvis_greeting: str = (
        "Namaste! You have reached Jarvis, an AI assistant. "
        "You can speak in Hindi, Gujarati, or English. How can I help you today?"
    )

    # Primary AI engine: Google Gemini
    gemini_api_key: str = ""
    gemini_model: str = "gemini-2.5-flash"
    gemini_live_model: str = "gemini-2.0-flash-live-001"
    gemini_voice: str = "Aoede"

    plivo_auth_id: str = ""
    plivo_auth_token: str = ""
    plivo_from_number: str = ""

    twilio_account_sid: str = ""
    twilio_auth_token: str = ""
    twilio_from_number: str = ""

    # Optional secondary AI engine: OpenAI
    openai_api_key: str = ""
    openai_realtime_model: str = "gpt-4o-realtime-preview"
    openai_chat_model: str = "gpt-4o-mini"
    openai_voice: str = "ash"

    work_webhook_url: str = ""

    database_path: str = "data/jarvis.db"
    data_dir: str = "data"

    @property
    def ws_base_url(self) -> str:
        url = self.public_base_url.rstrip("/")
        if url.startswith("https://"):
            return "wss://" + url[len("https://") :]
        if url.startswith("http://"):
            return "ws://" + url[len("http://") :]
        return f"wss://{url}"

    @property
    def data_path(self) -> Path:
        return Path(self.data_dir)

    @property
    def has_gemini_key(self) -> bool:
        return bool(self.gemini_api_key)

    @property
    def has_plivo_credentials(self) -> bool:
        return bool(self.plivo_auth_id and self.plivo_auth_token and self.plivo_from_number)

    @property
    def has_twilio_credentials(self) -> bool:
        return bool(self.twilio_account_sid and self.twilio_auth_token and self.twilio_from_number)

    @property
    def has_openai_key(self) -> bool:
        return bool(self.openai_api_key)

    @property
    def active_ai_provider(self) -> str:
        if self.has_gemini_key:
            return "gemini"
        if self.has_openai_key:
            return "openai"
        return "local-fallback"


@lru_cache
def get_settings() -> Settings:
    return Settings()
