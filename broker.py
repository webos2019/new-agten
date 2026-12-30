"""任务 Broker 抽象：默认 SQLite 队列（零运维），可配置切换 ARQ + Redis（多机 / 高并发）。

- ``TASK_BROKER=sqlite``（默认）：直接写 ``background_tasks`` 表，由 ``worker.py`` 轮询抢占，
  单机部署零额外依赖；
- ``TASK_BROKER=arq``：仍把任务状态、进度、检查点落在 SQLite（状态机真源），同时把
  ``task_id`` 投递到 ARQ（Redis）队列，由 ARQ Worker 异步唤醒执行，天然适配全异步代码风格。
  需要额外安装：``pip install arq redis``，并配置 ``TASK_REDIS_URL``。
"""
from __future__ import annotations

import os
from typing import Any

import task_queue

ARQ_FUNCTION = "run_background_task"


class SqliteBroker:
    name = "sqlite"

    def enqueue(self, kind: str, title: str, payload: dict[str, Any] | None = None, *, max_attempts: int = 3, task_id: str | None = None) -> str:
        return task_queue.enqueue(kind, title, payload, max_attempts=max_attempts, task_id=task_id)


class ArqBroker:
    name = "arq"

    def __init__(self, redis_url: str | None = None) -> None:
        self.redis_url = redis_url or os.getenv("TASK_REDIS_URL", "redis://localhost:6379")
        self._pool: Any = None

    async def _get_pool(self) -> Any:
        try:
            from arq.connections import RedisSettings, create_pool
        except ImportError as exc:  # pragma: no cover - 取决于可选依赖
            raise RuntimeError("TASK_BROKER=arq 需要安装 arq 与 redis：pip install arq redis") from exc
        if self._pool is None:
            self._pool = await create_pool(RedisSettings.from_dsn(self.redis_url))
        return self._pool

    async def enqueue(self, kind: str, title: str, payload: dict[str, Any] | None = None, *, max_attempts: int = 3, task_id: str | None = None) -> str:
        # SQLite 仍是状态/进度/断点的唯一真源，ARQ 只负责投递唤醒
        task_id = task_queue.enqueue(kind, title, payload, max_attempts=max_attempts, task_id=task_id)
        pool = await self._get_pool()
        await pool.enqueue_job(ARQ_FUNCTION, task_id, _job_id=f"task-{task_id}")
        return task_id


def broker_name() -> str:
    return (os.getenv("TASK_BROKER", "sqlite") or "sqlite").strip().lower()


def get_broker() -> SqliteBroker | ArqBroker:
    return ArqBroker() if broker_name() == "arq" else SqliteBroker()


async def enqueue_task(kind: str, title: str, payload: dict[str, Any] | None = None, *, max_attempts: int = 3, task_id: str | None = None) -> str:
    """按配置选择 Broker 入队；SQLite 模式同步完成，ARQ 模式额外投递 Redis job。"""
    broker = get_broker()
    if isinstance(broker, ArqBroker):
        return await broker.enqueue(kind, title, payload, max_attempts=max_attempts, task_id=task_id)
    return broker.enqueue(kind, title, payload, max_attempts=max_attempts, task_id=task_id)
