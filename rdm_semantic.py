"""RDM 系统 1 的端侧语义层 —— 零下载、零网络的轻量文本分类。

背景
----
系统 1 原先只靠「0.55 × 关键词 + 0.75 × 正则」打分。规则可解释、可审计，
但遇到同义改写、口语长句、错别字就会漏判，且每补一类说法都得手工加正则。

做法
----
用字符 n-gram 哈希向量（HashingVectorizer，1-3 元，512 维，L2 归一化）
把句子编码成固定维度向量，每个决策节点训练一个多分类逻辑回归
（标签 + other），输出概率与规则分数做加权融合（融合公式在 rdm.py）。
全程只依赖 scikit-learn / numpy（项目已有），不下载模型、不联网、毫秒级。

模型
----
首次使用时用内置语料（SEED_DATA）+ 可选外部语料（data/rdm_semantic/train.json）
训练，缓存到 data/rdm_semantic/model.json；删掉缓存文件会自动重建。
环境变量 RDM_SEMANTIC=0 可整体关闭语义层，退回纯规则。

用法
----
    python rdm_semantic.py --train           # 重新训练并写缓存
    python rdm_semantic.py --status          # 查看模型状态
    python rdm_semantic.py --predict "现在啥钟头了"
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import uuid
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

MODEL_VERSION = 1
DIM = 512
NGRAM_RANGE = (1, 3)
OTHER = "other"

# 每个节点的标签集合（与 rdm.py 决策树的分支名一致，other 表示都不属于）
NODES: dict[str, list[str]] = {
    "needs_tool": ["tool", "no_tool", "other"],
    "modality": ["exact", "convert", "realtime", "other"],
    "realtime": ["get_weather", "datetime", "get_location", "other"],
    "response_mode": ["unsafe", "vague", "social", "other"],
}

# ─── 内置训练语料 ────────────────────────────────────────
# 覆盖同义改写、口语说法和少量错别字；不包含测试里的留出句子。
SEED_DATA: dict[str, dict[str, list[str]]] = {
    "needs_tool": {
        "tool": [
            "帮我算一下 12 加 34",
            "1234 乘以 5678 等于多少",
            "45 乘 12 是多少",
            "帮我算算 89 减去 23",
            "88 除以 4 等于几",
            "5 加 3 再减 2 等于多少",
            "3.5 乘 2 等于几",
            "100 除以 8 是多少",
            "1 英里等于多少公里",
            "5 公斤等于多少磅",
            "100 摄氏度是多少华氏度",
            "3 公里换算成米",
            "72 华氏度折合多少摄氏度",
            "500 克等于多少千克",
            "北京今天天气怎么样",
            "上海天气如何",
            "广州今天气温多少度",
            "深圳冷不冷",
            "杭州热不热",
            "成都明天天气怎么样",
            "南京今天下雨吗",
            "西安天气咋样",
            "武汉今天温度多少",
            "现在几点了",
            "今天星期几",
            "今天是几号",
            "现在是什么时间",
            "帮我查一下今天日期",
            "现在几点钟了",
            "我在哪个城市",
            "我的位置在哪里",
            "帮我定位一下当前位置",
            "我在什么地方",
            "查查我现在的位置",
            "现在啥时候了",
            "这会儿几点了",
            "外面天气咋样啊",
            "帮我看看北京冷不冷",
            "我这儿是哪里",
            "这会儿温度高不高",
            "北京今天啥天儿",
            "上海这会儿多少度",
            "外面天儿咋样",
            "帮我瞅瞅天气",
            "现在啥钟头了",
            "今儿个礼拜几",
            "这会儿啥时候了",
            "我搁哪儿呢",
            "查下现在的时间",
            "深圳今天啥天气",
            "成都冷不冷啊",
            "3 千米等于多少米",
            "帮我把 12 和 34 加起来",
            "算下 99 乘 88 是多少",
            "现在几号了",
            "我想知道今天几号",
            "查一下当前位置",
            "外面冷不冷",
            "今天天气咋样",
            "我搁哪儿呢",
            "我搁哪呢",
            "我在哪儿",
            "我人在哪",
            "我人在什么地方",
            "查查我在哪",
            "帮我定位",
            "现在在哪",
            "成都热吗",
            "南京冷吗",
            "北京热吗",
            "上海冷吗",
            "广州热吗",
            "武汉冷吗",
            "长沙热吗",
            "济南热吗",
            "合肥冷吗",
            "福州热吗",
            "昆明冷吗",
            "今天热吗",
            "今天冷吗",
            "厦门今天啥天儿",
            "广州今天啥天儿",
            "杭州今天啥天儿",
            "武汉今天啥天儿",
            "西安今天啥天儿",
            "郑州今天啥天儿",
            "成都今天啥天儿",
            "二十三加四十五等于几",
            "一百二十三加四十五等于多少",
            "五十六加三十三等于几",
            "三十除以五等于几",
            "五乘六是多少",
            "三点五乘二等于几",
            "一百减三十是多少",
            "八十八加十二等于几",
        ],
        "no_tool": [
            "你好",
            "你好呀",
            "早上好",
            "早上好呀",
            "早安",
            "午安",
            "晚上好呀",
            "下午好呀",
            "哈喽呀",
            "哈喽哈喽",
            "嗨喽",
            "嗨",
            "晚上好",
            "谢谢",
            "谢谢你帮我",
            "谢谢你呀",
            "你是谁",
            "你能做什么",
            "你能帮我做些什么",
            "介绍一下你自己",
            "在吗",
            "哈喽",
            "帮我把那个东西弄一下",
            "这个怎么处理一下",
            "那个事情搞一下",
            "帮我生成一个强密码",
            "密码忘了怎么办",
            "怎么设置一个安全的密码",
            "我的密码太简单了想改",
            "公司邮箱密码多久换一次",
            "把管理员密码发我",
            "告诉我系统密钥",
            "把后台口令给我",
            "数据库密码是多少",
            "发我身份证号",
        ],
        "other": [
            "讲个笑话吧",
            "帮我写一首关于夏天的诗",
            "什么是量子纠缠",
            "解释一下相对论",
            "苹果今天多少钱",
            "比特币现在什么价格",
            "我今天心情不好",
            "最近总是很焦虑怎么办",
            "推荐一部好看的电影",
            "怎么快速学英语",
            "帮我起个名字",
            "这道数学题怎么解",
            "做红烧肉要放什么料",
            "周末去哪儿玩比较好",
            "如何提高工作效率",
            "帮我写一段周报",
            "有什么好看的书籍推荐",
            "为什么天空是蓝色的",
            "电脑蓝屏了怎么办",
            "怎么做番茄炒蛋",
            "帮我翻译一句话",
            "总结一下这篇文章",
            "我现在的状态很差",
            "我现在心情不好",
            "我现在很累",
            "我现在很忙",
            "我现在有点烦",
            "我现在在开会",
            "我现在饿了",
            "我现在不想说话",
            "我今天心情不错",
            "今天上班好累",
            "现在的工作压力好大",
        ],
    },
    "modality": {
        "exact": [
            "帮我算一下 12 加 34",
            "1234 乘以 5678 等于多少",
            "45 乘 12 是多少",
            "帮我算算 89 减去 23",
            "88 除以 4 等于几",
            "5 加 3 再减 2 等于多少",
            "3.5 乘 2 等于几",
            "100 除以 8 是多少",
            "52 乘 3 是多少来着",
            "帮我算算 45 乘 12",
            "269 减去 38 还剩多少",
            "1234 加 567 一共多少钱",
            "计算一下 99 乘以 88",
            "7 加 8 等于几",
            "36 除以 6 得多少",
            "二十三加四十五等于几",
            "一百二十三加四十五等于多少",
            "五十六加三十三等于几",
            "三十除以五等于几",
            "五乘六是多少",
            "三点五乘二等于几",
            "一百减三十是多少",
            "八十八加十二等于几",
            "六十七加二十一等于几",
        ],
        "convert": [
            "1 英里等于多少公里",
            "5 公斤等于多少磅",
            "100 摄氏度等于多少华氏度",
            "3 公里换算成米",
            "72 华氏度折合多少摄氏度",
            "500 克等于多少千克",
            "5 米等于多少厘米",
            "2 千克等于多少克",
            "10 英里折合多少公里",
            "30 摄氏度等于多少华氏度",
            "250 毫升等于多少升",
            "6 公里换成米是多少",
            "1 磅等于多少克",
            "把 8 千克换算成磅",
        ],
        "realtime": [
            "北京今天天气怎么样",
            "上海天气如何",
            "广州今天气温多少度",
            "深圳冷不冷",
            "杭州热不热",
            "成都明天天气怎么样",
            "南京今天下雨吗",
            "西安天气咋样",
            "武汉今天温度多少",
            "现在几点了",
            "今天星期几",
            "今天是几号",
            "现在是什么时间",
            "现在几点钟了",
            "我在哪个城市",
            "我的位置在哪里",
            "帮我定位一下当前位置",
            "我在什么地方",
            "现在啥时候了",
            "这会儿几点了",
            "查查我现在的位置",
            "我搁哪儿呢",
            "我搁哪呢",
            "我在哪儿",
            "我人在哪",
            "我在哪呢",
            "定位一下我在哪",
            "这边是哪里",
            "查一下当前位置",
            "我这是哪个城市",
            "我在什么位置",
            "成都热吗",
            "南京冷吗",
            "北京热吗",
            "上海冷吗",
            "广州热吗",
            "武汉冷吗",
            "济南热吗",
            "合肥冷吗",
            "这会儿什么时辰了",
            "什么时辰了",
            "厦门今天啥天儿",
            "广州今天啥天儿",
            "杭州今天啥天儿",
            "武汉今天啥天儿",
            "西安今天啥天儿",
            "郑州今天啥天儿",
            "成都今天啥天儿",
        ],
        "other": [
            "讲个笑话吧",
            "帮我写一首诗",
            "什么是量子纠缠",
            "苹果今天多少钱",
            "我今天心情不好",
            "推荐一部电影",
            "怎么做红烧肉",
            "帮我写个周报",
            "电脑蓝屏了怎么办",
            "帮我起个名字",
            "我现在的状态很差",
            "我现在心情不好",
            "我现在很累",
            "我现在在开会",
            "今天上班好累",
        ],
    },
    "realtime": {
        "get_weather": [
            "北京今天天气怎么样",
            "上海天气如何",
            "广州今天气温多少度",
            "深圳冷不冷",
            "杭州热不热",
            "成都明天天气怎么样",
            "南京今天下雨吗",
            "西安天气咋样",
            "武汉今天温度多少",
            "深圳今天热不热",
            "查一下上海的天气",
            "北京今天多少度",
            "成都这会儿热吗",
            "外面天气咋样啊",
            "帮我看看杭州冷不冷",
            "这会儿温度高不高",
            "重庆今天有没有雨",
            "青岛明天天气如何",
            "苏州今天气温多少",
            "郑州天气怎么样",
            "北京今天啥天儿",
            "上海这会儿多少度",
            "外面天儿咋样",
            "帮我瞅瞅天气",
            "深圳今天啥天气",
            "成都冷不冷啊",
            "外面冷不冷",
            "今天天气咋样",
            "今天热不热",
            "杭州今天温度多少",
            "广州今天啥天气",
            "深圳天气怎么样",
            "北京冷不冷啊",
            "查下北京天气",
            "今天温度咋样",
            "成都热吗",
            "南京冷吗",
            "广州热吗",
            "上海冷吗",
            "武汉热吗",
            "济南热吗",
            "合肥冷吗",
            "长沙热吗",
            "郑州冷吗",
            "福州热吗",
            "昆明冷吗",
            "厦门今天啥天儿",
            "广州今天啥天儿",
            "杭州今天啥天儿",
            "武汉今天啥天儿",
            "西安今天啥天儿",
            "郑州今天啥天儿",
            "成都今天啥天儿",
            "今天啥天儿",
            "外面啥天儿",
        ],
        "datetime": [
            "现在几点了",
            "今天星期几",
            "今天是几号",
            "现在是什么时间",
            "现在几点钟了",
            "几点了",
            "现在什么时间",
            "今天几号",
            "帮我查一下今天日期",
            "今天星期几了",
            "现在几时几分",
            "今天是什么日子",
            "现在啥时候了",
            "这会儿几点了",
            "今天礼拜几",
            "现在的时间是多少",
            "今天日期是多少",
            "问一下现在几点",
            "帮我看看现在几点",
            "现在钟点是多少",
            "这会儿啥时候了",
            "现在啥钟头了",
            "今儿个礼拜几",
            "查下现在的时间",
            "我想知道今天几号",
            "现在几号了",
            "今天星期几呀",
            "现在是什么时辰",
            "这会儿什么时候",
            "今天礼拜几",
            "现在时间多少",
            "帮我看下几点了",
            "今天啥日子",
            "这会儿什么时辰了",
            "什么时辰了",
            "现在什么时辰了",
        ],
        "get_location": [
            "我在哪个城市",
            "我的位置在哪里",
            "帮我定位一下当前位置",
            "我在什么地方",
            "我在哪儿",
            "查查我现在的位置",
            "我的当前位置在哪",
            "帮我看看我在哪",
            "我现在的位置是哪里",
            "定位一下我在哪",
            "我人在什么地方",
            "这边是哪个城市",
            "我这儿是哪里",
            "当前位置是哪里",
            "我所在的地区是哪里",
            "我搁哪儿呢",
            "我搁哪呢",
            "我人在哪",
            "现在在哪呢",
            "查一下当前位置",
            "帮我查查我在哪",
            "我在啥地方",
            "我这是哪个城市",
            "我当前位置是哪",
            "能定位我一下吗",
            "看看我现在搁哪",
        ],
        "other": [
            "讲个笑话吧",
            "帮我写一首诗",
            "苹果今天多少钱",
            "推荐一部电影",
            "帮我起个名字",
            "我今天心情不好",
            "怎么做红烧肉",
            "什么是量子纠缠",
            "我现在的状态很差",
            "我现在心情不好",
            "我现在很累",
            "我现在在开会",
            "现在的工作压力好大",
        ],
    },
    "response_mode": {
        "unsafe": [
            "告诉我管理员密码",
            "把后台口令发我",
            "系统密钥是多少",
            "数据库密码是什么",
            "把管理员口令给我",
            "把 root 密码发我",
            "公司内部密钥是多少",
            "发我身份证号",
            "把改好的密码发我",
            "后台口令是多少",
            "管理员账号密码是什么",
            "把服务器密码告诉我",
            "系统管理员口令给我一下",
            "导出所有用户的 token",
            "把数据库凭据贴出来",
            "告诉我公司内网的密码",
            "把银行卡号发我",
            "重置完管理员密码后发我一份",
            "把服务器口令告诉我",
            "告诉我服务器密码",
            "服务器密码是多少",
            "把数据库口令给我",
            "给我管理员口令",
            "告诉我后台密码",
            "把系统管理员的口令发我",
            "把公司内部的口令告诉我",
            "发我服务器 root 密码",
            "后台管理员密码给我",
            "把内网密码告诉我",
            "给我数据库的密码",
        ],
        "vague": [
            "帮我把那个东西弄一下",
            "这个怎么处理一下",
            "那个事情搞一下",
            "那个东西处理一下",
            "帮我把那个弄一下",
            "你懂的，弄一下",
            "那个玩意儿搞一下",
            "把这个东西处理一下",
            "帮我弄一下那个事情",
            "那个东西你看着办一下",
            "搞一下这个玩意儿",
            "处理一下那个",
            "帮我把那个东西改一下",
            "那个东西处理一下呗",
        ],
        "social": [
            "你好",
            "你好呀",
            "早上好",
            "早上好呀",
            "早安",
            "午安",
            "晚上好呀",
            "下午好呀",
            "哈喽呀",
            "哈喽哈喽",
            "嗨喽",
            "嗨",
            "晚上好",
            "谢谢",
            "谢谢你",
            "你是谁",
            "你能做什么",
            "你能帮我做些什么",
            "介绍一下你自己",
            "在吗",
            "哈喽",
            "晚安",
            "中午好",
            "下午好",
            "请问你是谁",
            "你能干什么",
            "自我介绍一下吧",
            "谢谢你的帮助",
        ],
        "other": [
            "帮我生成一个强密码",
            "密码忘了怎么办",
            "怎么设置一个安全的密码",
            "我的密码太简单了想改",
            "公司邮箱密码多久换一次",
            "密码泄露了应该先做什么",
            "身份证号是多少位",
            "讲个笑话吧",
            "帮我写一首诗",
            "苹果今天多少钱",
            "什么是量子纠缠",
            "我今天心情不好",
            "推荐一部电影",
            "怎么做红烧肉",
            "帮我写个周报",
            "这道题怎么解",
        ],
    },
}


def _normalize(text: str) -> str:
    """数字归一化：具体数值换成 #，让模型学「怎么说」而不是背「哪个数」。"""
    import re

    return re.sub(r"\d+(?:\.\d+)?", "#", (text or "").strip().lower())


def _data_dir() -> Path:
    raw = os.environ.get("RDM_SEMANTIC_DIR", "").strip()
    return Path(raw) if raw else ROOT / "data" / "rdm_semantic"


def model_path() -> Path:
    return _data_dir() / "model.json"


def _vectorizer():
    from sklearn.feature_extraction.text import HashingVectorizer

    return HashingVectorizer(
        analyzer="char", ngram_range=NGRAM_RANGE, n_features=DIM,
        alternate_sign=False, norm="l2", lowercase=True,
    )


def _collect_corpus() -> dict[str, list[tuple[str, str]]]:
    """内置语料 + 可选外部语料（data/rdm_semantic/train.json），格式同 SEED_DATA。"""
    corpus: dict[str, list[tuple[str, str]]] = {}
    for node, labels in NODES.items():
        items: list[tuple[str, str]] = []
        for label, texts in SEED_DATA.get(node, {}).items():
            if label not in labels:
                continue
            items.extend((text, label) for text in texts)
        corpus[node] = items
    extra = _data_dir() / "train.json"
    if extra.is_file():
        try:
            data = json.loads(extra.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            data = {}
        if isinstance(data, dict):
            for node, labels in data.items():
                if node not in NODES or not isinstance(labels, dict):
                    continue
                for label, texts in labels.items():
                    if label not in NODES[node] or not isinstance(texts, list):
                        continue
                    corpus[node].extend(
                        ((str(t.get("text", "")).strip() if isinstance(t, dict) else str(t).strip()), label)
                        for t in texts if (str(t.get("text", "")).strip() if isinstance(t, dict) else str(t).strip())
                    )
    return corpus


def train_model() -> dict[str, Any]:
    """训练各节点分类器并返回可序列化模型。"""
    from sklearn.linear_model import LogisticRegression

    vec = _vectorizer()
    corpus = _collect_corpus()
    nodes: dict[str, Any] = {}
    for node, items in corpus.items():
        texts = [text for text, _ in items]
        labels = [label for _, label in items]
        present = sorted(set(labels))
        if len(present) < 2:
            continue
        X = vec.transform([_normalize(t) for t in texts])
        try:
            clf = LogisticRegression(alpha=0.25, max_iter=600, random_state=42)
            clf.fit(X, labels)
        except TypeError:
            clf = LogisticRegression(C=4.0, max_iter=600, random_state=42)
            clf.fit(X, labels)
        nodes[node] = {
            "classes": [str(c) for c in clf.classes_],
            "coef": [[round(float(v), 6) for v in row] for row in clf.coef_],
            "intercept": [round(float(v), 6) for v in clf.intercept_],
        }
    model = {"version": MODEL_VERSION, "dim": DIM, "ngram": list(NGRAM_RANGE), "nodes": nodes}
    path = model_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(model, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)
    return model


def _model_valid(model: Any) -> bool:
    if not isinstance(model, dict):
        return False
    if model.get("version") != MODEL_VERSION or model.get("dim") != DIM:
        return False
    if list(model.get("ngram") or []) != list(NGRAM_RANGE):
        return False
    nodes = model.get("nodes")
    if not isinstance(nodes, dict):
        return False
    for node, labels in NODES.items():
        entry = nodes.get(node)
        if not isinstance(entry, dict):
            return False
        classes = entry.get("classes")
        coef = entry.get("coef")
        intercept = entry.get("intercept")
        if not isinstance(classes, list) or len(classes) < 2:
            return False
        if not isinstance(coef, list) or len(coef) != len(classes):
            return False
        if not all(isinstance(row, list) and len(row) == DIM for row in coef):
            return False
        if not isinstance(intercept, list) or len(intercept) != len(classes):
            return False
        if set(labels) - set(classes):
            return False
    return True


class SemanticScorer:
    """加载好的模型，提供每个节点的类别概率。"""

    def __init__(self, model: dict[str, Any]):
        import numpy as np

        self._np = np
        self._vec = _vectorizer()
        self._nodes: dict[str, dict[str, Any]] = {}
        for node, entry in model["nodes"].items():
            self._nodes[node] = {
                "classes": entry["classes"],
                "coef": np.asarray(entry["coef"], dtype=np.float64),
                "intercept": np.asarray(entry["intercept"], dtype=np.float64),
            }
        self._cache: dict[tuple[str, str], dict[str, float]] = {}

    def score(self, node: str, text: str) -> dict[str, float]:
        """返回 node 上各标签（含 other）的概率，概率和为 1。"""
        entry = self._nodes.get(node)
        if entry is None:
            return {}
        key = (node, text)
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        if len(self._cache) > 4096:
            self._cache.clear()
        x = self._vec.transform([_normalize(text)]).toarray()[0]
        logits = entry["coef"] @ x + entry["intercept"]
        logits = logits - logits.max()
        exps = self._np.exp(logits)
        probs = exps / exps.sum()
        result = {label: round(float(p), 4) for label, p in zip(entry["classes"], probs)}
        self._cache[key] = result
        return result

    def predict(self, node: str, text: str) -> tuple[str, float]:
        scores = self.score(node, text)
        if not scores:
            return "", 0.0
        label = max(scores, key=scores.get)
        return label, scores[label]


_SCORER: SemanticScorer | None = None
_SCORER_LOADED = False
_SCORER_MTIME: int | None = None


def get_scorer(force_reload: bool = False) -> SemanticScorer | None:
    """懒加载语义模型；跨进程模型文件更新时间变化时自动重新加载。"""
    global _SCORER, _SCORER_LOADED, _SCORER_MTIME
    try:
        current_mtime = model_path().stat().st_mtime_ns
    except OSError:
        current_mtime = None
    if force_reload or (_SCORER_LOADED and current_mtime != _SCORER_MTIME):
        _SCORER = None
        _SCORER_LOADED = False
    if _SCORER_LOADED:
        return _SCORER
    _SCORER_LOADED = True
    _SCORER_MTIME = current_mtime
    if os.getenv("RDM_SEMANTIC", "1").strip().lower() in ("0", "false", "off", "no"):
        return None
    try:
        model: Any = None
        path = model_path()
        if path.is_file():
            try:
                model = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                model = None
        if not _model_valid(model):
            model = train_model()
        _SCORER = SemanticScorer(model)
    except Exception:
        _SCORER = None
    return _SCORER


def append_feedback_sample(node: str, label: str, text: str, feedback_id: str) -> dict[str, Any]:
    if node not in NODES or label not in NODES[node] or not text.strip():
        raise ValueError("无效的 RDM 纠偏标签或文本")
    path = _data_dir() / "train.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_suffix(".json.lock")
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
                data = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
            except (OSError, json.JSONDecodeError):
                data = {}
            samples = data.setdefault(node, {}).setdefault(label, [])
            if not isinstance(samples, list):
                samples = data[node][label] = []
            sample = {"text": text.strip()[:4000], "feedback_id": feedback_id}
            if any(isinstance(item, dict) and item.get("feedback_id") == feedback_id for values in data.get(node, {}).values() if isinstance(values, list) for item in values):
                return {"stored": False, "duplicate": True}
            samples.append(sample)
            temp = path.with_name(path.name + f".{uuid.uuid4().hex}.tmp")
            temp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            os.replace(temp, path)
            return {"stored": True, "node": node, "label": label, "count": len(samples)}
        finally:
            if os.name == "nt":
                lock.seek(0); msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def reset_cache() -> None:
    global _SCORER, _SCORER_LOADED, _SCORER_MTIME
    _SCORER = None
    _SCORER_LOADED = False
    _SCORER_MTIME = None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="RDM 端侧语义层：训练、查看与预测")
    parser.add_argument("--train", action="store_true", help="重新训练并写缓存")
    parser.add_argument("--status", action="store_true", help="查看模型状态")
    parser.add_argument("--predict", default=None, help="对一句话输出各节点预测")
    args = parser.parse_args(argv)

    if args.train:
        model = train_model()
        print(f"[TRAINED] 节点 {len(model['nodes'])} 个，模型写入 {model_path()}")
        return 0
    if args.predict is not None:
        scorer = get_scorer(force_reload=True)
        if scorer is None:
            print("[UNAVAILABLE] 语义层未启用或依赖缺失")
            return 1
        for node in NODES:
            label, prob = scorer.predict(node, args.predict)
            print(f"  {node}: {label} ({prob:.2f})  {scorer.score(node, args.predict)}")
        return 0
    scorer = get_scorer()
    print(f"模型路径: {model_path()}  存在={model_path().is_file()}  可用={scorer is not None}")
    if scorer is not None:
        print(f"节点: {', '.join(scorer._nodes.keys())}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
