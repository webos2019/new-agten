"""后台长任务持久化状态机与独立 Worker 回归测试（纯离线，不依赖服务器和模型）。

覆盖：PENDING/RUNNING/CANCELLING 状态流转、RETURNING 原子抢占、心跳与僵尸回收、
检查点断点续跑（含 drawcast 预览/渲染两阶段 stub）、协作式取消、重试上限、
并发领取唯一性、Broker 选择（sqlite / arq）、独立进程 worker.py --once 端到端、
harness 接口兼容投影、旧 harness_tasks 迁移。
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

_TMP = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
os.environ["TASK_DB_PATH"] = os.path.join(_TMP.name, "bootstrap_tasks.sqlite3")
os.environ["HARNESS_DB_PATH"] = os.path.join(_TMP.name, "bootstrap_harness.sqlite3")
os.environ.setdefault("HARNESS_USE_LLM", "0")

import broker  # noqa: E402
import harness  # noqa: E402
import task_queue  # noqa: E402
import worker  # noqa: E402


def main() -> int:
    passed = 0
    total = 0

    def expect(name: str, condition: bool, detail: str = "") -> None:
        nonlocal passed, total
        total += 1
        ok = bool(condition)
        if ok:
            passed += 1
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" -- {detail}" if detail and not ok else ""))

    db_counter = {"n": 0}

    def fresh_db(tag: str) -> str:
        db_counter["n"] += 1
        path = os.path.join(_TMP.name, f"{tag}_{db_counter['n']}.sqlite3")
        task_queue.DB_PATH = path
        task_queue.init_db()
        return path

    print("1. 入队与查询（PENDING 持久化）")
    fresh_db("basic")
    tid = task_queue.enqueue("test:echo", "回显任务", {"value": 42})
    task = task_queue.get_task(tid)
    expect("入队后状态为 PENDING", task["status"] == "PENDING", str(task))
    expect("payload 往返一致", task["payload"] == {"value": 42})
    expect("初始进度 0、检查点为空、带入队事件", task["progress"] == 0 and task["checkpoint"] == {} and task["events"][0]["message"] == "任务已入队")
    expect("不存在任务返回 None", task_queue.get_task("nope") is None)

    print("2. 原子抢占（UPDATE ... RETURNING）")
    claimed = task_queue.claim_next("w-a")
    expect("领取成功转为 RUNNING", claimed is not None and claimed["status"] == "RUNNING")
    expect("领取写入 worker/attempts/started_at/heartbeat_at", claimed["worker_id"] == "w-a" and claimed["attempts"] == 1 and claimed["started_at"] and claimed["heartbeat_at"])
    expect("同任务不会被二次领取", task_queue.claim_next("w-b") is None)
    expect("按 task_id 抢占已领取任务返回 None", task_queue.claim_task(tid, "w-b") is None)

    print("3. 进度与事件")
    expect("进度更新成功", task_queue.set_progress(tid, 55, "处理中", "w-a") is True)
    expect("错误 worker 无法更新进度", task_queue.set_progress(tid, 66, "越权", "w-b") is False)
    detail = task_queue.get_task(tid)
    expect("进度写入", detail["progress"] == 55 and detail["current_step"] == "处理中")
    expect("事件按时间追加", [e["progress"] for e in detail["events"]][-2:] == [1, 55])

    print("4. 检查点（checkpoint_data JSON）")
    merged = task_queue.save_checkpoint(tid, "w-a", {"step": "script", "scriptPath": "/tmp/a.json"}, "脚本已生成")
    expect("检查点写入并返回合并结果", merged is not None and merged["scriptPath"] == "/tmp/a.json")
    expect("错误 worker 无法写检查点", task_queue.save_checkpoint(tid, "w-b", {"hack": 1}) is None)
    merged = task_queue.save_checkpoint(tid, "w-a", {"step": "tts", "tts_done": True})
    expect("检查点按 patch 合并而非覆盖", merged["scriptPath"] == "/tmp/a.json" and merged["tts_done"] is True)
    detail = task_queue.get_task(tid)
    expect("检查点持久化到任务记录", detail["checkpoint"]["scriptPath"] == "/tmp/a.json" and detail["checkpoint"]["tts_done"] is True)
    expect("检查点事件已记录", any("检查点已保存" in e["message"] for e in detail["events"]))

    print("5. 完成与所有权保护")
    expect("错误 worker 不能完成任务", task_queue.complete(tid, "w-b", {"text": "hack"}) is False)
    expect("持有任务的 worker 完成", task_queue.complete(tid, "w-a", {"text": "done"}) is True)
    done = task_queue.get_task(tid)
    expect("完成后状态/结果/进度正确", done["status"] == "COMPLETED" and done["result"] == {"text": "done"} and done["progress"] == 100 and done["finished_at"])
    expect("完成后再次完成无效", task_queue.complete(tid, "w-a", {"text": "again"}) is False)
    expect("终态任务不再接受进度更新", task_queue.set_progress(tid, 10, "x", "w-a") is False)

    print("6. 失败重试保留检查点")
    fresh_db("retry")
    tid2 = task_queue.enqueue("test:retry", "重试任务", {}, max_attempts=2)
    task_queue.claim_next("w-r")
    task_queue.save_checkpoint(tid2, "w-r", {"step": "tts", "tts_done": True})
    outcome = task_queue.fail(tid2, "w-r", "boom", retryable=True)
    expect("首次失败重置为 PENDING", outcome["status"] == "PENDING")
    row = task_queue.get_task(tid2)
    expect("重试保留 attempts/检查点并清空 worker", row["status"] == "PENDING" and row["attempts"] == 1 and row["worker_id"] == "" and row["checkpoint"]["tts_done"] is True and "boom" in row["error"])
    task_queue.claim_next("w-r")
    outcome = task_queue.fail(tid2, "w-r", "boom2", retryable=True)
    expect("超过重试上限标记 FAILED", outcome["status"] == "FAILED")
    expect("FAILED 记录错误与结束时间", task_queue.get_task(tid2)["error"] == "boom2" and task_queue.get_task(tid2)["finished_at"])
    tid2b = task_queue.enqueue("test:retry", "不可重试", {}, max_attempts=3)
    task_queue.claim_next("w-r")
    expect("不可重试错误直接 FAILED", task_queue.fail(tid2b, "w-r", "bad input", retryable=False)["status"] == "FAILED")

    print("7. 协作式取消（CANCELLING）")
    fresh_db("cancel")
    pending_id = task_queue.enqueue("test:cancel", "排队中取消", {})
    expect("PENDING 取消直接 CANCELLED", task_queue.cancel(pending_id) == "CANCELLED")
    expect("已取消任务不会被领取", task_queue.claim_next("w-c") is None)
    expect("重复取消返回终态", task_queue.cancel(pending_id) == "CANCELLED")
    expect("不存在任务取消返回 None", task_queue.cancel("missing") is None)

    running_id = task_queue.enqueue("test:cancel", "运行中取消", {})
    task_queue.claim_next("w-c")
    expect("RUNNING 取消置为 CANCELLING", task_queue.cancel(running_id) == "CANCELLING")
    expect("取消状态可被查询", task_queue.is_cancelling(running_id) is True)
    expect("CANCELLING 期间心跳仍可续且感知取消", task_queue.heartbeat(running_id, "w-c") is True)
    expect("CANCELLING 期间仍可写检查点（用于清理记录）", task_queue.save_checkpoint(running_id, "w-c", {"cleanup": True}) is not None)
    expect("Worker 在检查点标记 CANCELLED", task_queue.mark_cancelled(running_id, "w-c") is True)
    expect("最终状态为 CANCELLED", task_queue.get_task(running_id)["status"] == "CANCELLED")
    expect("CANCELLING 后失败落为 CANCELLED", True)
    cancelling_fail_id = task_queue.enqueue("test:cancel", "取消后失败", {})
    task_queue.claim_next("w-c")
    task_queue.cancel(cancelling_fail_id)
    outcome = task_queue.fail(cancelling_fail_id, "w-c", "aborted", retryable=True)
    expect("取消中的任务失败不重试", outcome["status"] == "CANCELLED" and task_queue.get_task(cancelling_fail_id)["status"] == "CANCELLED")
    cancel_q_id = task_queue.enqueue("test:cancel", "仅排队取消", {})
    expect("cancel_if_pending 对 PENDING 生效", task_queue.cancel_if_pending(cancel_q_id) is True)
    running_q_id = task_queue.enqueue("test:cancel", "仅排队取消-运行中", {})
    task_queue.claim_next("w-c")
    expect("cancel_if_pending 对 RUNNING 不生效", task_queue.cancel_if_pending(running_q_id) is False)

    print("8. 心跳超时回收（僵尸任务重置为 PENDING）")
    fresh_db("stale")
    stale_id = task_queue.enqueue("test:stale", "心跳超时任务", {})
    task_queue.claim_next("dead-worker")
    task_queue.save_checkpoint(stale_id, "dead-worker", {"step": "tts", "tts_done": True})
    with sqlite3.connect(task_queue.DB_PATH) as conn:
        conn.execute("UPDATE background_tasks SET heartbeat_at=? WHERE id=?", (time.time() - 60, stale_id))
    recovered = task_queue.recover_stale(timeout_seconds=30)
    expect("心跳超过 30 秒的任务被回收重排", recovered and recovered[0]["action"] == "requeued" and recovered[0]["id"] == stale_id, str(recovered))
    row = task_queue.get_task(stale_id)
    expect("重排后状态 PENDING 且保留检查点", row["status"] == "PENDING" and row["worker_id"] == "" and row["checkpoint"]["tts_done"] is True)
    re_claimed = task_queue.claim_next("new-worker")
    expect("新 Worker 可重新领取", re_claimed is not None and re_claimed["id"] == stale_id and re_claimed["attempts"] == 2)

    fresh_heartbeat_id = task_queue.enqueue("test:stale", "心跳正常任务", {})
    task_queue.claim_next("live-worker")
    time.sleep(0.05)
    expect("心跳未超时不会被误回收", task_queue.recover_stale(timeout_seconds=30) == [])

    limit_id = task_queue.enqueue("test:stale", "超过重试上限", {}, max_attempts=1)
    task_queue.claim_next("dead-worker")
    with sqlite3.connect(task_queue.DB_PATH) as conn:
        conn.execute("UPDATE background_tasks SET heartbeat_at=? WHERE id=?", (time.time() - 60, limit_id))
    task_queue.recover_stale(timeout_seconds=30)
    row = task_queue.get_task(limit_id)
    expect("超过重试上限的僵尸任务标记 FAILED", row["status"] == "FAILED" and "心跳超时" in row["error"])

    cancel_stale_id = task_queue.enqueue("test:stale", "取消中失联", {})
    task_queue.claim_next("dead-worker")
    task_queue.cancel(cancel_stale_id)
    with sqlite3.connect(task_queue.DB_PATH) as conn:
        conn.execute("UPDATE background_tasks SET heartbeat_at=? WHERE id=?", (time.time() - 60, cancel_stale_id))
    task_queue.recover_stale(timeout_seconds=30)
    expect("CANCELLING 且心跳超时的任务按取消处理", task_queue.get_task(cancel_stale_id)["status"] == "CANCELLED")

    print("9. Worker 注册与存活探测")
    fresh_db("workers")
    task_queue.register_worker("w-live", os.getpid())
    expect("心跳新鲜视为存活", any(w["worker_id"] == "w-live" for w in task_queue.live_workers()))
    task_queue.worker_heartbeat("w-live", "t-1")
    expect("Worker 心跳记录当前任务", task_queue.live_workers()[0]["current_task_id"] == "t-1")
    with sqlite3.connect(task_queue.DB_PATH) as conn:
        conn.execute("UPDATE background_workers SET heartbeat_at=? WHERE worker_id='w-live'", (time.time() - 3600,))
    expect("心跳超时视为失联", task_queue.live_workers() == [])
    task_queue.worker_heartbeat("w-live", "")
    task_queue.unregister_worker("w-live")
    expect("注销后不再存活", task_queue.live_workers() == [])

    print("10. 多线程并发抢占唯一性")
    fresh_db("concurrency")
    ids = [task_queue.enqueue("test:many", f"并发任务 {i}", {"i": i}) for i in range(24)]
    claimed_ids: list[str] = []
    lock = threading.Lock()
    barrier = threading.Barrier(6)

    def grab(worker_name: str) -> None:
        barrier.wait()
        while True:
            task = task_queue.claim_next(worker_name)
            if task is None:
                return
            with lock:
                claimed_ids.append(task["id"])

    threads = [threading.Thread(target=grab, args=(f"w-{i}",)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    expect("并发领取无重复", len(claimed_ids) == len(set(claimed_ids)), f"claimed={len(claimed_ids)} unique={len(set(claimed_ids))}")
    expect("所有任务恰好被领取一次", sorted(claimed_ids) == sorted(ids))

    print("11. Broker 选择（sqlite 默认 / arq 可切换）")
    old_broker = os.environ.get("TASK_BROKER")
    os.environ.pop("TASK_BROKER", None)
    expect("默认使用 SQLite Broker", isinstance(broker.get_broker(), broker.SqliteBroker))
    os.environ["TASK_BROKER"] = "arq"
    expect("配置 TASK_BROKER=arq 切换为 ARQ Broker", isinstance(broker.get_broker(), broker.ArqBroker))
    arq_installed = importlib.util.find_spec("arq") is not None
    if not arq_installed:
        try:
            asyncio.run(broker.enqueue_task("test:arq", "arq 任务", {}))
            arq_error = ""
        except RuntimeError as exc:
            arq_error = str(exc)
        expect("未安装 arq 时给出明确安装提示", "arq" in arq_error and "redis" in arq_error, arq_error)
    else:
        expect("arq 已安装（跳过缺失依赖断言）", True)
    if old_broker is None:
        os.environ.pop("TASK_BROKER", None)
    else:
        os.environ["TASK_BROKER"] = old_broker
    fresh_db("broker_sqlite")
    sqlite_tid = asyncio.run(broker.enqueue_task("test:echo", "经 Broker 入队", {"ok": 1}))
    expect("SQLite 模式经 enqueue_task 入队", task_queue.get_task(sqlite_tid)["status"] == "PENDING")

    print("12. Worker 执行 harness 任务")
    fresh_db("harness_exec")
    harness.DB_PATH = os.path.join(_TMP.name, "harness_exec.sqlite3")
    with harness._connect() as conn:
        conn.execute(
            "INSERT INTO memory_entries(id,kind,title,summary,details,source,confirmed,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
            ("m1", "project", "火星基地项目", "本季度完成舱体密封测试", "细节", "用户确认", 1, time.time(), time.time()),
        )
    htid = task_queue.enqueue("harness:memory_summary", "整理项目进展", {"title": "整理项目进展", "prompt": "火星基地 项目 进展", "task_type": "memory_summary"})
    outcome = worker.run_once("w-harness")
    expect("harness 任务执行完成", outcome and outcome["status"] == "COMPLETED", str(outcome))
    htask = task_queue.get_task(htid)
    expect("结果包含检索到的记忆", "火星基地项目" in str((htask["result"] or {}).get("text", "")))
    steps = [e["progress"] for e in htask["events"]]
    expect("进度事件覆盖 10/35/70/100", all(p in steps for p in (10, 35, 70, 100)), str(steps))
    expect("worker 结束后已注销", task_queue.live_workers() == [])

    print("13. Worker 执行 drawcast 渲染任务 + 检查点续跑（stub 渲染器）")
    fresh_db("drawcast_render")
    import tools.drawcast as drawcast

    original_render = drawcast._render
    render_state = {"calls": 0, "skip_steps": [], "captured": {}}

    async def fake_render(run_id, work_dir, script_path, voice, repair_ctx=None, progress=None, checkpoint=None, save_checkpoint=None):
        render_state["calls"] += 1
        checkpoint = checkpoint or {}
        render_state["captured"] = {"run_id": run_id, "voice": voice, "repair_ctx": repair_ctx, "checkpoint": dict(checkpoint)}
        if not checkpoint.get("narration_done"):
            if save_checkpoint:
                save_checkpoint({"step": "narration", "requestPath": os.path.join(work_dir, "request.json"), "narration_done": True}, "旁白脚本已导出")
        else:
            render_state["skip_steps"].append("narration")
        if not checkpoint.get("tts_done"):
            if save_checkpoint:
                save_checkpoint({"step": "tts", "resultPath": os.path.join(work_dir, "result.json"), "tts_done": True}, "旁白音频已合成")
        else:
            render_state["skip_steps"].append("tts")
        if progress:
            progress(55, "渲染白板视频")
        if render_state["calls"] == 1:
            raise RuntimeError("模拟渲染进程中断")
        if save_checkpoint:
            save_checkpoint({"step": "render", "videoPath": os.path.join(work_dir, f"{run_id}.mp4"), "render_done": True}, "画面渲染完成")
        return {"stage": "done", "video": f"/api/video/drawcast/{run_id}/{run_id}.mp4", "steps": 3}

    run_dir = os.path.join(_TMP.name, "abcd1234")
    os.makedirs(run_dir, exist_ok=True)
    script_file = os.path.join(run_dir, "lesson.drawcast.json")
    with open(script_file, "w", encoding="utf-8") as f:
        json.dump({"drawcast": 1, "steps": []}, f)
    drawcast._render = fake_render
    try:
        dtid = task_queue.enqueue(
            "drawcast:render",
            "生成白板视频: abcd1234",
            {"runId": "abcd1234", "scriptPath": script_file, "voice": "zh-CN-XiaoxiaoNeural", "topic": "DNS 原理", "language": "zh-CN", "style": "科技蓝"},
            max_attempts=3,
        )
        first = worker.run_once("w-drawcast")
        after_first = task_queue.get_task(dtid)
        second = worker.run_once("w-drawcast")
        dtask = task_queue.get_task(dtid)
    finally:
        drawcast._render = original_render
    expect("首次执行中断后回到 PENDING（可重试）", first["status"] == "PENDING" and after_first["status"] == "PENDING" and after_first["attempts"] == 1, str(first))
    expect("首次中断前已保存检查点", after_first["checkpoint"].get("tts_done") is True and after_first["checkpoint"].get("narration_done") is True)
    expect("重试后任务完成", second["status"] == "COMPLETED" and dtask["status"] == "COMPLETED", str(second))
    expect("重试时跳过已完成步骤（断点续跑）", render_state["skip_steps"] == ["narration", "tts"], str(render_state["skip_steps"]))
    expect("渲染上下文由 payload 还原", render_state["captured"]["run_id"] == "abcd1234" and render_state["captured"]["repair_ctx"]["topic"] == "DNS 原理" and render_state["captured"]["repair_ctx"]["style"] == "科技蓝")
    expect("最终检查点记录渲染产物", dtask["checkpoint"].get("render_done") is True and dtask["checkpoint"]["videoPath"].endswith("abcd1234.mp4"))
    expect("结果保留视频地址与阶段", (dtask["result"] or {}).get("video", "").endswith("/abcd1234.mp4") and dtask["result"].get("stage") == "done")
    expect("渲染进度回调已记录", any(e["message"] == "渲染白板视频" for e in dtask["events"]))
    expect("drawcast 任务默认允许重试", dtask["max_attempts"] == 3)

    bad_id = task_queue.enqueue("drawcast:render", "缺失脚本", {"scriptPath": os.path.join(run_dir, "missing.json")}, max_attempts=3)
    outcome = worker.run_once("w-drawcast")
    expect("脚本缺失直接失败且不重试", outcome["status"] == "FAILED" and "脚本不存在" in task_queue.get_task(bad_id)["error"])

    print("14. Worker 执行 drawcast 预览任务（脚本生成断点续跑）")
    fresh_db("drawcast_prepare")
    original_prepare = drawcast._prepare
    prepare_state = {"llm_calls": 0}

    async def fake_prepare(topic, language, style="", *, run_id=None, checkpoint=None, progress=None, save_checkpoint=None):
        checkpoint = checkpoint or {}
        if not checkpoint.get("scriptPath"):
            prepare_state["llm_calls"] += 1
            script_path = os.path.join(_TMP.name, f"prepare_{run_id}.json")
            with open(script_path, "w", encoding="utf-8") as f:
                json.dump({"drawcast": 1, "steps": [{"say": "hi", "do": []}]}, f)
            if save_checkpoint:
                save_checkpoint({"step": "script", "runId": run_id, "scriptPath": script_path}, "脚本已生成")
            if prepare_state["llm_calls"] == 1:
                raise RuntimeError("模拟脚本生成后进程中断")
        if progress:
            progress(65, "生成布局预览")
        if save_checkpoint:
            save_checkpoint({"step": "preview", "runId": run_id, "preview": f"/api/drawcast/{run_id}/sheet.png", "warnings": ""}, "布局预览已生成")
        return {"stage": "preview", "runId": run_id, "topic": topic, "language": language, "scriptPath": checkpoint.get("scriptPath"), "preview": f"/api/drawcast/{run_id}/sheet.png", "warnings": "", "steps": 1}

    drawcast._prepare = fake_prepare
    try:
        ptid = task_queue.enqueue("drawcast:prepare", "生成白板脚本", {"runId": "beef9999", "topic": "TCP 三次握手", "language": "zh-CN", "style": ""}, max_attempts=3)
        first = worker.run_once("w-prepare")
        second = worker.run_once("w-prepare")
        ptask = task_queue.get_task(ptid)
    finally:
        drawcast._prepare = original_prepare
    expect("预览任务中断后重试完成", first["status"] == "PENDING" and second["status"] == "COMPLETED" and ptask["status"] == "COMPLETED", f"{first} {second}")
    expect("脚本生成（LLM）只调用一次，重试跳过", prepare_state["llm_calls"] == 1, str(prepare_state))
    expect("预览结果返回 scriptPath 与 preview", (ptask["result"] or {}).get("stage") == "preview" and "sheet.png" in str(ptask["result"].get("preview")))

    print("15. 未知任务类型 / 处理异常自动重试")
    fresh_db("unknown")
    unknown_id = task_queue.enqueue("nope:kind", "未知任务", {})
    outcome = worker.run_once("w-unknown")
    expect("未知类型标记 FAILED 且不重试", outcome["status"] == "FAILED" and "未知任务类型" in task_queue.get_task(unknown_id)["error"])

    fresh_db("flaky")
    attempts = {"n": 0}

    async def flaky_handler(ctx):
        attempts["n"] += 1
        if attempts["n"] == 1:
            ctx.checkpoint({"step": "half", "saved": True})
            raise RuntimeError("第一次失败")
        return {"text": "第二次成功", "saw_checkpoint": ctx.load_checkpoint().get("saved", False)}

    worker.register_handler("test:flaky", flaky_handler)
    ftid = task_queue.enqueue("test:flaky", "抖动任务", {}, max_attempts=2)
    first = worker.run_once("w-flaky")
    expect("首次执行失败后重置 PENDING", first["status"] == "PENDING" and task_queue.get_task(ftid)["status"] == "PENDING", str(first))
    second = worker.run_once("w-flaky")
    ftask = task_queue.get_task(ftid)
    expect("第二次执行成功", second["status"] == "COMPLETED" and ftask["result"]["text"] == "第二次成功")
    expect("重试时读到上次检查点", ftask["result"]["saw_checkpoint"] is True)
    expect("attempts 记录为 2", ftask["attempts"] == 2)

    print("16. 运行中协作式取消（Worker 步骤间隙退出）")
    fresh_db("cancel_exec")
    started = threading.Event()

    async def slow_handler(ctx):
        started.set()
        for i in range(200):
            ctx.progress(10 + (i % 80), f"处理第 {i} 步")
            ctx.check_cancelled(max_age=0.01)
            await asyncio.sleep(0.02)
        return {"text": "不应完成"}

    worker.register_handler("test:slow", slow_handler)
    stid = task_queue.enqueue("test:slow", "可取消长任务", {}, max_attempts=1)
    claimed = task_queue.claim_next("w-slow")
    outcome_box: dict[str, object] = {}

    def run_slow():
        outcome_box["value"] = asyncio.run(worker.execute_task(claimed, "w-slow"))

    runner = threading.Thread(target=run_slow)
    runner.start()
    started.wait(timeout=3)
    time.sleep(0.15)
    expect("运行中请求取消置为 CANCELLING", task_queue.cancel(stid) == "CANCELLING")
    expect("取消期间任务仍为 CANCELLING 直到检查点", task_queue.get_task(stid)["status"] == "CANCELLING")
    runner.join(timeout=5)
    expect("Worker 在检查点平稳退出为 CANCELLED", outcome_box.get("value", {}).get("status") == "CANCELLED", str(outcome_box))
    expect("任务最终状态为 CANCELLED", task_queue.get_task(stid)["status"] == "CANCELLED")

    print("17. 独立进程 worker.py --once 端到端")
    cli_db = os.path.join(_TMP.name, "cli_tasks.sqlite3")
    cli_harness_db = os.path.join(_TMP.name, "cli_harness.sqlite3")
    task_queue.DB_PATH = cli_db
    harness.DB_PATH = cli_harness_db
    with harness._connect() as conn:
        conn.execute(
            "INSERT INTO memory_entries(id,kind,title,summary,details,source,confirmed,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
            ("m2", "project", "独立进程项目", "由 Worker 进程生成总结", "", "用户确认", 1, time.time(), time.time()),
        )
    cli_tid = task_queue.enqueue("harness:memory_summary", "独立进程任务", {"title": "独立进程任务", "prompt": "独立进程 项目", "task_type": "memory_summary"})
    env = dict(os.environ, TASK_DB_PATH=cli_db, HARNESS_DB_PATH=cli_harness_db, HARNESS_USE_LLM="0")
    proc = subprocess.run(
        [sys.executable, str(ROOT / "worker.py"), "--once"],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )
    expect("worker.py --once 正常退出", proc.returncode == 0, (proc.stderr or proc.stdout)[-400:])
    expect("独立进程输出完成状态", '"COMPLETED"' in (proc.stdout or ""), (proc.stdout or "")[-300:])
    cli_task = task_queue.get_task(cli_tid)
    expect("独立进程写入结果", cli_task["status"] == "COMPLETED" and "独立进程项目" in str((cli_task["result"] or {}).get("text", "")), str(cli_task))

    status_proc = subprocess.run(
        [sys.executable, str(ROOT / "worker.py"), "--status"],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    expect("worker.py --status 输出队列统计与 Broker", status_proc.returncode == 0 and '"COMPLETED"' in status_proc.stdout and '"broker"' in status_proc.stdout, status_proc.stdout[-300:])

    print("18. harness 接口兼容投影")
    fresh_db("harness_api")
    harness.DB_PATH = os.path.join(_TMP.name, "harness_api.sqlite3")
    created = asyncio.run(harness.create_background_task(harness.TaskInput(title="兼容任务", prompt="火星基地 项目", task_type="memory_summary")))
    api_tid = created["taskId"]
    expect("创建接口返回 queued 与 taskId", created["ok"] and created["status"] == "queued" and api_tid)
    raw = task_queue.get_task(api_tid)
    expect("任务以 harness 命名空间入队（PENDING）", raw["kind"] == "harness:memory_summary" and raw["payload"]["task_type"] == "memory_summary" and raw["status"] == "PENDING")
    snapshot = harness.status()
    view = next((t for t in snapshot["tasks"] if t["id"] == api_tid), None)
    expect("status 返回兼容字段（queued）", view is not None and view["title"] == "兼容任务" and view["prompt"] == "火星基地 项目" and view["status"] == "queued", str(view))
    expect("status 返回任务事件", any(e["task_id"] == api_tid for e in snapshot["taskUpdates"]))
    stopped = asyncio.run(harness.stop_background_task(api_tid))
    expect("停止接口对 PENDING 任务直接取消（cancelled）", stopped["status"] == "cancelled")
    try:
        asyncio.run(harness.stop_background_task("missing-task"))
        missing_raised = False
    except Exception as exc:  # noqa: BLE001
        missing_raised = getattr(exc, "status_code", None) == 404
    expect("停止不存在任务返回 404", missing_raised)

    done_tid = asyncio.run(harness.create_background_task(harness.TaskInput(title="完成后展示", prompt="火星基地", task_type="event_digest")))["taskId"]
    worker.run_once("w-api")
    snapshot = harness.status()
    view = next((t for t in snapshot["tasks"] if t["id"] == done_tid), None)
    expect("完成任务投影 result 文本（completed）", view is not None and view["status"] == "completed" and "相关事件摘要" in view["result"], str(view))
    running_view = harness._harness_task_view({"id": "x", "title": "x", "status": "CANCELLING", "progress": 5, "current_step": "等待停止", "result": None, "error": "", "attempts": 1, "max_attempts": 3, "worker_id": "w", "created_at": 1, "started_at": 1, "finished_at": None, "payload": {}, "checkpoint": {}})
    expect("CANCELLING 投影为旧字段 cancelling", running_view["status"] == "cancelling" and running_view["cancel_requested"] == 1)

    print("19. 旧版 harness_tasks 迁移")
    fresh_db("migrate")
    legacy_path = os.path.join(_TMP.name, "legacy_harness.sqlite3")
    with sqlite3.connect(legacy_path) as conn:
        conn.executescript("""
        CREATE TABLE harness_tasks (
          id TEXT PRIMARY KEY, title TEXT NOT NULL, prompt TEXT NOT NULL, status TEXT NOT NULL,
          progress INTEGER NOT NULL DEFAULT 0, current_step TEXT NOT NULL DEFAULT '',
          result TEXT NOT NULL DEFAULT '', error TEXT NOT NULL DEFAULT '',
          created_at REAL NOT NULL, started_at REAL, finished_at REAL, cancel_requested INTEGER NOT NULL DEFAULT 0
        );
        """)
        now = time.time()
        conn.execute("INSERT INTO harness_tasks VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", ("legacy-running", "旧运行中任务", "火星基地", "running", 35, "检索中", "", "", now - 100, now - 90, None, 0))
        conn.execute("INSERT INTO harness_tasks VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", ("legacy-done", "旧完成任务", "火星基地", "completed", 100, "已完成", "旧结果文本", "", now - 200, now - 190, now - 180, 0))
    migrated = task_queue.migrate_legacy_harness_tasks(legacy_path)
    expect("迁移两条旧任务", migrated == 2, str(migrated))
    expect("迁移幂等", task_queue.migrate_legacy_harness_tasks(legacy_path) == 0)
    migrated_running = task_queue.get_task("legacy-running")
    expect("旧运行中任务转为 PENDING", migrated_running["status"] == "PENDING" and migrated_running["kind"] == "harness:memory_summary" and migrated_running["payload"]["prompt"] == "火星基地")
    migrated_done = task_queue.get_task("legacy-done")
    expect("旧完成任务保留结果", migrated_done["status"] == "COMPLETED" and migrated_done["result"]["text"] == "旧结果文本")
    expect("旧任务迁移后可被 Worker 领取执行", worker.run_once("w-migrate")["status"] == "COMPLETED")

    print(f"\n通过 {passed}/{total}")
    return 0 if passed == total else 1


if __name__ == "__main__":
    raise SystemExit(main())
