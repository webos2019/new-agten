"""RDM active configuration store with mtime reload and atomic version history."""
from __future__ import annotations

import json
import os
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

ROOT = Path(__file__).resolve().parent
DEFAULTS: dict[str, Any] = {
    "version": 1,
    "threshold": 0.72,
    "confidence_margin": 0.08,
    "semantic": {
        "agree_min": 0.50,
        "agree_margin": 0.10,
        "agree_bonus": 0.40,
        "only_min": 0.65,
        "only_margin": 0.15,
        "override_max_rule": 0.72,
    },
    "weights": {},
    "enabled_keywords": {},
    "enabled_patterns": {},
    "added_patterns": {},
}
_CACHE: dict[str, Any] = {"key": None, "value": None}


def data_dir() -> Path:
    raw = os.getenv("RDM_DATA_DIR", "").strip()
    return Path(raw) if raw else ROOT / "data" / "rdm"


def active_path() -> Path:
    raw = os.getenv("RDM_ACTIVE_CONFIG", "").strip()
    return Path(raw) if raw else data_dir() / "active_rules.json"


def versions_dir() -> Path:
    return data_dir() / "versions"


def audit_path() -> Path:
    return data_dir() / "audit.jsonl"


def _normalize(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError("RDM 配置根节点必须是 JSON 对象")
    merged = {**DEFAULTS, **value}
    semantic = value.get("semantic", {})
    if not isinstance(semantic, dict):
        raise ValueError("semantic 必须是 JSON 对象")
    merged["semantic"] = {**DEFAULTS["semantic"], **semantic}
    for key in ("weights", "enabled_keywords", "enabled_patterns", "added_patterns"):
        if not isinstance(merged.get(key), dict):
            raise ValueError(f"{key} 必须是 JSON 对象")
    threshold = float(merged["threshold"])
    margin = float(merged["confidence_margin"])
    if not 0 < threshold <= 1 or not 0 <= margin <= 1:
        raise ValueError("threshold/confidence_margin 超出合法范围")
    merged["threshold"] = threshold
    merged["confidence_margin"] = margin
    for key, val in merged["weights"].items():
        weight = float(val)
        if not 0.1 <= weight <= 3.0:
            raise ValueError(f"规则权重超出范围：{key}")
        merged["weights"][key] = weight
    for key, patterns in merged["enabled_patterns"].items():
        if not isinstance(patterns, dict) or not all(isinstance(p, str) and isinstance(enabled, bool) for p, enabled in patterns.items()):
            raise ValueError(f"正则开关格式无效：{key}")
    return merged


def config_key() -> tuple[str, int | None, int | None]:
    path = active_path()
    try:
        stat = path.stat()
        return str(path.resolve()), stat.st_mtime_ns, stat.st_size
    except OSError:
        return str(path.resolve()), None, None


def load_active() -> dict[str, Any]:
    path = active_path()
    try:
        stat = path.stat()
    except OSError:
        return json.loads(json.dumps(DEFAULTS))
    key = (str(path.resolve()), stat.st_mtime_ns, stat.st_size)
    if _CACHE["key"] == key and isinstance(_CACHE["value"], dict):
        return _CACHE["value"]
    try:
        value = _normalize(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        # Keep last known good configuration on partial/invalid writes.
        if isinstance(_CACHE["value"], dict):
            return _CACHE["value"]
        return json.loads(json.dumps(DEFAULTS))
    _CACHE.update(key=key, value=value)
    return value


@contextmanager
def _store_lock() -> Iterator[None]:
    lock_path = data_dir() / ".rdm-store.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as lock:
        if os.name == "nt":
            import msvcrt
            lock.seek(0, os.SEEK_END)
            if lock.tell() == 0:
                lock.write(b"0")
                lock.flush()
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            if os.name == "nt":
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def _save_active_locked(normalized: dict[str, Any], *, backup: bool) -> dict[str, Any]:
    path = active_path()
    previous = load_active()
    if backup and path.is_file():
        versions_dir().mkdir(parents=True, exist_ok=True)
        previous_version = int(previous.get("version", 1))
        version_file = versions_dir() / f"v{previous_version}.json"
        if not version_file.exists():
            _atomic_json(version_file, previous)
    _atomic_json(path, normalized)
    _CACHE.update(key=None, value=normalized)
    return normalized


def save_active(
    config: dict[str, Any],
    *,
    backup: bool = True,
    action: str = "PROMOTE",
    note: str = "",
    source_run: str = "",
) -> dict[str, Any]:
    normalized = _normalize(config)
    with _store_lock():
        previous = load_active()
        saved = _save_active_locked(normalized, backup=backup)
        _append_audit(action, str(saved.get("version", "?")), str(previous.get("version", "base")), note, source_run=source_run)
        return saved


def _append_audit(action: str, target_version: str, from_version: str, note: str = "", **details: Any) -> None:
    path = audit_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    entry = {
        "timestamp": __import__("datetime").datetime.now().astimezone().isoformat(timespec="seconds"),
        "action": action,
        "from": from_version,
        "to": target_version,
        "note": note,
        **details,
    }
    with path.open("a", encoding="utf-8", newline="\n") as stream:
        stream.write(json.dumps(entry, ensure_ascii=False, default=str) + "\n")
        stream.flush()
        os.fsync(stream.fileno())


def _atomic_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, path)
    finally:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass


def list_versions() -> list[dict[str, Any]]:
    rows = []
    if not versions_dir().is_dir():
        return rows
    for path in versions_dir().glob("v*.json"):
        try:
            data = _normalize(json.loads(path.read_text(encoding="utf-8")))
            rows.append({"version": int(data.get("version", path.stem[1:])), "path": str(path)})
        except (OSError, ValueError, json.JSONDecodeError, TypeError):
            continue
    return sorted(rows, key=lambda row: row["version"], reverse=True)


def rollback(version: int | None = None) -> dict[str, Any]:
    with _store_lock():
        choices = list_versions()
        current = load_active()
        current_version = str(current.get("version", "base"))
        if version is None:
            active_version = int(current.get("version", 1))
            choices = [item for item in choices if item["version"] < active_version]
        else:
            choices = [item for item in choices if item["version"] == version]
        if not choices:
            return {"rolledBack": False, "reason": "没有匹配的历史 RDM 配置"}
        selected = choices[0]
        config = json.loads(Path(selected["path"]).read_text(encoding="utf-8"))
        restored = {**config, "version": int(current.get("version", 1)) + 1, "rollbackFrom": selected["version"]}
        path = active_path()
        if path.is_file():
            versions_dir().mkdir(parents=True, exist_ok=True)
            current_file = versions_dir() / f"v{int(current.get('version', 1))}.json"
            if not current_file.exists():
                _atomic_json(current_file, current)
        _atomic_json(path, _normalize(restored))
        _CACHE.update(key=None, value=restored)
        _append_audit("ROLLBACK", str(restored["version"]), current_version, f"restore v{selected['version']}", rollback_from=selected["version"])
        return {"rolledBack": True, "version": restored["version"], "rollbackFrom": selected["version"]}


def reset_to_base(note: str = "") -> dict[str, Any]:
    with _store_lock():
        path = active_path()
        current = load_active()
        current_version = str(current.get("version", "base"))
        if path.exists():
            archive = versions_dir() / f"v{int(current.get('version', 1))}.json"
            versions_dir().mkdir(parents=True, exist_ok=True)
            if not archive.exists():
                _atomic_json(archive, current)
            path.unlink()
        _CACHE.update(key=None, value=None)
        _append_audit("ROLLBACK_TO_BASE", "base", current_version, note or "active overlay removed")
        return {"rolledBack": True, "version": "base"}
