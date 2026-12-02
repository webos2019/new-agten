# 递归决策模型 (Recursive Decision Models, RDM)

## 一、它主张什么

传统 Agent 把「要不要用工具、用哪个工具、参数怎么填」连同最终回答一起交给大模型。
这些决策其实大多不需要语言理解能力：判断「1234 乘以 5678」要用计算器，靠的是模式匹配，
不是推理。

RDM 的思路是把决策从大模型里拆出来，组织成一棵树：

- **系统 1**：树上的每个节点是一个很小、很快、可解释的分类器。它只回答当前这一层的问题，
  比如「这条输入属于精确计算还是实时信息」。
- **系统 2**：任一层拿不准，就把这一层升级给 LLM。

这样大模型只在真正需要它的地方被调用。轻量分类器不消耗 token，微秒级返回，
而且每一步都能打印出来给人看。

## 二、为什么适合这个项目

agten 原来的编排是：`LLM（带 tools）→ 如果 tool_call 就执行 → LLM 总结`。
一次简单计算要两次模型调用。而工具注册表里每个工具本来就有 `keywords` 和
`decision_weight`，已经具备做系统 1 的原始材料，只是编排器从没用过它们。

RDM 把这层补上：`rdm.py` 用关键词 + 正则 + 权重打分做决策，
`chat_orchestrator.py` 在调用 LLM 之前先问它一次。

## 三、决策树结构

```
needs_tool                        第一层：要不要工具？
├─ tool → modality                第二层：哪一类能力？
│   ├─ exact    → calculator      第三层：抽取参数
│   ├─ convert  → unit_convert
│   └─ realtime → info_source
│                 ├─ get_weather
│                 ├─ datetime
│                 └─ get_location
└─ no_tool → response_mode        第二层：不用工具时怎么回应？
    ├─ unsafe   → refuse
    ├─ vague    → clarify
    └─ social   → direct
```

递归规则（`rdm.decide`）：

1. 从根开始，调用当前节点的分类器；
2. 无规则命中，或置信度低于阈值 → 立即返回 `__llm__`，带着完整路径；
3. 命中则把参数并入结果，进入子节点；
4. 到叶子后确认参数完整（不需要参数的叶子直接通过），返回结果。

## 四、置信度怎么算

每条规则长这样：

```python
Rule("get_weather", weight=1.2,
     keywords=("天气", "气温", "下雨", "预报", "温度"),
     patterns=(r"天气", r"下雨"))
```

命中一个关键词给 0.55，命中一条正则给 0.75，乘以规则权重，上限 1.0。
如果第一和第二名差距小于 0.08，说明分类器在纠结，主动扣 0.18。

默认值 `DEFAULT_THRESHOLD = 0.72`。低于这个值就升级 LLM——宁可多问一次大模型，
也不要让系统 1 猜错。编排器的快速路径另设了一道更严的闸门 `RDM_CONFIDENCE_GATE = 0.85`。

## 五、在对话里的实际行为

`chat_orchestrator._try_rdm_fast_path()` 的判定顺序：

1. `AGENT_RDM_ENABLED=0` → 直接跳过；
2. 取最后一条用户消息；
3. `rdm_decide(text)`，若升级/置信度 < 0.85/决策不是工具 → 跳过；
4. 工具不在当前技能的 `tool_names` 里 → 跳过；
5. 通过则发出 reasoning chunk、执行工具、发 tool_result chunk，最后让 LLM 总结一次。

也就是说，**系统 1 只抢走高把握的工具决策**，其余情况行为与原来完全一致。
使用 `refuse / clarify / direct` 这类非工具决策时也不抢——它们要生成自然语言，
交给 LLM 更稳妥，系统 1 的判断只作为参考。

实测 `/api/chat`：

| 输入 | 决策 | LLM 调用次数 |
|---|---|---|
| `1234乘以5678等于多少` | RDM → calculator | 1（仅总结） |
| `今天星期几` | RDM → datetime | 1（仅总结） |
| `帮我写一首关于夏天的诗` | 回退 LLM | 1 |

原来计算题是 2 次。对话流里能看到：

```
{"type":"reasoning","content":"[RDM 系统 1] needs_tool：命中 ... < modality：命中 ... < calculator：参数已就绪 → calculator（置信 100%），本次决策不调用大模型"}
```

## 六、怎么改

- **加意图**：在 `rdm.py` 的 `R_ROOT` / `R_MODALITY` / `R_REALTIME` / `R_RESPONSE`
  里加 `Rule`，再把新分支接进 `build_tree()`。
- **改参数抽取**：改 `build_calculator_args` / `build_convert_args` / `build_weather_args`。
  单位别名在 `UNIT_MAP`，城市名单在 `CITY_PATTERN`。
- **调激进程度**：`DEFAULT_THRESHOLD` 控制分类器本身，`RDM_CONFIDENCE_GATE` 控制
  编排器敢不敢让系统 1 直接执行。前者调低会让更多问题被系统 1 接走，后者调低会让
  更多工具决策跳过 LLM 选工具的那一轮。
- **彻底关掉**：`AGENT_RDM_ENABLED=0`。

## 七、边界与风险

1. **系统 1 只做决策，不做生成**。最终回答仍由 LLM 产出，除非调用方选择直接透出工具结果。
2. **规则是硬编码的语言模式**，跨语言、方言、复杂从句都会掉到 LLM 分支——这是设计好的降级，不是故障。
3. **关键词可能误伤**：比如「苹果今天多少钱」里的「今天」会让实时信息分支兴奋。
   阈值和二次确认（参数抽取必须成功）能挡住大部分，但不保证零误判。
4. **`estimate_savings()` 是理论估算**，用经验值 600ms / 800 token 假设一次 LLM 决策，
   没有扣除工具执行和最终回答生成的开销，只适合做数量级对比。
5. 想验证规则改得对不对，跑 `python rdm_demo.py`，看每层的路径和置信度，比猜快得多。
