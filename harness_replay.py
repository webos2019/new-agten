"""Deterministic synthetic multi-source replay and one-call-per-signal baseline."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import harness


def build_replay() -> list[dict[str, Any]]:
    signals: list[dict[str, Any]] = []
    base = 1_800_000_000.0

    def add(scenario: str, offset: float, source: str, modality: str, event_type: str, content: str, priority: int = 2, payload: dict[str, Any] | None = None) -> None:
        signals.append({"scenario": scenario, "occurred_at": base + offset, "source": source,
                        "modality": modality, "event_type": event_type, "content": content,
                        "priority": priority, "payload": payload or {}})

    add("daily_low_freq", 0, "calendar", "text", "meeting", "09:30 项目周会开始", 2, {"synthetic": True})
    add("daily_low_freq", 900, "mail", "text", "email", "脱敏合成：供应商发送发票待核对", 2, {"synthetic": True})
    add("daily_low_freq", 1800, "pa_device", "system", "resource", "CPU 负载 24%，内存 58%", 1, {"cpu_percent": 24, "memory_percent": 58, "synthetic": True})
    add("daily_low_freq", 2700, "glasses", "audio", "voice_note", "语音模拟流：记得下午确认会议材料", 2, {"duration_ms": 1800, "synthetic": True})

    for index in range(8):
        add("message_storm", 3000 + index * 0.2, "group_chat", "text", "message",
            f"脱敏合成群聊消息 {index + 1:02d}：项目 Alpha 进度讨论片段", 2,
            {"room": "synthetic-room", "sequence": index + 1, "synthetic": True})

    for index in range(8):
        add("duplicate_notifications", 3100 + index, "mail", "text", "notification",
            "脱敏合成：测试环境构建完成", 1, {"synthetic": True, "repeat": index + 1})
    add("urgent_insert", 3100.5, "calendar", "text", "urgent_change",
        "紧急：客户会议取消，请立即通知参会人", 3, {"synthetic": True, "injected_after_storm_start": True})

    add("hardware_camera", 3200, "camera", "image", "frame_summary", "模拟摄像头帧摘要：门口包裹已放置", 1,
        {"frame_id": "synthetic-frame-001", "width": 640, "height": 360, "synthetic": True})
    add("hardware_video", 3201, "smart_glasses", "video", "clip_summary", "模拟眼镜视频片段：进入会议室", 1,
        {"clip_id": "synthetic-clip-001", "duration_ms": 2400, "synthetic": True})
    return signals


async def run(live_model: bool) -> dict[str, Any]:
    signals = sorted(build_replay(), key=lambda signal: signal["occurred_at"])
    previous_use_llm = os.environ.get("HARNESS_USE_LLM")
    if live_model:
        if not os.getenv("DEEPSEEK_API_KEY"):
            raise RuntimeError("--live-model 需要先配置 DEEPSEEK_API_KEY")
        with harness._connect() as conn:
            used = harness._daily_calls(conn)
        remaining = max(0, harness.DAILY_CALL_BUDGET - used)
        if len(signals) > remaining:
            raise RuntimeError(f"回放需要 {len(signals)} 次模型调用，但今日预算只剩 {remaining} 次；未启动，防止预算超额")
        os.environ["HARNESS_USE_LLM"] = "1"

    results = []
    total_tokens = 0
    total_calls = 0
    started = time.perf_counter()
    for index, signal in enumerate(signals, 1):
        event = {"source": signal["source"], "priority": signal["priority"],
                 "content": f"[{signal['modality']}/{signal['event_type']}] {signal['content']}"}
        call_started = time.perf_counter()
        _, calls, mode = await harness._summarize([event])
        elapsed_ms = (time.perf_counter() - call_started) * 1000
        total_calls += calls
        if mode.startswith("llm:"):
            try:
                total_tokens += int(mode.split(":", 1)[1].split()[0])
            except (ValueError, IndexError):
                pass
        results.append({"index": index, "scenario": signal["scenario"], "source": signal["source"],
                        "modality": signal["modality"], "priority": signal["priority"],
                        "call_mode": mode, "model_calls": calls, "latency_ms": round(elapsed_ms, 2)})

    if previous_use_llm is None:
        os.environ.pop("HARNESS_USE_LLM", None)
    else:
        os.environ["HARNESS_USE_LLM"] = previous_use_llm
    elapsed = time.perf_counter() - started
    scenarios: dict[str, dict[str, int]] = {}
    for result in results:
        item = scenarios.setdefault(result["scenario"], {"signals": 0, "model_calls": 0})
        item["signals"] += 1
        item["model_calls"] += result["model_calls"]
    return {"benchmark": "personal-agent-multimodal-replay-v1", "synthetic_only": True,
            "baseline": "one sequential model request per arriving signal; no deduplication or batching",
            "live_model": live_model, "signal_count": len(signals), "processor_invocations": len(signals),
            "model_calls": total_calls, "expected_live_calls": len(signals), "total_tokens": total_tokens,
            "elapsed_seconds": round(elapsed, 3), "signals_per_second": round(len(signals) / elapsed, 3) if elapsed else 0,
            "baseline_limitations": "This establishes the per-signal call-count baseline; synthetic payloads are summaries/telemetry, not raw waveform or image tensors.",
            "scenarios": scenarios, "results": results}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live-model", action="store_true", help="call the configured model once for every synthetic signal; checks remaining daily budget first")
    parser.add_argument("--output", type=Path, help="write the JSON report to this path instead of stdout")
    args = parser.parse_args()
    try:
        report = asyncio.run(run(args.live_model))
    except Exception as exc:
        print(f"回放失败：{type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(text + "\n", encoding="utf-8")
        print(f"报告已写入 {args.output}")
    else:
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
