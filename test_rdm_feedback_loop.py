"""Offline regression checks for the RDM online-miss feedback loop."""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

import rdm_ga
import rdm_improve
import rdm_semantic


def main() -> int:
    passed = 0
    total = 0

    def expect(name: str, condition: bool) -> None:
        nonlocal passed, total
        total += 1
        ok = bool(condition)
        passed += int(ok)
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}")

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        semantic_dir = root / "semantic"
        ga_dir = root / "ga"
        ga_dir.mkdir()
        old_semantic = os.environ.get("RDM_SEMANTIC_DIR")
        old_ga_dir = rdm_ga.OUT_DIR
        os.environ["RDM_SEMANTIC_DIR"] = str(semantic_dir)
        rdm_ga.OUT_DIR = ga_dir
        try:
            sample = "帮我查 13800138000，联系 me@example.com，token=sk-abcdefghijklmnop"
            cleaned = rdm_improve._redact_miss_text(sample)
            expect("手机号、邮箱和密钥均脱敏", "13800138000" not in cleaned and "me@example.com" not in cleaned and "sk-abcdefghijklmnop" not in cleaned)

            result = rdm_improve.record_miss("深圳今天冷不冷", "get_weather", split="holdout", check={"kind": "weather", "city": "深圳"}, retrain=True)
            train = json.loads((semantic_dir / "train.json").read_text(encoding="utf-8"))
            ga_cases = json.loads((ga_dir / "custom_cases.json").read_text(encoding="utf-8"))
            expect("天气标签派生三层节点训练样本", all(node in train for node in ("needs_tool", "modality", "realtime")))
            expect("GA case 默认保留在 holdout", ga_cases[0]["split"] == "holdout")
            expect("retrain 在隔离目录写出语义模型", result.get("retrained") and (semantic_dir / "model.json").is_file())
            expect("反馈 ID 稳定可复现", result["feedbackId"] == rdm_improve.record_miss("深圳今天冷不冷", "get_weather", check={"kind": "weather", "city": "深圳"})["feedbackId"])
            expect("重复 GA 题不重复追加", len(json.loads((ga_dir / "custom_cases.json").read_text(encoding="utf-8"))) == 1)
            loaded = rdm_ga.load_cases()
            expect("GA 加载自定义 case", any(case["id"] == ga_cases[0]["id"] for case in loaded))
            expect("GA 风险审查使用自定义 case", any(case["text"] == ga_cases[0]["text"] for case in rdm_ga.load_cases()))

            refused = rdm_improve.record_miss("帮我计算 12345678 加 9", "upgrade_llm")
            stored = json.loads((semantic_dir / "train.json").read_text(encoding="utf-8"))
            expect("长数字被脱敏后写入", "12345678" not in refused["redactedText"])
            expect("升级标签映射到 root other", bool(stored["needs_tool"]["other"]))

            try:
                rdm_improve.record_miss("42 加 1", "calculator")
                check_required = False
            except ValueError:
                check_required = True
            expect("工具类缺参数规格时拒绝入库", check_required)
        finally:
            rdm_ga.OUT_DIR = old_ga_dir
            rdm_semantic.reset_cache()
            if old_semantic is None:
                os.environ.pop("RDM_SEMANTIC_DIR", None)
            else:
                os.environ["RDM_SEMANTIC_DIR"] = old_semantic

    print(f"结果: {passed}/{total} 通过")
    return 0 if passed == total else 1


if __name__ == "__main__":
    raise SystemExit(main())
