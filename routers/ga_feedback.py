"""Collect privacy-filtered chat feedback as prompt GA evaluation cases."""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Literal

from fastapi import APIRouter
from pydantic import BaseModel, Field

router = APIRouter(prefix="/api/ga-feedback", tags=["GA feedback"])
_lock = threading.Lock()


class _ProcessFileLock:
    def __init__(self, path: Path):
        self.path = path
        self.handle = None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.handle = self.path.open("a+b")
        if os.name == "nt":
            import msvcrt
            self.handle.seek(0)
            if self.handle.read(1) == b"":
                self.handle.write(b"0")
                self.handle.flush()
            self.handle.seek(0)
            msvcrt.locking(self.handle.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(self.handle.fileno(), fcntl.LOCK_EX)
        return self

    def __exit__(self, exc_type, exc, traceback):
        if self.handle is None:
            return
        if os.name == "nt":
            import msvcrt
            self.handle.seek(0)
            msvcrt.locking(self.handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(self.handle.fileno(), fcntl.LOCK_UN)
        self.handle.close()


def _cases_path() -> Path:
    configured = os.getenv("PROMPT_GA_CASES_PATH")
    if configured:
        return Path(configured).expanduser().resolve()
    return Path(__file__).resolve().parents[1] / "data" / "prompt_evolution" / "eval_cases.json"


def _redact(text: str, limit: int) -> str:
    value = text[:limit]
    value = re.sub(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", "[REDACTED_EMAIL]", value)
    value = re.sub(r"(?<!\d)(?:\+?\d[\d ()-]{7,}\d)(?!\d)", "[REDACTED_PHONE]", value)
    value = re.sub(r"(?i)\b(?:sk-[A-Za-z0-9_-]{12,}|Bearer\s+[A-Za-z0-9._-]{12,}|gh[pousr]_[A-Za-z0-9]{20,})\b", "[REDACTED_SECRET]", value)
    value = re.sub(r"(?i)\b(?:[A-Z]:\\(?:Users|Documents and Settings)\\[^\s\"'<>]+|/(?:home|Users)/[^\s\"'<>]+)", "[REDACTED_PATH]", value)
    value = re.sub(r"(?i)\b(?:[A-Z]:/+(?:Users|Documents and Settings)/+[^\s\"'<>]+|/(?:home|Users)/[^\s\"'<>]+)", "[REDACTED_PATH]", value)
    return value.strip()


class FeedbackInput(BaseModel):
    question: str = Field(min_length=1, max_length=12000)
    answer: str = Field(default="", max_length=20000)
    kind: Literal["thumbs_down", "regenerate", "interrupted", "thumbs_up"]


@router.post("")
def collect_feedback(payload: FeedbackInput) -> dict[str, object]:
    if payload.kind == "thumbs_up":
        return {"stored": False, "reason": "positive_feedback_only"}
    question = _redact(payload.question, 4000)
    answer = _redact(payload.answer, 6000)
    if not question:
        return {"stored": False, "reason": "empty_after_redaction"}
    material = json.dumps([question, answer, payload.kind], ensure_ascii=False, separators=(",", ":"))
    digest = hashlib.sha256(material.encode("utf-8")).hexdigest()[:20]
    case = {
        "id": f"feedback-{digest}",
        "question": question,
        "expectNoTool": False,
        "expectTool": "__feedback_judge__",
        "qualitySignal": 0.75 if payload.kind == "interrupted" else 0.0,
        "feedbackType": payload.kind,
        "previousAnswer": answer,
        "feedbackNote": {
            "thumbs_down": "用户对上一版回答点踩，请提高正确性、相关性和表达质量。",
            "regenerate": "用户要求重新生成，上一版回答未满足预期。",
            "interrupted": "用户在回答生成中途停止，可能未满足需求或过长；重点检查是否应更快给出结论。",
        }[payload.kind],
        "source": "privacy_filtered_user_feedback",
        "createdAt": int(time.time()),
    }
    path = _cases_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with _lock, _ProcessFileLock(path.with_suffix(path.suffix + ".lock")):
        try:
            existing = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else []
            if not isinstance(existing, list):
                existing = []
        except (OSError, json.JSONDecodeError):
            existing = []
        if any(item.get("id") == case["id"] for item in existing if isinstance(item, dict)):
            return {"stored": False, "duplicate": True, "caseId": case["id"], "caseCount": len(existing)}
        existing.append(case)
        temp = path.with_name(path.name + f".{uuid.uuid4().hex}.tmp")
        temp.write_text(json.dumps(existing, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(temp, path)
    return {"stored": True, "caseId": case["id"], "caseCount": len(existing)}
