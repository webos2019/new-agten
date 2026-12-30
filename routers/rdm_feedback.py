"""Collect route corrections and enqueue a safe local RDM retrain."""
from __future__ import annotations

import hashlib
import re
import uuid
from typing import Literal

from fastapi import APIRouter
from pydantic import BaseModel, Field

import broker
import rdm_semantic
import task_queue

router = APIRouter(prefix="/api/rdm-feedback", tags=["RDM feedback"])


class RouteFeedback(BaseModel):
    text: str = Field(min_length=1, max_length=12000)
    node: Literal["needs_tool", "modality", "realtime", "response_mode"]
    correct_label: str = Field(min_length=1, max_length=60)


def _redact(text: str) -> str:
    value = text[:4000]
    value = re.sub(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", "[REDACTED_EMAIL]", value)
    value = re.sub(r"(?<!\d)(?:\+?\d[\d ()-]{7,}\d)(?!\d)", "[REDACTED_PHONE]", value)
    value = re.sub(r"(?i)\b(?:sk-[A-Za-z0-9_-]{12,}|Bearer\s+[A-Za-z0-9._-]{12,}|gh[pousr]_[A-Za-z0-9]{20,})\b", "[REDACTED_SECRET]", value)
    value = re.sub(r"(?i)\b(?:[A-Z]:\\(?:Users|Documents and Settings)\\[^\s\"'<>]+|/(?:home|Users)/[^\s\"'<>]+)", "[REDACTED_PATH]", value)
    return value.strip()


@router.post("")
async def collect_route_feedback(payload: RouteFeedback) -> dict[str, object]:
    text = _redact(payload.text)
    sample_id = hashlib.sha256(f"{payload.node}\0{payload.correct_label}\0{text}".encode()).hexdigest()[:24]
    stored = await __import__("asyncio").to_thread(rdm_semantic.append_feedback_sample, payload.node, payload.correct_label, text, sample_id)
    if stored.get("stored"):
        task_id = await broker.enqueue_task("rdm:retrain", "RDM 语义增量重训", {"feedback_id": sample_id})
        return {**stored, "feedbackId": sample_id, "taskId": task_id}
    return {**stored, "feedbackId": sample_id}
