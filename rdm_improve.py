"""Regression-gated RDM configuration promotion and rollback CLI."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any

import rdm_store

ROOT = Path(__file__).resolve().parent


def _run_checks(candidate: Path) -> list[str]:
    env = os.environ.copy()
    env["RDM_ACTIVE_CONFIG"] = str(candidate)
    # Keep the candidate isolated while retaining repository evaluation data.
    env["RDM_DATA_DIR"] = str(rdm_store.data_dir())
    # 回归会加载本地语义模型，固定 BLAS 线程数，避免门禁进程争抢内存。
    for name in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS"):
        env[name] = "1"
    failures: list[str] = []
    for script in ("rdm_regress.py", "test_rdm_semantic.py"):
        result = subprocess.run([sys.executable, str(ROOT / script)], cwd=ROOT, env=env, capture_output=True, text=True)
        if result.returncode:
            failures.append(f"{script} failed ({result.returncode})\n{result.stdout[-3000:]}\n{result.stderr[-3000:]}")
            break
    if not failures:
        try:
            import self_improve
            report = self_improve.run_regression_tests()
            failed = [item for item in report if not item.get("ok")]
            if failed:
                failures.append("existing regression suite failed: " + json.dumps(failed, ensure_ascii=False))
        except Exception as exc:
            failures.append(f"existing regression suite unavailable: {exc}")
    return failures


def _config_from_result(result: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
    # latest-best.json 使用标准覆盖层格式；旧版原始 GA 报告仍可直接晋升。
    if result.get("schema") == "rdm-overlay-candidate-v1":
        raw = result.get("ga_result")
        if isinstance(raw, dict) and raw.get("best"):
            source = raw
        else:
            source = result
        metrics = result.get("metrics") or {}
        saturation = source.get("saturation") or {}
        if "saturated" not in saturation and "saturated" in metrics:
            saturation = {"saturated": bool(metrics.get("saturated"))}
        best = source.get("best") or {}
        baseline = source.get("baseline") or {}
        genome = {
            "threshold": result.get("threshold", best.get("threshold")),
            "weights": result.get("weights") or {},
            "disabled": result.get("disabled_keywords") or {},
            "added": result.get("added_patterns") or {},
        }
        # 标准候选如果没有嵌入完整 GA 报告，使用 metrics 做门禁。
        best = {**best,
                "threshold": genome.get("threshold"),
                "genome": genome,
                "holdout": metrics.get("holdout_acc", best.get("holdout", 0)),
                "falsePositives": metrics.get("false_positives", best.get("falsePositives", 0))}
        baseline = {**baseline,
                    "holdout": metrics.get("baseline_holdout_acc", baseline.get("holdout", 0)),
                    "falsePositives": metrics.get("baseline_false_positives", baseline.get("falsePositives", 0))}
    else:
        source = result
        saturation = result.get("saturation") or {}
        best = result.get("best") or {}
        baseline = result.get("baseline") or {}
        genome = best.get("genome") or {}

    if saturation.get("saturated"):
        return None, "评估集饱和，拒绝晋升"
    if float(best.get("holdout", 0)) < float(baseline.get("holdout", 0)):
        return None, "holdout 准确率低于基线"
    if int(best.get("falsePositives", 0)) > int(baseline.get("falsePositives", 0)):
        return None, "误接管数量高于基线"

    config = rdm_store.load_active()
    config = {
        **config,
        "version": int(config.get("version", 1)) + 1,
        "threshold": best.get("threshold", config.get("threshold", 0.72)),
        "weights": {**config.get("weights", {}), **(genome.get("weights") or {})},
    }
    disabled = genome.get("disabled") or {}
    enabled_keywords: dict[str, dict[str, bool]] = {}
    rules: dict[str, Any] = {}
    try:
        import rdm_ga
        rules = {f"{node}/{rule.name}": rule for node, group in rdm_ga.BASE_RULES.items() for rule in group}
    except Exception as exc:
        return None, f"无法载入 RDM 基础规则：{exc}"
    for key, off in disabled.items():
        rule = rules.get(key)
        if rule is None:
            return None, f"候选配置引用未知规则：{key}"
        # disabled_keywords 只允许关闭基础关键词；旧版 genome.disabled 也按关键词处理。
        off_set = set(off or [])
        if not off_set.issubset(set(rule.keywords)):
            return None, f"候选配置试图关闭未知关键词：{key}"
        enabled_keywords[key] = {keyword: keyword not in off_set for keyword in rule.keywords}
    config["enabled_keywords"] = {**config.get("enabled_keywords", {}), **enabled_keywords}

    added_entries = []
    for key, patterns in (genome.get("added") or {}).items():
        for pattern in patterns or []:
            added_entries.append({"rule": key, "pattern": pattern})
    if not added_entries:
        added_entries = source.get("addedPatterns", [])
    for entry in added_entries:
        pattern, key = entry.get("pattern"), entry.get("rule")
        if entry.get("risk"):
            return None, f"新增正则有风险：{entry['risk']}"
        if key not in rules or not isinstance(pattern, str) or not pattern or len(pattern) > 240:
            return None, "新增正则或所属规则无效"
        try:
            import re
            re.compile(pattern)
        except re.error as exc:
            return None, f"新增正则无法编译：{exc}"
        # The live classifier must be able to apply a new pattern, so add it to
        # the rule's base pattern tuple under the matching process-local layer.
        config.setdefault("enabled_patterns", {}).setdefault(key, {})[pattern] = True
        config.setdefault("added_patterns", {}).setdefault(key, []).append(pattern)
    try:
        return rdm_store._normalize(config), ""
    except (TypeError, ValueError) as exc:
        return None, str(exc)


def promote_result(result: dict[str, Any]) -> dict[str, Any]:
    config, reason = _config_from_result(result)
    if config is None:
        return {"promoted": False, "reason": reason}
    active = rdm_store.active_path()
    active.parent.mkdir(parents=True, exist_ok=True)
    candidate = active.with_name(f".{active.name}.{uuid.uuid4().hex}.candidate")
    with rdm_store._store_lock():
        current = rdm_store.load_active()
        if config["version"] != int(current.get("version", 1)) + 1:
            return {"promoted": False, "reason": "配置版本已变化，请重新评估候选结果"}
        candidate.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            failures = _run_checks(candidate)
            if failures:
                return {"promoted": False, "reason": "候选配置未通过回归门禁，线上配置未改变", "details": failures[0]}
            current_version = str(current.get("version", "base"))
            saved = rdm_store._save_active_locked(config, backup=True)
            rdm_store._append_audit("PROMOTE", str(saved.get("version", "?")), current_version, "GA candidate passed regression gates")
            return {"promoted": True, "version": saved["version"], "active": str(active)}
        finally:
            candidate.unlink(missing_ok=True)


def run_ga(population: int, generations: int, seed: int, lock_threshold: bool, allow_patterns: bool) -> dict[str, Any]:
    import rdm_ga
    result = rdm_ga.run(population, generations, seed, lock_threshold=lock_threshold, allow_patterns=allow_patterns)
    genome = (result.get("best") or {}).get("genome") or {}
    rule_map = {f"{node}/{rule.name}": rule for node, rules in rdm_ga.BASE_RULES.items() for rule in rules}
    result["disabledKeywords"] = {
        key: sorted(set(values or []) & set(rule_map[key].keywords))
        for key, values in (genome.get("disabled") or {}).items() if key in rule_map and values
    }
    return result


def _redact_miss_text(text: str) -> str:
    value = text[:4000]
    value = re.sub(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", "[REDACTED_EMAIL]", value)
    value = re.sub(r"(?<!\d)(?:\+?\d[\d ()-]{7,}\d)(?!\d)", "[REDACTED_PHONE]", value)
    value = re.sub(r"(?<!\d)\d{7,}(?!\d)", "[REDACTED_NUMBER]", value)
    value = re.sub(r"(?i)\b(?:sk-[A-Za-z0-9_-]{8,}|Bearer\s+[A-Za-z0-9._-]{8,}|gh[pousr]_[A-Za-z0-9]{16,}|AKIA[0-9A-Z]{16})\b", "[REDACTED_SECRET]", value)
    value = re.sub(r"(?i)\b(api[_-]?key|token|secret|password|passwd)\s*[:=]\s*[^\s,;]+", r"\1=[REDACTED_SECRET]", value)
    return value.strip()


def _miss_training_samples(label: str, text: str) -> dict[str, str]:
    import rdm_semantic

    paths = {
        "calculator": {"needs_tool": "tool", "modality": "exact"},
        "unit_convert": {"needs_tool": "tool", "modality": "convert"},
        "get_weather": {"needs_tool": "tool", "modality": "realtime", "realtime": "get_weather"},
        "datetime": {"needs_tool": "tool", "modality": "realtime", "realtime": "datetime"},
        "get_location": {"needs_tool": "tool", "modality": "realtime", "realtime": "get_location"},
        "refuse": {"needs_tool": "no_tool", "response_mode": "unsafe"},
        "clarify": {"needs_tool": "no_tool", "response_mode": "vague"},
        "direct": {"needs_tool": "no_tool", "response_mode": "social"},
        "upgrade_llm": {"needs_tool": "other"},
    }
    node_labels = paths.get(label)
    if node_labels is None:
        valid = sorted({"upgrade_llm", *paths.keys()})
        raise ValueError(f"不支持的目标标签：{label}；可用标签：{', '.join(valid)}")
    invalid = {node: target for node, target in node_labels.items() if target not in rdm_semantic.NODES[node]}
    if invalid:
        raise ValueError(f"目标标签无法映射到语义节点：{invalid}")
    return node_labels


def _append_miss_records(path: Path, records: list[dict[str, Any]], key_fields: tuple[str, ...]) -> dict[str, int]:
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_suffix(path.suffix + ".lock")
    with lock_path.open("a+b") as lock:
        if os.name == "nt":
            import msvcrt
            lock.seek(0, os.SEEK_END)
            if lock.tell() == 0:
                lock.write(b"0"); lock.flush()
            lock.seek(0); msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        try:
            try:
                data = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None
            except (OSError, json.JSONDecodeError) as exc:
                raise ValueError(f"无法读取现有数据文件 {path}: {exc}") from exc
            added = 0
            if data is None:
                data = {} if path.name == "train.json" else []
            if path.name == "train.json":
                if not isinstance(data, dict):
                    raise ValueError(f"训练集格式无效：{path}")
                for node, labels in data.items():
                    if not isinstance(labels, dict):
                        raise ValueError(f"训练集节点格式无效：{node}")
                    for label, samples in labels.items():
                        if not isinstance(samples, list):
                            raise ValueError(f"训练集分组格式无效：{node}/{label}")
                        if any(not isinstance(item, (str, dict)) for item in samples):
                            raise ValueError(f"训练集样本格式无效：{node}/{label}")
                        if any(isinstance(item, dict) and not isinstance(item.get("text", ""), str) for item in samples):
                            raise ValueError(f"训练集样本文本格式无效：{node}/{label}")
                for record in records:
                    node, label, text = record["node"], record["label"], record["text"]
                    labels = data.setdefault(node, {})
                    samples = labels.setdefault(label, [])
                    if any((item.get("text", "") if isinstance(item, dict) else item).strip() == text for item in samples):
                        continue
                    samples.append({"text": text, "feedback_id": record["feedback_id"]})
                    added += 1
            else:
                if not isinstance(data, list) or any(not isinstance(item, dict) for item in data):
                    raise ValueError(f"GA 自定义评估集格式必须是对象数组：{path}")
                existing = {tuple(str(item.get(k, "")) for k in key_fields) for item in data}
                for record in records:
                    key = tuple(str(record.get(k, "")) for k in key_fields)
                    if key in existing:
                        continue
                    data.append(record)
                    existing.add(key)
                    added += 1
            temp = path.with_name(path.name + f".{uuid.uuid4().hex}.tmp")
            try:
                temp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                os.replace(temp, path)
            finally:
                temp.unlink(missing_ok=True)
            return {"added": added, "total": len(data) if isinstance(data, list) else sum(len(v) for labels in data.values() for v in labels.values() if isinstance(v, list))}
        finally:
            if os.name == "nt":
                lock.seek(0); msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def record_miss(text: str, label: str, split: str = "holdout", retrain: bool = False, auto_loop: bool = False, check: dict[str, Any] | None = None) -> dict[str, Any]:
    import rdm_semantic

    if split not in {"train", "holdout"}:
        raise ValueError("split 只能是 train 或 holdout")
    if auto_loop and split != "train":
        raise ValueError("--auto-loop 需要 --split train，否则新样本不会参与本轮 GA")
    cleaned = _redact_miss_text(text)
    if not cleaned:
        raise ValueError("脱敏后文本为空，拒绝写入")
    node_labels = _miss_training_samples(label, cleaned)
    feedback_id = hashlib.sha256(f"{label}\0{cleaned}".encode("utf-8")).hexdigest()[:24]
    ga_case = {"id": f"feedback-{feedback_id}", "text": cleaned, "expect": "__llm__" if label == "upgrade_llm" else label, "split": split, "source": "record-miss", "feedback_id": feedback_id}
    if label in {"calculator", "unit_convert", "get_weather"}:
        check_kinds = {"calculator": "calc", "unit_convert": "unit", "get_weather": "weather"}
        expected_keys = {"calculator": {"expr"}, "unit_convert": {"from", "to"}, "get_weather": {"city"}}
        if not isinstance(check, dict) or check.get("kind") != check_kinds[label] or not expected_keys[label].issubset(check):
            raise ValueError(f"{label} 必须提供 --check-json 且包含参数：{', '.join(sorted(expected_keys[label]))}")
        if label == "calculator" and (not isinstance(check["expr"], str) or not check["expr"].strip()):
            raise ValueError("calculator 的 check.expr 必须是非空算式字符串")
        if label == "unit_convert" and (not all(isinstance(check[k], str) and check[k] for k in ("from", "to"))):
            raise ValueError("unit_convert 的 from/to 必须是非空单位名")
        if label == "get_weather" and (not isinstance(check["city"], str) or not check["city"].strip()):
            raise ValueError("get_weather 的 check.city 必须是非空城市名")
        ga_case["check"] = check
    elif check:
        raise ValueError(f"{label} 不接受参数检查规格")
    semantic_records = [{"node": node, "label": target, "text": cleaned, "feedback_id": feedback_id} for node, target in node_labels.items()]
    semantic_counts = _append_miss_records(rdm_semantic._data_dir() / "train.json", semantic_records, ("node", "label", "text"))
    import rdm_ga
    ga_counts = _append_miss_records(rdm_ga.OUT_DIR / "custom_cases.json", [ga_case], ("text", "expect"))
    result: dict[str, Any] = {"feedbackId": feedback_id, "label": label, "split": split, "redactedText": cleaned, "semanticSamples": semantic_counts, "gaCases": ga_counts}
    if retrain or auto_loop:
        model = rdm_semantic.train_model()
        rdm_semantic.reset_cache()
        result["retrained"] = True
        result["modelPath"] = str(rdm_semantic.model_path())
        result["modelNodes"] = len(model.get("nodes", {}))
    if auto_loop:
        ga_result = run_ga(40, 25, 42, False, True)
        promotion = promote_result(ga_result)
        result["autoLoop"] = {"promotion": promotion, "saturation": ga_result.get("saturation"), "metrics": ga_result.get("metrics")}
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description="RDM 配置评估、门禁晋升与回滚")
    sub = parser.add_subparsers(dest="command", required=True)
    evaluate = sub.add_parser("evaluate", help="运行 GA 评估并输出候选 JSON")
    evaluate.add_argument("--pop", type=int, default=40)
    evaluate.add_argument("--gen", type=int, default=25)
    evaluate.add_argument("--seed", type=int, default=42)
    evaluate.add_argument("--lock-threshold", action="store_true")
    evaluate.add_argument("--no-add-patterns", action="store_true")
    evaluate.add_argument("--output", type=Path, help="候选结果 JSON 输出路径；省略时只写标准输出")
    evaluate.add_argument("--auto-promote", action="store_true", help="评估后立即运行回归门禁，门禁通过才晋升")
    record = sub.add_parser("record-miss", help="脱敏记录线上误判并回流到语义训练与 GA 评估集")
    record.add_argument("text", help="误判原始文本；写盘前会自动脱敏")
    record.add_argument("--label", required=True, choices=["calculator", "unit_convert", "get_weather", "datetime", "get_location", "refuse", "clarify", "direct", "upgrade_llm"])
    record.add_argument("--split", choices=["train", "holdout"], default="holdout", help="GA 分集，默认 holdout")
    record.add_argument("--check-json", help="工具题参数核验 JSON，如 '{\"kind\":\"calc\",\"expr\":\"45*12\"}'")
    record.add_argument("--retrain", action="store_true", help="追加样本后立即重训端侧语义模型")
    record.add_argument("--auto-loop", action="store_true", help="立即重训并执行 GA 进化和回归门禁晋升")
    promote = sub.add_parser("promote", help="对候选结果执行回归门禁并晋升")
    promote.add_argument("result", type=Path, nargs="?", default=ROOT / "data" / "rdm_ga" / "latest-best.json", help="rdm_ga 结果文件；默认 latest-best.json")
    rollback = sub.add_parser("rollback", help="回滚到历史版本或清空覆盖层")
    rollback.add_argument("version", nargs="?", help="历史版本号；填写 none 回到源码基线；省略则回滚上一版")
    sub.add_parser("status", help="查看活跃配置、历史版本与审计记录")
    args = parser.parse_args()

    if args.command == "status":
        audit = rdm_store.audit_path()
        recent = audit.read_text(encoding="utf-8").splitlines()[-10:] if audit.is_file() else []
        print(json.dumps({"active": rdm_store.load_active(), "versions": rdm_store.list_versions(), "recentAudit": [json.loads(line) for line in recent]}, ensure_ascii=False, indent=2))
        return 0
    if args.command == "rollback":
        if args.version == "none":
            result = rdm_store.reset_to_base("CLI rollback to base")
        else:
            version = int(args.version) if args.version is not None else None
            result = rdm_store.rollback(version)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get("rolledBack") else 1
    if args.command == "promote":
        result = json.loads(args.result.read_text(encoding="utf-8"))
        result = promote_result(result)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get("promoted") else 1
    if args.command == "record-miss":
        try:
            check = json.loads(args.check_json) if args.check_json else None
            result = record_miss(args.text, args.label, args.split, args.retrain, args.auto_loop, check)
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            print(json.dumps({"recorded": False, "error": str(exc)}, ensure_ascii=False, indent=2), file=sys.stderr)
            return 2
        print(json.dumps({"recorded": True, **result}, ensure_ascii=False, indent=2))
        return 0

    result = run_ga(args.pop, args.gen, args.seed, args.lock_threshold, not args.no_add_patterns)
    if args.output:
        output = args.output if args.output.is_absolute() else ROOT / args.output
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    if args.auto_promote:
        promotion = promote_result(result)
        result["promotion"] = promotion
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if promotion.get("promoted") else 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
