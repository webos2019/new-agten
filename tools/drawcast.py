"""Drawcast 白板视频生成工具

参考 https://github.com/gaojude/drawcast 的脚本化白板动画方案:
  用户主题 -> LLM 生成 drawcast JSON 脚本 -> check 布局 ->
  narration export -> edge-tts 逐句合成 -> render MP4

依赖:
- Node.js 22.12+ 与 npx（drawcast 通过 npx 运行，无需安装）
- Chrome / Chromium / Edge（render 渲染浏览器）
- edge-tts（项目已有，用于旁白合成）
"""

import asyncio
import json
import os
import shutil
import subprocess
import time
import uuid
from typing import Any

from tool_registry import tool_registry, ChatToolDefinition

# ─── 路径配置 ─────────────────────────────────────────

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUTPUTS_DIR = os.path.join(BASE_DIR, "outputs", "drawcast")

# 默认 edge-tts 语音
DEFAULT_VOICE = "zh-CN-XiaoxiaoNeural"

# ─── LLM 脚本生成提示词 ───────────────────────────────

SCRIPT_SYSTEM_PROMPT = """你是白板动画脚本编剧。你要把用户给定的主题写成一份 drawcast 脚本，
让 AI 白板工具边朗读边画出解释视频。严格遵守以下格式:

顶层: {"drawcast": 1, "steps": [...]}
每个 step: {"say": "1-3句旁白", "do": [动作列表], "pause": 秒(可选)}
动作: {"at": "say中的短语", "add": {...}} / {"at": "...", "send": "轨迹id"} /
      {"at": "...", "point": "元素id"} / {"at": "...", "camera": {...}} / {"at": "...", "pulse": ["id"]}

元素格式:
- rectangle/ellipse/diamond: {"id": "a", "type": "rectangle", "x": 170, "y": 255, "width": 220, "height": 100, "label": "标签", "color": "blue"}
- arrow: {"id": "link", "type": "arrow", "from": "a", "to": "b"}
- line (折线/轨迹): {"id": "traj", "type": "line", "points": [[x1,y1],[x2,y2],...], "color": "gray"}
- text: {"id": "t1", "type": "text", "x": 640, "y": 100, "text": "标题", "fontSize": 28}
- math (LaTeX): {"id": "f1", "type": "math", "x": 640, "y": 200, "tex": "\\\\\\\\frac{1}{2}"}

动画动作 (do 列表里与 add 并用):
- send: 发光圆点沿 line/arrow 轨迹飞行, {"at": "短语", "send": "traj"} — 适合演示弹道飞行、流向、传递
- point: 激光指针圈选元素, {"at": "短语", "point": "元素id"}
- camera: 镜头推拉, {"at": "短语", "camera": {"fit": ["id1","id2"]}} 或 {"reset": true}
- pulse: 元素短暂膨胀, {"at": "短语", "pulse": ["id"]}

规则:
1. 画布 1280x720，绘图区 y 低于 620（底部 14% 是字幕区）
2. "at" 短语必须出现在对应 step 的 say 中且按朗读顺序出现
3. 每个 add 的元素 id 全局唯一
4. say 每步 1-3 句，总步数 8-14 步，适合约 1 分钟视频
5. 元素之间留出间距避免重叠，x 在 60-1220 之间，y 在 60-560 之间
6. 演示飞行/流动/传递类主题时, 用 line 画轨迹 + send 让光点沿轨迹飞行
7. color 只能用 red/orange/yellow/green/teal/blue/violet/pink/gray/black 十个名字, 不要发明新颜色
8. 构图美感: 每步只讲一件事, 画面突出一个主焦点, 大字标题 + 少量说明, 元素之间留足呼吸空间;
   同一画面颜色不超过 3 种, 靠字号和颜色对比建立层次, 不要把画布塞满
9. camera 动作必须写成 {"x": 数字, "y": 数字, "width": 正数} 或 {"fit": ["id"]}, 不要用 reset
10. 只输出 JSON 本身，不要任何解释文字"""

SCRIPT_USER_TEMPLATE = "主题: {topic}\n语言: {language}\n请输出 drawcast JSON 脚本。"


# ─── 工具函数 ─────────────────────────────────────────


def _run_npx(args: list[str], cwd: str, timeout: int = 300) -> tuple[int, str, str]:
    """同步运行 npx drawcast 命令（在线程池中执行避免阻塞事件循环）"""
    npx_exe = shutil.which("npx")
    if npx_exe is None:
        raise FileNotFoundError("npx 不在 PATH 中，请先安装 Node.js")
    cmd = [npx_exe, "--yes", "--prefer-online", "drawcast@latest", *args]
    proc = subprocess.run(
        cmd,
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    return proc.returncode, proc.stdout, proc.stderr


async def _run_npx_async(args: list[str], cwd: str, timeout: int = 300) -> tuple[int, str, str]:
    """异步运行 npx drawcast 命令"""
    loop = asyncio.get_running_loop()

    def _sync():
        return _run_npx(args, cwd, timeout)

    try:
        return await asyncio.wait_for(loop.run_in_executor(None, _sync), timeout=timeout + 30)
    except asyncio.TimeoutError:
        return 124, "", "命令超时"


async def _repair_script(
    script_path: str, error_msg: str, topic: str, language: str, style: str
) -> dict[str, Any] | None:
    """把 drawcast check/snapshot 的校验错误喂回 LLM，修复脚本后写回磁盘"""

    with open(script_path, "r", encoding="utf-8") as f:
        old_script = json.load(f)

    messages = [
        {"role": "system", "content": SCRIPT_SYSTEM_PROMPT},
        {
            "role": "user",
            "content": (
                SCRIPT_USER_TEMPLATE.format(topic=topic, language=language)
                + (f"\n视觉风格要求: {style}" if style else "")
                + (
                    "\n\n你上一版脚本被 drawcast 校验拒绝, 错误如下:\n"
                    f"{error_msg}\n\n"
                    "请在上一版 JSON 基础上最小修改修复这些错误 (保持整体结构不变), "
                    "只输出修复后的完整 JSON。"
                ),
            ),
        },
        {"role": "assistant", "content": json.dumps(old_script, ensure_ascii=False)},
    ]
    try:
        content = await _llm_text(messages, temperature=0.2)
    except Exception:
        return None
    if content.startswith("```"):
        content = content.split("\n", 1)[1] if "\n" in content else content[3:]
        if content.endswith("```"):
            content = content[: -3]
        content = content.strip()
    try:
        new_script = json.loads(content)
    except json.JSONDecodeError:
        return None
    if not (
        isinstance(new_script, dict)
        and new_script.get("drawcast") == 1
        and isinstance(new_script.get("steps"), list)
        and new_script["steps"]
    ):
        return None
    with open(script_path, "w", encoding="utf-8") as f:
        json.dump(new_script, f, ensure_ascii=False, indent=2)
    return new_script


async def _snapshot_sheet(script_path: str, work_dir: str, repair_ctx: dict[str, Any] | None = None) -> dict[str, Any]:
    """跑 snapshot --sheet 生成布局预览图，返回 sheet.png 相对路径与布局警告"""
    sheet_name = "sheet.png"
    code, out, err = await _run_npx_async(
        ["snapshot", "--sheet", script_path, "-o", sheet_name], work_dir, timeout=180
    )
    sheet_path = os.path.join(work_dir, sheet_name)
    if code != 0 or not os.path.isfile(sheet_path):
        warnings = ((err or out) or "").strip()
        # 校验类错误 (error 开头) 喂回 LLM 自动修复, 最多修两轮
        if not (repair_ctx and warnings.lower().startswith("error")):
            return {"error": f"snapshot 预览图生成失败: {warnings[:300]}"}
        for _ in range(2):
            fixed = await _repair_script(
                script_path, warnings, repair_ctx["topic"], repair_ctx["language"], repair_ctx.get("style", "")
            )
            if fixed is None:
                break
            code, out, err = await _run_npx_async(
                ["snapshot", "--sheet", script_path, "-o", sheet_name], work_dir, timeout=180
            )
            if code == 0 and os.path.isfile(sheet_path):
                warnings = ""
                break
            warnings = ((err or out) or "").strip()
        if warnings:
            return {"error": f"snapshot 预览图生成失败: {warnings[:300]}"}
    # check/snapshot 的布局警告一并带回，供前端展示
    check_code, check_out, check_err = await _run_npx_async(["check", script_path], work_dir, timeout=120)
    layout_warnings = "\n".join(
        line for line in (check_err or check_out or "").splitlines()
        if ("警告" in line or "warn" in line.lower() or "error" in line.lower())
    ).strip()
    return {"preview": f"/api/drawcast/{os.path.basename(work_dir)}/{sheet_name}", "warnings": layout_warnings}


def _check_node() -> str | None:
    """检查 Node.js / npx 是否可用，返回错误信息或 None"""
    if shutil.which("npx") is None:
        return "未找到 npx，请先安装 Node.js 22.12 或更高版本"
    try:
        proc = subprocess.run(
            ["node", "--version"], capture_output=True, text=True, timeout=15,
            encoding="utf-8", errors="replace",
        )
        version = proc.stdout.strip().lstrip("v")
        major = int(version.split(".")[0]) if version else 0
        if major < 22:
            return f"Node.js 版本过低 ({version})，drawcast 需要 22.12 或更高版本"
    except Exception:
        return "无法检测 Node.js 版本，请确认 node 已安装"
    return None


def _check_browser() -> str | None:
    """检查可用浏览器（render 需要），返回错误信息或 None"""
    for env_var in ("DRAWCAST_BROWSER",):
        path = os.environ.get(env_var)
        if path and os.path.isfile(path):
            return None
    for name in ("chrome", "chromium", "msedge"):
        if shutil.which(name):
            return None
    # Windows 常见安装路径
    win_paths = [
        os.path.expandvars(r"%ProgramFiles%\Google\Chrome\Application\chrome.exe"),
        os.path.expandvars(r"%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe"),
        os.path.expandvars(r"%LocalAppData%\Google\Chrome\Application\chrome.exe"),
        os.path.expandvars(r"%ProgramFiles%\Microsoft\Edge\Application\msedge.exe"),
        os.path.expandvars(r"%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe"),
    ]
    for p in win_paths:
        if os.path.isfile(p):
            return None
    return "未找到 Chrome/Chromium/Edge，render 需要浏览器渲染（可设置 DRAWCAST_BROWSER 环境变量）"


# 电信 MaaS 的 Xing 系列是推理模型: 思维链本身要消耗数千到上万 token,
# max_tokens 给小了正文会返回空 (finish_reason=length), 所以按梯度放大重试
SCRIPT_TOKEN_BUDGETS = (32768, 49152, 65536)


async def _llm_text(messages: list[dict[str, Any]], temperature: float = 0.3) -> str:
    """调用 LLM 并保证拿到非空正文；推理模型需要足够大的 token 预算"""
    from deepseek import chat_completion

    last_finish = ""
    for budget in SCRIPT_TOKEN_BUDGETS:
        response = await chat_completion(messages, temperature=temperature, max_tokens=budget)
        choice = response.choices[0]
        content = (choice.message.content or "").strip()
        last_finish = choice.finish_reason or ""
        if content:
            return content
        if last_finish != "length":
            break  # 不是预算问题，重试也没用
    raise RuntimeError(f"模型返回空内容 (finish_reason={last_finish})")


async def _generate_script(topic: str, language: str, style: str = "") -> dict[str, Any]:
    """调用 LLM 生成 drawcast JSON 脚本，格式不对时自动追问修复一次"""
    base_prompt = SCRIPT_USER_TEMPLATE.format(topic=topic, language=language)
    if style:
        base_prompt += f"\n视觉风格要求: {style}"
    feedback = ""

    for attempt in range(2):
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": SCRIPT_SYSTEM_PROMPT},
            {"role": "user", "content": base_prompt},
        ]
        if feedback:
            messages.append({"role": "user", "content": feedback})
        try:
            content = await _llm_text(messages, temperature=0.3)
        except Exception as e:
            if attempt == 0:
                feedback = "上次请求没有返回正文，请直接输出完整 drawcast JSON，不要输出思考过程。"
                continue
            return {"error": f"LLM 脚本生成失败: {e}"}

        # 兼容 markdown 代码块包裹
        if content.startswith("```"):
            content = content.split("\n", 1)[1] if "\n" in content else content[3:]
            if content.endswith("```"):
                content = content[: -3]
            content = content.strip()

        try:
            script = json.loads(content)
        except json.JSONDecodeError as e:
            if attempt == 0:
                feedback = f"你上一次输出不是合法 JSON ({e})。请只输出合法 JSON。"
                continue
            return {"error": f"LLM 生成的脚本不是合法 JSON: {e}"}

        if (
            isinstance(script, dict)
            and script.get("drawcast") == 1
            and isinstance(script.get("steps"), list)
            and script["steps"]
            and all(isinstance(s, dict) and "say" in s and "do" in s for s in script["steps"])
        ):
            return script

        if attempt == 0:
            feedback = (
                "你上一次输出的 JSON 结构不对 (缺少 drawcast=1 或 steps 里的 say/do 字段)。"
                "请严格按系统提示词重新输出完整脚本，主题保持不变。"
            )
            continue
        return {"error": "LLM 生成的脚本缺少 drawcast/steps 结构或 say/do 字段"}


async def _synthesize_narration(
    request: dict[str, Any], work_dir: str, voice: str
) -> dict[str, Any]:
    """用 edge-tts 逐句合成旁白，返回 result.json 内容"""
    try:
        import edge_tts
    except ImportError:
        return {"error": "edge-tts 未安装，请运行 pip install edge-tts"}

    sentences_out = []
    for step in request.get("steps", []):
        for s in step.get("sentences", []):
            text = s.get("text", "").strip()
            if not text:
                continue
            audio_name = f"{s['id']}.mp3"
            audio_path = os.path.join(work_dir, audio_name)
            # 已合成过的句子直接复用（中断后续跑，也避开重复请求）
            if os.path.isfile(audio_path) and os.path.getsize(audio_path) > 1024:
                sentences_out.append({"id": s["id"], "audio": audio_name})
                continue
            last_err: Exception | None = None
            for attempt in range(4):
                try:
                    communicate = edge_tts.Communicate(text, voice)
                    await communicate.save(audio_path)
                    last_err = None
                    break
                except Exception as e:
                    last_err = e
                    await asyncio.sleep(2 * (attempt + 1))  # edge-tts 偶发 503，退避重试
            if last_err is not None:
                return {"error": f"句子 {s['id']} 语音合成失败: {last_err}"}
            sentences_out.append({"id": s["id"], "audio": audio_name})

    return {
        "version": request.get("version", 1),
        "fingerprint": request.get("fingerprint", ""),
        "sentences": sentences_out,
    }


# ─── 工具主入口 ───────────────────────────────────────


def _report_to(progress: Any):
    def _report(percent: int, message: str) -> None:
        if progress is not None:
            progress(percent, message)

    return _report


def _save_ckpt(save_checkpoint: Any, patch: dict[str, Any], message: str = "") -> None:
    if save_checkpoint is not None:
        save_checkpoint(patch, message)


def _load_cached_tts(result_path: str, work_dir: str) -> dict[str, Any] | None:
    """检查点续跑：result.json 与全部音频文件都在时复用，避免重复调用 edge-tts。"""
    if not os.path.isfile(result_path):
        return None
    try:
        with open(result_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return None
    sentences = data.get("sentences") if isinstance(data, dict) else None
    if not isinstance(sentences, list) or not sentences:
        return None
    for item in sentences:
        audio = item.get("audio") if isinstance(item, dict) else None
        if not audio or not os.path.isfile(os.path.join(work_dir, str(audio))):
            return None
    return data


async def _prepare(
    topic: str,
    language: str,
    style: str = "",
    *,
    run_id: str | None = None,
    checkpoint: dict[str, Any] | None = None,
    progress: Any = None,
    save_checkpoint: Any = None,
) -> dict[str, Any]:
    """阶段一: 生成脚本 → 写盘 → snapshot 布局预览 (不烧 TTS/渲染)

    检查点：脚本生成后记录 scriptPath，重试时若脚本文件仍有效则跳过 LLM 调用（省 Token）；
    布局预览后记录 preview。
    """
    node_err = _check_node()
    if node_err:
        return {"error": node_err}
    browser_err = _check_browser()
    if browser_err:
        return {"error": browser_err}

    checkpoint = checkpoint or {}
    _report = _report_to(progress)
    run_id = str(run_id or checkpoint.get("runId") or uuid.uuid4().hex[:8])
    work_dir = os.path.join(OUTPUTS_DIR, run_id)
    os.makedirs(work_dir, exist_ok=True)
    script_path = os.path.join(work_dir, "lesson.drawcast.json")
    _report(10, "生成讲解脚本")

    # 断点续跑：已有合法脚本则不再调用 LLM
    script: dict[str, Any] | None = None
    cached_script = str(checkpoint.get("scriptPath") or "")
    if checkpoint.get("runId") == run_id and cached_script and os.path.isfile(cached_script):
        try:
            with open(cached_script, "r", encoding="utf-8") as f:
                cached = json.load(f)
            if isinstance(cached, dict) and cached.get("drawcast") == 1 and cached.get("steps"):
                script = cached
                script_path = cached_script
        except Exception:
            script = None
    if script is None:
        script = await _generate_script(topic, language, style)
        if isinstance(script, dict) and script.get("error"):
            return script
        with open(script_path, "w", encoding="utf-8") as f:
            json.dump(script, f, ensure_ascii=False, indent=2)
    # 记录生成参数：渲染阶段（可能在独立 Worker 中）需要它来构造修复上下文
    with open(os.path.join(work_dir, "lesson.meta.json"), "w", encoding="utf-8") as f:
        json.dump({"topic": topic, "language": language, "style": style}, f, ensure_ascii=False, indent=2)
    _save_ckpt(
        save_checkpoint,
        {"step": "script", "runId": run_id, "scriptPath": script_path, "topic": topic, "language": language, "style": style},
        "脚本已生成",
    )
    _report(50, "脚本已生成")

    _report(65, "生成布局预览")
    sheet_file = os.path.join(work_dir, "sheet.png")
    if checkpoint.get("step") == "preview" and checkpoint.get("runId") == run_id and checkpoint.get("preview") and os.path.isfile(sheet_file):
        preview = {"preview": str(checkpoint["preview"]), "warnings": str(checkpoint.get("warnings", ""))}
    else:
        preview = await _snapshot_sheet(
            script_path, work_dir, {"topic": topic, "language": language, "style": style}
        )
        if preview.get("error"):
            return preview
        _save_ckpt(
            save_checkpoint,
            {"step": "preview", "runId": run_id, "preview": preview["preview"], "warnings": preview.get("warnings", "")},
            "布局预览已生成",
        )
    _report(90, "整理预览结果")

    return {
        "stage": "preview",
        "runId": run_id,
        "topic": topic,
        "language": language,
        "scriptPath": script_path,
        "preview": preview["preview"],
        "warnings": preview.get("warnings", ""),
        "steps": len(script.get("steps", [])),
    }


async def _render(
    run_id: str,
    work_dir: str,
    script_path: str,
    voice: str,
    repair_ctx: dict[str, Any] | None = None,
    progress: Any = None,
    checkpoint: dict[str, Any] | None = None,
    save_checkpoint: Any = None,
) -> dict[str, Any]:
    """阶段二: narration export → TTS 合成 → render MP4 (渲染失败按校验错误自动修复一次)

    progress: 可选回调 ``(percent, message)``，由独立 Worker 传入用于上报进度与检查取消。
    checkpoint / save_checkpoint: 断点续跑——每完成一步把中间产物路径写入 checkpoint_data，
    任务中断重试后跳过已完成的步骤（旁白导出 / TTS 合成 / 画面渲染），避免重复消耗。
    """
    start = time.time()
    checkpoint = checkpoint or {}
    _report = _report_to(progress)

    # 1. narration export
    _report(10, "导出旁白脚本")
    request_path = os.path.join(work_dir, "request.json")
    cached_request = str(checkpoint.get("requestPath") or "")
    if checkpoint.get("narration_done") and cached_request and os.path.isfile(cached_request):
        request_path = cached_request
    else:
        code, out, err = await _run_npx_async(
            ["narration", "export", script_path, "-o", request_path], work_dir, timeout=120
        )
        if code != 0:
            return {
                "error": f"narration export 失败: {(err or out).strip()[:300]}",
                "script": script_path,
            }
        _save_ckpt(save_checkpoint, {"step": "narration", "requestPath": request_path, "narration_done": True}, "旁白脚本已导出")

    with open(request_path, "r", encoding="utf-8") as f:
        request = json.load(f)

    # 2. TTS 合成（检查点：result.json + 全部音频文件都在则跳过）
    _report(25, "合成旁白语音")
    result_path = os.path.join(work_dir, "result.json")
    result: dict[str, Any] | None = _load_cached_tts(result_path, work_dir) if checkpoint.get("tts_done") else None
    if result is None:
        result = await _synthesize_narration(request, work_dir, voice)
        if result.get("error"):
            return result
        with open(result_path, "w", encoding="utf-8") as f:
            json.dump(result, f, ensure_ascii=False, indent=2)
        _save_ckpt(save_checkpoint, {"step": "tts", "resultPath": result_path, "tts_done": True}, "旁白音频已合成")

    # 3. render (失败时按校验错误自动修复脚本并重试一次)
    _report(55, "渲染白板视频")
    video_name = f"{run_id}.mp4"
    video_path = os.path.join(work_dir, video_name)

    async def _do_render() -> tuple[int, str, str]:
        # 帧率/分辨率可调: 浏览器内编码在长视频下容易 CDP 超时, 降一档更稳
        fps = os.environ.get("DRAWCAST_FPS", "24")
        width = os.environ.get("DRAWCAST_WIDTH", "1280")
        return await _run_npx_async(
            [
                "render", script_path, "--narration", result_path, "-o", video_name,
                "--fps", fps, "--width", width,
            ],
            work_dir,
            timeout=600,
        )

    if checkpoint.get("render_done") and os.path.isfile(video_path):
        code, out, err = 0, "", ""
    else:
        code, out, err = await _do_render()
        if (code != 0 or not os.path.isfile(video_path)) and repair_ctx:
            fix_msg = ((err or out) or "").strip()
            if fix_msg and ("warning" in fix_msg.lower() or "error" in fix_msg.lower()):
                fixed = await _repair_script(
                    script_path, fix_msg, repair_ctx["topic"], repair_ctx["language"], repair_ctx.get("style", "")
                )
                if fixed is not None:
                    # 脚本变了要重新导出 narration 与 TTS，并刷新对应检查点
                    request_path = os.path.join(work_dir, "request.json")
                    code2, out2, err2 = await _run_npx_async(
                        ["narration", "export", script_path, "-o", request_path], work_dir, timeout=120
                    )
                    if code2 == 0:
                        _save_ckpt(save_checkpoint, {"step": "narration", "requestPath": request_path, "narration_done": True}, "旁白脚本已重新导出")
                        with open(request_path, "r", encoding="utf-8") as f:
                            request = json.load(f)
                        result = await _synthesize_narration(request, work_dir, voice)
                        if not result.get("error"):
                            result_path = os.path.join(work_dir, "result.json")
                            with open(result_path, "w", encoding="utf-8") as f:
                                json.dump(result, f, ensure_ascii=False, indent=2)
                            _save_ckpt(save_checkpoint, {"step": "tts", "resultPath": result_path, "tts_done": True}, "旁白音频已重新合成")
                    code, out, err = await _do_render()
        if code != 0 or not os.path.isfile(video_path):
            return {
                "error": f"render 失败: {(err or out).strip()[:300]}",
                "script": script_path,
            }
        _save_ckpt(save_checkpoint, {"step": "render", "videoPath": video_path, "render_done": True}, "画面渲染完成")

    duration_s = round(time.time() - start, 1)
    try:
        with open(script_path, "r", encoding="utf-8") as f:
            step_count = len((json.load(f).get("steps") or []))
    except Exception:
        step_count = 0
    _report(90, "整理视频结果")
    return {
        "stage": "done",
        "video": f"/api/video/drawcast/{run_id}/{video_name}",
        "steps": step_count,
        "durationSeconds": duration_s,
        "scriptPath": script_path,
    }


def _load_lesson_meta(work_dir: str) -> dict[str, str]:
    """读取预览阶段保存的生成参数（旧目录可能没有，返回空字典）。"""
    try:
        with open(os.path.join(work_dir, "lesson.meta.json"), "r", encoding="utf-8") as f:
            data = json.load(f)
        return {k: str(data.get(k, "")) for k in ("topic", "language", "style")} if isinstance(data, dict) else {}
    except Exception:
        return {}


async def _run_task_via_worker(
    kind: str,
    title: str,
    payload: dict[str, Any],
    fallback: Any,
    timeout_env: str = "DRAWCAST_TASK_TIMEOUT",
    default_timeout: float = 900,
) -> dict[str, Any]:
    """把阶段任务交给持久化队列，由独立 Worker 进程执行并轮询结果。

    - API 进程重启/热重载不会中断执行（状态、进度、检查点都在 SQLite 里）；
    - 任务默认允许重试（DRAWCAST_TASK_MAX_ATTEMPTS，默认 3），重试时 Worker 从
      checkpoint_data 断点续跑，跳过已完成的脚本生成 / TTS / 渲染步骤；
    - 若没有存活 Worker（例如禁用了自动拉起且未手动启动 worker.py），退回进程内执行，
      保持原有可用性，只是不再具备跨重启能力。
    """
    import broker
    import task_queue

    max_attempts = int(os.getenv("DRAWCAST_TASK_MAX_ATTEMPTS", "3"))
    task_id = await broker.enqueue_task(kind, title, payload, max_attempts=max_attempts)

    # 给自动拉起的 Worker 一点上线时间；仍然没有存活 Worker 则本地兜底
    wait_worker = float(os.getenv("TASK_WORKER_WAIT_SECONDS", "5"))
    if not task_queue.live_workers():
        deadline_worker = time.time() + wait_worker
        while time.time() < deadline_worker and not task_queue.live_workers():
            await asyncio.sleep(0.2)
        if not task_queue.live_workers():
            if task_queue.cancel_if_pending(task_id):
                return await fallback()
            # 任务已被 Worker 领取，继续按队列结果等待

    timeout = float(os.getenv(timeout_env, str(default_timeout)))
    deadline = time.time() + timeout
    while time.time() < deadline:
        task = task_queue.get_task(task_id, include_events=False)
        if task is None:
            return {"error": "后台任务记录丢失", "taskId": task_id}
        status = task["status"]
        if status == task_queue.STATUS_COMPLETED:
            result = task.get("result")
            return result if isinstance(result, dict) else {"stage": "done", "taskId": task_id, "raw": result}
        if status == task_queue.STATUS_CANCELLED:
            return {"error": "视频生成任务已取消", "taskId": task_id}
        if status == task_queue.STATUS_FAILED:
            return {"error": task.get("error") or "视频生成失败", "taskId": task_id}
        await asyncio.sleep(0.5)
    task_queue.cancel(task_id)
    return {"error": f"等待视频生成超时（任务仍在后台执行，taskId={task_id}）", "taskId": task_id}


async def execute(args: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
    """两阶段执行:
    - 首次调用 (无 scriptPath): 生成脚本 + snapshot 布局预览, 等人确认（drawcast:prepare）
    - 带 scriptPath 再次调用: narration → TTS → render 出 MP4（drawcast:render）
    两个阶段都交给独立 Worker 执行，支持检查点续跑与协作式取消。
    """
    script_path = str(args.get("scriptPath", "")).strip()
    if script_path and os.path.isfile(script_path):
        # 阶段二: 渲染 (runId 沿用预览阶段的工作目录名, 保证 URL 与目录一致)
        work_dir = os.path.dirname(os.path.abspath(script_path))
        run_id = os.path.basename(work_dir)
        voice = str(args.get("voice", DEFAULT_VOICE)).strip() or DEFAULT_VOICE
        meta = _load_lesson_meta(work_dir)
        repair_ctx = {
            "topic": str(args.get("topic") or meta.get("topic") or "").strip(),
            "language": str(args.get("language") or meta.get("language") or "zh-CN").strip(),
            "style": str(args.get("style") or meta.get("style") or "").strip(),
        }
        payload = {"runId": run_id, "scriptPath": script_path, "voice": voice, **repair_ctx}
        return await _run_task_via_worker(
            "drawcast:render",
            f"生成白板视频: {run_id}",
            payload,
            fallback=lambda: _render(run_id, work_dir, script_path, voice, repair_ctx),
        )

    # 阶段一: 预览
    topic = str(args.get("topic", "")).strip()
    language = str(args.get("language", "zh-CN")).strip()
    style = str(args.get("style", "")).strip()
    if not topic:
        return {"error": "topic 不能为空"}
    run_id = uuid.uuid4().hex[:8]
    payload = {"runId": run_id, "topic": topic, "language": language, "style": style}
    return await _run_task_via_worker(
        "drawcast:prepare",
        f"生成白板视频脚本: {topic[:40]}",
        payload,
        fallback=lambda: _prepare(topic, language, style, run_id=run_id),
    )


def register():
    tool_registry.register(ChatToolDefinition(
        name="drawcast",
        description=(
            "生成带旁白的白板讲解视频（MP4），分两阶段: "
            "首次调用只生成脚本并返回布局预览图（preview），不烧 TTS/渲染; "
            "用户确认布局后，带上返回的 scriptPath 再次调用才真正渲染。"
            "当用户想要以动画/画板/视频形式讲解某个概念、算法或流程时使用。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "topic": {
                    "type": "string",
                    "description": "要讲解的主题，如 'DNS 的工作原理'、'二分查找'（首次调用必填）",
                },
                "language": {
                    "type": "string",
                    "description": "旁白语言，默认 zh-CN（中文）",
                },
                "style": {
                    "type": "string",
                    "description": (
                        "视觉风格要求, 如 '科技深蓝风: 深色画布背景 #0b1e33, 青色发光轨迹, 冷色调' "
                        "或 '手绘笔记风: 米黄纸张底色 #fdf6e3, 暖色手绘元素'"
                    ),
                },
                "voice": {
                    "type": "string",
                    "description": (
                        "edge-tts 语音名，如 zh-CN-XiaoxiaoNeural；"
                        "英文可用 en-US-AriaNeural"
                    ),
                },
                "scriptPath": {
                    "type": "string",
                    "description": (
                        "首次调用返回的脚本路径。用户确认布局后再次调用时必传, "
                        "跳过脚本生成直接进入渲染阶段"
                    ),
                },
            },
            "required": ["topic"],
        },
        execute=execute,
        format_input=lambda args: f"生成白板视频: {args.get('topic', '')}",
        format_output=lambda r: json.dumps(r, ensure_ascii=False, default=str),
        planning_category="media",
        decision_weight=0.9,
        result_is_authoritative=True,
        keywords=["画板", "白板", "视频", "动画", "讲解", "drawcast", "动画演示", "做视频"],
    ))
