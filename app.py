"""
Code Assistant - Python 版本
基于 FastAPI + DeepSeek API 的智能代码助手
"""

import os
import json
import asyncio
from typing import Any

from fastapi import FastAPI, Request, UploadFile, File
from fastapi.responses import StreamingResponse, JSONResponse, FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from dotenv import load_dotenv

# 加载环境变量
load_dotenv()

# 导入工具注册（触发自动注册）
import tools  # noqa: F401
from chat_service import create_chat_service
from validators import validate_message_text, validate_file
from thread_state import thread_store, session_store
from routers import kb as kb_router
from routers import tts as tts_router
from routers import harness as harness_router
from routers import ga_feedback as ga_feedback_router
from routers import tasks as tasks_router
from routers import rdm_feedback as rdm_feedback_router
from harness import start_worker, stop_worker, events_stream
from contextlib import asynccontextmanager

def _warmup_rdm_semantic() -> None:
    """后台预热 RDM 端侧语义模型（首次加载要导入 sklearn / 训练，约数秒），避免首条消息卡顿。"""
    try:
        import rdm

        rdm.decide("你好")
    except Exception:
        pass


@asynccontextmanager
async def lifespan(_: FastAPI):
    asyncio.get_running_loop().run_in_executor(None, _warmup_rdm_semantic)
    await start_worker()
    # 后台长任务：初始化持久化队列，并在没有存活 Worker 时拉起独立 Worker 进程（不随 API 退出）
    try:
        import task_queue
        from worker import ensure_worker_process

        task_queue.init_db()
        await asyncio.to_thread(task_queue.migrate_legacy_harness_tasks)
        if os.getenv("TASK_WORKER_AUTOSTART", "1") != "0":
            await asyncio.to_thread(ensure_worker_process)
    except Exception:
        pass
    try:
        yield
    finally:
        await stop_worker()


app = FastAPI(title="Code Assistant", version="0.1.0", lifespan=lifespan)

app.include_router(kb_router.router)
app.include_router(tts_router.router)
app.include_router(harness_router.router)
app.include_router(ga_feedback_router.router)
app.include_router(tasks_router.router)
app.include_router(rdm_feedback_router.router)


@app.get("/api/events/stream")
async def events_stream_endpoint(request: Request, after: str | None = None):
    return await events_stream(request, after)


# 静态文件 - React 构建产物优先，旧版静态文件作为回退
dist_dir = os.path.join(os.path.dirname(__file__), "static", "dist")
static_dir = os.path.join(os.path.dirname(__file__), "static")

# React 构建产物 (npm run build 后生成)
if os.path.isdir(dist_dir):
    app.mount("/assets", StaticFiles(directory=os.path.join(dist_dir, "assets")), name="react-assets")
# 旧版静态文件 (开发模式回退)
if os.path.isdir(static_dir):
    app.mount("/static", StaticFiles(directory=static_dir), name="static")

chat_service = create_chat_service()

# Drawcast 白板视频输出目录
DRAWCAST_DIR = os.path.join(os.path.dirname(__file__), "outputs", "drawcast")


def get_client_ip(request: Request) -> str:
    """获取客户端 IP"""
    forwarded_for = request.headers.get("x-forwarded-for")
    if forwarded_for:
        return forwarded_for.split(",")[0].strip()
    real_ip = request.headers.get("x-real-ip")
    if real_ip:
        return real_ip
    ip = request.headers.get("x-client-ip")
    if ip:
        return ip
    return "127.0.0.1"


@app.get("/harness")
async def harness_page():
    """Agent Harness 事件调度工作台"""
    harness_path = os.path.join(static_dir, "harness.html")
    if os.path.isfile(harness_path):
        return FileResponse(harness_path, headers={"Cache-Control": "no-cache, no-store, must-revalidate"})
    return JSONResponse({"error": "harness.html not found"}, status_code=404)


@app.get("/")
async def index():
    """主页 - 优先返回 React 构建产物，回退到旧版"""
    # React 构建产物
    dist_index = os.path.join(dist_dir, "index.html")
    if os.path.isfile(dist_index):
        return FileResponse(dist_index, headers={"Cache-Control": "no-cache, no-store, must-revalidate"})
    # 旧版静态文件
    index_path = os.path.join(static_dir, "index.html")
    if os.path.isfile(index_path):
        return FileResponse(index_path, headers={"Cache-Control": "no-cache, no-store, must-revalidate"})
    return JSONResponse({"error": "index.html not found"}, status_code=404)

@app.get("/assets/{filepath:path}")
async def react_assets(filepath: str):
    """React 构建资源"""
    file_path = os.path.join(dist_dir, "assets", filepath)
    if os.path.isfile(file_path):
        return FileResponse(file_path)
    return JSONResponse({"error": "not found"}, status_code=404)


@app.get("/api/video/drawcast/{run_id}/{filename}")
async def drawcast_video(run_id: str, filename: str):
    """提供 drawcast 生成的白板视频"""
    import re
    if not re.fullmatch(r"[a-f0-9]{8}", run_id):
        return JSONResponse({"error": "invalid run id"}, status_code=400)
    if not re.fullmatch(r"[\w\-]+\.mp4", filename):
        return JSONResponse({"error": "invalid filename"}, status_code=400)

    file_path = os.path.join(DRAWCAST_DIR, run_id, filename)
    # 防目录穿越
    real_path = os.path.realpath(file_path)
    real_base = os.path.realpath(DRAWCAST_DIR)
    if not real_path.startswith(real_base + os.sep):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    if not os.path.isfile(real_path):
        return JSONResponse({"error": "video not found"}, status_code=404)
    return FileResponse(real_path, media_type="video/mp4")


@app.get("/api/drawcast/{run_id}/{filename}")
async def drawcast_image(run_id: str, filename: str):
    """提供 drawcast 生成的预览图等静态产物 (sheet.png 等)"""
    import re
    if not re.fullmatch(r"[a-f0-9]{8}", run_id):
        return JSONResponse({"error": "invalid run id"}, status_code=400)
    if not re.fullmatch(r"[\w\-]+\.(png|jpg|jpeg)", filename):
        return JSONResponse({"error": "invalid filename"}, status_code=400)

    file_path = os.path.join(DRAWCAST_DIR, run_id, filename)
    # 防目录穿越
    real_path = os.path.realpath(file_path)
    real_base = os.path.realpath(DRAWCAST_DIR)
    if not real_path.startswith(real_base + os.sep):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    if not os.path.isfile(real_path):
        return JSONResponse({"error": "image not found"}, status_code=404)
    return FileResponse(real_path, media_type="image/png")


@app.post("/api/demo")
async def demo_stream():
    """模拟推理链路 NDJSON 流 — 无需 API Key，用于验证前端链路可视化"""
    import asyncio

    chunks = [
        {"type": "start", "messageId": "demo-001"},
        # 用户消息由前端自行添加，这里只发 assistant 侧的 blocks
        {"type": "reasoning", "content": "用户问北京天气，我需要调用 get_weather 工具查询北京实时天气。"},
        {"type": "tool_call", "toolCallId": "tc1", "toolName": "get_weather", "toolArgs": {"city": "北京"}},
        {"type": "tool_result", "toolCallId": "tc1", "toolName": "get_weather",
         "toolResult": '{"city":"北京","weather":"晴","temperature":22,"humidity":45}', "isValid": True},
        {"type": "reasoning", "content": "拿到天气数据了，北京今天晴天 22°C，湿度 45%。可以给用户一个简洁的回答。"},
        {"type": "text", "content": "北京今天**晴天**，气温 **22°C**，湿度 45%。适合户外活动，建议穿薄外套。"},
        {"type": "done"},
    ]

    async def stream():
        for chunk in chunks:
            yield (json.dumps(chunk, ensure_ascii=False) + "\n").encode("utf-8")
            await asyncio.sleep(0.6)

    return StreamingResponse(stream(), media_type="application/x-ndjson")


@app.post("/api/demo/viz")
async def demo_viz_stream():
    """模拟带可视化脚本的回复 NDJSON 流 — 无需 API Key，用于验证对话可视化"""
    import asyncio

    text = (
        "DNS（域名系统）就像互联网的电话簿，把网址翻译成服务器地址。\n\n"
        "下面用一张图看看它的工作过程：\n\n"
        "```viz\n"
        + json.dumps({
            "viz": 1,
            "kind": "flow",
            "title": "DNS 工作原理",
            "steps": [
                {
                    "say": "第一步：用户在浏览器输入网址",
                    "nodes": [
                        {"id": "user", "label": "用户", "type": "box", "col": 0, "row": 0, "color": "gray"},
                        {"id": "browser", "label": "浏览器", "type": "box", "col": 1, "row": 0, "color": "blue"},
                    ],
                },
                {
                    "say": "浏览器向 DNS 服务器发起查询：这个域名对应哪个 IP？",
                    "nodes": [
                        {"id": "dns", "label": "DNS 服务器", "type": "ellipse", "col": 2, "row": 0, "color": "teal"},
                    ],
                    "edges": [
                        {"from": "browser", "to": "dns", "label": "查询域名", "send": True},
                    ],
                    "highlight": ["dns"],
                },
                {
                    "say": "DNS 服务器查到记录，返回对应的 IP 地址",
                    "edges": [
                        {"from": "dns", "to": "browser", "label": "返回 IP", "send": True, "color": "green"},
                    ],
                    "highlight": ["browser"],
                },
                {
                    "say": "浏览器拿到 IP，就能连接到目标网站了",
                    "nodes": [
                        {"id": "site", "label": "目标网站", "type": "box", "col": 3, "row": 0, "color": "violet"},
                    ],
                    "edges": [
                        {"from": "browser", "to": "site", "label": "访问", "send": True},
                    ],
                    "highlight": ["site"],
                },
            ],
        }, ensure_ascii=False)
        + "\n```\n\n"
        "简单说：**输入网址 → 查询 DNS → 拿到 IP → 连接网站**，整个过程通常只需几毫秒。"
    )

    chunks = [
        {"type": "start", "messageId": "demo-viz-001"},
        {"type": "text", "content": text},
        {"type": "done"},
    ]

    async def stream():
        for chunk in chunks:
            yield (json.dumps(chunk, ensure_ascii=False) + "\n").encode("utf-8")
            await asyncio.sleep(0.3)

    return StreamingResponse(stream(), media_type="application/x-ndjson")


class ChatRequest(BaseModel):
    messages: list[dict[str, Any]]
    skill: str | None = None
    clientIP: str | None = None


@app.post("/api/chat")
async def chat(request: Request):
    """聊天 API - NDJSON 流式响应"""
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "请求解析失败"}, status_code=400)

    messages = body.get("messages")
    if not isinstance(messages, list) or len(messages) == 0:
        return JSONResponse({"error": "messages 必须为非空数组"}, status_code=400)

    # 验证消息
    for i, msg in enumerate(messages):
        if not isinstance(msg, dict):
            return JSONResponse(
                {"error": f"messages[{i}] 必须是对象"}, status_code=400
            )
        role = msg.get("role")
        if role not in ("user", "assistant", "system"):
            return JSONResponse(
                {"error": f"messages[{i}].role 无效"}, status_code=400
            )
        if not isinstance(msg.get("content", ""), str):
            return JSONResponse(
                {"error": f"messages[{i}].content 必须为字符串"}, status_code=400
            )

    client_ip = get_client_ip(request)

    async def stream_generator():
        try:
            async for chunk_line in chat_service.stream_chat(body, client_ip):
                yield chunk_line.encode("utf-8")
        except Exception as e:
            error_chunk = json.dumps(
                {"type": "error", "error": str(e)},
                ensure_ascii=False,
            )
            yield (error_chunk + "\n").encode("utf-8")

    return StreamingResponse(
        stream_generator(),
        media_type="application/x-ndjson",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
        },
    )


# ─── 会话 API (多会话短期记忆容器) ──────────────────────

@app.get("/api/conversations")
async def list_conversations(session_id: str = ""):
    """获取会话注册表 (当前浏览器会话)"""
    if not session_id:
        return JSONResponse({"error": "session_id 必填"}, status_code=400)
    registry = session_store.get_or_create(session_id)
    return registry.to_dto()


@app.post("/api/conversations")
async def create_conversation(request: Request):
    """创建新会话 (正式持久化, 加入注册表)"""
    body = await request.json()
    session_id = body.get("sessionId", "")
    title = body.get("title", "新对话")
    if not session_id:
        return JSONResponse({"error": "sessionId 必填"}, status_code=400)
    registry = session_store.get_or_create(session_id)
    conv = registry.create(title)
    # 创建对应的 ThreadState
    thread_store.get_or_create(conv.thread_id)
    registry.select(conv.conversation_id)
    return {**conv.to_dto(), "threadId": conv.thread_id}


@app.get("/api/conversations/{conversation_id}")
async def get_conversation(conversation_id: str, session_id: str = ""):
    """获取会话详情 + ThreadState hydration (刷新恢复)"""
    if not session_id:
        return JSONResponse({"error": "session_id 必填"}, status_code=400)
    registry = session_store.get(session_id)
    if not registry:
        return {"conversationId": conversation_id, "messages": [], "summary": "", "pinnedDecisions": [], "restored": False}
    conv = registry.get(conversation_id)
    if not conv:
        return JSONResponse({"error": "会话不存在"}, status_code=404)
    state = thread_store.get(conv.thread_id)
    if not state:
        return {"conversationId": conversation_id, "messages": [], "summary": "", "pinnedDecisions": [], "restored": False}
    dto = state.to_hydration_dto()
    dto["conversationId"] = conversation_id
    dto["title"] = conv.title
    return dto


@app.patch("/api/conversations/{conversation_id}")
async def update_conversation(conversation_id: str, request: Request):
    """切换选中会话 / 重命名 / touch 活跃时间"""
    body = await request.json()
    session_id = body.get("sessionId", "")
    if not session_id:
        return JSONResponse({"error": "sessionId 必填"}, status_code=400)
    registry = session_store.get_or_create(session_id)
    # 重命名
    if "title" in body:
        registry.rename(conversation_id, body["title"])
    # 切换选中 + touch 活跃时间
    if body.get("select", False):
        if not registry.select(conversation_id):
            return JSONResponse({"error": "会话不存在"}, status_code=404)
        registry.touch(conversation_id)
    # 单独 touch (发送消息时)
    if body.get("touch", False):
        registry.touch(conversation_id)
    return registry.to_dto()


@app.delete("/api/conversations/{conversation_id}")
async def delete_conversation(conversation_id: str, session_id: str = ""):
    """删除会话"""
    if not session_id:
        return JSONResponse({"error": "session_id 必填"}, status_code=400)
    registry = session_store.get(session_id)
    if not registry:
        return {"ok": True}
    thread_id = registry.delete(conversation_id)
    if thread_id:
        thread_store.delete(thread_id)
    return {"ok": True, "selectedConversationId": registry.selected_conversation_id}


@app.get("/api/health")
async def health():
    """健康检查"""
    from deepseek import MODEL
    import prompt_store
    return {"status": "ok", "model": MODEL, "promptVersion": prompt_store.get_active_version()}


@app.get("/api/model")
async def get_model_config():
    """查询当前模型配置"""
    from deepseek import _MODEL_PRESETS, API_BASE, MODEL, DISABLE_THINKING
    active = next(
        (pid for pid, cfg in _MODEL_PRESETS.items()
         if cfg["api_base"] == API_BASE and cfg["model"] == MODEL),
        "",
    )
    return {
        "active": active,
        "model": MODEL,
        "baseUrl": API_BASE,
        "disableThinking": DISABLE_THINKING,
        "providers": [
            {"id": pid, "label": cfg["label"], "model": cfg["model"]}
            for pid, cfg in _MODEL_PRESETS.items()
        ],
    }


@app.post("/api/model")
async def switch_model(request: Request):
    """运行时切换模型 (无需重启应用)"""
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "请求解析失败"}, status_code=400)
    provider = body.get("provider")
    try:
        from deepseek import set_model_config
        info = set_model_config(provider)
        return {"ok": True, **info}
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)


if __name__ == "__main__":
    import uvicorn
    # 默认不开热重载: reload 会 spawn 子进程, 在虚拟环境/多 Python 共存的机器上
    # 子进程可能拿到全局解释器导致依赖缺失; 日常跑也用不到 (改 .env 本来就要重启)。
    # 开发时想热重载: set APP_RELOAD=1
    uvicorn.run(
        "app:app",
        host="0.0.0.0",
        port=8000,
        reload=os.getenv("APP_RELOAD", "0") == "1",
    )
