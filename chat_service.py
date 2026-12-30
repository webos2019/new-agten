"""聊天服务"""

import json
import re
from typing import Any, AsyncIterator

from chat_session import create_chat_session
from chat_orchestrator import orchestrate_chat
from deepseek import reset_usage, get_usage
from stream import StreamWriter, create_ndjson_stream
from thread_state import (
    thread_store,
    session_store,
    compact_thread,
    TextCollectingWriter,
)


_URL_PATTERN = re.compile(r"(https?://|www\.|github\.com/)", re.IGNORECASE)
_FILE_PATTERN = re.compile(r"[\w\-.]+\.(?:md|txt|pdf|docx?|xlsx?|pptx?|json|ya?ml|csv|log|py|tsx?|js)\b", re.IGNORECASE)


def _needs_reader(user_message: str) -> bool:
    """消息是否明显需要网页浏览或文件读取能力。"""
    if _URL_PATTERN.search(user_message):
        return True
    # 本地文件名（排除 docs:// 这类应用内伪 URI）
    if "://" not in user_message and _FILE_PATTERN.search(user_message):
        return True
    lower = user_message.lower()
    return any(k in lower for k in ("链接", "网址", "网页", "网站", "浏览", "讲什么", "仓库", "readme", "repo", "url"))


def resolve_skill(explicit_skill: str | None, user_message: str) -> str:
    """根据用户消息自动检测技能。

    explicit_skill 支持 utility-skill / reader-skill / auto（或空）；
    auto 时完全按消息内容判断。即使显式指定 utility-skill，消息里明显包含
    链接或文件时仍自动升级为 reader-skill，避免只能用天气/定位等工具答非所问。
    """
    explicit = (explicit_skill or "").strip().lower()
    if explicit not in ("utility-skill", "reader-skill"):
        explicit = ""  # "auto"、空值或未知技能都按自动识别处理
    if explicit == "reader-skill":
        return explicit

    utility_keywords = ["计算", "时间", "日期", "换算", "convert", "datetime",
                        "calculator", "math", "unit", "天气", "weather", "city"]
    reader_keywords = ["文件", "读取", "目录", "read", "file", "directory", "location"]

    lower_msg = user_message.lower()
    utility_matches = sum(1 for k in utility_keywords if k in lower_msg)
    reader_matches = sum(1 for k in reader_keywords if k in lower_msg)
    needs_reader = _needs_reader(user_message)

    if explicit:
        if needs_reader:
            return "reader-skill"
        return explicit

    if needs_reader or reader_matches > utility_matches or reader_matches > 0:
        return "reader-skill"
    return "utility-skill"


class ChatService:
    """聊天服务"""

    async def stream_chat(
        self,
        request_body: dict[str, Any],
        client_ip: str = "127.0.0.1",
    ) -> AsyncIterator[str]:
        """
        处理聊天请求，返回 NDJSON 流。

        集成多会话短期记忆 (v0.4.4):
        - 会话归属: createConversation (新建) 或 conversationId (已有)，互斥
        - 上下文隔离: 模型上下文只来自当前选中会话的 ThreadState
        - 写入隔离: 最终回复写入流开始时捕获的会话 (不随 UI 切换变动)
        - 流级错误不写入记忆 (安全降级)
        - 超 8 条触发 compaction
        """
        # 重置本回合 token 用量累计（异步上下文隔离，多会话串线安全）
        reset_usage()

        messages = request_body.get("messages", [])
        skill = request_body.get("skill")
        client_ip_req = request_body.get("clientIP") or client_ip

        # ── 多会话参数 ──
        session_id = request_body.get("sessionId", "")
        conversation_id = request_body.get("conversationId", "")
        create_conversation = request_body.get("createConversation", False)

        if not isinstance(messages, list):
            raise ValueError("messages 必须是数组")

        # 提取当前用户消息和结构化请求
        user_message = ""
        structured = None
        current_user_msg = None
        if messages:
            current_user_msg = messages[-1]
            user_message = current_user_msg.get("content", "")
            structured = current_user_msg.get("structured")

        resolved_skill = resolve_skill(skill, user_message)

        # ── 会话归属解析 (服务端校验) ──
        thread_state = None
        resolved_conversation_id = ""

        if session_id:
            registry = session_store.get_or_create(session_id)

            if create_conversation:
                # 新建会话 (首条消息触发)
                conv = registry.create(user_message[:40] if user_message else "新对话")
                thread_store.get_or_create(conv.thread_id)
                registry.select(conv.conversation_id)
                resolved_conversation_id = conv.conversation_id
                thread_state = thread_store.get(conv.thread_id)
            elif conversation_id:
                # 已有会话 — 服务端校验
                conv = registry.get(conversation_id)
                if not conv:
                    # 前端传来的 conversationId 在服务端已不存在（localStorage 旧 ID /
                    # 会话被裁剪或删除 / 服务重启后注册表不一致）——兜底新建会话，
                    # 避免落入"无会话归属"分支导致消息不落盘（静默丢数据）。
                    conv = registry.create(user_message[:40] if user_message else "新对话")
                    thread_store.get_or_create(conv.thread_id)
                    registry.select(conv.conversation_id)
                resolved_conversation_id = conv.conversation_id
                thread_state = thread_store.get_or_create(conv.thread_id)
                # touch 活跃时间
                registry.touch(conversation_id if registry.get(conversation_id) else conv.conversation_id)
            else:
                # 传了 sessionId 但没有 conversationId：选中已有会话或新建，
                # 保证有 thread_state 可写，消息不丢。
                conv = registry.get(registry.selected_conversation_id) if registry.selected_conversation_id else None
                if not conv:
                    conv = registry.create(user_message[:40] if user_message else "新对话")
                    registry.select(conv.conversation_id)
                thread_store.get_or_create(conv.thread_id)
                resolved_conversation_id = conv.conversation_id
                thread_state = thread_store.get_or_create(conv.thread_id)

        # ── 构建模型上下文 ──
        if thread_state:
            # 从 ThreadState 构建历史上下文 (纯文本，不含运行时状态)
            context_messages = thread_state.build_model_context()
            # 追加当前用户消息 (保留 structured/files 供工具增强和 Agent 检测)
            if current_user_msg:
                context_messages.append(current_user_msg)
            session = create_chat_session(resolved_skill, context_messages)
        else:
            # 无会话归属，回退到前端 messages (兼容)
            session = create_chat_session(resolved_skill, messages)

        # 将结构化请求传入 context，供 Agent Runtime 检测
        agent_context: dict[str, Any] = {"clientIP": client_ip_req}
        if structured:
            agent_context["structured"] = structured

        # ── 捕获流开始时的会话归属 (写入不串线) ──
        write_conversation_id = resolved_conversation_id
        write_thread_state = thread_state

        async def on_start(writer: StreamWriter) -> None:
            # 用 TextCollectingWriter 包装，收集最终文本
            collector = TextCollectingWriter(writer)
            await orchestrate_chat(session, collector, agent_context)

            # ── 回合完成后写入 ThreadState ──
            # 只在无流级错误时写入 (cancelled/failed 不写)
            # 写入流开始时捕获的会话 (不随 UI 切换变动)
            if write_thread_state and not collector.has_error():
                final_text = collector.get_collected_text()

                # 写入用户文本
                write_thread_state.append("user", user_message)

                # 写入助手最终文本
                if final_text.strip():
                    write_thread_state.append("assistant", final_text)

                # 触发压缩 (超 8 条)
                if write_thread_state.should_compact():
                    await compact_thread(write_thread_state)

                # 落盘 (append 增量; compact 内部截断后已自行落盘)
                thread_store.persist_thread(write_thread_state.thread_id)

                # touch 会话活跃时间
                if write_conversation_id and session_id:
                    registry = session_store.get(session_id)
                    if registry:
                        registry.touch(write_conversation_id)

        async for chunk_line in create_ndjson_stream(on_start, usage_provider=get_usage):
            yield chunk_line


def create_chat_service() -> ChatService:
    """创建聊天服务实例"""
    return ChatService()
