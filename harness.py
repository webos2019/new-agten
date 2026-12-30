"""Personal Agent Harness: event intake, memory wiki and follow-up tasks."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import sqlite3
import time
import threading
import uuid
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

import broker
import task_queue

router = APIRouter(prefix="/api/harness", tags=["Personal Agent"])


def _env_int(name: str, default: int, minimum: int = 0) -> int:
    try:
        value = int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        value = default
    return max(minimum, value)


def _env_float(name: str, default: float, minimum: float = 0.0) -> float:
    try:
        value = float(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        value = default
    return max(minimum, value)


DB_PATH = os.getenv("HARNESS_DB_PATH", os.path.join(os.path.dirname(__file__), "data", "harness.sqlite3"))
BATCH_WINDOW_SECONDS = _env_int("HARNESS_BATCH_WINDOW_SECONDS", 12, 2)
DAILY_CALL_BUDGET = _env_int("HARNESS_DAILY_CALL_BUDGET", 20)
MAX_QUEUED_EVENTS = _env_int("HARNESS_MAX_QUEUED_EVENTS", 1000, 1)
PROCESSING_TIMEOUT_SECONDS = _env_int("HARNESS_PROCESSING_TIMEOUT_SECONDS", 900, 60)
WATCH_POLL_SECONDS = _env_float("HARNESS_WATCH_POLL_SECONDS", 2.0, 1.0)
MAX_BATCH_EVENTS = 20
SSE_HEARTBEAT_SECONDS = _env_int("HARNESS_SSE_HEARTBEAT_SECONDS", 15, 5)
_event_processing_lock: asyncio.Lock | None = None
_worker: asyncio.Task | None = None
_signal_windows: dict[tuple[str, str], list[float]] = {}
_stream_subscribers: set[asyncio.Queue[dict[str, Any]]] = set()
_SCHEMA_READY_PATH: str | None = None
_SCHEMA_LOCK = threading.Lock()


async def _publish_stream(kind: str, data: dict[str, Any]) -> None:
    event = {"id": str(uuid.uuid4()), "kind": kind, "created_at": time.time(), **data}
    try:
        await asyncio.to_thread(task_queue.publish_system_event, kind, "harness", str(data.get("event_id") or data.get("run_id") or ""), data)
    except Exception:
        pass
    stale: list[asyncio.Queue[dict[str, Any]]] = []
    for queue in tuple(_stream_subscribers):
        try:
            queue.put_nowait(event)
        except asyncio.QueueFull:
            stale.append(queue)
    for queue in stale:
        _stream_subscribers.discard(queue)


def _file_snapshot(path: str, recursive: bool = False) -> dict[str, Any]:
    target = Path(path).expanduser()
    if not target.exists():
        return {"exists": False, "kind": "missing", "mtime": None, "size": 0, "files": 0}
    if target.is_file():
        stat = target.stat()
        return {"exists": True, "kind": "file", "mtime": stat.st_mtime, "size": stat.st_size, "files": 1}
    if not recursive:
        stat = target.stat()
        return {"exists": True, "kind": "directory", "mtime": stat.st_mtime, "size": 0, "files": 0}
    total_size = 0
    files = 0
    latest_mtime = target.stat().st_mtime
    for item in target.rglob("*"):
        try:
            if item.is_file():
                stat = item.stat()
                total_size += stat.st_size
                files += 1
                latest_mtime = max(latest_mtime, stat.st_mtime)
        except OSError:
            continue
    return {"exists": True, "kind": "directory", "mtime": latest_mtime, "size": total_size, "files": files}


def _connect() -> sqlite3.Connection:
    global _SCHEMA_READY_PATH
    schema_path = str(Path(DB_PATH).resolve())
    Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=5)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA foreign_keys=ON")
    if _SCHEMA_READY_PATH == schema_path:
        return conn
    with _SCHEMA_LOCK:
        if _SCHEMA_READY_PATH == schema_path:
            return conn
        conn.executescript("""
    CREATE TABLE IF NOT EXISTS harness_events (
      id TEXT PRIMARY KEY, source TEXT NOT NULL, session_id TEXT NOT NULL DEFAULT '', content TEXT NOT NULL,
      priority INTEGER NOT NULL, fingerprint TEXT NOT NULL, status TEXT NOT NULL,
      created_at REAL NOT NULL, processing_at REAL, processed_at REAL, result TEXT, call_mode TEXT DEFAULT ''
    );
    CREATE INDEX IF NOT EXISTS idx_harness_events_queue ON harness_events(status, priority DESC, created_at ASC);
    CREATE TABLE IF NOT EXISTS harness_signals (
      event_id TEXT PRIMARY KEY, modality TEXT NOT NULL, event_type TEXT NOT NULL,
      payload_json TEXT NOT NULL DEFAULT '{}', occurred_at REAL, schema_version INTEGER NOT NULL DEFAULT 1,
      FOREIGN KEY(event_id) REFERENCES harness_events(id) ON DELETE CASCADE
    );
    CREATE TABLE IF NOT EXISTS harness_runs (
      id TEXT PRIMARY KEY, event_ids TEXT NOT NULL, event_count INTEGER NOT NULL,
      priority INTEGER NOT NULL, status TEXT NOT NULL, result TEXT NOT NULL,
      model_calls INTEGER NOT NULL, input_chars INTEGER NOT NULL, created_at REAL NOT NULL
    );
    CREATE TABLE IF NOT EXISTS memory_entries (
      id TEXT PRIMARY KEY, kind TEXT NOT NULL, title TEXT NOT NULL, summary TEXT NOT NULL DEFAULT '',
      details TEXT NOT NULL DEFAULT '', source TEXT NOT NULL DEFAULT '', source_event_id TEXT,
      confirmed INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL, updated_at REAL NOT NULL,
      FOREIGN KEY(source_event_id) REFERENCES harness_events(id) ON DELETE SET NULL
    );
    CREATE INDEX IF NOT EXISTS idx_memory_kind ON memory_entries(kind, updated_at DESC);
    CREATE TABLE IF NOT EXISTS followup_items (
      id TEXT PRIMARY KEY, title TEXT NOT NULL, details TEXT NOT NULL DEFAULT '', due_at REAL,
      priority INTEGER NOT NULL DEFAULT 2, status TEXT NOT NULL DEFAULT 'open',
      memory_id TEXT, source_event_id TEXT, reminder_sent_at REAL,
      created_at REAL NOT NULL, updated_at REAL NOT NULL,
      FOREIGN KEY(memory_id) REFERENCES memory_entries(id) ON DELETE SET NULL,
      FOREIGN KEY(source_event_id) REFERENCES harness_events(id) ON DELETE SET NULL
    );
    CREATE INDEX IF NOT EXISTS idx_followup_due ON followup_items(status, due_at);
    CREATE TABLE IF NOT EXISTS harness_decisions (
      id TEXT PRIMARY KEY, run_id TEXT NOT NULL, event_id TEXT NOT NULL,
      action TEXT NOT NULL, reason TEXT NOT NULL, memory_ids TEXT NOT NULL DEFAULT '[]',
      created_at REAL NOT NULL,
      FOREIGN KEY(run_id) REFERENCES harness_runs(id) ON DELETE CASCADE,
      FOREIGN KEY(event_id) REFERENCES harness_events(id) ON DELETE CASCADE
    );
    CREATE TABLE IF NOT EXISTS harness_candidates (
      id TEXT PRIMARY KEY, event_id TEXT NOT NULL, kind TEXT NOT NULL,
      title TEXT NOT NULL, summary TEXT NOT NULL DEFAULT '', details TEXT NOT NULL DEFAULT '',
      due_at REAL, priority INTEGER NOT NULL DEFAULT 2, status TEXT NOT NULL DEFAULT 'pending',
      created_at REAL NOT NULL,
      FOREIGN KEY(event_id) REFERENCES harness_events(id) ON DELETE CASCADE
    );
    CREATE INDEX IF NOT EXISTS idx_candidates_status ON harness_candidates(status, created_at DESC);
    CREATE TABLE IF NOT EXISTS harness_rules (
      id TEXT PRIMARY KEY, instruction TEXT NOT NULL, action TEXT NOT NULL,
      keywords_json TEXT NOT NULL DEFAULT '[]', sources_json TEXT NOT NULL DEFAULT '[]',
      enabled INTEGER NOT NULL DEFAULT 1, confirmed INTEGER NOT NULL DEFAULT 0,
      created_at REAL NOT NULL, updated_at REAL NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_rules_enabled ON harness_rules(enabled, confirmed, updated_at DESC);
    CREATE TABLE IF NOT EXISTS harness_guidelines (
      id TEXT PRIMARY KEY, version INTEGER NOT NULL, specific_json TEXT NOT NULL DEFAULT '[]',
      clues_json TEXT NOT NULL DEFAULT '[]', change_note TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_guidelines_version ON harness_guidelines(version DESC);
    CREATE TABLE IF NOT EXISTS harness_proactive_outputs (
      id TEXT PRIMARY KEY, event_id TEXT, action TEXT NOT NULL, content TEXT NOT NULL,
      created_at REAL NOT NULL, reviewed_at REAL, feedback_json TEXT NOT NULL DEFAULT '{}',
      delivered_at REAL
    );
    CREATE INDEX IF NOT EXISTS idx_proactive_outputs_created ON harness_proactive_outputs(created_at DESC);
    CREATE UNIQUE INDEX IF NOT EXISTS idx_proactive_output_event ON harness_proactive_outputs(event_id) WHERE event_id IS NOT NULL;
    CREATE TABLE IF NOT EXISTS harness_learning_runs (
      id TEXT PRIMARY KEY, guideline_version INTEGER NOT NULL, exchange_count INTEGER NOT NULL,
      status TEXT NOT NULL, change_note TEXT NOT NULL DEFAULT '', error TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL
    );
    CREATE TABLE IF NOT EXISTS harness_tasks (
      id TEXT PRIMARY KEY, title TEXT NOT NULL, prompt TEXT NOT NULL, status TEXT NOT NULL,
      progress INTEGER NOT NULL DEFAULT 0, current_step TEXT NOT NULL DEFAULT '',
      result TEXT NOT NULL DEFAULT '', error TEXT NOT NULL DEFAULT '',
      created_at REAL NOT NULL, started_at REAL, finished_at REAL, cancel_requested INTEGER NOT NULL DEFAULT 0
    );
    CREATE INDEX IF NOT EXISTS idx_tasks_created ON harness_tasks(created_at DESC);
    CREATE TABLE IF NOT EXISTS harness_task_updates (
      id TEXT PRIMARY KEY, task_id TEXT NOT NULL, progress INTEGER NOT NULL,
      message TEXT NOT NULL, created_at REAL NOT NULL,
      FOREIGN KEY(task_id) REFERENCES harness_tasks(id) ON DELETE CASCADE
    );
    CREATE TABLE IF NOT EXISTS harness_notifications (
      id TEXT PRIMARY KEY, item_id TEXT NOT NULL, title TEXT NOT NULL, message TEXT NOT NULL,
      created_at REAL NOT NULL, read_at REAL,
      FOREIGN KEY(item_id) REFERENCES followup_items(id) ON DELETE CASCADE
    );
    CREATE TABLE IF NOT EXISTS harness_watch_paths (
      id TEXT PRIMARY KEY, path TEXT NOT NULL UNIQUE, label TEXT NOT NULL DEFAULT '',
      recursive INTEGER NOT NULL DEFAULT 0, snapshot_json TEXT NOT NULL DEFAULT '{}',
      enabled INTEGER NOT NULL DEFAULT 1, created_at REAL NOT NULL, updated_at REAL NOT NULL
    );
    """)
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(harness_events)").fetchall()}
    if "processing_at" not in columns:
        conn.execute("ALTER TABLE harness_events ADD COLUMN processing_at REAL")
    if "session_id" not in columns:
        conn.execute("ALTER TABLE harness_events ADD COLUMN session_id TEXT NOT NULL DEFAULT ''")
    output_columns = {row["name"] for row in conn.execute("PRAGMA table_info(harness_proactive_outputs)").fetchall()}
    if "delivered_at" not in output_columns:
        conn.execute("ALTER TABLE harness_proactive_outputs ADD COLUMN delivered_at REAL")
    _SCHEMA_READY_PATH = schema_path
    return conn


class EventInput(BaseModel):
    source: str = Field(default="chat", min_length=1, max_length=40)
    session_id: str = Field(default="", max_length=120)
    content: str = Field(min_length=1, max_length=12000)
    priority: int = Field(default=2, ge=1, le=3)
    event_id: str | None = Field(default=None, max_length=120)


class ProcessInput(BaseModel):
    force: bool = False


class WatchPathInput(BaseModel):
    path: str = Field(min_length=1, max_length=1000)
    label: str = Field(default="", max_length=180)
    recursive: bool = False


class SignalInput(BaseModel):
    source: str = Field(min_length=1, max_length=40)
    session_id: str = Field(default="", max_length=120)
    modality: str = Field(pattern="^(text|audio|image|video|telemetry|system)$")
    event_type: str = Field(default="notification", min_length=1, max_length=60)
    content: str = Field(min_length=1, max_length=12000)
    payload: dict[str, Any] = Field(default_factory=dict)
    priority: int = Field(default=2, ge=1, le=3)
    occurred_at: float | None = None
    event_id: str | None = Field(default=None, max_length=120)


class TaskInput(BaseModel):
    title: str = Field(min_length=1, max_length=180)
    prompt: str = Field(min_length=1, max_length=12000)
    task_type: str = Field(default="memory_summary", pattern="^(memory_summary|event_digest)$")


class MemoryInput(BaseModel):
    kind: str = Field(pattern="^(person|project|topic|meeting)$")
    title: str = Field(min_length=1, max_length=180)
    summary: str = Field(default="", max_length=3000)
    details: str = Field(default="", max_length=12000)
    source: str = Field(default="user confirmed", max_length=120)
    source_event_id: str | None = None
    confirmed: bool = True


class MemoryPatch(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=180)
    summary: str | None = Field(default=None, max_length=3000)
    details: str | None = Field(default=None, max_length=12000)
    source: str | None = Field(default=None, max_length=120)
    confirmed: bool | None = None


class FollowupInput(BaseModel):
    title: str = Field(min_length=1, max_length=240)
    details: str = Field(default="", max_length=12000)
    due_at: float | None = None
    priority: int = Field(default=2, ge=1, le=3)
    memory_id: str | None = None
    source_event_id: str | None = None


class CandidateDecision(BaseModel):
    decision: str = Field(pattern="^(confirm|reject)$")
    title: str | None = Field(default=None, min_length=1, max_length=240)
    summary: str | None = Field(default=None, max_length=3000)
    details: str | None = Field(default=None, max_length=12000)
    due_at: float | None = None
    priority: int | None = Field(default=None, ge=1, le=3)


class RuleInput(BaseModel):
    instruction: str = Field(min_length=3, max_length=1000)


class ProactiveFeedbackInput(BaseModel):
    output_id: str = Field(min_length=1, max_length=120)
    reply: str = Field(min_length=1, max_length=4000)


class RuleConfirm(BaseModel):
    instruction: str = Field(min_length=3, max_length=1000)
    action: str = Field(pattern="^(tell_now|follow_up|silent)$")
    keywords: list[str] = Field(min_length=1, max_length=20)
    sources: list[str] = Field(default_factory=list, max_length=20)


class RulePatch(BaseModel):
    enabled: bool | None = None


class GuidelineOutput(BaseModel):
    specific: list[str] = Field(default_factory=list, max_length=20)
    removed_rules: list[str] = Field(default_factory=list, max_length=40)
    clues: list[dict[str, Any]] = Field(default_factory=list, max_length=20)
    change_note: str = Field(default="", max_length=2000)


class FollowupPatch(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=240)
    details: str | None = Field(default=None, max_length=12000)
    due_at: float | None = None
    priority: int | None = Field(default=None, ge=1, le=3)
    memory_id: str | None = None
    status: str | None = Field(default=None, pattern="^(open|done|dismissed)$")


def _dicts(rows: list[sqlite3.Row]) -> list[dict[str, Any]]:
    return [dict(row) for row in rows]


def _fingerprint(source: str, content: str) -> str:
    normalized = " ".join(content.casefold().split())
    return hashlib.sha256(f"{source.casefold()}\0{normalized}".encode()).hexdigest()


def _is_urgent_signal(content: str, priority: int) -> bool:
    urgent_words = ("立即", "马上", "紧急", "尽快", "现在处理", "今天必须", "故障", "逾期", "urgent", "asap")
    lowered = content.casefold()
    return priority >= 3 or any(word.casefold() in lowered for word in urgent_words)


def _daily_calls(conn: sqlite3.Connection) -> int:
    day_start = time.time() - (time.time() % 86400)
    row = conn.execute("SELECT COALESCE(SUM(model_calls),0) AS n FROM harness_runs WHERE created_at >= ?", (day_start,)).fetchone()
    return int(row["n"])


def _parse_rule_instruction(instruction: str) -> dict[str, Any]:
    text = instruction.strip()
    lowered = text.casefold()
    if any(word in text for word in ("不要打扰", "别打扰", "静默", "不提醒", "忽略", "保持安静")):
        action = "silent"
    elif any(word in text for word in ("立即提醒", "马上提醒", "立刻通知", "立即通知", "马上告诉")):
        action = "tell_now"
    elif any(word in text for word in ("稍后提醒", "安排跟进", "之后提醒", "提醒我跟进", "加入待办")):
        action = "follow_up"
    else:
        action = "follow_up"

    # Extract explicit phrases after common condition markers; keep parsing reviewable.
    candidates: list[str] = []
    quoted = re.findall(r"[\"'“「『]([^\"'”」』]{1,80})[\"'”」』]", text)
    candidates.extend(quoted)
    for pattern in (r"(?:包含|提到|出现|涉及|关键词(?:是|为)?)[：:\s]*([^，。；;]+)", r"(?:来自|来源于|在)(?:于)?\s*([\w\-\u4e00-\u9fff]{2,40})(?:的)?(?:邮件|群聊|日历|消息|通知)?"):
        candidates.extend(re.findall(pattern, text))
    stop = ("的邮件", "邮件", "群聊", "日历", "消息", "通知", "立即提醒我", "马上提醒我", "提醒我", "时", "就", "则", "所有", "任何")
    keywords = []
    for candidate in candidates:
        value = candidate.strip(" \t，。；;、")
        value = re.sub(r"^(?:我|以后|所有|任何|来自|来源于|在)+", "", value)
        for suffix in stop:
            value = value.replace(suffix, " ")
        parts = re.split(r"[,，、/|和与或]", value)
        for part in parts:
            part = part.strip()
            if len(part) >= 2 and part not in keywords:
                keywords.append(part[:80])
    # Natural-language instruction without an explicit condition marker gets an editable keyword guess.
    if not keywords:
        cleaned = re.sub(r"(?:请|帮我|以后|如果|当|凡是|遇到|出现|提到|包含|就|则|请|不要打扰|别打扰|静默|不提醒|忽略|立即提醒|马上提醒|立刻通知|稍后提醒|安排跟进|之后提醒|提醒我跟进|加入待办)", " ", text)
        keywords = [p.strip() for p in re.split(r"[,，、;；\s]+", cleaned) if len(p.strip()) >= 2][:8]
    known_sources = ("email", "邮件", "群聊", "微信", "企业微信", "日历", "calendar", "钉钉", "slack", "文件", "camera", "摄像头", "眼镜", "system")
    sources = [source for source in known_sources if source.casefold() in lowered]
    return {"instruction": text, "action": action, "keywords": keywords[:20], "sources": list(dict.fromkeys(sources)), "needsReview": True}


def _match_learned_rule(rules: list[str], event: dict[str, Any]) -> dict[str, str] | None:
    content = event["content"].casefold()
    source = event["source"].casefold()
    for rule in rules:
        if "→" not in rule:
            continue
        condition, decision = (part.strip() for part in rule.rsplit("→", 1))
        action = "tell_now" if any(x in decision.casefold() for x in ("remind directly", "tell now", "直接提醒", "立即提醒")) else "silent" if any(x in decision.casefold() for x in ("stay silent", "保持安静", "静默")) else "follow_up" if any(x in decision.casefold() for x in ("track for follow-up", "follow up", "跟进")) else ""
        if not action:
            continue
        terms = [part.strip(" ，,、") for part in re.split(r"[,，、]+", condition) if part.strip()]
        source_terms = [term for term in terms if any(label in term.casefold() for label in ("邮件", "mail", "群聊", "微信", "calendar", "日历", "会议", "slack", "钉钉"))]
        content_terms = [term for term in terms if term not in source_terms and not re.search(r"(?:after|before|晚上|凌晨|早上|\d{1,2}:\d{2})", term, re.I)]
        source_ok = not source_terms or any(term.casefold() in source for term in source_terms)
        content_ok = not content_terms or any(term.casefold() in content for term in content_terms)
        if source_ok and content_ok and (source_terms or content_terms):
            return {"rule": rule, "action": action}
    return None


def _matching_rule(conn: sqlite3.Connection, event: dict[str, Any]) -> dict[str, Any] | None:
    rows = conn.execute("SELECT * FROM harness_rules WHERE enabled=1 AND confirmed=1 ORDER BY updated_at DESC").fetchall()
    content = event["content"].casefold()
    source = event["source"].casefold()
    matches = []
    for row in rows:
        keywords = json.loads(row["keywords_json"] or "[]")
        sources = json.loads(row["sources_json"] or "[]")
        keyword_hits = [word for word in keywords if word.casefold() in content]
        source_hits = not sources or any(value.casefold() in source for value in sources)
        if keyword_hits and source_hits:
            matches.append((len(keyword_hits), row, keyword_hits))
    if not matches:
        return None
    _, row, keyword_hits = max(matches, key=lambda item: (item[0], item[1]["updated_at"]))
    return {"id": row["id"], "instruction": row["instruction"], "action": row["action"], "keywords": keyword_hits}


def _save_guideline(conn: sqlite3.Connection, specific: list[str], clues: list[dict[str, Any]], note: str, created_at: float | None = None) -> int:
    current = conn.execute("SELECT version,specific_json,clues_json FROM harness_guidelines ORDER BY version DESC LIMIT 1").fetchone()
    version = int(current["version"]) + 1 if current else 1
    conn.execute("INSERT INTO harness_guidelines(id,version,specific_json,clues_json,change_note,created_at) VALUES(?,?,?,?,?,?)",
                 (str(uuid.uuid4()), version, json.dumps(specific[:20], ensure_ascii=False), json.dumps(clues[:20], ensure_ascii=False), note[:2000], created_at or time.time()))
    return version


def _latest_guideline(conn: sqlite3.Connection) -> tuple[int, list[str], list[dict[str, Any]]]:
    row = conn.execute("SELECT version,specific_json,clues_json FROM harness_guidelines ORDER BY version DESC LIMIT 1").fetchone()
    if not row:
        return 0, [], []
    return int(row["version"]), json.loads(row["specific_json"] or "[]"), json.loads(row["clues_json"] or "[]")


def _direct_feedback_rule(reply: str) -> tuple[str, str] | None:
    text = reply.strip()
    if not any(marker in text for marker in ("以后", "今后", "从现在起", "从此", "这类", "这种", "这一类")):
        return None
    if any(marker in text for marker in ("不要提醒", "别提醒", "不必提醒", "别打扰", "保持安静", "静默")):
        action = "stay silent"
    elif any(marker in text for marker in ("稍后", "跟进", "待办", "之后提醒")):
        action = "track for follow-up"
    elif any(marker in text for marker in ("直接提醒", "立即提醒", "馬上提醒", "马上提醒", "告诉我", "通知我")):
        action = "remind directly"
    else:
        return None
    kind = text
    for phrase in ("从现在起", "以后", "今后", "这类", "这种", "这一类", "都", "直接", "立即", "马上", "请", "记得", "提醒我", "告诉我", "通知我", "不要", "别", "不必", "保持安静", "静默", "稍后", "跟进", "待办", "之后"):
        kind = kind.replace(phrase, " ")
    kind = re.sub(r"[，。！？；：,.!?;]+", " ", kind)
    kind = " ".join(kind.split()).strip()
    if len(kind) < 2:
        return None
    return kind[:120], action


def _store_proactive_feedback(conn: sqlite3.Connection, output_id: str, reply: str, now: float | None = None) -> dict[str, Any]:
    timestamp = now or time.time()
    output = conn.execute("SELECT * FROM harness_proactive_outputs WHERE id=?", (output_id,)).fetchone()
    if not output:
        raise HTTPException(404, "找不到对应的主动提醒记录")
    if output["delivered_at"] is None:
        raise HTTPException(409, "这条主动提醒尚未送达，不能作为学习反馈")
    if output["reviewed_at"] is not None:
        raise HTTPException(409, "这条主动提醒反馈已经记录")
    conn.execute("UPDATE harness_proactive_outputs SET reviewed_at=?,feedback_json=? WHERE id=?", (timestamp, json.dumps({"reply": reply.strip()}, ensure_ascii=False), output_id))
    direct = _direct_feedback_rule(reply)
    version, specific, clues = _latest_guideline(conn)
    if direct:
        kind, action = direct
        rewritten = [rule for rule in specific if kind.casefold() not in rule.casefold()]
        rewritten.insert(0, f"{kind} → {action}")
        version = _save_guideline(conn, rewritten, [clue for clue in clues if kind.casefold() not in str(clue.get("kind", "")).casefold()], f"用户明确要求：{reply.strip()}", timestamp)
        return {"stored": True, "promoted": True, "version": version}
    leaning = None
    if any(word in reply for word in ("太晚", "太早", "这个时间", "现在不用", "暂时不用", "不用提醒", "没必要提醒", "不需要提醒")):
        leaning = "stay_silent"
    elif any(word in reply for word in ("应该早点", "早点告诉", "希望收到提醒", "有用", "及时提醒")):
        leaning = "remind_directly"
    elif any(word in reply for word in ("之后跟进", "帮我盯着", "稍后提醒", "继续跟踪")):
        leaning = "track_for_follow_up"
    if leaning:
        matter = output["content"][:100]
        old = next((clue for clue in clues if clue.get("matter") == matter or clue.get("kind") == matter), None)
        if old and old.get("leaning") == leaning:
            old["seen"] = int(old.get("seen", 1)) + 1
            old["last_seen"] = time.strftime("%Y-%m-%d", time.localtime(timestamp))
        else:
            clues.insert(0, {"matter": matter, "kind": matter[:60], "time": None, "leaning": leaning, "seen": 1, "last_seen": time.strftime("%Y-%m-%d", time.localtime(timestamp))})
        if old and old.get("seen", 0) >= 2:
            action = {"stay_silent": "stay silent", "remind_directly": "remind directly", "track_for_follow_up": "track for follow-up"}[leaning]
            specific.insert(0, f"{matter[:60]} → {action}")
            clues = [clue for clue in clues if clue is not old]
        version = _save_guideline(conn, specific, clues, f"从提醒反馈更新线索：{reply.strip()}", timestamp)
        return {"stored": True, "promoted": bool(old and old.get("seen", 0) >= 2), "version": version}
    return {"stored": True, "promoted": False, "version": version}


def _decide_event(conn: sqlite3.Connection, event: dict[str, Any]) -> dict[str, Any]:
    """Explainable event decision using versioned user guidance, explicit rules and context."""
    content = event["content"].strip()
    lowered = content.casefold()
    all_memories = conn.execute("SELECT id,kind,title,summary,details FROM memory_entries WHERE confirmed=1 ORDER BY updated_at DESC LIMIT 100").fetchall()
    memories = [row for row in all_memories if row["title"].casefold() in lowered or any(part and part.casefold() in lowered for part in row["summary"].split()[:8])]
    memories = memories[:8]
    # For English or space-delimited names, also use a conservative SQLite text search.
    if not memories:
        tokens = [token for token in content.replace("，", " ").replace("。", " ").split() if len(token) >= 2][:12]
        if tokens:
            clauses = " OR ".join("title LIKE ? OR summary LIKE ? OR details LIKE ?" for _ in tokens)
            args = [value for token in tokens for value in (f"%{token}%", f"%{token}%", f"%{token}%")]
            memories = conn.execute(f"SELECT id,kind,title,summary,details FROM memory_entries WHERE confirmed=1 AND ({clauses}) ORDER BY updated_at DESC LIMIT 8", args).fetchall()
    memory_ids = [row["id"] for row in memories]
    urgent_words = ("立即", "马上", "紧急", "尽快", "现在处理", "今天必须", "取消", "故障", "逾期")
    follow_words = ("截止", "之前", "前发", "记得", "跟进", "回复", "等待", "准备", "安排", "明天", "周五", "下周", "会议")
    silent_words = ("谢谢", "收到", "好的", "了解", "已完成", "不用了", "仅供参考")
    guideline_version, guideline_rules, _ = _latest_guideline(conn)
    learned = _match_learned_rule(guideline_rules, event)
    rule = _matching_rule(conn, event)
    if event["priority"] >= 3 or any(word in content for word in urgent_words):
        action, reason = "tell_now", "事件标记为紧急，或包含需要立即处理的表达。"
    elif learned:
        action = learned["action"]
        reason = f"命中版本 {guideline_version} 的用户提醒指南：{learned['rule']}。"
    elif rule:
        action = rule["action"]
        reason = f"命中用户确认的动态规则“{rule['instruction']}”，关键词：{'、'.join(rule['keywords'])}。"
    elif any(word in content for word in silent_words) and not any(word in content for word in follow_words):
        action, reason = "silent", "内容像确认、感谢或已完成反馈，没有发现新的行动。"
    elif any(word in content for word in follow_words):
        action, reason = "follow_up", "检测到截止时间、等待回复或后续动作；先安排跟进，避免立刻打扰。"
    else:
        action, reason = "silent", "当前没有检测到紧急性或明确后续动作。"
    if memory_ids:
        reason += f" 已匹配 {len(memory_ids)} 条已确认记忆：" + "、".join(row["title"] for row in memories[:3]) + "。"
    return {"action": action, "reason": reason, "memory_ids": memory_ids, "rule_id": rule["id"] if rule else None}


def _extract_candidates(conn: sqlite3.Connection, event: dict[str, Any], decision: dict[str, Any], created_at: float) -> int:
    """Create reviewable candidates; nothing enters Wiki until the user confirms."""
    content = event["content"].strip()
    created = 0
    person_match = next((part for part in content.replace("，", " ").replace("。", " ").split() if any(mark in part for mark in ("老师", "同学", "客户", "经理", "医生"))), None)
    if person_match:
        conn.execute("INSERT INTO harness_candidates(id,event_id,kind,title,summary,details,priority,created_at) VALUES(?,?,?,?,?,?,?,?)",
                     (str(uuid.uuid4()), event["id"], "person", person_match[:80], "从事件中识别到的人物，待确认后写入 Wiki。", content, event["priority"], created_at))
        created += 1
    if any(word in content for word in ("项目", "申请", "课程", "装修", "旅行")):
        title = next((part for part in content.replace("，", " ").replace("。", " ").split() if any(mark in part for mark in ("项目", "申请", "课程", "装修", "旅行"))), "相关事项")
        conn.execute("INSERT INTO harness_candidates(id,event_id,kind,title,summary,details,priority,created_at) VALUES(?,?,?,?,?,?,?,?)",
                     (str(uuid.uuid4()), event["id"], "project", title[:80], "从事件中识别到的项目背景，待确认后写入 Wiki。", content, event["priority"], created_at))
        created += 1
    if decision["action"] in ("tell_now", "follow_up"):
        conn.execute("INSERT INTO harness_candidates(id,event_id,kind,title,summary,details,due_at,priority,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                     (str(uuid.uuid4()), event["id"], "followup", content[:120], "从事件中识别到的潜在跟进事项，确认后才会建立正式待办。", decision["reason"], (created_at if decision["action"] == "tell_now" else created_at + 86400), event["priority"], created_at))
        created += 1
    return created


def _send_due_reminders(conn: sqlite3.Connection, now: float | None = None) -> int:
    current = now or time.time()
    due = conn.execute("SELECT id,title,details,due_at,source_event_id,priority FROM followup_items WHERE status='open' AND due_at IS NOT NULL AND due_at<=? AND reminder_sent_at IS NULL", (current,)).fetchall()
    for item in due:
        notification_id = str(uuid.uuid4())
        message = f"{item['title']} · 已到提醒时间"
        conn.execute("INSERT INTO harness_notifications(id,item_id,title,message,created_at) VALUES(?,?,?,?,?)",
                     (notification_id, item["id"], "跟进提醒", message, current))
        proactive_id = str(uuid.uuid4())
        conn.execute("INSERT OR IGNORE INTO harness_proactive_outputs(id,event_id,action,content,created_at,delivered_at) VALUES(?,?,?,?,?,?)",
                     (proactive_id,item["source_event_id"],"tell_now",message,current,current))
        conn.execute("UPDATE followup_items SET reminder_sent_at=?,updated_at=? WHERE id=?", (current,current,item["id"]))
    return len(due)


@router.get("/status")
def status() -> dict[str, Any]:
    with _connect() as conn:
        _send_due_reminders(conn)
        queued = conn.execute("SELECT COUNT(*) AS n FROM harness_events WHERE status='queued'").fetchone()["n"]
        stale_before = time.time() - PROCESSING_TIMEOUT_SECONDS
        conn.execute("UPDATE harness_events SET status='queued',processing_at=NULL WHERE status='processing' AND processed_at IS NULL AND processing_at<?", (stale_before,))
        recent = conn.execute("SELECT id,source,session_id,content,priority,status,created_at,processed_at,result,call_mode FROM harness_events ORDER BY created_at DESC LIMIT 30").fetchall()
        runs = conn.execute("SELECT id,event_count,priority,status,result,model_calls,input_chars,created_at FROM harness_runs ORDER BY created_at DESC LIMIT 20").fetchall()
        open_items = conn.execute("SELECT f.*,m.title AS memory_title FROM followup_items f LEFT JOIN memory_entries m ON m.id=f.memory_id ORDER BY CASE WHEN f.status='open' THEN 0 ELSE 1 END, f.due_at IS NULL, f.due_at ASC, f.updated_at DESC LIMIT 100").fetchall()
        memories = conn.execute("SELECT * FROM memory_entries ORDER BY updated_at DESC LIMIT 100").fetchall()
        notifications = conn.execute("SELECT * FROM harness_notifications ORDER BY created_at DESC LIMIT 30").fetchall()
        decisions = conn.execute("SELECT * FROM harness_decisions ORDER BY created_at DESC LIMIT 50").fetchall()
        candidates = conn.execute("SELECT c.*,e.source AS event_source,e.content AS event_content FROM harness_candidates c LEFT JOIN harness_events e ON e.id=c.event_id WHERE c.status='pending' ORDER BY c.created_at DESC LIMIT 50").fetchall()
        tasks = [_harness_task_view(task) for task in task_queue.list_tasks(kind_prefix="harness:", limit=50)]
        task_updates = task_queue.recent_events(limit=100, kind_prefix="harness:")
        watch_paths = conn.execute("SELECT * FROM harness_watch_paths ORDER BY created_at DESC").fetchall()
        guideline_version, guideline_rules, guideline_clues = _latest_guideline(conn)
        return {"queued": queued, "dailyCalls": _daily_calls(conn), "dailyBudget": DAILY_CALL_BUDGET,
                "windowSeconds": BATCH_WINDOW_SECONDS, "queueLimit": MAX_QUEUED_EVENTS, "modelConfigured": bool(os.getenv("DEEPSEEK_API_KEY")),
                "eventStream": {"path": "/api/events/stream", "durable": True, "retainedEvents": 2000},
                "stream": {"enabled": True, "heartbeatSeconds": SSE_HEARTBEAT_SECONDS},
                "events": _dicts(recent), "runs": _dicts(runs), "items": _dicts(open_items),
                "memories": _dicts(memories), "notifications": _dicts(notifications), "decisions": _dicts(decisions), "candidates": _dicts(candidates), "tasks": _dicts(tasks), "taskUpdates": _dicts(task_updates),
                "rules": [{**dict(row), "keywords": json.loads(row["keywords_json"] or "[]"), "sources": json.loads(row["sources_json"] or "[]")} for row in conn.execute("SELECT * FROM harness_rules ORDER BY updated_at DESC LIMIT 100").fetchall()],
                "guideline": {"version": guideline_version, "specific": guideline_rules, "clues": guideline_clues},
                "learningRuns": _dicts(conn.execute("SELECT * FROM harness_learning_runs ORDER BY created_at DESC LIMIT 20").fetchall()),
                "proactiveOutputs": _dicts(conn.execute("SELECT id,event_id,action,content,created_at,reviewed_at,delivered_at FROM harness_proactive_outputs ORDER BY created_at DESC LIMIT 30").fetchall()),
                "watchPaths": _dicts(watch_paths)}


@router.get("/watch-paths")
def list_watch_paths() -> dict[str, Any]:
    with _connect() as conn:
        rows = conn.execute("SELECT * FROM harness_watch_paths ORDER BY created_at DESC").fetchall()
    return {"watchPaths": _dicts(rows)}


@router.post("/watch-paths")
def add_watch_path(payload: WatchPathInput) -> dict[str, Any]:
    target = str(Path(payload.path).expanduser().resolve())
    snapshot = _file_snapshot(target, payload.recursive)
    if not snapshot["exists"]:
        raise HTTPException(422, "文件或目录不存在")
    now = time.time()
    watch_id = str(uuid.uuid4())
    try:
        with _connect() as conn:
            conn.execute("INSERT INTO harness_watch_paths(id,path,label,recursive,snapshot_json,created_at,updated_at) VALUES(?,?,?,?,?,?,?)", (watch_id, target, payload.label.strip() or Path(target).name, int(payload.recursive), json.dumps(snapshot), now, now))
    except sqlite3.IntegrityError:
        raise HTTPException(409, "该路径已经在监听")
    return {"ok": True, "watchPathId": watch_id, "snapshot": snapshot}


@router.delete("/watch-paths/{watch_id}")
def delete_watch_path(watch_id: str) -> dict[str, Any]:
    with _connect() as conn:
        cur = conn.execute("DELETE FROM harness_watch_paths WHERE id=?", (watch_id,))
        if cur.rowcount == 0:
            raise HTTPException(404, "监听路径不存在")
    return {"ok": True}


def _poll_watch_paths() -> int:
    changed = 0
    with _connect() as conn:
        rows = conn.execute("SELECT * FROM harness_watch_paths WHERE enabled=1").fetchall()
        for row in rows:
            current = _file_snapshot(row["path"], bool(row["recursive"]))
            previous = json.loads(row["snapshot_json"] or "{}")
            if current == previous:
                continue
            now = time.time()
            label = row["label"] or row["path"]
            content = f"文件监听发现变化：{label} ({row['path']})；当前状态：{current}；之前状态：{previous}"
            event_id = str(uuid.uuid4())
            fp = _fingerprint("file_watch", content)
            duplicate = conn.execute("SELECT id FROM harness_events WHERE fingerprint=? AND created_at>? ORDER BY created_at DESC LIMIT 1", (fp, now - 300)).fetchone()
            if not duplicate:
                conn.execute("INSERT INTO harness_events(id,source,content,priority,fingerprint,status,created_at) VALUES(?,?,?,?,?,'queued',?)", (event_id, "file_watch", content, 2, fp, now))
                changed += 1
            conn.execute("UPDATE harness_watch_paths SET snapshot_json=?,updated_at=? WHERE id=?", (json.dumps(current, ensure_ascii=False), now, row["id"]))
    return changed


@router.post("/events")
async def add_event(payload: EventInput) -> dict[str, Any]:
    now = time.time()
    event_id = payload.event_id or str(uuid.uuid4())
    source = payload.source.strip()
    session_id = payload.session_id.strip()
    fp = _fingerprint(source, payload.content)
    with _connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        duplicate = conn.execute("SELECT id FROM harness_events WHERE fingerprint=? AND created_at>? AND status IN ('queued','processing','processed') ORDER BY created_at DESC LIMIT 1", (fp, now - 86400)).fetchone()
        if duplicate:
            return {"accepted": False, "duplicate": True, "duplicateOf": duplicate["id"], "queued": conn.execute("SELECT COUNT(*) FROM harness_events WHERE status='queued'").fetchone()[0]}
        queued = conn.execute("SELECT COUNT(*) AS n FROM harness_events WHERE status='queued'").fetchone()["n"]
        if queued >= MAX_QUEUED_EVENTS:
            raise HTTPException(429, {"code": "event_queue_full", "message": "事件队列已满，请稍后重试", "queued": queued, "limit": MAX_QUEUED_EVENTS})
        try:
            conn.execute("INSERT INTO harness_events(id,source,session_id,content,priority,fingerprint,status,created_at) VALUES(?,?,?,?,?,?,'queued',?)", (event_id,source,session_id,payload.content.strip(),payload.priority,fp,now))
        except sqlite3.IntegrityError:
            return {"accepted": False, "duplicate": True, "duplicateOf": event_id}
        count = conn.execute("SELECT COUNT(*) FROM harness_events WHERE status='queued'").fetchone()[0]
    try:
        await asyncio.to_thread(task_queue.publish_system_event, "event_received", "harness", event_id, {"event_id": event_id, "source": source, "session_id": session_id, "priority": payload.priority, "content": payload.content.strip()[:1200]})
    except Exception:
        pass
    return {"accepted": True, "eventId": event_id, "queued": count, "readyAfterSeconds": BATCH_WINDOW_SECONDS}


@router.post("/signals")
async def add_signal(payload: SignalInput) -> dict[str, Any]:
    modality = payload.modality
    source = payload.source.strip()
    if source.casefold() in {"glasses", "camera", "wearable", "mic", "microphone", "smart_glasses"} and modality not in {"audio", "image", "video"}:
        raise HTTPException(422, "硬件来源必须使用 audio、image 或 video 模态")
    if source.casefold() in {"device", "pa_device", "system_monitor", "os"} and modality != "system":
        raise HTTPException(422, "PA 运行设备来源必须使用 system 模态")
    event_id = payload.event_id or str(uuid.uuid4())
    now = time.time()
    content = f"[{modality}/{payload.event_type}] {payload.content.strip()}"
    urgent = _is_urgent_signal(content, payload.priority)
    event = await add_event(EventInput(source=source, session_id=payload.session_id, content=content, priority=payload.priority, event_id=event_id))
    if not event.get("accepted"):
        return {**event, "signalStored": False}
    try:
        with _connect() as conn:
            conn.execute("INSERT INTO harness_signals(event_id,modality,event_type,payload_json,occurred_at,schema_version) VALUES(?,?,?,?,?,1)",
                         (event_id, modality, payload.event_type, json.dumps(payload.payload, ensure_ascii=False), payload.occurred_at or now))
    except Exception:
        with _connect() as conn:
            conn.execute("UPDATE harness_events SET status='failed',result=? WHERE id=?", ("signal metadata persistence failed", event_id))
        raise
    if urgent:
        immediate = await process_events(event_ids=[event_id])
        await _publish_stream("signal_processed", {"event_id": event_id, "urgent": True, "result": immediate})
    else:
        key = (source.casefold(), payload.session_id.strip())
        _signal_windows.setdefault(key, []).append(now)
        await _publish_stream("signal_received", {"event_id": event_id, "source": source, "session_id": payload.session_id.strip(), "urgent": False})
    return {**event, "signalStored": True, "schemaVersion": 1, "urgent": urgent, "readyAfterSeconds": 0 if urgent else BATCH_WINDOW_SECONDS}


@router.get("/stream")
async def harness_stream(request: Request, after: str | None = Query(default=None)) -> StreamingResponse:
    return await events_stream(request, after)


async def events_stream(request: Request, after: str | None = None) -> StreamingResponse:
    queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=100)
    _stream_subscribers.add(queue)
    async def stream():
        last_heartbeat = time.monotonic()
        await asyncio.to_thread(task_queue.init_db)
        recent = await asyncio.to_thread(task_queue.events_after, 0, 1)
        cursor = max(0, int(recent[0]["seq"]) - 1) if after is None and recent else (int(after) if after and after.isdigit() else 0)
        try:
            yield ": connected\n\n"
            while True:
                if await request.is_disconnected():
                    break
                try:
                    await asyncio.wait_for(queue.get(), timeout=1)
                except asyncio.TimeoutError:
                    pass
                system_events = await asyncio.to_thread(task_queue.events_after, cursor, 200)
                for stored_event in system_events:
                    cursor = max(cursor, int(stored_event["seq"]))
                    event = {"id": str(stored_event["seq"]), "kind": stored_event["kind"], "source": stored_event["source"], "entity_id": stored_event["entity_id"], "created_at": stored_event["created_at"], **stored_event.get("payload", {})}
                    yield f"id: {event['id']}\ndata: {json.dumps(event, ensure_ascii=False)}\n\n"
                if time.monotonic() - last_heartbeat >= SSE_HEARTBEAT_SECONDS:
                    last_heartbeat = time.monotonic()
                    yield ": heartbeat\n\n"
        finally:
            _stream_subscribers.discard(queue)
    return StreamingResponse(stream(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"})


@router.post("/proactive/outputs")
def record_proactive_output(payload: dict[str, Any]) -> dict[str, Any]:
    event_id = str(payload.get("event_id") or "").strip() or None
    action = str(payload.get("action") or "").strip()
    content = str(payload.get("content") or "").strip()
    if action not in {"tell_now", "follow_up", "silent"} or not content:
        raise HTTPException(422, "主动提醒记录需要有效 action 和 content")
    output_id = str(uuid.uuid4())
    delivered_at = time.time() if payload.get("delivered") else None
    with _connect() as conn:
        conn.execute("INSERT INTO harness_proactive_outputs(id,event_id,action,content,created_at,delivered_at) VALUES(?,?,?,?,?,?)", (output_id,event_id,action,content,time.time(),delivered_at))
    return {"ok": True, "outputId": output_id}


@router.post("/proactive/feedback")
def record_proactive_feedback(payload: ProactiveFeedbackInput) -> dict[str, Any]:
    with _connect() as conn:
        return _store_proactive_feedback(conn, payload.output_id, payload.reply)


@router.post("/rules/parse")
def parse_rule(payload: RuleInput) -> dict[str, Any]:
    return _parse_rule_instruction(payload.instruction)


@router.post("/rules")
def create_rule(payload: RuleConfirm) -> dict[str, Any]:
    if not any(value.strip() for value in payload.keywords):
        raise HTTPException(422, "触发关键词不能为空")
    rule_id, now = str(uuid.uuid4()), time.time()
    keywords = list(dict.fromkeys(value.strip() for value in payload.keywords if value.strip()))
    sources = list(dict.fromkeys(value.strip() for value in payload.sources if value.strip()))
    with _connect() as conn:
        conn.execute("INSERT INTO harness_rules(id,instruction,action,keywords_json,sources_json,enabled,confirmed,created_at,updated_at) VALUES(?,?,?,?,?,1,1,?,?)",
                     (rule_id, payload.instruction.strip(), payload.action, json.dumps(keywords, ensure_ascii=False), json.dumps(sources, ensure_ascii=False), now, now))
    return {"ok": True, "id": rule_id, "instruction": payload.instruction.strip(), "action": payload.action, "keywords": keywords, "sources": sources, "confirmed": True}


@router.patch("/rules/{rule_id}")
def update_rule(rule_id: str, payload: RulePatch) -> dict[str, Any]:
    changes = payload.model_dump(exclude_unset=True)
    if not changes:
        return {"ok": True}
    changes = {"enabled": int(value) if key == "enabled" else value for key, value in changes.items()}
    changes["updated_at"] = time.time()
    with _connect() as conn:
        if not conn.execute("SELECT 1 FROM harness_rules WHERE id=?", (rule_id,)).fetchone():
            raise HTTPException(404, "动态规则不存在")
        conn.execute(f"UPDATE harness_rules SET {','.join(f'{key}=?' for key in changes)} WHERE id=?", (*changes.values(), rule_id))
    return {"ok": True}


@router.delete("/rules/{rule_id}")
def delete_rule(rule_id: str) -> dict[str, Any]:
    with _connect() as conn:
        cur = conn.execute("DELETE FROM harness_rules WHERE id=?", (rule_id,))
        if cur.rowcount == 0:
            raise HTTPException(404, "动态规则不存在")
    return {"ok": True}


@router.get("/memories")
def list_memories(kind: str | None = None) -> dict[str, Any]:
    with _connect() as conn:
        rows = conn.execute("SELECT * FROM memory_entries WHERE (? IS NULL OR kind=?) ORDER BY updated_at DESC", (kind,kind)).fetchall()
        return {"memories": _dicts(rows)}


@router.post("/memories")
def create_memory(payload: MemoryInput) -> dict[str, Any]:
    now, entry_id = time.time(), str(uuid.uuid4())
    with _connect() as conn:
        if payload.source_event_id and not conn.execute("SELECT 1 FROM harness_events WHERE id=?", (payload.source_event_id,)).fetchone():
            raise HTTPException(404, "来源事件不存在")
        conn.execute("INSERT INTO memory_entries(id,kind,title,summary,details,source,source_event_id,confirmed,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                     (entry_id,payload.kind,payload.title.strip(),payload.summary.strip(),payload.details.strip(),payload.source.strip(),payload.source_event_id,int(payload.confirmed),now,now))
        return {"ok": True, "id": entry_id}


@router.patch("/memories/{memory_id}")
def update_memory(memory_id: str, payload: MemoryPatch) -> dict[str, Any]:
    changes = payload.model_dump(exclude_unset=True)
    if not changes:
        return {"ok": True}
    changes["updated_at"] = time.time()
    changes = {k: (int(v) if k == "confirmed" else v) for k,v in changes.items()}
    with _connect() as conn:
        if not conn.execute("SELECT 1 FROM memory_entries WHERE id=?", (memory_id,)).fetchone():
            raise HTTPException(404, "记忆页面不存在")
        conn.execute(f"UPDATE memory_entries SET {','.join(f'{k}=?' for k in changes)} WHERE id=?", (*changes.values(),memory_id))
    return {"ok": True}


@router.delete("/memories/{memory_id}")
def delete_memory(memory_id: str) -> dict[str, Any]:
    with _connect() as conn:
        cur = conn.execute("DELETE FROM memory_entries WHERE id=?", (memory_id,))
        if cur.rowcount == 0:
            raise HTTPException(404, "记忆页面不存在")
    return {"ok": True}


@router.get("/memories/search")
def search_memories(q: str = Query(min_length=1, max_length=300)) -> dict[str, Any]:
    query = f"%{q.strip()}%"
    with _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM memory_entries WHERE title LIKE ? OR summary LIKE ? OR details LIKE ? ORDER BY confirmed DESC, updated_at DESC LIMIT 20",
            (query, query, query),
        ).fetchall()
        return {"memories": _dicts(rows)}


_LEGACY_TASK_STATUS = {
    "PENDING": "queued",
    "RUNNING": "running",
    "CANCELLING": "cancelling",
    "COMPLETED": "completed",
    "FAILED": "failed",
    "CANCELLED": "cancelled",
}


def _harness_task_view(task: dict[str, Any]) -> dict[str, Any]:
    """把持久化队列任务投影成旧版 harness_tasks 字段，保持前端与接口兼容。"""
    status = _LEGACY_TASK_STATUS.get(task["status"], str(task["status"]).lower())
    result = task.get("result")
    if isinstance(result, dict):
        result_text = str(result.get("text", ""))
    elif result is None:
        result_text = ""
    else:
        result_text = str(result)
    payload = task.get("payload") or {}
    return {
        "id": task["id"],
        "title": task["title"],
        "prompt": payload.get("prompt", ""),
        "task_type": payload.get("task_type", "memory_summary"),
        "status": status,
        "progress": task["progress"],
        "current_step": task["current_step"],
        "result": result_text,
        "error": task["error"],
        "attempts": task["attempts"],
        "max_attempts": task["max_attempts"],
        "worker_id": task["worker_id"],
        "checkpoint": task.get("checkpoint") or {},
        "created_at": task["created_at"],
        "started_at": task["started_at"],
        "finished_at": task["finished_at"],
        "cancel_requested": int(task["status"] == "CANCELLING"),
    }


def _query_terms(prompt: str) -> list[str]:
    import re
    text = prompt.casefold()
    for phrase in ("帮我", "请把", "请帮我", "整理", "总结", "汇总", "相关", "最近", "本周", "本月", "上周", "进展", "情况", "当前", "内容", "记录", "信息", "数据", "哪些", "如何", "一下"):
        text = text.replace(phrase, " ")
    tokens = re.findall(r"[a-z0-9][a-z0-9._-]*|[\u4e00-\u9fff]+", text)
    terms: list[str] = []
    for token in tokens:
        if re.fullmatch(r"[\u4e00-\u9fff]+", token):
            terms.append(token)
        elif len(token) >= 2:
            terms.append(token)
    stop = {"项目", "最近", "情况", "内容", "记录", "跟进", "事项", "当前", "关于", "以及", "和", "的", "了", "吗", "吧", "这个", "那个"}
    return list(dict.fromkeys(term for term in terms if term not in stop and len(term) >= 2))


def _rank_records(records: list[sqlite3.Row], fields: tuple[str, ...], terms: list[str]) -> list[tuple[int, sqlite3.Row]]:
    if not terms:
        return [(0, row) for row in records]
    ranked = []
    for row in records:
        text = " ".join(str(row[field] or "").casefold() for field in fields)
        matched = {term for term in terms if term in text}
        if matched:
            title = str(row[fields[0]] or "").casefold()
            score = sum(2 if term in title else 1 for term in matched)
            ranked.append((score, row))
    return sorted(ranked, key=lambda pair: pair[0], reverse=True)


def _load_task_sources(prompt: str) -> tuple[list[tuple[int, sqlite3.Row]], list[tuple[int, sqlite3.Row]], list[tuple[int, sqlite3.Row]], int]:
    terms = _query_terms(prompt)
    with _connect() as conn:
        memories = conn.execute("SELECT kind,title,summary,details,source,updated_at FROM memory_entries WHERE confirmed=1 ORDER BY updated_at DESC LIMIT 100").fetchall()
        events = conn.execute("SELECT source,content,priority,created_at FROM harness_events WHERE status='processed' ORDER BY created_at DESC LIMIT 50").fetchall()
        items = conn.execute("SELECT title,details,due_at,priority,status FROM followup_items WHERE status='open' ORDER BY priority DESC,due_at ASC LIMIT 50").fetchall()
    return (_rank_records(memories, ("title", "summary", "details"), terms),
            _rank_records(events, ("content", "source"), terms),
            _rank_records(items, ("title", "details"), terms), len(terms))


def _relevance_note(score: int, term_count: int) -> str:
    if term_count == 0:
        return "未指定检索词，按最近记录展示"
    matched = (score + 1) // 2
    return f"关键词覆盖 {matched}/{term_count}，加权分 {score}"


def _dedupe_ranked(records: list[tuple[int, sqlite3.Row]], fields: tuple[str, ...], limit: int) -> list[tuple[int, sqlite3.Row]]:
    result = []
    seen = set()
    for score, row in records:
        signature = " ".join(str(row[field] or "").casefold() for field in fields)
        if signature in seen:
            continue
        seen.add(signature)
        result.append((score, row))
        if len(result) >= limit:
            break
    return result


def _build_memory_summary(prompt: str, sources: tuple[list[tuple[int, sqlite3.Row]], list[tuple[int, sqlite3.Row]], list[tuple[int, sqlite3.Row]], int] | None = None) -> str:
    memories, events, items, term_count = sources or _load_task_sources(prompt)
    memories = _dedupe_ranked(memories, ("title", "summary", "details"), 20)
    items = _dedupe_ranked(items, ("title", "details"), 20)
    events = _dedupe_ranked(events, ("source", "content"), 10)
    lines = [f"个人记忆总结：{prompt}", "", "## 已确认 Wiki"]
    lines += [f"- [{m['kind']}] {m['title']}：{m['summary'] or m['details'][:240]}（来源：{m['source'] or '未填写'}；更新：{time.strftime('%Y-%m-%d', time.localtime(m['updated_at']))}；{_relevance_note(score, term_count)}）" for score, m in memories] or ["- 没有找到匹配的已确认记忆。"]
    lines += ["", "## 相关待跟进事项"]
    lines += [f"- {i['title']}：{i['details'][:220]}（优先级 {i['priority']}；提醒时间：{time.strftime('%Y-%m-%d %H:%M', time.localtime(i['due_at'])) if i['due_at'] else '未设置'}；{_relevance_note(score, term_count)}）" for score, i in items] or ["- 没有找到匹配的未完成事项。"]
    lines += ["", "## 相关事件线索"]
    lines += [f"- [{e['source']}] {e['content'][:280]}（{_relevance_note(score, term_count)}）" for score, e in events] or ["- 没有找到匹配的已处理事件。"]
    lines += ["", "以上内容来自本地已确认记忆、处理记录和开放事项；相关度用于说明关键词命中，不代表事实置信度。"]
    return "\n".join(lines)


def _build_event_digest(prompt: str, sources: tuple[list[tuple[int, sqlite3.Row]], list[tuple[int, sqlite3.Row]], list[tuple[int, sqlite3.Row]], int] | None = None) -> str:
    _, events, items, term_count = sources or _load_task_sources(prompt)
    events = _dedupe_ranked(events, ("source", "content"), 30)
    items = _dedupe_ranked(items, ("title", "details"), 20)
    lines = [f"相关事件摘要：{prompt}", "", "## 已处理事件"]
    lines += [f"- {time.strftime('%Y-%m-%d %H:%M', time.localtime(e['created_at']))} [{e['source']}] {e['content'][:360]}（优先级 {e['priority']}；{_relevance_note(score, term_count)}）" for score, e in events] or ["- 没有找到匹配的已处理事件。"]
    lines += ["", "## 仍开放的后续事项"]
    lines += [f"- {i['title']}：{i['details'][:220]}（{_relevance_note(score, term_count)}）" for score, i in items] or ["- 没有找到匹配的开放事项。"]
    lines += ["", "本摘要只整理已有记录，不推断事件之间的因果关系；相关度反映关键词命中，不代表事实置信度。"]
    return "\n".join(lines)


@router.post("/tasks")
async def create_background_task(payload: TaskInput) -> dict[str, Any]:
    """任务写入持久化队列后立即返回，由独立 Worker 进程执行（服务重启不丢任务）。"""
    title, prompt = payload.title.strip(), payload.prompt.strip()
    task_id = await broker.enqueue_task(
        f"harness:{payload.task_type}",
        title,
        {"title": title, "prompt": prompt, "task_type": payload.task_type},
    )
    return {"ok": True, "taskId": task_id, "status": "queued"}


@router.post("/tasks/{task_id}/stop")
async def stop_background_task(task_id: str) -> dict[str, Any]:
    status = task_queue.cancel(task_id)
    if status is None:
        raise HTTPException(404, "后台任务不存在")
    return {"ok": True, "status": _LEGACY_TASK_STATUS.get(status, status.lower())}


@router.post("/candidates/{candidate_id}")
def decide_candidate(candidate_id: str, payload: CandidateDecision) -> dict[str, Any]:
    now = time.time()
    with _connect() as conn:
        candidate = conn.execute("SELECT * FROM harness_candidates WHERE id=? AND status='pending'", (candidate_id,)).fetchone()
        if not candidate:
            raise HTTPException(404, "候选项不存在或已经处理")
        if payload.decision == "reject":
            conn.execute("UPDATE harness_candidates SET status='rejected' WHERE id=?", (candidate_id,))
            return {"ok": True, "decision": "reject"}
        title = (payload.title or candidate["title"]).strip()
        summary = (payload.summary if payload.summary is not None else candidate["summary"]).strip()
        details = (payload.details if payload.details is not None else candidate["details"]).strip()
        due_at = payload.due_at if payload.due_at is not None else candidate["due_at"]
        priority = payload.priority if payload.priority is not None else candidate["priority"]
        if candidate["kind"] == "followup":
            item_id = str(uuid.uuid4())
            conn.execute("INSERT INTO followup_items(id,title,details,due_at,priority,status,source_event_id,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
                         (item_id, title, details, due_at, priority, "open", candidate["event_id"], now, now))
            output = {"type": "item", "id": item_id}
        else:
            memory_id = str(uuid.uuid4())
            conn.execute("INSERT INTO memory_entries(id,kind,title,summary,details,source,source_event_id,confirmed,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                         (memory_id, candidate["kind"], title, summary, details, "用户确认的事件候选", candidate["event_id"], 1, now, now))
            output = {"type": "memory", "id": memory_id}
        conn.execute("UPDATE harness_candidates SET status='confirmed' WHERE id=?", (candidate_id,))
        return {"ok": True, "decision": "confirm", **output}


@router.post("/items")
def create_item(payload: FollowupInput) -> dict[str, Any]:
    now, item_id = time.time(), str(uuid.uuid4())
    with _connect() as conn:
        if payload.memory_id and not conn.execute("SELECT 1 FROM memory_entries WHERE id=?", (payload.memory_id,)).fetchone():
            raise HTTPException(404, "关联记忆不存在")
        if payload.source_event_id and not conn.execute("SELECT 1 FROM harness_events WHERE id=?", (payload.source_event_id,)).fetchone():
            raise HTTPException(404, "来源事件不存在")
        conn.execute("INSERT INTO followup_items(id,title,details,due_at,priority,memory_id,source_event_id,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
                     (item_id,payload.title.strip(),payload.details.strip(),payload.due_at,payload.priority,payload.memory_id,payload.source_event_id,now,now))
    return {"ok": True, "id": item_id}


@router.patch("/items/{item_id}")
def update_item(item_id: str, payload: FollowupPatch) -> dict[str, Any]:
    changes = payload.model_dump(exclude_unset=True)
    if not changes:
        return {"ok": True}
    changes["updated_at"] = time.time()
    with _connect() as conn:
        if not conn.execute("SELECT 1 FROM followup_items WHERE id=?", (item_id,)).fetchone():
            raise HTTPException(404, "跟进事项不存在")
        conn.execute(f"UPDATE followup_items SET {','.join(f'{k}=?' for k in changes)} WHERE id=?", (*changes.values(),item_id))
    return {"ok": True}


async def _summarize(events: list[dict[str, Any]]) -> tuple[str, int, str]:
    text = "\n".join(f"[{e['source']} / priority {e['priority']}] {e['content']}" for e in events)
    if os.getenv("HARNESS_USE_LLM", "0") != "1" or not os.getenv("DEEPSEEK_API_KEY"):
        distinct: list[str] = []
        seen: set[str] = set()
        for event in events:
            content = event["content"].strip()
            key = " ".join(content.casefold().split())
            if key not in seen:
                seen.add(key)
                distinct.append(content)
        return f"演示处理：合并 {len(events)} 条事件。\n\n重点：\n" + "\n".join(f"- {s[:360]}" for s in distinct), 0, "mock"
    from deepseek import chat_completion
    response = await chat_completion(messages=[
        {"role": "system", "content": "你是个人事项跟进助手。归纳事件事实、潜在待办和需要用户确认的信息。不得将推测写成事实，不要擅自添加日期。"},
        {"role": "user", "content": text},
    ], tools=[], temperature=0.1, max_tokens=1200)
    usage = getattr(response, "usage", None)
    tokens = int(getattr(usage, "total_tokens", 0) or 0) if usage else 0
    return response.choices[0].message.content or "模型未返回内容。", 1, f"llm:{tokens} tokens"


def _learn_from_feedback_batch(conn: sqlite3.Connection, outputs: list[sqlite3.Row], now: float) -> dict[str, Any]:
    _, specific, clues = _latest_guideline(conn)
    changed = False
    for output in outputs:
        reply = json.loads(output["feedback_json"] or "{}").get("reply", "")
        direct = _direct_feedback_rule(reply)
        if direct:
            continue
        leaning = None
        if any(word in reply for word in ("太晚", "太早", "这个时间", "现在不用", "暂时不用", "不用提醒", "没必要提醒", "不需要提醒")):
            leaning = "stay_silent"
        elif any(word in reply for word in ("應該早点", "应该早点", "早点告诉", "希望收到提醒", "有用", "及时提醒")):
            leaning = "remind_directly"
        elif any(word in reply for word in ("之后跟进", "帮我盯着", "稍后提醒", "继续跟踪")):
            leaning = "track_for_follow_up"
        if not leaning:
            continue
        matter = output["content"][:100]
        clue = next((item for item in clues if item.get("matter") == matter), None)
        if clue and clue.get("leaning") == leaning:
            clue["seen"] = int(clue.get("seen", 1)) + 1
            clue["last_seen"] = time.strftime("%Y-%m-%d", time.localtime(now))
        else:
            clue = {"matter": matter, "kind": matter[:60], "time": None, "leaning": leaning, "seen": 1, "last_seen": time.strftime("%Y-%m-%d", time.localtime(now))}
            clues.insert(0, clue)
        changed = True
        if clue["seen"] >= 2:
            action = {"stay_silent": "stay silent", "remind_directly": "remind directly", "track_for_follow_up": "track for follow-up"}[leaning]
            specific = [rule for rule in specific if matter.casefold() not in rule.casefold()]
            specific.insert(0, f"{matter[:60]} → {action}")
            clues.remove(clue)
    cutoff = time.time() - 14 * 86400
    clues = [clue for clue in clues if _parse_date_epoch(str(clue.get("last_seen", ""))) >= cutoff][:20]
    if changed:
        return {"version": _save_guideline(conn, specific[:20], clues, "按主动提醒反馈更新", now), "specific": specific[:20], "clues": clues}
    return {"version": _latest_guideline(conn)[0], "specific": specific[:20], "clues": clues}


def _parse_date_epoch(value: str) -> float:
    try:
        return time.mktime(time.strptime(value, "%Y-%m-%d"))
    except ValueError:
        return 0


async def run_daily_rule_learning(now: float | None = None) -> dict[str, Any]:
    timestamp = now or time.time()
    run_id = str(uuid.uuid4())
    with _connect() as conn:
        outputs = conn.execute("SELECT * FROM harness_proactive_outputs WHERE reviewed_at IS NOT NULL ORDER BY reviewed_at,id").fetchall()
        if not outputs:
            return {"status": "no_feedback", "exchangeCount": 0}
        output_ids = [row["id"] for row in outputs]
        conn.execute("INSERT INTO harness_learning_runs(id,guideline_version,exchange_count,status,created_at) VALUES(?,?,?,?,?)", (run_id,_latest_guideline(conn)[0],len(outputs),"running",timestamp))
    try:
        learned = await _learn_feedback_with_model([dict(row) for row in outputs], timestamp)
        with _connect() as conn:
            version = _save_guideline(conn, learned["specific"], learned["clues"], learned["change_note"], timestamp)
            conn.execute("UPDATE harness_learning_runs SET guideline_version=?,status='completed',change_note=? WHERE id=?", (version,learned["change_note"],run_id))
            conn.executemany("DELETE FROM harness_proactive_outputs WHERE id=? AND reviewed_at IS NOT NULL", [(output_id,) for output_id in output_ids])
        return {"status": "completed", "version": version, "exchangeCount": len(outputs), "changeNote": learned["change_note"]}
    except Exception as exc:
        with _connect() as conn:
            conn.execute("UPDATE harness_learning_runs SET status='failed',error=? WHERE id=?", (f"{type(exc).__name__}: {exc}",run_id))
        return {"status": "failed", "exchangeCount": len(outputs), "error": str(exc)}


async def _learn_feedback_with_model(outputs: list[dict[str, Any]], now: float) -> dict[str, Any]:
    current_version, specific, clues = (0, [], [])
    with _connect() as conn:
        current_version, specific, clues = _latest_guideline(conn)
    prompt = "你负责更新个人主动提醒指南。只学习用户对提醒方式和时机的反馈，不学习用户对事项内容本身的喜好。谢谢、做完、沉默和无关回复不算反馈。明确说‘以后/这类都…’则形成规则；含蓄反馈先存 clue，同类两次才升级。指南使用简体中文，格式为‘事项类别 → 直接提醒/稍后跟进/保持安静’。最多20条规则和20条clue；合并相似类别，冲突时保留较新的明确偏好。输出 JSON 对象，字段 specific、removed_rules、clues、change_note。clues 每项含 matter、kind、time、leaning（remind_directly/track_for_follow_up/stay_silent）、seen、last_seen。"
    try:
        from deepseek import chat_completion
    except Exception as exc:
        raise RuntimeError(f"规则学习模型不可用：{exc}") from exc
    response = await chat_completion(messages=[{"role":"system","content":prompt},{"role":"user","content":json.dumps({"current_specific":specific,"current_clues":clues,"feedback":outputs},ensure_ascii=False)}],tools=[],temperature=0.1,max_tokens=1800,timeout=60)
    try:
        content = response.choices[0].message.content or "{}"
    except (AttributeError, IndexError, TypeError) as exc:
        raise ValueError("规则学习模型响应结构无效") from exc
    try:
        data = json.loads(content)
    except json.JSONDecodeError:
        match = re.search(r"\{[\s\S]*\}", content)
        if not match:
            raise ValueError("规则学习模型未返回 JSON")
        data = json.loads(match.group(0))
    if not isinstance(data, dict):
        raise ValueError("规则学习模型 JSON 顶层必须是对象")
    next_specific = data.get("specific", specific)
    removed = data.get("removed_rules", [])
    raw_clues = data.get("clues", clues)
    if not isinstance(next_specific, list) or not isinstance(removed, list) or not isinstance(raw_clues, list):
        raise ValueError("规则学习模型字段类型无效")
    next_specific = [rule.strip() for rule in next_specific if isinstance(rule, str) and rule.strip()]
    removed_rules = {rule for rule in removed if isinstance(rule, str)}
    next_specific.extend(rule for rule in specific if rule not in removed_rules and rule not in next_specific)
    valid_clues = [clue for clue in raw_clues if isinstance(clue, dict) and clue.get("matter") and clue.get("leaning") in {"remind_directly", "track_for_follow_up", "stay_silent"}]
    return {"specific": next_specific[:20], "clues": valid_clues[:20], "change_note": str(data.get("change_note", ""))[:2000]}


async def _process_events_unlocked(force: bool = False, event_ids: list[str] | None = None) -> dict[str, Any]:
    now = time.time()
    with _connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if event_ids:
            placeholders = ",".join("?" for _ in event_ids)
            candidates = conn.execute(f"SELECT * FROM harness_events WHERE status='queued' AND id IN ({placeholders}) ORDER BY priority DESC, created_at ASC LIMIT ?", (*event_ids, MAX_BATCH_EVENTS)).fetchall()
        else:
            candidates = conn.execute("SELECT * FROM harness_events WHERE status='queued' AND (? OR created_at<=?) ORDER BY priority DESC, created_at ASC LIMIT ?", (1 if force else 0, now - BATCH_WINDOW_SECONDS, MAX_BATCH_EVENTS)).fetchall()
        if not event_ids and candidates:
            first_source, first_session = candidates[0]["source"], candidates[0]["session_id"]
            candidates = [row for row in candidates if row["source"] == first_source and row["session_id"] == first_session]
        if not candidates:
            return {"processed": False, "reason": "no_ready_events"}
        rows = _dicts(candidates)
        calls_used = _daily_calls(conn)
        will_call_model = os.getenv("HARNESS_USE_LLM", "0") == "1" and bool(os.getenv("DEEPSEEK_API_KEY"))
        if will_call_model and calls_used >= DAILY_CALL_BUDGET:
            return {"processed": False, "reason": "daily_model_budget_exhausted", "dailyCalls": calls_used, "dailyBudget": DAILY_CALL_BUDGET}
        ids = [r["id"] for r in rows]
        placeholders = ",".join("?" for _ in ids)
        conn.execute(f"UPDATE harness_events SET status='processing',processing_at=? WHERE id IN ({placeholders}) AND status='queued'", (now, *ids))
    try:
        result, calls, mode = await _summarize(rows)
        status_value = "processed"
    except Exception as exc:
        result, calls, mode = f"处理失败：{type(exc).__name__}: {exc}", 0, "error"
        status_value = "failed"
    finished, run_id = time.time(), str(uuid.uuid4())
    highest, input_chars = max(r["priority"] for r in rows), sum(len(r["content"]) for r in rows)
    decisions: list[dict[str, Any]] = []
    candidate_notifications: list[dict[str, Any]] = []
    with _connect() as conn:
        conn.execute("INSERT INTO harness_runs VALUES(?,?,?,?,?,?,?,?,?)", (run_id,json.dumps([r["id"] for r in rows],ensure_ascii=False),len(rows),highest,status_value,result,calls,input_chars,finished))
        conn.execute(f"UPDATE harness_events SET status=?,processed_at=?,result=?,call_mode=? WHERE id IN ({placeholders})", (status_value,finished,result,mode,*[r["id"] for r in rows]))
        for event in rows:
            decision = _decide_event(conn, event)
            decisions.append({"eventId": event["id"], **decision})
            if decision["action"] == "tell_now":
                conn.execute("INSERT OR IGNORE INTO harness_proactive_outputs(id,event_id,action,content,created_at,delivered_at) VALUES(?,?,?,?,?,?)", (str(uuid.uuid4()),event["id"],decision["action"],event["content"],finished,finished))
            candidate_count = _extract_candidates(conn, event, decision, finished)
            conn.execute("INSERT INTO harness_decisions(id,run_id,event_id,action,reason,memory_ids,created_at) VALUES(?,?,?,?,?,?,?)",
                         (str(uuid.uuid4()), run_id, event["id"], decision["action"], decision["reason"], json.dumps(decision["memory_ids"], ensure_ascii=False), finished))
            if candidate_count:
                candidate_notifications.append({"event_id": event["id"], "count": candidate_count})
            if decision["action"] == "tell_now":
                item_id = str(uuid.uuid4())
                conn.execute("INSERT INTO followup_items(id,title,details,due_at,priority,status,memory_id,source_event_id,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                             (item_id, "立即关注：" + event["content"][:120], decision["reason"], finished, event["priority"], "open", decision["memory_ids"][0] if decision["memory_ids"] else None, event["id"], finished, finished))
                _send_due_reminders(conn, finished)
            elif decision["action"] == "follow_up":
                item_id = str(uuid.uuid4())
                conn.execute("INSERT INTO followup_items(id,title,details,due_at,priority,status,memory_id,source_event_id,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                             (item_id, "跟进：" + event["content"][:120], decision["reason"], finished + 86400, event["priority"], "open", decision["memory_ids"][0] if decision["memory_ids"] else None, event["id"], finished, finished))
    outcome = {"processed": True, "runId": run_id, "eventCount": len(rows), "priority": highest, "modelCalls": calls, "mode": mode, "decisions": decisions}
    for notification in candidate_notifications:
        await _publish_stream("candidates_ready", notification)
    await _publish_stream("batch_processed", {"run_id": run_id, "event_ids": [r["id"] for r in rows], "outcome": outcome})
    for decision in decisions:
        if decision["action"] == "tell_now":
            await _publish_stream("tell_now", {"event_id": decision["eventId"], "decision": decision})
    return outcome


async def process_events(force: bool = False, event_ids: list[str] | None = None) -> dict[str, Any]:
    global _event_processing_lock
    if _event_processing_lock is None:
        _event_processing_lock = asyncio.Lock()
    if _event_processing_lock.locked():
        return {"processed": False, "reason": "processing_in_progress"}
    async with _event_processing_lock:
        return await _process_events_unlocked(force, event_ids)


async def _worker_loop() -> None:
    last_watch_poll = 0.0
    while True:
        try:
            now = time.monotonic()
            if now - last_watch_poll >= WATCH_POLL_SECONDS:
                await asyncio.to_thread(_poll_watch_paths)
                last_watch_poll = now
            processed = await process_events()
            with _connect() as conn:
                reminders = _send_due_reminders(conn)
                pending_feedback = conn.execute("SELECT COUNT(*) FROM harness_proactive_outputs WHERE reviewed_at IS NOT NULL").fetchone()[0]
                latest_learning = conn.execute("SELECT created_at FROM harness_learning_runs ORDER BY created_at DESC LIMIT 1").fetchone()
            if processed.get("processed") or reminders:
                await _publish_stream("worker_progress", {"processed": processed, "reminders": reminders})
            if pending_feedback and (not latest_learning or time.time() - latest_learning["created_at"] >= 86400):
                await run_daily_rule_learning()
        except asyncio.CancelledError:
            raise
        except Exception:
            pass
        await asyncio.sleep(1)


@router.post("/notifications/{notification_id}/read")
def mark_notification_read(notification_id: str) -> dict[str, Any]:
    with _connect() as conn:
        cur = conn.execute("UPDATE harness_notifications SET read_at=? WHERE id=? AND read_at IS NULL", (time.time(), notification_id))
        if cur.rowcount == 0 and not conn.execute("SELECT 1 FROM harness_notifications WHERE id=?", (notification_id,)).fetchone():
            raise HTTPException(404, "提醒不存在")
    return {"ok": True}


@router.post("/learning/run")
async def learning_run() -> dict[str, Any]:
    return await run_daily_rule_learning()


@router.post("/process")
async def process_now(payload: ProcessInput) -> dict[str, Any]:
    return await process_events(force=payload.force)


async def start_worker() -> None:
    global _worker
    if _worker is None or _worker.done():
        _worker = asyncio.create_task(_worker_loop())


async def stop_worker() -> None:
    global _worker
    if _worker and not _worker.done():
        _worker.cancel()
        try:
            await _worker
        except asyncio.CancelledError:
            pass
    _worker = None
