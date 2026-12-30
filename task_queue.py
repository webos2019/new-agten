"""轻量后台长任务队列：SQLite 持久化状态机（FastAPI 进程与独立 Worker 进程共享）。

状态机::

    PENDING ──claim──> RUNNING ──complete──> COMPLETED
       │                 ├──fail(可重试)──> PENDING（保留 checkpoint_data 断点续跑）
       │                 ├──fail(不可重试)─> FAILED
       │                 └──cancel────────> CANCELLING ──worker 检查点──> CANCELLED
       └──cancel─────────> CANCELLED

设计要点:
- 任务先落库再执行：API 进程重启 / 热重载 / 崩溃都不会丢任务；
- 原子抢占：``UPDATE ... WHERE status='PENDING' ... RETURNING *``（BEGIN IMMEDIATE 写事务），
  多 Worker / 多线程不会重复执行；
- 心跳与僵尸回收：Worker 每 ``TASK_HEARTBEAT_SECONDS``（默认 10s）刷新 heartbeat_at；
  ``recover_stale`` 把 RUNNING 但心跳超过 ``TASK_HEARTBEAT_TIMEOUT_SECONDS``（默认 30s）
  未更新的任务重置为 PENDING 重新调度（超过重试上限标记 FAILED）；
- 检查点：``save_checkpoint`` 把中间产物路径合并写入 checkpoint_data JSON，任务重试/重启后
  Worker 读到断点直接续跑（例如白板视频跳过已完成的脚本生成 / TTS 合成）；
- 协作式取消：RUNNING 置为 CANCELLING，Worker 在步骤间隙检查状态并平稳退出为 CANCELLED；
- 只依赖标准库 sqlite3，不引入 Redis / Celery；需要多机或高并发时通过 ``TASK_BROKER=arq``
  平滑切换 Broker（见 broker.py），SQLite 仍作为状态与断点的真源。
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
import uuid
import threading
from contextlib import contextmanager
from typing import Any, Iterator

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def _env_float(name: str, default: float, minimum: float) -> float:
    try:
        return max(minimum, float(os.getenv(name, str(default))))
    except (TypeError, ValueError):
        return default


DB_PATH = os.getenv("TASK_DB_PATH", os.path.join(BASE_DIR, "data", "tasks.sqlite3"))
HEARTBEAT_SECONDS = _env_float("TASK_HEARTBEAT_SECONDS", 10, 1)
HEARTBEAT_TIMEOUT_SECONDS = _env_float("TASK_HEARTBEAT_TIMEOUT_SECONDS", 30, 3)
POLL_SECONDS = _env_float("TASK_POLL_SECONDS", 1, 0.05)
WORKER_STALE_SECONDS = _env_float("TASK_WORKER_STALE_SECONDS", 15, 3)
DEFAULT_MAX_ATTEMPTS = 3
_SCHEMA_READY_PATH: str | None = None
_SCHEMA_LOCK = threading.Lock()

STATUS_PENDING = "PENDING"
STATUS_RUNNING = "RUNNING"
STATUS_CANCELLING = "CANCELLING"
STATUS_COMPLETED = "COMPLETED"
STATUS_FAILED = "FAILED"
STATUS_CANCELLED = "CANCELLED"
TERMINAL_STATUSES = (STATUS_COMPLETED, STATUS_FAILED, STATUS_CANCELLED)
ACTIVE_STATUSES = (STATUS_PENDING, STATUS_RUNNING, STATUS_CANCELLING)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS background_tasks (
  id TEXT PRIMARY KEY,
  kind TEXT NOT NULL,
  title TEXT NOT NULL,
  payload_json TEXT NOT NULL DEFAULT '{}',
  status TEXT NOT NULL,
  progress INTEGER NOT NULL DEFAULT 0,
  current_step TEXT NOT NULL DEFAULT '',
  result_json TEXT NOT NULL DEFAULT '',
  error TEXT NOT NULL DEFAULT '',
  attempts INTEGER NOT NULL DEFAULT 0,
  max_attempts INTEGER NOT NULL DEFAULT 3,
  worker_id TEXT NOT NULL DEFAULT '',
  heartbeat_at REAL,
  checkpoint_data TEXT NOT NULL DEFAULT '{}',
  created_at REAL NOT NULL,
  started_at REAL,
  finished_at REAL,
  updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_background_tasks_claim ON background_tasks(status, created_at);
CREATE INDEX IF NOT EXISTS idx_background_tasks_kind ON background_tasks(kind, created_at DESC);
CREATE TABLE IF NOT EXISTS background_task_events (
  id TEXT PRIMARY KEY,
  task_id TEXT NOT NULL,
  progress INTEGER NOT NULL DEFAULT 0,
  message TEXT NOT NULL DEFAULT '',
  level TEXT NOT NULL DEFAULT 'info',
  created_at REAL NOT NULL,
  FOREIGN KEY(task_id) REFERENCES background_tasks(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_background_task_events_task ON background_task_events(task_id, created_at);
CREATE TABLE IF NOT EXISTS background_workers (
  worker_id TEXT PRIMARY KEY,
  pid INTEGER NOT NULL DEFAULT 0,
  started_at REAL NOT NULL,
  heartbeat_at REAL NOT NULL,
  stopped_at REAL,
  current_task_id TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS system_events (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  event_id TEXT NOT NULL UNIQUE,
  kind TEXT NOT NULL,
  source TEXT NOT NULL DEFAULT '',
  entity_id TEXT NOT NULL DEFAULT '',
  payload_json TEXT NOT NULL DEFAULT '{}',
  created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_system_events_created ON system_events(created_at, seq);
"""


def _connect() -> sqlite3.Connection:
    path = DB_PATH
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(path, timeout=5, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db() -> None:
    global _SCHEMA_READY_PATH
    schema_path = os.path.abspath(DB_PATH)
    if _SCHEMA_READY_PATH == schema_path:
        return
    with _SCHEMA_LOCK:
        if _SCHEMA_READY_PATH == schema_path:
            return
        with _connect() as conn:
            conn.executescript(_SCHEMA)
        _SCHEMA_READY_PATH = schema_path


def database_path() -> str:
    return DB_PATH


@contextmanager
def _write_tx() -> Iterator[sqlite3.Connection]:
    """BEGIN IMMEDIATE 写事务：跨进程串行化领取/状态流转，避免重复执行。"""
    conn = _connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        conn.execute("COMMIT")
    finally:
        conn.close()


def _publish_system_event(conn: sqlite3.Connection, kind: str, source: str, entity_id: str, payload: dict[str, Any], now: float | None = None) -> str:
    event_id = str(uuid.uuid4())
    cursor = conn.execute(
        "INSERT INTO system_events(event_id,kind,source,entity_id,payload_json,created_at) VALUES(?,?,?,?,?,?)",
        (event_id, kind[:80], source[:80], entity_id[:160], json.dumps(payload, ensure_ascii=False, default=str), now or time.time()),
    )
    conn.execute("DELETE FROM system_events WHERE seq <= (SELECT COALESCE(MAX(seq),0)-2000 FROM system_events)")
    return str(cursor.lastrowid)


def publish_system_event(kind: str, source: str, entity_id: str, payload: dict[str, Any]) -> str:
    with _write_tx() as conn:
        return _publish_system_event(conn, kind, source, entity_id, payload)


def events_after(seq: int = 0, limit: int = 200) -> list[dict[str, Any]]:
    with _connect() as conn:
        rows = conn.execute("SELECT seq,event_id,kind,source,entity_id,payload_json,created_at FROM system_events WHERE seq>? ORDER BY seq LIMIT ?", (max(0, int(seq)), max(1, min(500, int(limit))))).fetchall()
    result = []
    for row in rows:
        item = dict(row)
        try:
            item["payload"] = json.loads(item.pop("payload_json") or "{}")
        except (TypeError, json.JSONDecodeError):
            item["payload"] = {}
        result.append(item)
    return result


def _insert_event(conn: sqlite3.Connection, task_id: str, progress: int, message: str, level: str, now: float) -> None:
    conn.execute(
        "INSERT INTO background_task_events(id,task_id,progress,message,level,created_at) VALUES(?,?,?,?,?,?)",
        (str(uuid.uuid4()), task_id, int(progress), message, level, now),
    )
    task = conn.execute("SELECT kind,status,title,current_step,result_json,error FROM background_tasks WHERE id=?", (task_id,)).fetchone()
    payload = {"task_id": task_id, "progress": int(progress), "message": message[:4000], "level": level}
    if task:
        payload.update({"kind": task["kind"], "status": task["status"], "title": task["title"], "current_step": task["current_step"], "result": _parse_result(task["result_json"]), "error": task["error"]})
    _publish_system_event(conn, "task_progress", "worker", task_id, payload, now)
    if task and task["kind"].startswith("drawcast:") and int(progress) >= 100:
        _publish_system_event(conn, "drawcast_render_completed", "worker", task_id, payload, now)


def _parse_json(raw: str, default: Any) -> Any:
    if not raw:
        return default
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return default
    return data if isinstance(data, type(default)) else default


def _parse_result(raw: str) -> Any:
    if not raw:
        return None
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return raw


def _row_to_task(row: sqlite3.Row, events: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    task: dict[str, Any] = {
        "id": row["id"],
        "kind": row["kind"],
        "title": row["title"],
        "payload": _parse_json(row["payload_json"], {}),
        "status": row["status"],
        "progress": row["progress"],
        "current_step": row["current_step"],
        "result": _parse_result(row["result_json"]),
        "error": row["error"],
        "attempts": row["attempts"],
        "max_attempts": row["max_attempts"],
        "worker_id": row["worker_id"],
        "heartbeat_at": row["heartbeat_at"],
        "checkpoint": _parse_json(row["checkpoint_data"], {}),
        "created_at": row["created_at"],
        "started_at": row["started_at"],
        "finished_at": row["finished_at"],
        "updated_at": row["updated_at"],
    }
    if events is not None:
        task["events"] = events
    return task


# ─── 入队 / 原子抢占 / 心跳 ──────────────────────────────────────────


def enqueue(kind: str, title: str, payload: dict[str, Any] | None = None, *, max_attempts: int = DEFAULT_MAX_ATTEMPTS, task_id: str | None = None) -> str:
    """持久化入队：事务提交后任务即存在，即使 API 立刻重启也不会丢。"""
    task_id = task_id or str(uuid.uuid4())
    now = time.time()
    init_db()
    with _write_tx() as conn:
        conn.execute(
            "INSERT INTO background_tasks(id,kind,title,payload_json,status,progress,current_step,created_at,updated_at,max_attempts) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            (task_id, kind, title, json.dumps(payload or {}, ensure_ascii=False, default=str), STATUS_PENDING, 0, "等待后台执行", now, now, max(1, int(max_attempts))),
        )
        _insert_event(conn, task_id, 0, "任务已入队", "info", now)
    return task_id


def _claim_rows(conn: sqlite3.Connection, worker_id: str, now: float, *, task_id: str | None = None) -> list[sqlite3.Row]:
    """原子抢占：UPDATE ... WHERE status='PENDING' RETURNING *（不支持 RETURNING 的旧 SQLite 走回退）。"""
    base_set = (
        "status=?, worker_id=?, attempts=attempts+1, started_at=COALESCE(started_at, ?), "
        "heartbeat_at=?, updated_at=?, current_step=?"
    )
    values: list[Any] = [STATUS_RUNNING, worker_id, now, now, now, "Worker 已领取任务"]
    try:
        if task_id is not None:
            return conn.execute(
                f"UPDATE background_tasks SET {base_set} WHERE id=? AND status=? RETURNING *",
                (*values, task_id, STATUS_PENDING),
            ).fetchall()
        return conn.execute(
            f"UPDATE background_tasks SET {base_set} WHERE id=("
            "SELECT id FROM background_tasks WHERE status=? ORDER BY created_at ASC, id ASC LIMIT 1"
            ") AND status=? RETURNING *",
            (*values, STATUS_PENDING, STATUS_PENDING),
        ).fetchall()
    except sqlite3.OperationalError:
        # 旧版 SQLite（<3.35）不支持 RETURNING：退化为事务内 SELECT + 条件 UPDATE
        if task_id is not None:
            row = conn.execute("SELECT id FROM background_tasks WHERE id=? AND status=?", (task_id, STATUS_PENDING)).fetchone()
        else:
            row = conn.execute(
                "SELECT id FROM background_tasks WHERE status=? ORDER BY created_at ASC, id ASC LIMIT 1", (STATUS_PENDING,)
            ).fetchone()
        if row is None:
            return []
        cur = conn.execute(
            f"UPDATE background_tasks SET {base_set} WHERE id=? AND status=?",
            (*values, row["id"], STATUS_PENDING),
        )
        if cur.rowcount == 0:
            return []
        return conn.execute("SELECT * FROM background_tasks WHERE id=?", (row["id"],)).fetchall()


def claim_next(worker_id: str) -> dict[str, Any] | None:
    """原子抢占最早的 PENDING 任务；没有可领取任务时返回 None。"""
    now = time.time()
    init_db()
    with _write_tx() as conn:
        rows = _claim_rows(conn, worker_id, now)
        if not rows:
            return None
        row = rows[0]
        progress = row["progress"] if row["progress"] > 0 else 1
        conn.execute("UPDATE background_tasks SET progress=? WHERE id=?", (progress, row["id"]))
        _insert_event(conn, row["id"], progress, f"Worker {worker_id} 已领取任务（第 {row['attempts']} 次尝试）", "info", now)
        fresh = conn.execute("SELECT * FROM background_tasks WHERE id=?", (row["id"],)).fetchone()
    return _row_to_task(fresh)


def claim_task(task_id: str, worker_id: str) -> dict[str, Any] | None:
    """按 task_id 原子抢占（ARQ Broker 投递 job_id 时使用）；已被领取或已取消返回 None。"""
    now = time.time()
    init_db()
    with _write_tx() as conn:
        rows = _claim_rows(conn, worker_id, now, task_id=task_id)
        if not rows:
            return None
        row = rows[0]
        progress = row["progress"] if row["progress"] > 0 else 1
        conn.execute("UPDATE background_tasks SET progress=? WHERE id=?", (progress, row["id"]))
        _insert_event(conn, row["id"], progress, f"Worker {worker_id} 已领取任务（第 {row['attempts']} 次尝试）", "info", now)
        fresh = conn.execute("SELECT * FROM background_tasks WHERE id=?", (row["id"],)).fetchone()
    return _row_to_task(fresh)


def heartbeat(task_id: str, worker_id: str) -> bool | None:
    """刷新 heartbeat_at；返回是否收到取消请求（CANCELLING）；任务已不属于该 Worker 时返回 None。"""
    now = time.time()
    with _write_tx() as conn:
        cur = conn.execute(
            "UPDATE background_tasks SET heartbeat_at=?,updated_at=? WHERE id=? AND status IN (?,?) AND worker_id=?",
            (now, now, task_id, STATUS_RUNNING, STATUS_CANCELLING, worker_id),
        )
        if cur.rowcount == 0:
            return None
        row = conn.execute("SELECT status FROM background_tasks WHERE id=?", (task_id,)).fetchone()
        return bool(row and row["status"] == STATUS_CANCELLING)


def is_cancelling(task_id: str) -> bool:
    with _connect() as conn:
        row = conn.execute("SELECT status FROM background_tasks WHERE id=?", (task_id,)).fetchone()
        return bool(row and row["status"] == STATUS_CANCELLING)


def set_progress(task_id: str, progress: int, message: str, worker_id: str | None = None) -> bool:
    """更新进度并追加一条事件；可选校验 worker 所有权，失去所有权时返回 False。"""
    now = time.time()
    percent = max(0, min(100, int(progress)))
    with _write_tx() as conn:
        if worker_id:
            cur = conn.execute(
                "UPDATE background_tasks SET progress=?,current_step=?,updated_at=?,heartbeat_at=? "
                "WHERE id=? AND status=? AND worker_id=?",
                (percent, message, now, now, task_id, STATUS_RUNNING, worker_id),
            )
        else:
            cur = conn.execute(
                "UPDATE background_tasks SET progress=?,current_step=?,updated_at=? WHERE id=? AND status NOT IN (?,?,?)",
                (percent, message, now, task_id, *TERMINAL_STATUSES),
            )
        if cur.rowcount == 0:
            return False
        _insert_event(conn, task_id, percent, message, "info", now)
    return True


# ─── 检查点（断点续跑） ──────────────────────────────────────────────


def save_checkpoint(task_id: str, worker_id: str, patch: dict[str, Any], message: str = "") -> dict[str, Any] | None:
    """合并写入 checkpoint_data JSON 并刷新心跳；失去所有权返回 None。"""
    now = time.time()
    with _write_tx() as conn:
        row = conn.execute(
            "SELECT checkpoint_data, progress FROM background_tasks WHERE id=? AND status IN (?,?) AND worker_id=?",
            (task_id, STATUS_RUNNING, STATUS_CANCELLING, worker_id),
        ).fetchone()
        if row is None:
            return None
        checkpoint = _parse_json(row["checkpoint_data"], {})
        checkpoint.update(patch or {})
        checkpoint["updatedAt"] = now
        conn.execute(
            "UPDATE background_tasks SET checkpoint_data=?,heartbeat_at=?,updated_at=? WHERE id=?",
            (json.dumps(checkpoint, ensure_ascii=False, default=str), now, now, task_id),
        )
        label = message or checkpoint.get("step") or "步骤完成"
        _insert_event(conn, task_id, row["progress"], f"检查点已保存：{label}", "info", now)
    return checkpoint


def get_checkpoint(task_id: str) -> dict[str, Any]:
    try:
        with _connect() as conn:
            row = conn.execute("SELECT checkpoint_data FROM background_tasks WHERE id=?", (task_id,)).fetchone()
    except sqlite3.Error:
        return {}
    return _parse_json(row["checkpoint_data"], {}) if row else {}


# ─── 终态流转 ────────────────────────────────────────────────────────


def complete(task_id: str, worker_id: str, result: dict[str, Any] | str, message: str = "已完成") -> bool:
    """完成任务；只有仍持有任务的 Worker 才能写入，避免覆盖被回收后重跑的结果。"""
    now = time.time()
    if isinstance(result, str):
        result = {"text": result}
    with _write_tx() as conn:
        cur = conn.execute(
            "UPDATE background_tasks SET status=?,progress=100,current_step=?,result_json=?,error='',finished_at=?,updated_at=? "
            "WHERE id=? AND status=? AND worker_id=?",
            (STATUS_COMPLETED, message, json.dumps(result, ensure_ascii=False, default=str), now, now, task_id, STATUS_RUNNING, worker_id),
        )
        if cur.rowcount == 0:
            return False
        _insert_event(conn, task_id, 100, "结果已生成", "info", now)
    return True


def mark_cancelled(task_id: str, worker_id: str, message: str = "已停止") -> bool:
    now = time.time()
    with _write_tx() as conn:
        row = conn.execute(
            "SELECT progress FROM background_tasks WHERE id=? AND status IN (?,?) AND worker_id=?",
            (task_id, STATUS_RUNNING, STATUS_CANCELLING, worker_id),
        ).fetchone()
        if row is None:
            return False
        conn.execute(
            "UPDATE background_tasks SET status=?,finished_at=?,current_step=?,updated_at=? WHERE id=?",
            (STATUS_CANCELLED, now, message, now, task_id),
        )
        _insert_event(conn, task_id, row["progress"], message, "warn", now)
    return True


def fail(task_id: str, worker_id: str, error: str, *, retryable: bool = True) -> dict[str, Any]:
    """记录失败：未超重试上限且未被取消时重新排队（保留 checkpoint_data），否则 FAILED / CANCELLED。"""
    now = time.time()
    error = (error or "未知错误")[:2000]
    with _write_tx() as conn:
        row = conn.execute(
            "SELECT * FROM background_tasks WHERE id=? AND status IN (?,?) AND worker_id=?",
            (task_id, STATUS_RUNNING, STATUS_CANCELLING, worker_id),
        ).fetchone()
        if row is None:
            return {"ok": False, "status": None}
        if row["status"] == STATUS_CANCELLING:
            conn.execute(
                "UPDATE background_tasks SET status=?,error=?,finished_at=?,current_step=?,updated_at=? WHERE id=?",
                (STATUS_CANCELLED, error, now, "已停止", now, task_id),
            )
            _insert_event(conn, task_id, row["progress"], f"任务已取消：{error}", "warn", now)
            return {"ok": True, "status": STATUS_CANCELLED}
        if retryable and row["attempts"] < row["max_attempts"]:
            conn.execute(
                "UPDATE background_tasks SET status=?,worker_id='',heartbeat_at=NULL,error=?,current_step=?,updated_at=? WHERE id=?",
                (STATUS_PENDING, error, f"第 {row['attempts']} 次执行失败，等待重试（可从检查点续跑）", now, task_id),
            )
            _insert_event(conn, task_id, row["progress"], f"执行失败，将重试：{error}", "warn", now)
            return {"ok": True, "status": STATUS_PENDING}
        conn.execute(
            "UPDATE background_tasks SET status=?,error=?,finished_at=?,current_step=?,updated_at=? WHERE id=?",
            (STATUS_FAILED, error, now, "执行失败", now, task_id),
        )
        _insert_event(conn, task_id, row["progress"], f"执行失败：{error}", "error", now)
        return {"ok": True, "status": STATUS_FAILED}


def cancel(task_id: str) -> str | None:
    """请求取消：PENDING 直接 CANCELLED；RUNNING 置 CANCELLING 等待 Worker 在检查点退出。"""
    now = time.time()
    init_db()
    with _write_tx() as conn:
        row = conn.execute("SELECT status, progress FROM background_tasks WHERE id=?", (task_id,)).fetchone()
        if row is None:
            return None
        status = row["status"]
        if status in TERMINAL_STATUSES:
            return status
        if status == STATUS_PENDING:
            conn.execute(
                "UPDATE background_tasks SET status=?,finished_at=?,current_step=?,updated_at=? WHERE id=? AND status=?",
                (STATUS_CANCELLED, now, "已停止", now, task_id, STATUS_PENDING),
            )
            _insert_event(conn, task_id, row["progress"], "任务在排队阶段被取消", "warn", now)
            return STATUS_CANCELLED
        if status == STATUS_CANCELLING:
            return STATUS_CANCELLING
        conn.execute(
            "UPDATE background_tasks SET status=?,current_step=?,updated_at=? WHERE id=? AND status=?",
            (STATUS_CANCELLING, "等待停止", now, task_id, STATUS_RUNNING),
        )
        _insert_event(conn, task_id, row["progress"], "已收到停止请求，等待 Worker 在检查点终止", "warn", now)
        return STATUS_CANCELLING


def cancel_if_pending(task_id: str) -> bool:
    """仅当任务仍 PENDING 时取消（原子）；用于 API 侧判断是否可以安全地本地兜底执行。"""
    now = time.time()
    with _write_tx() as conn:
        row = conn.execute("SELECT progress FROM background_tasks WHERE id=? AND status=?", (task_id, STATUS_PENDING)).fetchone()
        if row is None:
            return False
        cur = conn.execute(
            "UPDATE background_tasks SET status=?,finished_at=?,current_step=?,updated_at=? WHERE id=? AND status=?",
            (STATUS_CANCELLED, now, "已停止", now, task_id, STATUS_PENDING),
        )
        if cur.rowcount == 0:
            return False
        _insert_event(conn, task_id, row["progress"], "任务在排队阶段被取消", "warn", now)
    return True


def recover_stale(timeout_seconds: float | None = None) -> list[dict[str, Any]]:
    """僵尸任务回收：RUNNING 但心跳超过 timeout（默认 30s）未更新的任务重置为 PENDING。

    - CANCELLING 且心跳超时：Worker 已失联，直接落为 CANCELLED；
    - 超过重试上限：标记 FAILED；未超限：保留 checkpoint_data 重新调度（断点续跑）。
    """
    timeout = timeout_seconds if timeout_seconds is not None else HEARTBEAT_TIMEOUT_SECONDS
    now = time.time()
    threshold = now - timeout
    init_db()
    recovered: list[dict[str, Any]] = []
    with _write_tx() as conn:
        rows = conn.execute(
            "SELECT * FROM background_tasks WHERE status IN (?,?) AND COALESCE(heartbeat_at, started_at, updated_at) < ?",
            (STATUS_RUNNING, STATUS_CANCELLING, threshold),
        ).fetchall()
        for row in rows:
            task_id = row["id"]
            if row["status"] == STATUS_CANCELLING:
                conn.execute(
                    "UPDATE background_tasks SET status=?,finished_at=?,current_step=?,updated_at=? WHERE id=?",
                    (STATUS_CANCELLED, now, "已停止", now, task_id),
                )
                _insert_event(conn, task_id, row["progress"], "Worker 失联，任务按取消处理", "warn", now)
                recovered.append({"id": task_id, "action": "cancelled", "attempts": row["attempts"]})
                continue
            if row["attempts"] < row["max_attempts"]:
                conn.execute(
                    "UPDATE background_tasks SET status=?,worker_id='',heartbeat_at=NULL,current_step=?,updated_at=? WHERE id=?",
                    (STATUS_PENDING, "Worker 心跳超时，重新调度", now, task_id),
                )
                _insert_event(conn, task_id, row["progress"], f"心跳超过 {int(timeout)} 秒未更新，任务重置为 PENDING 重新调度", "warn", now)
                recovered.append({"id": task_id, "action": "requeued", "attempts": row["attempts"]})
                continue
            error = f"Worker 心跳超时且已达最大重试次数（{row['attempts']}/{row['max_attempts']}）"
            conn.execute(
                "UPDATE background_tasks SET status=?,error=?,finished_at=?,current_step=?,updated_at=? WHERE id=?",
                (STATUS_FAILED, error, now, "执行失败", now, task_id),
            )
            _insert_event(conn, task_id, row["progress"], error, "error", now)
            recovered.append({"id": task_id, "action": "failed", "attempts": row["attempts"]})
    return recovered


# ─── Worker 注册与存活探测 ───────────────────────────────────────────


def register_worker(worker_id: str, pid: int | None = None) -> None:
    now = time.time()
    init_db()
    with _write_tx() as conn:
        conn.execute(
            "INSERT INTO background_workers(worker_id,pid,started_at,heartbeat_at,stopped_at,current_task_id) VALUES(?,?,?,?,NULL,'') "
            "ON CONFLICT(worker_id) DO UPDATE SET pid=excluded.pid,started_at=excluded.started_at,heartbeat_at=excluded.heartbeat_at,stopped_at=NULL",
            (worker_id, int(pid if pid is not None else os.getpid()), now, now),
        )


def worker_heartbeat(worker_id: str, current_task_id: str = "") -> None:
    now = time.time()
    with _write_tx() as conn:
        conn.execute(
            "UPDATE background_workers SET heartbeat_at=?,current_task_id=?,stopped_at=NULL WHERE worker_id=?",
            (now, current_task_id or "", worker_id),
        )


def unregister_worker(worker_id: str) -> None:
    now = time.time()
    with _write_tx() as conn:
        conn.execute("UPDATE background_workers SET stopped_at=?,current_task_id='' WHERE worker_id=?", (now, worker_id))


def live_workers(stale_seconds: float | None = None) -> list[dict[str, Any]]:
    """Worker 存活探测（心跳新鲜即存活，不依赖平台相关的进程探测）。"""
    threshold = time.time() - (stale_seconds if stale_seconds is not None else WORKER_STALE_SECONDS)
    try:
        with _connect() as conn:
            rows = conn.execute(
                "SELECT worker_id,pid,started_at,heartbeat_at,current_task_id FROM background_workers "
                "WHERE stopped_at IS NULL AND heartbeat_at >= ? ORDER BY heartbeat_at DESC",
                (threshold,),
            ).fetchall()
    except sqlite3.Error:
        return []
    return [dict(row) for row in rows]


# ─── 查询 ────────────────────────────────────────────────────────────


def _task_events(conn: sqlite3.Connection, task_id: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT id,task_id,progress,message,level,created_at FROM background_task_events WHERE task_id=? ORDER BY created_at ASC, rowid ASC",
        (task_id,),
    ).fetchall()
    return [dict(row) for row in rows]


def get_task(task_id: str, include_events: bool = True) -> dict[str, Any] | None:
    try:
        with _connect() as conn:
            row = conn.execute("SELECT * FROM background_tasks WHERE id=?", (task_id,)).fetchone()
            if row is None:
                return None
            events = _task_events(conn, task_id) if include_events else None
            return _row_to_task(row, events)
    except sqlite3.Error:
        return None


def list_tasks(limit: int = 50, *, kind_prefix: str | None = None, status: str | None = None) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if kind_prefix:
        clauses.append("substr(kind,1,length(?))=?")
        params.extend([kind_prefix, kind_prefix])
    if status:
        clauses.append("status=?")
        params.append(status.upper())
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    try:
        with _connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM background_tasks {where} ORDER BY created_at DESC LIMIT ?", (*params, max(1, int(limit)))
            ).fetchall()
    except sqlite3.Error:
        return []
    return [_row_to_task(row) for row in rows]


def recent_events(limit: int = 100, *, kind_prefix: str | None = None) -> list[dict[str, Any]]:
    params: list[Any] = []
    where = ""
    if kind_prefix:
        where = "WHERE substr(t.kind,1,length(?))=?"
        params.extend([kind_prefix, kind_prefix])
    try:
        with _connect() as conn:
            rows = conn.execute(
                "SELECT e.id,e.task_id,e.progress,e.message,e.level,e.created_at FROM background_task_events e "
                f"JOIN background_tasks t ON t.id=e.task_id {where} ORDER BY e.created_at DESC, e.rowid DESC LIMIT ?",
                (*params, max(1, int(limit))),
            ).fetchall()
    except sqlite3.Error:
        return []
    return [dict(row) for row in rows]


def stats() -> dict[str, Any]:
    counts = {status: 0 for status in (STATUS_PENDING, STATUS_RUNNING, STATUS_CANCELLING, STATUS_COMPLETED, STATUS_FAILED, STATUS_CANCELLED)}
    try:
        with _connect() as conn:
            for row in conn.execute("SELECT status, COUNT(*) AS n FROM background_tasks GROUP BY status").fetchall():
                counts[row["status"]] = row["n"]
    except sqlite3.Error:
        pass
    workers = live_workers()
    return {
        "counts": counts,
        "workers": workers,
        "workerAlive": bool(workers),
        "heartbeatSeconds": HEARTBEAT_SECONDS,
        "heartbeatTimeoutSeconds": HEARTBEAT_TIMEOUT_SECONDS,
        "broker": (os.getenv("TASK_BROKER", "sqlite") or "sqlite").strip().lower(),
        "dbPath": os.path.abspath(DB_PATH),
    }


# ─── 旧 harness_tasks 迁移 ───────────────────────────────────────────


def migrate_legacy_harness_tasks(harness_db_path: str | None = None) -> int:
    """把旧版 harness_tasks 表里「排队中/运行中」的任务接管过来，并保留历史完成记录。

    幂等：已存在同 id 任务时跳过。返回迁移条数。
    """
    path = harness_db_path or os.getenv("HARNESS_DB_PATH", os.path.join(BASE_DIR, "data", "harness.sqlite3"))
    if not os.path.isfile(path):
        return 0
    try:
        source = sqlite3.connect(path, timeout=5)
        source.row_factory = sqlite3.Row
        try:
            rows = source.execute("SELECT * FROM harness_tasks ORDER BY created_at ASC").fetchall()
        finally:
            source.close()
    except sqlite3.Error:
        return 0
    if not rows:
        return 0
    init_db()
    migrated = 0
    with _write_tx() as conn:
        existing = {row["id"] for row in conn.execute("SELECT id FROM background_tasks").fetchall()}
        for row in rows:
            task_id = row["id"]
            if task_id in existing:
                continue
            status = row["status"]
            if status in ("queued", "running", "cancelling"):
                status = STATUS_PENDING
            elif status == "completed":
                status = STATUS_COMPLETED
            elif status == "failed":
                status = STATUS_FAILED
            elif status == "cancelled":
                status = STATUS_CANCELLED
            payload = {"title": row["title"], "prompt": row["prompt"], "task_type": "memory_summary"}
            result_json = json.dumps({"text": row["result"]}, ensure_ascii=False) if row["result"] else ""
            created_at = row["created_at"]
            finished_at = row["finished_at"] if status in TERMINAL_STATUSES else None
            conn.execute(
                "INSERT INTO background_tasks(id,kind,title,payload_json,status,progress,current_step,result_json,error,attempts,max_attempts,"
                "worker_id,created_at,started_at,finished_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    task_id, "harness:memory_summary", row["title"], json.dumps(payload, ensure_ascii=False),
                    status, 100 if status == STATUS_COMPLETED else (row["progress"] or 0),
                    "已完成" if status == STATUS_COMPLETED else ("已停止" if status == STATUS_CANCELLED else "等待后台执行"),
                    result_json, row["error"] or "", 0, DEFAULT_MAX_ATTEMPTS, "",
                    created_at, row["started_at"], finished_at, finished_at or created_at,
                ),
            )
            if row["result"]:
                _insert_event(conn, task_id, 100, "结果已生成（自旧版任务表迁移）", "info", finished_at or created_at)
            migrated += 1
    return migrated
