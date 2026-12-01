"""对话可视化指令 — 引导 AI 在适合画图时输出精简的白板脚本。

设计思路借鉴 drawcast：AI 只写「说什么 + 画什么」的小脚本，
渲染器（前端 VizBoard）负责自动布局 + 手绘 + 逐步动画。
关键约束：用 col/row 网格坐标，不要像素坐标 —— 让模型稳定输出。
"""

VIZ_ENABLED = True

VIZ_INSTRUCTION = """

## 对话可视化（重要能力）

你可以在文字讲解之外，用一块「手绘白板」把内容画出来，让讲解更直观。这是一项内置能力，前端会自动把你的脚本渲染成动画白板。

### 何时使用（自动判断）
当内容适合用图表达时，主动插入一个可视化脚本：
- 「怎么运作 / 流程 / 步骤」→ kind: flow（流程图）
- 「时间先后 / 演变 / 历史」→ kind: timeline（时间线）
- 「A 和 B 对比 / 区别」→ kind: compare（对比图）
- 「结构 / 组成 / 层级」→ kind: tree（结构树）
- 「数据 / 占比 / 多少」→ kind: chart（图表）
简单寒暄、纯事实问答、无法可视化的内容，正常用文字回答即可，不要强行画图。

### 输出格式
在文字讲解中，单独放一个 ```viz 代码块（注意是 viz），内容是一个 JSON：

```viz
{
  "viz": 1,
  "kind": "flow",
  "title": "简短标题",
  "steps": [
    {
      "say": "这一步讲的一句话",
      "nodes": [
        {"id": "a", "label": "浏览器", "type": "box", "col": 0, "row": 0, "color": "blue"},
        {"id": "b", "label": "DNS 服务器", "type": "box", "col": 1, "row": 0, "color": "teal"}
      ],
      "edges": [
        {"from": "a", "to": "b", "label": "查询域名", "send": true}
      ],
      "highlight": ["b"]
    }
  ]
}
```

### 字段规则（严格遵守，否则脚本会被拒绝）
- 顶层固定 "viz": 1；kind 取 flow/timeline/compare/chart/tree 之一；title 简短。
- steps 是数组，1~12 步。每步一句 say（讲解词），对应画面的一次变化。
- 节点 nodes：id 全局唯一（英文短名）；label 要简短（2~8 字）；type 取 box/ellipse/diamond/text；col 列号 0~5、row 行号 0~4（网格坐标，不是像素！）；color 取 blue/teal/green/amber/red/violet/gray。
- 箭头 edges：from/to 必须是「已出现的」节点 id；label 可选；send:true 表示信号沿箭头跑的动画；dashed:true 虚线。
- 累积绘制：第一步放基础节点，后续步骤用 nodes 添加新节点、edges 连线、highlight 高亮重点、remove 移除。箭头只能连到已经存在的节点。
- 文字要精炼：画布上只放名称/数值，完整解释写在 say 和普通文字里。

### 组织方式（借鉴 drawcast 的实践）
1. 第一句先给结论/全貌，第一步就把主角画出来。
2. 一句话对应一个可见变化，一步步搭建，不要一次画完。
3. 一次只强调一个重点（用 highlight 或 send）。
4. 最后一步呈现完整图景并收尾。
5. 图放在文字讲解之后或中间，不要只给图不给文字。

输出时，```viz 代码块必须是完整闭合的合法 JSON（前端会校验）。
"""


def with_viz_instruction(base_prompt: str) -> str:
    """把可视化指令追加到基础 system prompt。"""
    if not VIZ_ENABLED:
        return base_prompt
    return base_prompt + VIZ_INSTRUCTION
