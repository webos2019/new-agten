"""DeepSeek API 客户端 - 基于 OpenAI 兼容接口 (异步)"""

import asyncio
import functools
import os
import sqlite3
import threading
import time
import uuid
from contextvars import ContextVar
from pathlib import Path
from typing import Any

from openai import AsyncOpenAI
from dotenv import load_dotenv

load_dotenv()

API_KEY = os.getenv("DEEPSEEK_API_KEY", "")
API_BASE = os.getenv("DEEPSEEK_API_BASE", "https://api.deepseek.com")
MODEL = os.getenv("DEEPSEEK_MODEL", "deepseek-chat")
# 思考型模型(如 MiniCPM5)通过 llama-server 的 chat_template_kwargs 关闭思考模式
DISABLE_THINKING = os.getenv("DISABLE_THINKING", "0") == "1"

# ── 模型切换 (运行时切换, 无需重启应用) ──
_MODEL_PRESETS: dict[str, dict[str, Any]] = {
    "local": {
        "label": "本地 MiniCPM5-2B",
        "api_key": "sk-local-llama",
        "api_base": "http://127.0.0.1:8081/v1",
        "model": "MiniCPM5-2B",
        "disable_thinking": True,
    },
    "cloud": {
        "label": "云端 sensenova-6.8-flash-lite",
        "api_key": "sk-zqEnusOQ6gPEFjwFiKhElIXcRbn8Gqjt",
        "api_base": "https://token.sensenova.cn/v1",
        "model": "sensenova-6.8-flash-lite",
        "disable_thinking": False,
    },
}
_ACTIVE_MODEL_PATH = Path(__file__).resolve().parent / "data" / "active_model.json"


def _apply_preset(provider: str) -> None:
    global API_KEY, API_BASE, MODEL, DISABLE_THINKING
    preset = _MODEL_PRESETS[provider]
    API_KEY = preset["api_key"]
    API_BASE = preset["api_base"]
    MODEL = preset["model"]
    DISABLE_THINKING = preset["disable_thinking"]


def _load_active_model() -> str:
    """启动时读取上次选择的模型, 返回 provider 名; 失败返回空串"""
    try:
        import json
        with open(_ACTIVE_MODEL_PATH, "r", encoding="utf-8") as f:
            provider = json.load(f).get("provider")
        if provider in _MODEL_PRESETS:
            _apply_preset(provider)
            return provider
    except Exception:
        pass
    return ""


def set_model_config(provider: str) -> dict[str, Any]:
    """运行时切换模型: 更新全局配置、重置客户端单例并持久化"""
    if provider not in _MODEL_PRESETS:
        raise ValueError(f"未知模型: {provider}")
    _apply_preset(provider)
    reset_client()
    try:
        _ACTIVE_MODEL_PATH.parent.mkdir(parents=True, exist_ok=True)
        import json
        with open(_ACTIVE_MODEL_PATH, "w", encoding="utf-8") as f:
            json.dump({"provider": provider}, f, ensure_ascii=False)
    except Exception:
        pass
    preset = _MODEL_PRESETS[provider]
    return {
        "provider": provider,
        "label": preset["label"],
        "model": MODEL,
        "baseUrl": API_BASE,
        "disableThinking": DISABLE_THINKING,
    }


_load_active_model()
try:
    MODEL_MAX_CONCURRENCY = min(2, max(1, int(os.getenv("MODEL_MAX_CONCURRENCY", "2"))))
except (TypeError, ValueError):
    MODEL_MAX_CONCURRENCY = 2
MODEL_GATE_DB_PATH = os.getenv(
    "MODEL_GATE_DB_PATH",
    str(Path(__file__).resolve().parent / "data" / "model_gate.sqlite3"),
)
try:
    MODEL_GATE_LEASE_SECONDS = max(30, int(os.getenv("MODEL_GATE_LEASE_SECONDS", "300")))
except (TypeError, ValueError):
    MODEL_GATE_LEASE_SECONDS = 300
try:
    MODEL_GATE_POLL_SECONDS = max(0.02, float(os.getenv("MODEL_GATE_POLL_SECONDS", "0.1")))
except (TypeError, ValueError):
    MODEL_GATE_POLL_SECONDS = 0.1
try:
    MODEL_GATE_WAIT_TIMEOUT_SECONDS = max(1, int(os.getenv("MODEL_GATE_WAIT_TIMEOUT_SECONDS", "120")))
except (TypeError, ValueError):
    MODEL_GATE_WAIT_TIMEOUT_SECONDS = 120

_client: AsyncOpenAI | None = None
_model_semaphore: asyncio.Semaphore | None = None
_model_semaphore_loop: asyncio.AbstractEventLoop | None = None


def _get_model_semaphore() -> asyncio.Semaphore:
    """Return a shared per-event-loop gate for model requests."""
    global _model_semaphore, _model_semaphore_loop
    loop = asyncio.get_running_loop()
    if _model_semaphore is None or _model_semaphore_loop is not loop:
        _model_semaphore = asyncio.Semaphore(MODEL_MAX_CONCURRENCY)
        _model_semaphore_loop = loop
    return _model_semaphore


_GATE_SCHEMA_READY_PATH: str | None = None
_GATE_SCHEMA_LOCK = threading.Lock()


def _ensure_gate_schema(conn: sqlite3.Connection) -> None:
    global _GATE_SCHEMA_READY_PATH
    path = os.path.abspath(MODEL_GATE_DB_PATH)
    if _GATE_SCHEMA_READY_PATH == path:
        return
    with _GATE_SCHEMA_LOCK:
        if _GATE_SCHEMA_READY_PATH == path:
            return
        conn.execute("CREATE TABLE IF NOT EXISTS model_gate_slots (slot_id TEXT PRIMARY KEY, expires_at REAL NOT NULL)")
        conn.execute("CREATE TABLE IF NOT EXISTS model_gate_waiters (queue_position INTEGER PRIMARY KEY AUTOINCREMENT, waiter_id TEXT UNIQUE NOT NULL, expires_at REAL NOT NULL)")
        conn.execute("CREATE TABLE IF NOT EXISTS model_gate_config (singleton INTEGER PRIMARY KEY CHECK(singleton=1), capacity INTEGER NOT NULL)")
        _GATE_SCHEMA_READY_PATH = path


def _retry_sqlite_busy(func):
    @functools.wraps(func)
    def wrapped(*args, **kwargs):
        last_error = None
        for attempt in range(8):
            try:
                return func(*args, **kwargs)
            except sqlite3.OperationalError as exc:
                text = str(exc).lower()
                if not any(token in text for token in ("locked", "busy", "readonly database")):
                    raise
                last_error = exc
                time.sleep(min(0.025 * (attempt + 1), 0.2))
        raise RuntimeError("模型闸门 SQLite 连续争用失败") from last_error
    return wrapped


@_retry_sqlite_busy
def _try_acquire_model_slot(slot_id: str, waiter_id: str, deadline: float) -> bool:
    """Atomically acquire a process-shared SQLite lease slot in FIFO order."""
    path = Path(MODEL_GATE_DB_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    now = time.time()
    conn = sqlite3.connect(str(path), timeout=10)
    try:
        conn.execute("PRAGMA busy_timeout=10000")
        conn.execute("BEGIN IMMEDIATE")
        _ensure_gate_schema(conn)
        config = conn.execute("SELECT capacity FROM model_gate_config WHERE singleton=1").fetchone()
        if config is None:
            conn.execute("INSERT INTO model_gate_config(singleton,capacity) VALUES(1,?)", (MODEL_MAX_CONCURRENCY,))
        elif config[0] != MODEL_MAX_CONCURRENCY:
            raise RuntimeError("共享模型闸门的进程配置不一致；请让所有服务进程使用相同的 MODEL_MAX_CONCURRENCY")
        conn.execute("DELETE FROM model_gate_slots WHERE expires_at <= ?", (now,))
        conn.execute("DELETE FROM model_gate_waiters WHERE expires_at <= ?", (now,))
        queue_row = conn.execute("SELECT queue_position FROM model_gate_waiters WHERE waiter_id=?", (waiter_id,)).fetchone()
        if queue_row is None or now >= deadline:
            conn.rollback()
            return False
        head = conn.execute("SELECT waiter_id FROM model_gate_waiters ORDER BY queue_position LIMIT 1").fetchone()
        count = conn.execute("SELECT COUNT(*) FROM model_gate_slots").fetchone()[0]
        if count >= MODEL_MAX_CONCURRENCY or head[0] != waiter_id:
            conn.rollback()
            return False
        conn.execute("INSERT INTO model_gate_slots(slot_id, expires_at) VALUES(?,?)", (slot_id, now + MODEL_GATE_LEASE_SECONDS))
        conn.execute("DELETE FROM model_gate_waiters WHERE waiter_id=?", (waiter_id,))
        conn.commit()
        return True
    finally:
        conn.close()


@_retry_sqlite_busy
def _join_model_wait_queue(waiter_id: str) -> None:
    path = Path(MODEL_GATE_DB_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=10)
    try:
        conn.execute("PRAGMA busy_timeout=10000")
        conn.execute("BEGIN IMMEDIATE")
        _ensure_gate_schema(conn)
        conn.execute("INSERT OR IGNORE INTO model_gate_waiters(waiter_id,expires_at) VALUES(?,?)", (waiter_id, time.time() + MODEL_GATE_LEASE_SECONDS * 2))
        conn.commit()
    finally:
        conn.close()


@_retry_sqlite_busy
def _leave_model_wait_queue(waiter_id: str) -> None:
    path = Path(MODEL_GATE_DB_PATH)
    if not path.exists():
        return
    conn = sqlite3.connect(str(path), timeout=10)
    try:
        conn.execute("DELETE FROM model_gate_waiters WHERE waiter_id = ?", (waiter_id,))
        conn.commit()
    finally:
        conn.close()


@_retry_sqlite_busy
def _renew_model_waiter(waiter_id: str) -> None:
    path = Path(MODEL_GATE_DB_PATH)
    conn = sqlite3.connect(str(path), timeout=10)
    try:
        cursor = conn.execute("UPDATE model_gate_waiters SET expires_at = ? WHERE waiter_id = ?", (time.time() + MODEL_GATE_LEASE_SECONDS * 2, waiter_id))
        conn.commit()
        if cursor.rowcount != 1:
            raise RuntimeError("模型等待队列租约已丢失")
    finally:
        conn.close()


@_retry_sqlite_busy
def _renew_model_slot(slot_id: str) -> None:
    path = Path(MODEL_GATE_DB_PATH)
    conn = sqlite3.connect(str(path), timeout=10)
    try:
        cursor = conn.execute("UPDATE model_gate_slots SET expires_at = ? WHERE slot_id = ?", (time.time() + MODEL_GATE_LEASE_SECONDS, slot_id))
        conn.commit()
        if cursor.rowcount != 1:
            raise RuntimeError("模型并发租约已丢失")
    finally:
        conn.close()


def _release_model_slot(slot_id: str) -> None:
    path = Path(MODEL_GATE_DB_PATH)
    if not path.exists():
        return
    conn = sqlite3.connect(str(path), timeout=10)
    try:
        conn.execute("DELETE FROM model_gate_slots WHERE slot_id = ?", (slot_id,))
        conn.commit()
    finally:
        conn.close()


async def _renew_shared_model_slot(slot_id: str, request_task: asyncio.Task) -> None:
    interval = max(1.0, MODEL_GATE_LEASE_SECONDS / 3)
    while True:
        await asyncio.sleep(interval)
        try:
            await asyncio.to_thread(_renew_model_slot, slot_id)
        except Exception:
            request_task.cancel()
            raise


async def _acquire_shared_model_slot() -> str:
    slot_id = str(uuid.uuid4())
    waiter_id = str(uuid.uuid4())
    await asyncio.to_thread(_join_model_wait_queue, waiter_id)
    started_at = time.monotonic()
    waiter_renewal = asyncio.create_task(_renew_waiter_lease(waiter_id, asyncio.current_task()))
    try:
        while True:
            remaining = MODEL_GATE_WAIT_TIMEOUT_SECONDS - (time.monotonic() - started_at)
            if remaining <= 0:
                raise TimeoutError("等待模型并发槽位超时")
            acquire_task = asyncio.create_task(asyncio.to_thread(_try_acquire_model_slot, slot_id, waiter_id, time.time() + remaining))
            try:
                acquired = await asyncio.wait_for(asyncio.shield(acquire_task), timeout=remaining)
            except asyncio.TimeoutError as exc:
                acquire_task.cancel()
                try:
                    acquired_late = await asyncio.shield(acquire_task)
                except Exception:
                    acquired_late = False
                if acquired_late:
                    await asyncio.to_thread(_release_model_slot, slot_id)
                raise TimeoutError("等待模型并发槽位超时") from exc
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc).lower() and "busy" not in str(exc).lower():
                    raise
                acquired = False
            except asyncio.CancelledError:
                try:
                    acquired_late = await asyncio.shield(acquire_task)
                except Exception:
                    acquired_late = False
                if acquired_late:
                    await asyncio.to_thread(_release_model_slot, slot_id)
                raise
            if acquired:
                return slot_id
            await asyncio.sleep(min(MODEL_GATE_POLL_SECONDS, max(0, remaining)))
    finally:
        waiter_renewal.cancel()
        try:
            await waiter_renewal
        except asyncio.CancelledError:
            pass
        await asyncio.to_thread(_leave_model_wait_queue, waiter_id)


async def _renew_waiter_lease(waiter_id: str, owner_task: asyncio.Task) -> None:
    while True:
        await asyncio.sleep(max(1.0, MODEL_GATE_LEASE_SECONDS / 3))
        try:
            await asyncio.to_thread(_renew_model_waiter, waiter_id)
        except Exception:
            owner_task.cancel()
            raise

class _ModelGate:
    """Combined in-process and same-host process-shared model request gate."""

    async def __aenter__(self) -> str:
        await _get_model_semaphore().acquire()
        try:
            self.slot_id = await _acquire_shared_model_slot()
        except BaseException:
            _get_model_semaphore().release()
            raise
        self.request_task = asyncio.current_task()
        self.renewal_task = asyncio.create_task(
            _renew_shared_model_slot(self.slot_id, self.request_task)
        )
        return self.slot_id

    async def __aexit__(self, exc_type, exc, traceback) -> None:
        self.renewal_task.cancel()
        try:
            await self.renewal_task
        except (asyncio.CancelledError, Exception):
            pass
        finally:
            try:
                await asyncio.to_thread(_release_model_slot, self.slot_id)
            finally:
                _get_model_semaphore().release()


# ─── Token Usage 累计 (按请求隔离) ─────────────────────────
# 一个对话回合可能多次调用模型（工具循环、summary、重试），
# 用 ContextVar 把本回合所有调用的 usage 累加起来，最后随 done chunk 下发。
# 默认给一个模型上下文窗口预算，供前端计算"使用率"。
CONTEXT_WINDOW = int(os.getenv("DEEPSEEK_CONTEXT_WINDOW", "65536"))

_usage_var: ContextVar[dict[str, Any] | None] = ContextVar("deepseek_token_usage", default=None)


def reset_usage() -> None:
    """在请求开始时重置本回合的 usage 累计器"""
    _usage_var.set({
        "promptTokens": 0,
        "completionTokens": 0,
        "totalTokens": 0,
        "cachedTokens": 0,
        "calls": 0,
        "contextWindow": CONTEXT_WINDOW,
    })


def _accumulate_usage(response: Any) -> None:
    """从 API 响应中提取 usage 并累加到当前请求上下文"""
    usage = getattr(response, "usage", None)
    if usage is None:
        return
    state = _usage_var.get()
    if state is None:
        state = {
            "promptTokens": 0, "completionTokens": 0, "totalTokens": 0,
            "cachedTokens": 0, "calls": 0, "contextWindow": CONTEXT_WINDOW,
        }
        _usage_var.set(state)
    prompt = getattr(usage, "prompt_tokens", 0) or 0
    completion = getattr(usage, "completion_tokens", 0) or 0
    total = getattr(usage, "total_tokens", 0) or (prompt + completion)
    cached = 0
    details = getattr(usage, "prompt_tokens_details", None)
    if details is not None:
        cached = getattr(details, "cached_tokens", 0) or 0
    state["promptTokens"] += prompt
    state["completionTokens"] += completion
    state["totalTokens"] += total
    state["cachedTokens"] += cached
    state["calls"] += 1


def get_usage() -> dict[str, Any] | None:
    """读取本回合累计 usage；没有任何模型调用时返回 None"""
    state = _usage_var.get()
    if state is None or state.get("calls", 0) == 0:
        return None
    return dict(state)


def context_window() -> int:
    return CONTEXT_WINDOW


def get_deepseek_client() -> AsyncOpenAI:
    """获取 DeepSeek API 异步客户端单例"""
    global _client
    if not API_KEY or API_KEY == "your_deepseek_api_key_here":
        raise RuntimeError(
            "DEEPSEEK_API_KEY 未配置。请在 .env 文件中设置有效的 DEEPSEEK_API_KEY。"
        )
    if _client is None:
        _client = AsyncOpenAI(
            api_key=API_KEY,
            base_url=API_BASE,
        )
    return _client


def get_model() -> str:
    """获取模型名称"""
    return MODEL


async def chat_completion(
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None = None,
    temperature: float = 0.1,
    max_tokens: int = 4096,
    timeout: float | None = None,
) -> Any:
    """异步调用 chat completion 接口。

    timeout: 单次请求超时上限 (秒), None 用客户端默认;
    超时抛 APITimeoutError (Exception 子类), 由调用方降级处理。
    """
    client = get_deepseek_client()
    kwargs: dict[str, Any] = {
        "model": MODEL,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    if tools:
        kwargs["tools"] = tools
        kwargs["tool_choice"] = "auto"
    if DISABLE_THINKING:
        kwargs["extra_body"] = {"chat_template_kwargs": {"enable_thinking": False}}
    if timeout is not None:
        kwargs["timeout"] = timeout
    async with _ModelGate():
        response = await client.chat.completions.create(**kwargs)
    _accumulate_usage(response)
    return response


def reset_client() -> None:
    """重置客户端实例"""
    global _client, _model_semaphore, _model_semaphore_loop
    _client = None
    _model_semaphore = None
    _model_semaphore_loop = None
