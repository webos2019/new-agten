"""独立后台任务 Worker 进程。

与 FastAPI 进程解耦：通过 ``task_queue``（SQLite 状态机）领取任务、上报进度、保存检查点、
每 10 秒刷新 heartbeat_at；系统启动或定时巡检时回收心跳超时（默认 30 秒）的僵尸任务。
可单独运行，也可由 API 进程在启动时自动拉起（detached，不随 API 退出）。

用法::

    python worker.py             # 常驻消费（默认 SQLite 队列）
    python worker.py --once      # 只处理一个任务后退出（测试 / CI / 定时拉起）
    python worker.py --status    # 查看队列统计与 Worker 存活情况
    python worker.py --arq       # 以 ARQ Worker 方式消费（需 TASK_BROKER=arq + Redis）
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import signal
import subprocess
import sys
import time
import uuid
from typing import Any, Awaitable, Callable

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

try:  # 独立进程启动时也要读取 .env，保证队列路径/模型配置与 API 一致
    from dotenv import load_dotenv

    load_dotenv(os.path.join(BASE_DIR, ".env"))
except Exception:
    pass

import task_queue  # noqa: E402


class TaskCancelled(Exception):
    """任务在检查点检测到 CANCELLING 状态（或所有权失效），需要平稳退出。"""


class PermanentTaskError(Exception):
    """不可重试的任务错误（例如参数非法 / 环境缺失），直接标记 FAILED。"""


class TaskContext:
    """传给任务处理器的上下文：读取载荷/检查点、上报进度、保存断点、检查取消。"""

    def __init__(self, task: dict[str, Any], worker_id: str) -> None:
        self.task = task
        self.task_id: str = task["id"]
        self.kind: str = task["kind"]
        self.payload: dict[str, Any] = dict(task.get("payload") or {})
        self.worker_id = worker_id
        self._checkpoint: dict[str, Any] = dict(task.get("checkpoint") or {})
        self._cancel_checked_at = 0.0
        self._cancelling = False

    def progress(self, percent: int, message: str) -> None:
        if not task_queue.set_progress(self.task_id, percent, message, self.worker_id):
            raise TaskCancelled("任务所有权已失效")

    def checkpoint(self, patch: dict[str, Any], message: str = "") -> dict[str, Any]:
        """保存断点（合并进 checkpoint_data JSON）；任务中断重试后从这里继续。"""
        merged = task_queue.save_checkpoint(self.task_id, self.worker_id, patch, message)
        if merged is None:
            raise TaskCancelled("任务所有权已失效")
        self._checkpoint = merged
        return merged

    def load_checkpoint(self) -> dict[str, Any]:
        return dict(self._checkpoint)

    def check_cancelled(self, max_age: float = 1.0) -> None:
        """协作式取消检查：读取数据库状态是否为 CANCELLING；1 秒内缓存，避免高频查库。"""
        now = time.time()
        if now - self._cancel_checked_at > max_age:
            self._cancel_checked_at = now
            self._cancelling = task_queue.is_cancelling(self.task_id)
        if self._cancelling:
            raise TaskCancelled("任务已取消")


Handler = Callable[[TaskContext], Awaitable[dict[str, Any]]]
_HANDLERS: dict[str, Handler] = {}


def register_handler(kind: str, handler: Handler) -> None:
    _HANDLERS[kind] = handler


def get_handler(kind: str) -> Handler | None:
    if kind not in _HANDLERS:
        _load_builtin_handlers()
    return _HANDLERS.get(kind)


# ─── 内置任务处理器 ──────────────────────────────────────────────────


async def _harness_task_handler(ctx: TaskContext) -> dict[str, Any]:
    import harness

    prompt = str(ctx.payload.get("prompt", "")).strip()
    task_type = str(ctx.payload.get("task_type") or ctx.kind.split(":", 1)[-1] or "memory_summary")
    ctx.progress(10, "解析任务要求")
    ctx.check_cancelled()
    ctx.progress(35, "检索本地记忆、事件和事项")
    sources = await asyncio.to_thread(harness._load_task_sources, prompt)
    ctx.check_cancelled()
    ctx.progress(70, "根据任务类型整理结果")
    builder = harness._build_memory_summary if task_type == "memory_summary" else harness._build_event_digest
    text = await asyncio.to_thread(builder, prompt, sources)
    ctx.check_cancelled()
    return {"text": text}


def _drawcast_error(msg: str) -> Exception:
    """环境类错误重试无意义，直接失败；其余（LLM / 渲染）允许重试并从检查点续跑。"""
    permanent_markers = ("Node.js", "Chrome", "Chromium", "Edge", "npx", "topic 不能为空")
    if any(marker in msg for marker in permanent_markers):
        return PermanentTaskError(msg)
    return RuntimeError(msg)


async def _transcribe_audio_handler(ctx: TaskContext) -> dict[str, Any]:
    from pathlib import Path
    import httpx

    audio_path = Path(str(ctx.payload.get("path", ""))).resolve()
    upload_root = (Path(__file__).resolve().parent / "data" / "perception_uploads").resolve()
    if upload_root not in audio_path.parents or not audio_path.is_file():
        raise PermanentTaskError("音频任务路径无效或不在隔离上传目录")
    ctx.progress(15, "读取音频并调用本地转写桥接")
    try:
        from local_perception import transcribe_audio
        text = await asyncio.to_thread(transcribe_audio, str(audio_path))
        provider = "local_whisper"
    except ImportError:
        api_key = os.getenv("DEEPSEEK_API_KEY", "")
        if not api_key:
            raise PermanentTaskError("未安装 local_perception Whisper 桥接，且没有可用转写服务")
        async with httpx.AsyncClient(timeout=180) as client:
            with audio_path.open("rb") as audio_file:
                response = await client.post(
                    "https://api.deepseek.com/v1/audio/transcriptions",
                    headers={"Authorization": f"Bearer {api_key}"},
                    data={"model": os.getenv("LOCAL_WHISPER_MODEL", "whisper-1")},
                    files={"file": (audio_path.name, audio_file, "application/octet-stream")},
                )
            response.raise_for_status()
            text = str(response.json().get("text", "")).strip()
        provider = "whisper_api"
    ctx.check_cancelled()
    if not text:
        raise PermanentTaskError("语音转写没有返回文本")
    import harness
    result = await asyncio.to_thread(
        harness.add_signal,
        harness.SignalInput(source="microphone", modality="audio", event_type="transcription", content=text, payload={"provider": provider, "task_id": ctx.task_id}, session_id=str(ctx.payload.get("session_id", ""))),
    )
    return {"text": text[:12000], "provider": provider, "signal": result}


async def _rdm_retrain_handler(ctx: TaskContext) -> dict[str, Any]:
    import rdm
    import rdm_semantic

    ctx.progress(10, "读取新增纠偏样本")
    corpus = await asyncio.to_thread(rdm_semantic._collect_corpus)
    sample_count = sum(len(items) for items in corpus.values())
    ctx.check_cancelled()
    ctx.progress(35, "训练端侧语义分类器")
    model = await asyncio.to_thread(rdm_semantic.train_model)
    ctx.check_cancelled()
    ctx.progress(85, "重载分类器并验证可用")
    await asyncio.to_thread(rdm_semantic.get_scorer, True)
    await asyncio.to_thread(rdm.load_active_config)
    return {"modelVersion": model.get("version"), "samples": sample_count, "trained": True}


async def _drawcast_prepare_handler(ctx: TaskContext) -> dict[str, Any]:
    """白板视频阶段一：脚本生成（断点：scriptPath）→ 布局预览（断点：preview）。"""
    from tools import drawcast

    payload = ctx.payload
    topic = str(payload.get("topic", "")).strip()
    if not topic:
        raise PermanentTaskError("topic 不能为空")
    language = str(payload.get("language") or "zh-CN")
    style = str(payload.get("style") or "")
    run_id = str(payload.get("runId") or uuid.uuid4().hex[:8])

    def on_progress(percent: int, message: str) -> None:
        ctx.progress(percent, message)
        ctx.check_cancelled()

    ctx.progress(5, "准备生成白板脚本")
    ctx.check_cancelled()
    result = await drawcast._prepare(
        topic,
        language,
        style,
        run_id=run_id,
        checkpoint=ctx.load_checkpoint(),
        progress=on_progress,
        save_checkpoint=ctx.checkpoint,
    )
    if not isinstance(result, dict):
        raise RuntimeError("drawcast 预览返回结构无效")
    if result.get("error"):
        raise _drawcast_error(str(result["error"]))
    ctx.check_cancelled()
    return result


async def _drawcast_render_handler(ctx: TaskContext) -> dict[str, Any]:
    """白板视频阶段二：旁白导出 → TTS 音频合成（断点）→ 画面渲染（断点），中断后断点续跑。"""
    from tools import drawcast

    payload = ctx.payload
    script_path = str(payload.get("scriptPath", "")).strip()
    if not script_path or not os.path.isfile(script_path):
        raise PermanentTaskError(f"脚本不存在：{script_path or '(空)'}")
    work_dir = os.path.dirname(os.path.abspath(script_path))
    run_id = str(payload.get("runId") or os.path.basename(work_dir))
    voice = str(payload.get("voice") or drawcast.DEFAULT_VOICE)
    repair_ctx = {
        "topic": str(payload.get("topic", "")),
        "language": str(payload.get("language", "zh-CN")),
        "style": str(payload.get("style", "")),
    }

    def on_progress(percent: int, message: str) -> None:
        ctx.progress(percent, message)
        ctx.check_cancelled()

    ctx.progress(5, "准备渲染白板视频")
    ctx.check_cancelled()
    result = await drawcast._render(
        run_id,
        work_dir,
        script_path,
        voice,
        repair_ctx,
        progress=on_progress,
        checkpoint=ctx.load_checkpoint(),
        save_checkpoint=ctx.checkpoint,
    )
    if not isinstance(result, dict):
        raise RuntimeError("drawcast 渲染返回结构无效")
    if result.get("error"):
        raise _drawcast_error(str(result["error"]))
    ctx.check_cancelled()
    return result


def _load_builtin_handlers() -> None:
    if not _HANDLERS:
        register_handler("harness:memory_summary", _harness_task_handler)
        register_handler("harness:event_digest", _harness_task_handler)
        register_handler("rdm:retrain", _rdm_retrain_handler)
        register_handler("perception:transcribe", _transcribe_audio_handler)
        register_handler("drawcast:prepare", _drawcast_prepare_handler)
        register_handler("drawcast:render", _drawcast_render_handler)


# ─── 执行单个任务 ────────────────────────────────────────────────────


async def _heartbeat_loop(task_id: str, worker_id: str, stop: asyncio.Event) -> None:
    """任务执行期间每 HEARTBEAT_SECONDS（默认 10s）刷新 heartbeat_at；任务结束/失联即退出。"""
    while not stop.is_set():
        try:
            await asyncio.wait_for(stop.wait(), timeout=task_queue.HEARTBEAT_SECONDS)
            return
        except asyncio.TimeoutError:
            pass
        try:
            state = await asyncio.to_thread(task_queue.heartbeat, task_id, worker_id)
        except Exception:
            continue
        if state is None:  # 任务已不归本 Worker（被回收或已终态）
            return


async def execute_task(task: dict[str, Any], worker_id: str) -> dict[str, Any]:
    """执行已领取的任务，返回最终状态摘要。异常不会向上抛（由状态机记录）。"""
    task_id = task["id"]
    ctx = TaskContext(task, worker_id)
    handler = get_handler(task["kind"])
    stop_heartbeat = asyncio.Event()
    heartbeat_task = asyncio.create_task(_heartbeat_loop(task_id, worker_id, stop_heartbeat))
    try:
        if handler is None:
            raise PermanentTaskError(f"未知任务类型：{task['kind']}")
        result = await handler(ctx)
        if task_queue.is_cancelling(task_id):
            task_queue.mark_cancelled(task_id, worker_id, "已停止")
            return {"id": task_id, "status": task_queue.STATUS_CANCELLED}
        if not isinstance(result, dict):
            result = {"text": str(result)}
        ok = task_queue.complete(task_id, worker_id, result)
        return {"id": task_id, "status": task_queue.STATUS_COMPLETED if ok else "lease_lost"}
    except TaskCancelled:
        task_queue.mark_cancelled(task_id, worker_id, "已停止")
        return {"id": task_id, "status": task_queue.STATUS_CANCELLED}
    except PermanentTaskError as exc:
        task_queue.fail(task_id, worker_id, f"{type(exc).__name__}: {exc}", retryable=False)
        return {"id": task_id, "status": task_queue.STATUS_FAILED, "error": str(exc)}
    except asyncio.CancelledError:
        # 处理器被外部取消（例如 Worker 关闭），保持 RUNNING 让心跳超时后由新 Worker 回收
        raise
    except Exception as exc:  # noqa: BLE001
        outcome = task_queue.fail(task_id, worker_id, f"{type(exc).__name__}: {exc}", retryable=True)
        return {"id": task_id, "status": outcome.get("status"), "error": f"{type(exc).__name__}: {exc}"}
    finally:
        stop_heartbeat.set()
        heartbeat_task.cancel()
        try:
            await heartbeat_task
        except (asyncio.CancelledError, Exception):
            pass


def run_once(worker_id: str | None = None, *, recover: bool = True) -> dict[str, Any] | None:
    """回收僵尸任务并处理一个 PENDING 任务；没有任务时返回 None。"""
    worker_id = worker_id or f"worker-{os.getpid()}-{uuid.uuid4().hex[:6]}"
    task_queue.init_db()
    task_queue.register_worker(worker_id)
    try:
        if recover:
            task_queue.recover_stale()
        task = task_queue.claim_next(worker_id)
        if task is None:
            return None
        task_queue.worker_heartbeat(worker_id, task["id"])
        return asyncio.run(execute_task(task, worker_id))
    finally:
        task_queue.unregister_worker(worker_id)


def _install_signal_handlers(stop_flag: list[bool]) -> None:
    def _handler(*_: Any) -> None:
        stop_flag[0] = True

    for name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        sig = getattr(signal, name, None)
        if sig is None:
            continue
        try:
            signal.signal(sig, _handler)
        except (ValueError, OSError):
            pass


def run_forever(worker_id: str | None = None, *, poll_seconds: float | None = None, max_tasks: int | None = None) -> int:
    """常驻消费循环；返回处理过的任务数（max_tasks 用于测试）。"""
    worker_id = worker_id or f"worker-{os.getpid()}-{uuid.uuid4().hex[:6]}"
    interval = poll_seconds if poll_seconds is not None else task_queue.POLL_SECONDS
    recover_interval = min(10.0, max(2.0, task_queue.HEARTBEAT_TIMEOUT_SECONDS / 3))
    task_queue.init_db()
    task_queue.migrate_legacy_harness_tasks()
    task_queue.register_worker(worker_id)
    stop_flag = [False]
    _install_signal_handlers(stop_flag)
    processed = 0
    last_recover = 0.0
    try:
        while not stop_flag[0]:
            if max_tasks is not None and processed >= max_tasks:
                break
            try:
                now = time.time()
                if now - last_recover >= recover_interval:
                    task_queue.recover_stale()
                    last_recover = now
                task = task_queue.claim_next(worker_id)
                if task is None:
                    task_queue.worker_heartbeat(worker_id, "")
                    time.sleep(interval)
                    continue
                task_queue.worker_heartbeat(worker_id, task["id"])
                asyncio.run(execute_task(task, worker_id))
                processed += 1
            except KeyboardInterrupt:
                break
            except Exception as exc:  # noqa: BLE001
                print(f"[worker] loop error: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
                time.sleep(max(0.2, interval))
    finally:
        task_queue.unregister_worker(worker_id)
    return processed


# ─── ARQ Broker 模式（可选，TASK_BROKER=arq） ────────────────────────


async def arq_run_background_task(ctx: dict[str, Any], task_id: str) -> dict[str, Any]:
    """ARQ 投递的 job 入口：按 task_id 原子抢占 SQLite 中的 PENDING 任务后执行。"""
    worker_id = str(ctx.get("worker_id") or f"arq-{os.getpid()}")
    task = task_queue.claim_task(task_id, worker_id)
    if task is None:
        return {"id": task_id, "status": "skipped"}
    task_queue.worker_heartbeat(worker_id, task["id"])
    return await execute_task(task, worker_id)


async def _arq_on_startup(ctx: dict[str, Any]) -> None:
    task_queue.init_db()
    task_queue.migrate_legacy_harness_tasks()
    worker_id = str(ctx.get("worker_id") or f"arq-{os.getpid()}-{uuid.uuid4().hex[:6]}")
    ctx["worker_id"] = worker_id
    task_queue.register_worker(worker_id)


async def _arq_on_shutdown(ctx: dict[str, Any]) -> None:
    worker_id = ctx.get("worker_id")
    if worker_id:
        task_queue.unregister_worker(str(worker_id))


def _arq_worker_settings() -> Any:
    try:
        from arq.connections import RedisSettings
    except ImportError as exc:  # pragma: no cover - 取决于可选依赖
        raise RuntimeError("TASK_BROKER=arq 需要安装 arq 与 redis：pip install arq redis") from exc
    _redis_url = os.getenv("TASK_REDIS_URL", "redis://localhost:6379")
    _max_jobs = int(os.getenv("TASK_WORKER_CONCURRENCY", "4"))
    _job_timeout = int(os.getenv("TASK_JOB_TIMEOUT", "3600"))

    class WorkerSettings:
        functions = [arq_run_background_task]
        redis_settings = RedisSettings.from_dsn(_redis_url)
        max_jobs = _max_jobs
        job_timeout = _job_timeout
        max_tries = 1
        retry_jobs = False
        on_startup = _arq_on_startup
        on_shutdown = _arq_on_shutdown

    return WorkerSettings


def run_arq_worker() -> int:
    try:
        from arq import run_worker
    except ImportError as exc:  # pragma: no cover - 取决于可选依赖
        print("TASK_BROKER=arq 需要安装 arq 与 redis：pip install arq redis", file=sys.stderr)
        raise SystemExit(2) from exc
    run_worker(_arq_worker_settings())
    return 0


# ─── 由 API 进程自动拉起（detached，独立存活） ───────────────────────


def ensure_worker_process() -> dict[str, Any]:
    """没有存活 Worker 时拉起一个独立进程；已有存活 Worker 则直接复用。"""
    task_queue.init_db()
    workers = task_queue.live_workers()
    if workers:
        return {"spawned": False, "workers": workers}
    log_path = os.path.join(BASE_DIR, "data", "task_worker.log")
    os.makedirs(os.path.dirname(log_path), exist_ok=True)
    kwargs: dict[str, Any] = {
        "cwd": BASE_DIR,
        "stdin": subprocess.DEVNULL,
        "stdout": open(log_path, "a", encoding="utf-8"),
        "stderr": subprocess.STDOUT,
        "close_fds": True,
    }
    if os.name == "nt":
        creationflags = 0
        for flag in ("CREATE_NEW_PROCESS_GROUP", "DETACHED_PROCESS", "CREATE_NO_WINDOW"):
            creationflags |= getattr(subprocess, flag, 0)
        kwargs["creationflags"] = creationflags
    else:
        kwargs["start_new_session"] = True
    cmd = [sys.executable, os.path.join(BASE_DIR, "worker.py")]
    if (os.getenv("TASK_BROKER", "sqlite") or "sqlite").strip().lower() == "arq":
        cmd.append("--arq")
    try:
        try:
            if os.name == "nt":
                # 尽量脱离父进程所在的 Job Object，避免 API 被结束/重启时连带杀掉 Worker
                proc = subprocess.Popen(cmd, **{**kwargs, "creationflags": kwargs["creationflags"] | 0x01000000})
            else:
                proc = subprocess.Popen(cmd, **kwargs)
        except OSError:
            if os.name != "nt":
                raise
            proc = subprocess.Popen(cmd, **kwargs)
    finally:
        try:
            kwargs["stdout"].close()
        except Exception:
            pass
    return {"spawned": True, "pid": proc.pid, "workers": task_queue.live_workers()}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="后台长任务独立 Worker")
    parser.add_argument("--once", action="store_true", help="只处理一个任务后退出")
    parser.add_argument("--status", action="store_true", help="打印队列与 Worker 状态后退出")
    parser.add_argument("--arq", action="store_true", help="以 ARQ Worker 方式运行（需 TASK_BROKER=arq）")
    parser.add_argument("--worker-id", default="", help="自定义 Worker 标识")
    parser.add_argument("--poll", type=float, default=None, help="空闲轮询间隔（秒）")
    parser.add_argument("--max-tasks", type=int, default=None, help="处理指定数量任务后退出")
    args = parser.parse_args(argv)

    if args.status:
        print(json.dumps(task_queue.stats(), ensure_ascii=False, indent=2))
        return 0
    if args.once:
        outcome = run_once(args.worker_id or None)
        print(json.dumps(outcome or {"status": "idle"}, ensure_ascii=False))
        return 0
    if args.arq or (os.getenv("TASK_BROKER", "sqlite") or "sqlite").strip().lower() == "arq":
        return run_arq_worker()
    processed = run_forever(args.worker_id or None, poll_seconds=args.poll, max_tasks=args.max_tasks)
    print(f"[worker] stopped, processed {processed} task(s)", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
