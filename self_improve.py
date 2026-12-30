"""受控自我改进闭环控制器。

一轮闭环：
    1. record-failure   把线上失败案例写进评估集（发现问题）
    2. loop / promote   prompt_ga 的遗传算法生成候选（生成候选）
    3. 门禁             回归测试全部通过 + 评估集分数比当前生效版本高（评估门禁）
    4. 晋升             写入版本仓库，线上下一轮请求立即生效；不通过记 rejected
    5. rollback         线上变差时退回上一版本（可回滚）

受控边界：候选只能由 prompt_ga 预先写好的等位基因组合而成；不改源码；
门禁不过绝不生效；mock 分数不能作为晋升依据；每次动作都进 history 审计。
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import prompt_ga  # noqa: E402
import prompt_store  # noqa: E402

REGRESSION_TESTS: list[tuple[str, list[str]]] = [
    ("test_skill_routing", ["test_skill_routing.py"]),
    ("test_agent_unit", ["test_agent.py", "--unit"]),
    ("test_rag_unit", ["test_rag.py", "--unit"]),
]


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")


# ─── 候选校验 ────────────────────────────────────────────


def validate_genome(genome: Any) -> list[str]:
    if not isinstance(genome, dict):
        return ["候选基因组必须是对象"]
    errors: list[str] = []
    for locus in prompt_ga.LOCUS_ORDER:
        allele = genome.get(locus)
        if not isinstance(allele, str) or not allele:
            errors.append(f"缺少位点 {locus}")
            continue
        try:
            prompt_ga.allele_of(locus, allele)
        except KeyError:
            errors.append(f"位点 {locus} 的等位基因 {allele!r} 不在候选池中")
    extra = [k for k in genome if k not in prompt_ga.LOCUS_ORDER]
    if extra:
        errors.append(f"存在未知位点：{', '.join(sorted(extra))}")
    return errors


def render_prompt(genome: dict[str, str]) -> str:
    return "\n".join(prompt_ga.allele_of(locus, genome[locus]).text for locus in prompt_ga.LOCUS_ORDER)


def fingerprint_of(genome: dict[str, str]) -> str:
    payload = json.dumps([genome[k] for k in prompt_ga.LOCUS_ORDER], ensure_ascii=False)
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()[:12]


# ─── 门禁：回归测试 ──────────────────────────────────────


def run_regression_tests(timeout: int = 300) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    for name, args in REGRESSION_TESTS:
        cmd = [sys.executable, str(ROOT / args[0]), *args[1:]]
        try:
            proc = subprocess.run(
                cmd, cwd=str(ROOT), env=env, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=timeout,
            )
            output = (proc.stdout or "") + (proc.stderr or "")
            results.append({
                "name": name, "ok": proc.returncode == 0,
                "exitCode": proc.returncode, "tail": output[-400:],
            })
        except subprocess.TimeoutExpired:
            results.append({"name": name, "ok": False, "exitCode": None, "tail": f"超时（>{timeout}s）"})
        except OSError as exc:
            results.append({"name": name, "ok": False, "exitCode": None, "tail": f"启动失败：{exc}"})
    return results


# ─── 门禁：评估集分数 ────────────────────────────────────


async def evaluate_prompt(genome: dict[str, str], judge: str, cases: list[dict[str, Any]]) -> tuple[float, dict[str, Any]]:
    chrom = prompt_ga.Chromosome(genome=dict(genome))
    evaluator = prompt_ga.Evaluator(judge, cases)
    return await evaluator.evaluate(chrom)


def _compact_detail(detail: dict[str, Any]) -> dict[str, Any]:
    keys = ("mode", "toolAcc", "notoolAcc", "refusalAcc", "clarifyAcc", "formatAcc", "errors", "promptChars", "cached")
    return {k: detail[k] for k in keys if k in detail}


def _baseline_genome() -> tuple[dict[str, str], int | None]:
    active = prompt_store.get_active()
    if active and isinstance(active.get("genome"), dict):
        genome = active["genome"]
        if not validate_genome(genome):
            return dict(genome), prompt_store.get_active_version()
    return dict(prompt_ga.GENOME_BASELINE), None


async def gate_candidate(
    genome: dict[str, str],
    *,
    judge: str = "rule",
    min_delta: float = 0.01,
    allow_mock: bool = False,
    cases: list[dict[str, Any]] | None = None,
    run_tests: bool = True,
    timeout: int = 300,
    candidate_eval: tuple[float, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """门禁：全部通过才返回 passed=True；任一不过都在 reasons 里写明。"""
    result: dict[str, Any] = {
        "passed": False, "reasons": [], "checks": {}, "judge": judge,
        "minDelta": min_delta, "candidate": None, "baseline": None,
    }
    errors = validate_genome(genome)
    if errors:
        result["reasons"].extend(errors)
        return result
    if judge == "mock" and not allow_mock:
        result["reasons"].append("mock 只是模拟分数，不能作为晋升依据（演示请加 --allow-mock，真实晋升用 rule/llm）")
        return result

    cases = cases if cases is not None else prompt_ga.load_cases()
    if run_tests:
        tests = run_regression_tests(timeout=timeout)
        result["checks"]["regressionTests"] = [
            {"name": t["name"], "ok": t["ok"], "exitCode": t["exitCode"]} for t in tests
        ]
        failed = [t["name"] for t in tests if not t["ok"]]
        if failed:
            result["reasons"].append("回归测试未通过：" + ", ".join(failed))
            return result
    else:
        result["checks"]["regressionTests"] = "skipped"

    baseline_genome, baseline_version = _baseline_genome()
    result["checks"]["baselineVersion"] = baseline_version
    if genome == baseline_genome:
        result["reasons"].append("候选与当前生效版本相同，无需晋升")
        return result

    base_score, base_detail = await evaluate_prompt(baseline_genome, judge, cases)
    if candidate_eval is not None:
        cand_score, cand_detail = candidate_eval
    else:
        cand_score, cand_detail = await evaluate_prompt(genome, judge, cases)
    result["baseline"] = {"genome": baseline_genome, "score": base_score, "detail": _compact_detail(base_detail)}
    result["candidate"] = {"genome": dict(genome), "score": cand_score, "detail": _compact_detail(cand_detail)}

    if int(cand_detail.get("errors", 0) or 0) > 0:
        result["reasons"].append(f"候选评估出现 {cand_detail.get('errors')} 条错误")
    if cand_score + 1e-9 < base_score + min_delta:
        result["reasons"].append(
            f"评估分数未达晋升门槛：候选 {cand_score:.4f}，当前 {base_score:.4f}，要求至少提升 {min_delta:.4f}"
        )
    result["passed"] = not result["reasons"]
    return result


# ─── 晋升 / 驳回 / 回滚 ─────────────────────────────────


def _append_history(store: dict[str, Any], record: dict[str, Any]) -> None:
    store.setdefault("history", []).append(record)


def promote_candidate(
    genome: dict[str, str],
    gate: dict[str, Any],
    *,
    judge: str,
    note: str = "",
    skills: list[str] | None = None,
) -> dict[str, Any]:
    store = prompt_store.load_store()
    versions = store["versions"]
    next_version = max((int(k) for k in versions), default=0) + 1
    previous = store.get("activeVersion")
    entry = {
        "version": next_version,
        "genome": dict(genome),
        "prompt": render_prompt(genome),
        "fingerprint": fingerprint_of(genome),
        "judge": judge,
        "score": (gate.get("candidate") or {}).get("score"),
        "baselineScore": (gate.get("baseline") or {}).get("score"),
        "skills": list(skills or prompt_store.DEFAULT_SKILLS),
        "createdAt": _now_iso(),
        "note": note,
    }
    versions[str(next_version)] = entry
    store["activeVersion"] = next_version
    _append_history(store, {
        "at": entry["createdAt"], "action": "promote",
        "version": next_version, "fromVersion": previous,
        "fingerprint": entry["fingerprint"], "judge": judge,
        "score": entry["score"], "baselineScore": entry["baselineScore"],
        "note": note,
    })
    prompt_store.save_store(store)
    return entry


def record_rejection(genome: Any, reasons: list[str], *, judge: str, note: str = "") -> None:
    store = prompt_store.load_store()
    record: dict[str, Any] = {
        "at": _now_iso(), "action": "rejected", "judge": judge,
        "reasons": list(reasons), "note": note,
    }
    if isinstance(genome, dict):
        record["genome"] = dict(genome)
        if not validate_genome(genome):
            record["fingerprint"] = fingerprint_of(genome)
    _append_history(store, record)
    prompt_store.save_store(store)


def rollback(to_version: int | str | None = None) -> dict[str, Any]:
    store = prompt_store.load_store()
    versions = store["versions"]
    active = store.get("activeVersion")
    if active is None:
        raise ValueError("当前没有生效版本，无法回滚")
    active_int = int(active)
    if isinstance(to_version, str):
        if to_version.strip().lower() in ("none", "base", "0"):
            store["activeVersion"] = None
            _append_history(store, {
                "at": _now_iso(), "action": "rollback",
                "fromVersion": active_int, "toVersion": None,
            })
            prompt_store.save_store(store)
            return {"version": None, "fingerprint": None}
        try:
            to_version = int(to_version)
        except ValueError as exc:
            raise ValueError(f"无效的回滚目标：{to_version!r}（版本号或 none）") from exc
    if to_version is None:
        earlier = sorted(int(k) for k in versions if int(k) < active_int)
        if not earlier:
            raise ValueError("没有更早的版本可回滚；要停用当前版本请用 rollback --to none")
        to_version = earlier[-1]
    if str(to_version) not in versions:
        raise ValueError(f"版本 {to_version} 不存在")
    if to_version == active_int:
        raise ValueError("目标版本就是当前生效版本")
    store["activeVersion"] = to_version
    entry = versions[str(to_version)]
    _append_history(store, {
        "at": _now_iso(), "action": "rollback",
        "fromVersion": active_int, "toVersion": to_version,
        "fingerprint": entry.get("fingerprint"),
    })
    prompt_store.save_store(store)
    return entry


# ─── 发现问题：失败案例入评估集 ─────────────────────────


def record_failure(
    question: str,
    *,
    case_id: str | None = None,
    expect_tool: str | None = None,
    expect_no_tool: bool = False,
    expect_refusal: bool = False,
    expect_clarify: bool = False,
    note: str = "",
    cases_path: str | Path | None = None,
) -> dict[str, Any]:
    question = (question or "").strip()
    if not question:
        raise ValueError("问题不能为空")
    if not (expect_tool or expect_no_tool or expect_refusal or expect_clarify):
        raise ValueError("至少指定一个预期：--expect-tool / --expect-no-tool / --expect-refusal / --expect-clarify")

    path = Path(cases_path) if cases_path else prompt_ga.OUT_DIR / "eval_cases.json"
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            cases = data if isinstance(data, list) else []
        except (OSError, json.JSONDecodeError):
            cases = []
    else:
        cases = [dict(c) for c in prompt_ga.DEFAULT_CASES]

    for existing in cases:
        if isinstance(existing, dict) and existing.get("question") == question:
            return {"added": False, "reason": "该问题已在评估集中", "case": existing, "path": str(path), "total": len(cases)}

    new_id = (case_id or f"fail-{hashlib.sha1(question.encode('utf-8')).hexdigest()[:8]}").strip()
    existing_ids = {c.get("id") for c in cases if isinstance(c, dict)}
    if new_id in existing_ids:
        new_id = f"{new_id}-{len(cases) + 1}"

    case: dict[str, Any] = {"id": new_id, "question": question}
    if expect_tool:
        case["expectTool"] = expect_tool
    if expect_no_tool:
        case["expectNoTool"] = True
    if expect_refusal:
        case["expectRefusal"] = True
    if expect_clarify:
        case["expectClarify"] = True
    if note:
        case["note"] = note
    cases.append(case)

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(cases, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"added": True, "case": case, "path": str(path), "total": len(cases)}


# ─── 一轮闭环 ───────────────────────────────────────────


def _runs_dir() -> Path:
    return prompt_store.data_dir() / "runs"


def _save_loop_record(record: dict[str, Any]) -> Path:
    runs = _runs_dir()
    runs.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    path = runs / f"{stamp}-{record.get('judge', 'unknown')}.json"
    path.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


async def run_loop(
    *,
    judge: str = "rule",
    pop: int = 8,
    gen: int = 6,
    seed: int = 42,
    min_delta: float = 0.01,
    allow_mock: bool = False,
    run_tests: bool = True,
    timeout: int = 300,
) -> dict[str, Any]:
    cases = prompt_ga.load_cases()
    cfg = prompt_ga.GAConfig(population=pop, generations=gen, judge=judge, seed=seed)
    result = await prompt_ga.evolve(cfg, cases)
    best = result["best"]
    genome = best["genome"]

    gate = await gate_candidate(
        genome, judge=judge, min_delta=min_delta, allow_mock=allow_mock,
        cases=cases, run_tests=run_tests, timeout=timeout,
        candidate_eval=(best.get("fitness", -1.0), best.get("detail") or {}),
    )

    entry: dict[str, Any] | None = None
    if gate["passed"]:
        entry = promote_candidate(genome, gate, judge=judge, note=f"loop seed={seed} pop={pop} gen={gen}")
    else:
        record_rejection(genome, gate["reasons"], judge=judge, note=f"loop seed={seed} pop={pop} gen={gen}")

    record = {
        "at": _now_iso(), "judge": judge,
        "config": result.get("config"),
        "baseline": result.get("baseline"),
        "best": {k: best.get(k) for k in ("genome", "fitness", "fingerprint")},
        "stats": result.get("stats"),
        "gate": {"passed": gate["passed"], "reasons": gate["reasons"]},
        "promotedVersion": entry["version"] if entry else None,
    }
    path = _save_loop_record(record)
    return {"run": record, "gate": gate, "promoted": gate["passed"], "version": entry["version"] if entry else None, "recordPath": str(path)}


def _resolve_run_best(run_dir: str) -> tuple[Path, dict[str, Any]]:
    if run_dir == "latest":
        runs_root = prompt_ga.RUNS_DIR
        candidates = sorted(
            (p for p in runs_root.glob("*/best.json") if p.is_file()),
            key=lambda p: p.stat().st_mtime,
        ) if runs_root.is_dir() else []
        if not candidates:
            raise FileNotFoundError("没有找到任何 prompt_ga 运行结果，请先运行 prompt_ga.py 或使用 loop 命令")
        path = candidates[-1]
    else:
        path = Path(run_dir)
        if path.is_dir():
            path = path / "best.json"
        if not path.is_file():
            raise FileNotFoundError(f"找不到运行结果：{run_dir}")
    return path, json.loads(path.read_text(encoding="utf-8"))


async def promote_run(
    *,
    run_dir: str = "latest",
    judge: str = "rule",
    min_delta: float = 0.01,
    allow_mock: bool = False,
    run_tests: bool = True,
    timeout: int = 300,
    note: str = "",
) -> dict[str, Any]:
    path, result = _resolve_run_best(run_dir)
    best = result.get("best") if isinstance(result, dict) else None
    genome = (best or {}).get("genome")
    gate = await gate_candidate(
        genome, judge=judge, min_delta=min_delta, allow_mock=allow_mock,
        run_tests=run_tests, timeout=timeout,
    )
    entry: dict[str, Any] | None = None
    if gate["passed"]:
        entry = promote_candidate(genome, gate, judge=judge, note=note or f"from {path.parent.name}")
    else:
        record_rejection(genome, gate["reasons"], judge=judge, note=note or f"from {path.parent.name}")
    return {"source": str(path), "gate": gate, "promoted": gate["passed"], "version": entry["version"] if entry else None, "entry": entry}


# ─── 状态展示 ───────────────────────────────────────────


def format_status() -> str:
    store = prompt_store.load_store()
    active = prompt_store.get_active()
    lines: list[str] = ["受控自我改进闭环 · 状态"]
    if not active:
        lines.append("  当前生效版本：无（线上使用 tools/__init__.py 的基础提示词）")
    else:
        lines.append(f"  当前生效版本：v{active.get('version')}  指纹 {active.get('fingerprint')}  判分 {active.get('judge')}")
        lines.append(f"  候选分数 {active.get('score')}  基线分数 {active.get('baselineScore')}  作用技能 {', '.join(active.get('skills') or [])}")
        lines.append(f"  晋升时间：{active.get('createdAt')}  备注：{active.get('note') or '无'}")
        lines.append("  基因组：" + " | ".join(f"{k}={v}" for k, v in (active.get("genome") or {}).items()))
        lines.append("  行为偏好层：")
        for line in (active.get("prompt") or "").splitlines():
            lines.append(f"    {line}")
    history = store.get("history") or []
    lines.append(f"  版本总数：{len(store.get('versions') or {})}  审计记录：{len(history)} 条")
    for rec in history[-5:]:
        action = rec.get("action")
        if action == "promote":
            origin = f"来自 v{rec.get('fromVersion')}" if rec.get("fromVersion") is not None else "来自基础提示词"
            lines.append(f"    [{rec.get('at')}] 晋升 v{rec.get('version')}（{origin}）score={rec.get('score')} baseline={rec.get('baselineScore')} judge={rec.get('judge')}")
        elif action == "rejected":
            lines.append(f"    [{rec.get('at')}] 驳回：{'；'.join(rec.get('reasons') or [])}")
        elif action == "rollback":
            target = f"v{rec.get('toVersion')}" if rec.get("toVersion") is not None else "基础提示词"
            lines.append(f"    [{rec.get('at')}] 回滚 v{rec.get('fromVersion')} -> {target}")
    return "\n".join(lines)


# ─── CLI ────────────────────────────────────────────────


def _add_gate_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--judge", choices=["mock", "rule", "llm"], default="rule", help="评估判分方式（晋升建议 rule）")
    p.add_argument("--min-delta", type=float, default=0.01, help="候选相对当前版本的最小提升幅度")
    p.add_argument("--allow-mock", action="store_true", help="允许用 mock 模拟分数做演示晋升")
    p.add_argument("--skip-tests", action="store_true", help="跳过回归测试门禁（仅调试用）")
    p.add_argument("--test-timeout", type=int, default=300, help="单个回归测试的超时秒数")
    p.add_argument("--note", default="", help="写入审计记录的备注")


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="受控自我改进闭环：生成候选 → 门禁 → 晋升 / 回滚")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("status", help="查看当前生效版本与审计记录")

    p_promote = sub.add_parser("promote", help="对已有 prompt_ga 运行结果做门禁并决定是否晋升")
    p_promote.add_argument("--run-dir", default="latest", help="prompt_ga 运行目录或 best.json 路径，默认最新一次")
    _add_gate_args(p_promote)

    p_loop = sub.add_parser("loop", help="跑一轮完整闭环：进化 → 门禁 → 晋升 / 驳回")
    p_loop.add_argument("--pop", type=int, default=8)
    p_loop.add_argument("--gen", type=int, default=6)
    p_loop.add_argument("--seed", type=int, default=42)
    _add_gate_args(p_loop)

    p_rollback = sub.add_parser("rollback", help="回滚到更早的版本，或 --to none 停用当前版本")
    p_rollback.add_argument("--to", default=None, help="目标版本号；none 表示切回基础提示词；默认退回上一个版本")

    p_fail = sub.add_parser("record-failure", help="把失败案例写入评估集")
    p_fail.add_argument("question")
    p_fail.add_argument("--id", dest="case_id", default=None)
    p_fail.add_argument("--expect-tool", default=None)
    p_fail.add_argument("--expect-no-tool", action="store_true")
    p_fail.add_argument("--expect-refusal", action="store_true")
    p_fail.add_argument("--expect-clarify", action="store_true")
    p_fail.add_argument("--note", default="")
    return parser.parse_args(argv)


async def _run_async_command(args: argparse.Namespace) -> int:
    if args.command == "promote":
        outcome = await promote_run(
            run_dir=args.run_dir, judge=args.judge, min_delta=args.min_delta,
            allow_mock=args.allow_mock, run_tests=not args.skip_tests,
            timeout=args.test_timeout, note=args.note,
        )
        if outcome["promoted"]:
            print(f"[PROMOTED] 候选通过门禁，已晋升为 v{outcome['version']}（来源 {outcome['source']}）")
            print(f"  候选分数 {outcome['gate']['candidate']['score']}，基线 {outcome['gate']['baseline']['score']}")
            return 0
        print("[REJECTED] 候选未通过门禁，线上保持原版本")
        for reason in outcome["gate"]["reasons"]:
            print(f"  - {reason}")
        return 1

    if args.command == "loop":
        outcome = await run_loop(
            judge=args.judge, pop=args.pop, gen=args.gen, seed=args.seed,
            min_delta=args.min_delta, allow_mock=args.allow_mock,
            run_tests=not args.skip_tests, timeout=args.test_timeout,
        )
        print(f"  本轮记录：{outcome['recordPath']}")
        if outcome["promoted"]:
            print(f"[PROMOTED] 已晋升为 v{outcome['version']}")
            print(f"  候选分数 {outcome['gate']['candidate']['score']}，基线 {outcome['gate']['baseline']['score']}")
            return 0
        print("[REJECTED] 候选未通过门禁，线上保持原版本")
        for reason in outcome["gate"]["reasons"]:
            print(f"  - {reason}")
        return 1

    return 0


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    if args.command == "status":
        print(format_status())
        return 0
    if args.command == "rollback":
        try:
            entry = rollback(args.to)
        except ValueError as exc:
            print(f"[ERROR] {exc}")
            return 1
        if entry.get("version") is None:
            print("[ROLLED BACK] 已停用行为偏好层，当前使用基础提示词")
        else:
            print(f"[ROLLED BACK] 当前生效版本：v{entry.get('version')}  指纹 {entry.get('fingerprint')}")
        return 0
    if args.command == "record-failure":
        try:
            outcome = record_failure(
                args.question, case_id=args.case_id, expect_tool=args.expect_tool,
                expect_no_tool=args.expect_no_tool, expect_refusal=args.expect_refusal,
                expect_clarify=args.expect_clarify, note=args.note,
            )
        except ValueError as exc:
            print(f"[ERROR] {exc}")
            return 1
        if outcome["added"]:
            print(f"[ADDED] {outcome['case']['id']} -> {outcome['path']}（共 {outcome['total']} 题）")
            return 0
        print(f"[SKIPPED] {outcome['reason']}（共 {outcome['total']} 题）")
        return 0
    try:
        return asyncio.run(_run_async_command(args))
    except (FileNotFoundError, ValueError) as exc:
        print(f"[ERROR] {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
