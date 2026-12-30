"""提示词版本仓库 —— 受控自我改进闭环的运行时读取端。

线上技能提示词 = 基础提示词（tools/__init__.py 的 SkillMeta.system_prompt）
+ 已晋升的「行为偏好层」（存在时）。

活跃版本只能由 self_improve.py 在通过回归测试与评估门禁后写入，随时可回滚；
本模块只负责读取与拼接，不做任何写入决策。
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent

# 行为偏好层默认只作用于带工具的对话技能，不影响白板视频等专用技能
DEFAULT_SKILLS: tuple[str, ...] = ("utility-skill", "reader-skill")

_LAYER_HEADER = "\n\n## 行为偏好层（v{version}，自动优化，可回滚）\n"

_CACHE: dict[str, Any] = {"key": None, "active": None}


def data_dir() -> Path:
    raw = os.environ.get("SELF_IMPROVE_DIR", "").strip()
    return Path(raw) if raw else ROOT / "data" / "self_improve"


def store_path() -> Path:
    return data_dir() / "prompt_versions.json"


def _empty_store() -> dict[str, Any]:
    return {"activeVersion": None, "versions": {}, "history": []}


def load_store() -> dict[str, Any]:
    path = store_path()
    if not path.is_file():
        return _empty_store()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return _empty_store()
    if not isinstance(data, dict):
        return _empty_store()
    data.setdefault("activeVersion", None)
    if not isinstance(data.get("versions"), dict):
        data["versions"] = {}
    if not isinstance(data.get("history"), list):
        data["history"] = []
    return data


def save_store(store: dict[str, Any]) -> None:
    path = store_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(store, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _load_active() -> dict[str, Any] | None:
    """按文件 mtime 缓存活跃版本，独立进程晋升后无需重启即可生效。"""
    path = store_path()
    try:
        stat = path.stat()
    except OSError:
        _CACHE["key"] = None
        _CACHE["active"] = None
        return None
    key = (str(path), stat.st_mtime_ns, stat.st_size)
    if _CACHE["key"] != key:
        store = load_store()
        active: dict[str, Any] | None = None
        version = store.get("activeVersion")
        if version is not None:
            entry = store.get("versions", {}).get(str(version))
            if isinstance(entry, dict):
                active = entry
        _CACHE["key"] = key
        _CACHE["active"] = active
    return _CACHE["active"]


def get_active() -> dict[str, Any] | None:
    return _load_active()


def get_active_version() -> int | None:
    active = _load_active()
    if not active:
        return None
    try:
        return int(active.get("version"))
    except (TypeError, ValueError):
        return None


def get_active_prompt() -> str | None:
    active = _load_active()
    if not active:
        return None
    prompt = active.get("prompt")
    return prompt if isinstance(prompt, str) and prompt.strip() else None


def compose_system_prompt(skill_id: str, base_prompt: str) -> str:
    """基础提示词 + 活跃行为偏好层（技能不在作用范围或没有活跃版本时原样返回）。"""
    active = _load_active()
    if not active:
        return base_prompt
    skills = active.get("skills") or list(DEFAULT_SKILLS)
    if skill_id not in skills:
        return base_prompt
    layer = active.get("prompt")
    if not isinstance(layer, str) or not layer.strip():
        return base_prompt
    return base_prompt + _LAYER_HEADER.format(version=active.get("version", "?")) + layer.strip()
