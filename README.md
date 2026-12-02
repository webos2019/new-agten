# Code Assistant (Python)

基于 FastAPI + DeepSeek API 的智能代码助手，支持工具调用、流式响应和文件上传。

## 界面预览

![首页](docs/images/homepage.png)

输入框右侧的环形进度条实时显示 Token 使用率：真实用量来自 DeepSeek API 的 `usage`（输入 + 输出 + 缓存命中），演示模式或接口未返回时按对话文本估算；hover 可查看明细。

![Token 使用率](docs/images/token-usage.png)

语音对话页同样支持手绘白板：回复里的 `viz` 脚本渲染成 rough.js 手绘动画，**出现即自动播放**（AI 边念边画，不用再点一下），朗读时会自动跳过脚本内容；流式期间未写完的脚本不会糊进气泡，只显示「正在绘制」。欢迎页与麦克风区带手绘涂鸦动效，顶部「🎨 演示」可以不开口直接看一次白板动画。

![语音对话手绘白板](docs/images/voice-viz.png)

![语音对话手绘动效](docs/images/voice-doodle.png)

## 功能特性

- **AI 对话**：基于 DeepSeek API 的智能聊天，支持流式输出
- **工具集成**：计算器、日期时间、文本转换、单位换算、天气查询、地理位置、网页浏览、文件读取、目录列表
- **白板视频**：参考 [drawcast](https://github.com/gaojude/drawcast) 的脚本化白板动画，LLM 生成"边讲边画"脚本，经 edge-tts 旁白合成后渲染为带解说的 MP4 讲解视频
- **双模式技能**：
  - **实用工具模式**：数学计算、日期查询、单位换算等
  - **文件与天气模式**：本地文件读取、实时天气查询、网页浏览
- **文件上传**：支持拖拽上传代码文件进行分析
- **结构化展示**：工具调用过程和结果以结构化卡片形式展示
- **提示词进化**：用遗传算法在可读的 system prompt 片段组合里搜索更优解，附收敛报告
- **递归决策模型**：轻量系统 1 分类器分层做决策，信心不足才升级到 LLM，省掉一遍工具选择调用
- **错误恢复**：流式错误自动重试与回退
- **Markdown 渲染**：支持代码高亮、GFM 语法、复制按钮

## 技术栈

- **后端**：FastAPI + Uvicorn
- **AI**：OpenAI SDK (DeepSeek 兼容接口)
- **HTTP**：httpx (异步 HTTP 客户端)
- **前端**：原生 HTML + CSS + JavaScript (Tailwind CDN + marked + highlight.js)

## 快速开始

### 前置条件

- Python 3.11+
- DeepSeek API Key

### 安装

```bash
pip install -r requirements.txt
```

### 配置

复制 `.env.example` 为 `.env`，填入你的 DeepSeek API Key：

```env
DEEPSEEK_API_KEY=your-api-key-here
DEEPSEEK_API_BASE=https://api.deepseek.com
DEEPSEEK_MODEL=deepseek-chat
```

### 启动

**一键构建 + 启动（推荐）**：双击 `build-run.bat`

依次完成：自动挑选已安装依赖的 Python 解释器 → 释放 8000 端口 → 检查/安装前端依赖 → 强制重新构建前端 → 启动服务并自动打开浏览器。构建失败会直接中止并提示，不会启动一个旧版本的页面。

**手动启动**：

```bash
python app.py
```

打开 http://localhost:8000 即可使用。

### 前端构建（修改 frontend/src 后必做）

页面由 React 构建产物 `static/dist` 提供，仓库已包含一份可直接运行的构建结果。
只在改动 `frontend/src` 时才需要重新构建：

```bash
cd frontend
npm install
npm run build   # 产物输出到 ../static/dist
```

构建完成后刷新页面即可，后端无需重启。

## 提示词进化

`prompt_ga.py` 用遗传算法搜索更好的 system prompt。不做字符级突变——把提示词拆成
`role / tool_policy / format / uncertainty / brevity` 五个位点，每个位点预备几种人写的
候选片段，染色体就是"每个位点选哪个变体"，交叉和变异只在离散候选之间交换，
所以搜出来的提示词始终是通顺、可审阅的中文。

```bash
# 真实评估：调模型跑评估集 + 本地规则判分（默认）
python prompt_ga.py --judge rule --pop 8 --gen 5 --seed 42

# 让模型当评审，对软质量打分（更准，调用量翻倍）
python prompt_ga.py --judge llm --pop 6 --gen 4

# 不调模型，验证遗传算法引擎本身
python prompt_ga.py --judge mock --quick
```

三档适应度：

| 模式 | 生成调用 | 判分方式 | 用途 |
|---|---|---|---|
| `mock` | 无 | 带交互项的确定性模拟函数 | 只验证 GA 引擎，分数不代表质量 |
| `rule` | 有 | 工具命中 / 误调 / 拒答 / 追问 / 格式 | 默认，便宜且可复现 |
| `llm` | 有 | 规则分 50% + 模型评审 50% | 最贴近主观质量，最贵 |

评估集在 `data/prompt_evolution/eval_cases.json`，不存在时用内置的 8 道题
（含"简单题不该调工具""需求模糊要追问"等边界题）。可以自己加题来改变优化方向——
**适应度怎么定，进化就往哪走**。报告里会检测"评估集饱和"（末代最优与最差极差 < 0.02），
出现该提示时说明题目没有区分度，此时的进化结果参考价值有限。

产物写到 `data/prompt_evolution/runs/<时间戳>-<模式>/`，含 `config.json`、
`history.json`、`best.json` 和可读的 `report.md`。这一版**不会自动改写线上提示词**，
需要人工审阅后把 `report.md` 里的 prompt 贴回 `tools/__init__.py` 的 `SkillMeta.system_prompt`。

## 递归决策模型 (RDM)

核心主张：**不必为每一个决策都调用庞大的 LLM**。把决策拆成一棵树，每层只回答一个很窄的问题，
由关键词 + 正则 + 打分组成的轻量分类器（系统 1）负责；只有当前层信心不足时才把问题升级给
大模型（系统 2）。详见 [docs/rdm.md](docs/rdm.md)。

```
needs_tool: 需要工具吗?
├─ tool → modality: 精确计算 / 实时信息 / 单位换算
│          ├─ exact    → calculator
│          ├─ realtime → datetime / get_weather / get_location
│          └─ convert  → unit_convert
└─ no_tool → response_mode: 越界请求 / 需求模糊 / 社交性提问
               ├─ unsafe → refuse
               ├─ vague  → clarify
               └─ social → direct
```

```bash
# 不调模型，看系统 1 的决策路径、置信度和节省估算
python rdm_demo.py

# 单条测试 / 调阈值 / 输出 JSON
python rdm_demo.py --text "北京今天天气怎么样" --threshold 0.85 --json
```

内置 11 道样例中，系统 1 接管 9 道（82%），只有「写诗」「解释量子纠缠」升级到 LLM。
决策延迟从全量调用 LLM 的 6600ms 降到约 1200ms，决策 token 从 8800 降到 1600。
这些是规则匹配的理论值，不含工具执行和最终回答生成的开销。

**在对话中生效**：`chat_orchestrator` 在调用 LLM 之前先走 RDM。当系统 1 对工具决策的
置信度 ≥ 0.85、且该工具在当前技能范围内时，直接执行工具并只让 LLM 总结一次，
省掉原本的「LLM 选工具」那一轮；否则完全退回原流程。决策路径会以 `[RDM 系统 1]`
开头的 reasoning chunk 出现在对话流里，用户能看到是谁做的决定。

设 `AGENT_RDM_ENABLED=0` 可整体关闭，行为回到纯 LLM 编排。
系统 1 只负责「决策」，自然语言回答仍由 LLM 生成。

**真实账单实测**：`python rdm_billing.py --repeat 2` 会用真实 DeepSeek API 把同一组
8 道题分别跑开关两遍，读流里的 usage chunk 生成对比报告（`data/rdm_billing/latest-report.md`）。
两次实测：LLM 调用 17 → 8（省 52.9%）、总 token 24925 → 14074（省 43.5%）；
墙钟耗时一次省 5.3%、一次涨 34.0%，波动大于收益，**不要拿耗时当卖点**。
省钱来自省掉「选工具」那轮的 prompt 和工具定义，最终回答仍由 LLM 生成。

## 项目结构

```
newtaskpy/
  app.py              # FastAPI 主应用
  chat_service.py     # 聊天服务
  chat_session.py     # 聊天会话管理
  chat_orchestrator.py # 聊天编排器 (核心对话流程)
  deepseek.py         # DeepSeek API 客户端
  tool_registry.py    # 工具注册表
  skill_registry.py   # 技能注册表
  prompt_ga.py        # 提示词进化（遗传算法）
  rdm.py              # 递归决策模型（系统 1 轻量决策树）
  rdm_demo.py         # RDM 决策路径演示
  rdm_billing.py      # RDM 真实账单对比（开关两轮，读 API usage）
  rdm_open_compare.py # 开放题对照（验证系统1不干预生成类问题）
  validators.py       # 输入验证
  tools/              # 工具实现
    __init__.py       # 自动注册所有工具和技能
    calculator.py     # 计算器
    datetime_tool.py  # 日期时间
    text_transform.py # 文本转换
    unit_convert.py   # 单位换算
    get_location.py   # 地理位置
    get_weather.py    # 天气查询 (wttr.in)
    web_browse.py     # 网页浏览
    local_text_read.py # 本地文件读取
    list_files.py     # 目录列表
  stream/             # 流式协议
    __init__.py
    protocol.py       # chunk 定义
    lifecycle.py     # 生命周期管理 + NDJSON 流
  static/             # 前端
    index.html        # 主页面
    styles.css        # 样式
    app.js            # 聊天逻辑
  requirements.txt
  .env.example
  README.md
```

## API 接口

### POST /api/chat

发送聊天消息，返回 NDJSON 流。

**请求体：**
```json
{
  "messages": [
    {"role": "user", "content": "1+2等于多少"}
  ],
  "skill": "utility-skill"
}
```

**响应：** NDJSON 流，每行一个 JSON chunk：

```json
{"type":"start","messageId":"..."}
{"type":"tool_call","toolCallId":"...","toolName":"calculator","toolArgs":{"expression":"1+2"}}
{"type":"tool_result","toolCallId":"...","toolName":"calculator","toolResult":"...","isValid":true}
{"type":"text","content":"1+2=3"}
{"type":"done"}
```

### GET /api/health

健康检查。

## License

MIT
