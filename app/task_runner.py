from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import httpx

from app.config import Settings
from app.db import JarvisDB, utc_now
from app.models import ActionItem, CallAnalysis


def _slugify(text: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", text.lower()).strip("-")
    return slug[:40] or "item"


async def execute_post_call_tasks(
    settings: Settings,
    db: JarvisDB,
    call: dict[str, Any],
    analysis: CallAnalysis,
) -> list[dict[str, Any]]:
    """Save and execute post-call work items (notes, drafts, reminders, optional webhook)."""
    call_id = call["id"]
    notes_dir = settings.data_path / "notes"
    drafts_dir = settings.data_path / "drafts"
    notes_dir.mkdir(parents=True, exist_ok=True)
    drafts_dir.mkdir(parents=True, exist_ok=True)

    # Always save a structured call summary note.
    summary_path = notes_dir / f"{call_id}_summary.md"
    transcript_md = "\n".join(
        f"- **{m['role'].capitalize()}**: {m['text']}" for m in call.get("transcript", [])
    )
    items_md = "\n".join(
        f"- [{item.category}] **{item.title}** ({item.priority}): {item.details}"
        for item in analysis.action_items
    ) or "- None"
    summary_path.write_text(
        f"# Call Summary: {call_id}\n\n"
        f"- **Caller**: {call.get('caller_name') or 'Unknown'} ({call['caller_number']})\n"
        f"- **Provider**: {call['provider']}\n"
        f"- **Urgency**: {analysis.urgency}\n"
        f"- **Sentiment**: {analysis.sentiment}\n"
        f"- **Saved At**: {utc_now()}\n\n"
        f"## Summary\n{analysis.summary}\n\n"
        f"## Action Items\n{items_md}\n\n"
        f"## Transcript\n{transcript_md or '_No transcript_'}\n",
        encoding="utf-8",
    )

    created_tasks: list[dict[str, Any]] = []
    for idx, item in enumerate(analysis.action_items, start=1):
        status = "pending"
        artifact_path: str | None = str(summary_path)
        log = "Saved to Jarvis task queue."

        if item.category == "note":
            note_file = notes_dir / f"{call_id}_{idx}_{_slugify(item.title)}.md"
            note_file.write_text(
                f"# {item.title}\n\n{item.details}\n\n_Source call: {call_id}_\n",
                encoding="utf-8",
            )
            artifact_path = str(note_file)
            status = "completed"
            log = f"Saved markdown note to {note_file.name}."

        elif item.category in ("email_draft", "message_draft"):
            draft_file = drafts_dir / f"{call_id}_{idx}_{_slugify(item.title)}.md"
            draft_kind = "Email Draft" if item.category == "email_draft" else "Message Draft"
            draft_file.write_text(
                f"# {draft_kind}: {item.title}\n\n"
                f"**To / Reference Caller**: {call.get('caller_name') or ''} {call['caller_number']}\n"
                f"**Context from Call**: {item.details}\n\n"
                "---\n\n"
                "Hi,\n\n"
                f"Following up on your call regarding: {item.details}\n\n"
                f"Best regards,\n{settings.owner_name} (drafted by Jarvis)\n",
                encoding="utf-8",
            )
            artifact_path = str(draft_file)
            status = "completed"
            log = f"Generated {draft_kind.lower()} at {draft_file.name} for review."

        elif item.category == "reminder":
            status = "pending"
            log = "Reminder queued in Jarvis dashboard for scheduling."

        task = db.create_task(
            call_id=call_id,
            title=item.title,
            details=item.details,
            category=item.category,
            priority=item.priority,
            due_date=item.due_date,
            status=status,
            artifact_path=artifact_path,
            execution_log=log,
        )
        created_tasks.append(task)

    # Dispatch summary + tasks to external automation webhook if configured (n8n, Zapier, Make, etc.).
    if settings.work_webhook_url:
        payload = {
            "event": "jarvis.call.completed",
            "call_id": call_id,
            "caller_number": call["caller_number"],
            "caller_name": call.get("caller_name", ""),
            "provider": call["provider"],
            "analysis": analysis.model_dump(),
            "tasks": created_tasks,
            "summary_note_path": str(summary_path),
        }
        webhook_status = "dispatched"
        webhook_log = f"Dispatched call payload to {settings.work_webhook_url}"
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                resp = await client.post(settings.work_webhook_url, json=payload)
                if not resp.is_success:
                    webhook_status = "failed"
                    webhook_log = f"Webhook returned HTTP {resp.status_code}: {resp.text[:200]}"
        except Exception as exc:
            webhook_status = "failed"
            webhook_log = f"Webhook dispatch failed: {exc}"

        webhook_task = db.create_task(
            call_id=call_id,
            title="Dispatch post-call automation webhook",
            details=f"POST to {settings.work_webhook_url}",
            category="webhook",
            priority="high" if analysis.urgency in ("high", "critical") else "normal",
            status=webhook_status,
            artifact_path=str(summary_path),
            execution_log=webhook_log,
        )
        created_tasks.append(webhook_task)

    return created_tasks
