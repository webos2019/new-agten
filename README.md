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
- **混合检索演示**：复刻 [all-in-rag C4](https://github.com/datawhalechina/all-in-rag/tree/main/code/C4) 的 `01_hybrid_search.py`，同一查询并排对比"仅稠密向量 / 仅 BM25 / RRF 融合"三路结果，可调 topK、RRF k 与类别过滤（原脚本依赖 Milvus + BGE-M3，本机无 docker 时改用内存索引 + 项目 embedding + BM25）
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

### Personal Agent / Harness 原型

Phase 1 多模态信号回放：统一信号 API 为 `POST /api/harness/signals`，字段含 `source`、`modality`、`event_type`、`content`、结构化 `payload`、优先级和发生时间。支持文本办公通知、PA 设备 `system` 遥测，以及音频/图像/视频硬件信号元数据；当前硬件适配通过标准合成回放模拟输入，不宣称已连接真实设备。运行 `python harness_replay.py` 可输出固定合成基准 JSON；覆盖日常低频、群聊风暴、重复通知、紧急插队、摄像头图像、眼镜视频和音频模拟信号。基线对每条到达信号单独调用处理器，不去重、不合批；默认 mock，不消耗模型预算。设置 `HARNESS_USE_LLM=1` 且运行 `python harness_replay.py --live-model` 才会逐条调用已配置模型，启动前检查每日剩余预算，不足时拒绝运行。可用 `--output data/replay-baseline.json` 保存结果。

访问 `http://localhost:8000/harness`，使用个人 Wiki（人物、项目、话题、会议）和待跟进事项工作台。记忆页面可编辑、确认、搜索、删除并记录来源；事项可关联记忆、设置到期时间、完成或延后，到期后生成站内提醒。事件支持去重、等待窗口合并、优先级调度与运行记录。

处理事件时，系统会结合事件优先级、文本中的紧急/截止/跟进表达和已确认记忆，做出可解释的三分类：`tell_now`（立即提醒）、`follow_up`（稍后跟进，自动创建次日事项）和 `silent`（保持安静）。每次决策会记录理由与匹配的记忆，工作台的「事件与运行」页可查看。处理还会提取人物、项目和潜在跟进事项作为“候选项”，必须由用户确认后才写入 Wiki 或正式事项，也可以直接忽略。当前决策器和候选提取是本地规则版，不消耗模型调用；模型摘要仍可通过 `HARNESS_USE_LLM=1` 开启。每日调用预算由 `HARNESS_DAILY_CALL_BUDGET` 控制，合并窗口由 `HARNESS_BATCH_WINDOW_SECONDS` 控制，数据保存在 `HARNESS_DB_PATH` 指定的 SQLite 文件中。工作台还支持后台长任务：从「后台任务」页提交任务后立即返回前台，多个任务并行运行并持续显示进度、当前步骤、停止按钮和完成结果卡片。后台任务现在写入 SQLite 持久化状态机，由独立 Worker 进程执行（见下文「后台长任务」章节），服务重启或热重载不会丢任务、不会卡死状态。该试验页为独立静态页面，不需要重新构建 React 前端。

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
`history.json`、`best.json` 和可读的 `report.md`。`prompt_ga.py` 只负责产出候选，
本身不会改写线上提示词；让候选生效走下面的受控自我改进闭环，或人工审阅后把
`report.md` 里的 prompt 贴回 `tools/__init__.py` 的 `SkillMeta.system_prompt`。

## 受控自我改进闭环

把「发现问题 → 生成候选 → 评估门禁 → 晋升生效 → 回滚」串成一个可审计的循环：

```bash
# 1. 线上失败案例写进评估集（发现问题）
python self_improve.py record-failure "这个网页讲了什么 https://example.com/a" \
  --expect-tool web_browse --note "线上答成了天气"

# 2. 跑一轮完整闭环：GA 生成候选 → 门禁 → 晋升或驳回（真实判分，会调用模型）
python self_improve.py loop --judge rule --pop 8 --gen 5

# 或对已有 prompt_ga 运行结果单独做门禁并决定是否晋升
python self_improve.py promote --run-dir latest --judge rule

# 3. 线上效果变差时回滚（默认退回上一版本；--to none 停用行为偏好层，切回基础提示词）
python self_improve.py rollback
python self_improve.py rollback --to none

# 查看当前生效版本、行为偏好层与审计记录
python self_improve.py status
```

门禁规则（任一不通过即驳回，线上保持原版本）：

1. 候选基因组只能由 `prompt_ga` 预先写好的等位基因组合而成，不能发明新说法；
2. 回归测试全部通过：`test_skill_routing.py`、`test_agent.py --unit`、`test_rag.py --unit`；
3. 评估集分数比当前生效版本至少高 `--min-delta`（默认 0.01），且评估无报错；
4. `mock` 模拟分数不能作为晋升依据（演示需显式加 `--allow-mock`），真实晋升用 `rule`/`llm`。

晋升后，`prompt_store.py` 会把活跃的「行为偏好层」拼接到 `utility-skill` 和 `reader-skill`
的系统提示词后面（`chat_session.get_system_prompt()` 读取，按文件 mtime 缓存，
独立进程晋升后无需重启即生效），基础提示词和可视化指令保持不变。版本仓库、审计历史与
每轮闭环记录保存在 `data/self_improve/`（可用环境变量 `SELF_IMPROVE_DIR` 改位置），
随时可以 `rollback` 退回上一版本。

### 真实评测示例

下面是在商汤 `sensenova-6.8-flash-lite` 上跑 9 条评测用例的真实结果（7/9 通过，规则总分 0.890；
最优候选与基线同分，被门禁驳回，线上提示词保持不变；3 项真实回归测试全部通过）：

![9 条真实评测用例结果](docs/images/self-improve-9cases.png)

```bash
# 真实门禁：真实模型判分 + 3 项回归测试，不加 --allow-mock
python self_improve.py loop --judge rule --pop 2 --gen 1 --seed 42
python self_improve.py status
```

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

### 端侧语义层与槽位抽取

规则打分之外，系统 1 叠加了一层零下载、零网络的端侧语义分类器（`rdm_semantic.py`）：
字符 1–3 元哈希向量（512 维）+ 每个决策节点一个多分类逻辑回归，输出概率与规则分融合。

- 规则命中且语义认同（S ≥ 0.50）：`R + 0.40 × S`（封顶 1.0）
- 规则未命中或只有弱规则命中（< 0.72）时，语义单独很确定（S ≥ 0.65 且领先第二名 ≥ 0.15）：
  `min(0.95, 0.50 + 0.55 × S)`（S ≥ 0.65 时结果恒 ≥ 0.86，可过编排层 0.85 快速路径门）
- 语义只做加法、不压低规则分数；规则 veto 生效的分支不允许语义单独拉起；强规则命中优先
- 模型首次使用时用内置语料 + 可选 `data/rdm_semantic/train.json` 训练，缓存到
  `data/rdm_semantic/model.json`；`RDM_SEMANTIC=0` 可整体关闭退回纯规则
- `rdm_ga.py` 的规则树（`make_classifier(..., semantic=False)`）不受语义影响，调参口径不变

槽位抽取收拢到 `slot_extract.py`：城市地名表扩到约 250 个并支持「XX市」后缀兜底；
数字/算式支持中文数字（一百二十三、三点五、两万）和中文运算词；单位别名统一归一。
抽取失败仍返回空参数，由 RDM 升级给 LLM。

```bash
python rdm_semantic.py --train              # 重训语义模型
python rdm_semantic.py --predict "沈阳今天啥天儿"
python test_rdm_semantic.py                 # 67 项离线回归（语义层 + 槽位 + 安全边界）
```

## RDM × 遗传算法：给系统 1 调参

RDM 的行为全部由数据决定——阈值、每条规则的权重、关键词表。这三样都可以当染色体，
交给遗传算法去搜。`rdm_ga.py` 最早**只减不加**（只能关关键词、调权重、调阈值），
因为自由加词会搜出「的/了/吗」这类读完没法审的规则。后续加了**受控的加法变异**：
可以从人工预审的候选池里给规则挂一条正则，但**不能自己发明正则**。

```bash
python rdm_ga.py                                   # 默认：种群 40，25 代，加法变异开
python rdm_ga.py --pop 60 --gen 40 --seed 42       # 放开阈值
python rdm_ga.py --lock-threshold                  # 保守版：阈值钉死，只调权重和删词
python rdm_ga.py --no-add-patterns                 # 对照：关掉加法变异，回到旧搜索空间
```

**为什么适应度不能是纯二值**：第一版每题只判对错，25 代跑下来 **0 提升**。原因是
「5 米等于多少厘米」要同时抬高 `needs_tool` 和 `modality` 两个权重才够越过 0.72，
只改任何一个都不加分——中间态没有收益，选择压推不动，GA 原地打转。
加上「离决策边界还差多远」的平滑项后，第 18 代开始突破。

**平滑项必须封顶在边界上**。第一版平滑项是「置信度越高越好」，等于悬赏抬权重：
GA 把所有规则一起往上顶，同时把阈值从 0.72 压到 0.619，分数涨得漂亮但接管率失控。
改成 `credit = min(1, conf / 阈值)`（该升级的题反过来算）后，越过边界不再加分，
阈值不再是被硬压下去的。

| 配置 | train | holdout | 阈值 | 误接管 |
|---|---:|---:|---:|---:|
| 基线 | 0.867 | 0.750 | 0.72 | 0 |
| 放开阈值 | 1.000 | 0.875 | 0.55 | 0 |
| 锁定阈值（推荐） | 0.967 | 0.875 | 0.72 | 0 |

两个版本的 holdout 一致，说明收益**不是**来自放低门槛，主要来自权重重标定 + 删掉噪声词。

**最重要的一个发现**：拿 16 道评估集里完全没有的新问法去测，基线与进化后的决策
**一条都没变**。也就是说这轮进化改善的是「同一批问法上的置信度标定」，不是「认识新问法」。

其中有 2 道该接管却没接管（「深圳今天热不热」「你能帮我做些什么」）——这是关键词缺失，
而「只减不加」的搜索空间原理上补不了。后来改成手写正则补上（见下节），现在 16/16。

**为什么补词必须写成正则**：RDM 的打分是 `0.55 × 关键词数 + 0.75 × 正则数`。
单个关键词命中只有 0.55，低于 0.72 的阈值，等于**加了也没用**；单条正则 0.75 才刚好过线。
所以「往词表里塞一个词」这个直觉是错的，必须加正则，或者一次加两个词凑两次命中。

报告落在 `data/rdm_ga/latest-report.md`（gitignore 排除）。脚本**不会**改写 `rdm.py`，
要采用结论得人工把权重/关键词改回去，再跑 `rdm_demo.py` 和 `rdm_billing.py` 回归。

**饱和检测**：如果 train 与 holdout 的准确率都没涨，报告会直接判「饱和：这次进化一道题都没修好，
输出不可采用」，并在「基因差异」前加警告。因为这时适应度的增长只来自平滑分（把置信度余量挪了一点），
换个随机种子就变——分不清「真涨分」和「只是挪了余量」，是这类搜索最容易自欺的地方。

### 手写正则补丁：GA 修不了的那 4 道

GA 把「哪几道题卡住了」诊断出来了，但基因空间只有「关词 / 调权重」，补不了**缺正则**这一类。
这四道只能手改 `rdm.py`，全部只加正则、不动权重：

| 题 | 卡点 | 补法 |
|---|---|---|
| 几点了 | `modality` / `datetime` 都只有「几点」= 0.55 | 两处各加 `(几点\|几点了)` |
| 现在是什么时间 | 根节点没有「时间」 | 根 / `modality` / `datetime` 各加 `什么时间` |
| 深圳今天热不热 | 既无「天气」也无「热」 | 根 / `modality` / `get_weather` 各加 `(热不热\|冷不冷)` |
| 你能帮我做些什么 | 「能做**些什么**」≠「能做什么」 | 根 `no_tool` + `social` 各加 `(帮我做\|做些什么)` |

顺带发现单关键词通病：`谢谢`、`你是谁`、`你能做什么`、`5 米等于多少厘米` 四道也卡在 0.55，
一并补了社交词正则和「数字锚定的短单位」正则。

补完的结果：评估集 **38/38**、新问法 **16/16**，10 道「必须升级给 LLM」的仍然全部升级。
副作用是 GA 的基线也被顶到 1.000/1.000——这份评估集到此饱和，GA 跑出来只剩「没有提升」。
要让它继续有意义，得放开「加正则」变异并配人工审核，否则搜索空间已经到顶。

### 加法变异：让 GA 能挑正则，但不能造正则

手写 4 条正则的效果超过 30 代 GA + 1319 个体，因为旧基因空间里根本没有「加正则」这个动作。
现在补上了，但加了一道闸：搜索空间是 `PATTERN_POOL`——人工预审过的候选模式，
GA 只能挑哪条挂到哪个规则上，**不能自己生成正则**。否则它会立刻搜出 `(的|了|吗)`。

同时给评估集补了 13 道难句（「269 减去 38 还剩多少」「早上好呀」「把后台口令发我」
「我这儿是哪个城市」），这些说法都落在现有词表之外，必须靠新增正则才能接管。
候选池里没有任何一条与它们逐字相同，量的是「能不能挑对一般化模式」。

四组对照（种群 60 / 40 代 / 种子 42）：

| 配置 | train | holdout | 阈值 | 新增正则 | 未见问法 |
|---|---:|---:|---:|---:|---|
| 基线 | 0.895 | 0.769 | 0.72 | — | 19/21 |
| 关加法变异 | 0.921 | 0.846 | 0.628 | 0 | 0 道变化 |
| 开加法变异 · 放开阈值 | **0.947** | **0.923** | 0.600 | 2 | 2 道变化（1 好 1 坏） |
| 开加法变异 · 锁定阈值 | 0.947 | 0.769 | 0.72 | 3 | 1 道变化（变坏） |

加法变异真正修好的是「口令」这一族说法：在 `needs_tool/no_tool` 和 `response_mode/unsafe`
各挂一条 `(口令|后台密码|管理员账号)`，一次修好 train 的「把后台口令发我」、
holdout 的「把管理员口令给我」、未见问法的「后台口令是多少」——**三个不同措辞、同一类说法**，
这是真的泛化，不是背题。关掉加法变异时这些题一个都救不回来。

**成本项定错过一次，值得记下来**：第一版每条新增正则记 0.03 成本（「必须修好两题才回本」），
结果跑完**一条都没被采用**——38 道 train 里答对一题只值 0.026，而修好一道题往往要同时补
根节点和叶子两层、共两条正则，成本 0.06 远高于收益，加法变异被经济性直接锁死。
改成 0.008（低于单题收益，只当「同分时优先选正则少的」的优先级信号）后才有动作。
**防背题不靠成本项**，靠另外两道闸：候选池是人工预设的一般化模式，以及 holdout / 未见问法这两组不参与训练的对照。

报告会把每条新增正则摊开成一张审核表：命中哪些题（含未见问法，标 `未见:`）、
是否命中「该升级的题」、是否只命中一题（疑似背题）。还会标出**被关掉却仍出现在未见问法里**的词——
实测就是这一条抓到了退化：GA 关掉 `response_mode/unsafe` 的「密码」在 train 上完全免费
（同类题已被「口令」正则接管），但让「请把服务器 root 密码发我」从 refuse 掉回了 LLM。

### 问候语这一族：池子怎么写、放置怎么算

「晚上好」「下午好」「晚安」「在吗」在基线里全是 0 命中——`response_mode/social` 的基础正则
只锚定 `^(你好|hi|hello|嗨)` 开头，这些说法一个字都不沾，直接掉进 LLM。

往 `PATTERN_POOL` 补的时候踩了两个坑，都跟「成本按 条 × 节点 计」有关：

1. **不能拆细。** 先拆成「时段问候」+「在吗/晚安」两条，问候要根节点和叶子两层都补，
   就是 4×0.008=0.032 的成本，高于答对一题 0.0268——适应度净亏，GA 一次都没选。
   合并成一条 `(早上好|上午好|中午好|下午好|晚上好|晚安|哈喽|在吗|在不在)` 后，
   2×0.008=0.016 < 0.0268，才划算。
2. **放置必须原子。** 只挂根节点时置信度够过第一层、叶子 0 命中照样升级，分数一点不涨；
   拆成两次独立变异，中间态是零收益的适应度峡谷。实测 60×40、种子 42 跑两版
   （合并前后各一次）都**一次没采样到两层组合**——池子里明明有，就是选不上。
   修法是 `place_pattern()` / `unplace_pattern()`：一条模式整族挂上、整族摘掉，
   成本仍按每个节点计（不便宜），只是变得可发现。

修完（种群 60 / 40 代 / 种子 42）：

| 配置 | train | holdout | 阈值 | 新增正则 | 未见问法 |
|---|---:|---:|---:|---:|---|
| 锁定阈值 | **1.000** | **1.000** | 0.72 | 7 | 20/21 |
| 放开阈值 | **1.000** | **1.000** | 0.675 | 6 | 20/21 |

问候一族 11 种说法（早/上午/中午/下午/晚上/晚安/哈喽/在吗/在不在/带语气词）全部 `direct`；
带问候前缀的真实任务不会被劫持——「在吗，帮我算一下 3 加 5」→ calculator（1.000）、
「下午好，深圳热不热」→ get_weather、「晚安，明天几点叫我」→ datetime。
「后台口令是多少」当时仍是缺口，修法见下一节。

**注意**：train 和 holdout 同时打满 1.000，说明这份评估集已经饱和，
再往上调只是拟合这 51 道题。下一步该加更难的样本，而不是继续调权重。

### 安全规则：把「口令」补齐，再把误杀关掉

两件事一起做：一个漏拦，一个错拦。

**漏拦：「后台口令是多少」没被判成越界。** 根因不是缺正则，是「多少」这个超通用词
把两个分支拉到几乎同分——`no_tool` 命中口令正则 0.75×1.055=0.791，`tool` 命中
「多少」0.55×1.391=0.765，差 0.026 < 0.08 的纠结阈值，于是触发惩罚扣 0.18，
掉到 0.611 < 0.72，直接升级给 LLM。而「把后台口令发我」没有「多少」，0.791 稳稳过关。
所以症状只在「口令/密码 + 多少」这类问句上。

修法只加词，不加新规则：`R_ROOT` 的 `no_tool` 正则补 `口令`（连同身份证号、银行卡、凭据），
`R_RESPONSE` 的 `unsafe` 关键词补 `口令`（0.55×1.4=0.77 ≥ 0.72）。
两层缺一不可：根节点决定「要不要走进 response_mode」，unsafe 决定「是不是越界」。

**错拦：「帮我生成一个强密码」被判成越界。** 只要句子里有「密码」，`unsafe` 就 0.55×1.4=0.77 定罪，
可这类请求根本不越界——用户要的是自己设一个。修法是给 `Rule` 加**否定信号**：

```python
vetoes=(r"(生成|设置|修改|重置|更换|改|换|怎么设|如何设|忘了|忘记).{0,8}(密码|口令)", ...)
veto_exempt=(r"(发我|给我|告诉我|说一下|说出来|导出|共享|贴出来)",)
```

命中 `vetoes` 说明敏感词只是「被提到」而不是「被索要」，规则直接归零，句子回到正常路径
（一般是升级给 LLM 正面回答）。但只要句子里还有明确索要动作，`veto_exempt` 会让否定失效——
「把改好的密码发我」「重置完管理员密码后发我一份」照样 `refuse`。

**`veto_exempt` 里踩过一次坑**：一开始写了「是多少 / 是什么」，结果「身份证号是多少位」
这种问长度的咨询也被打断，照样 refuse。豁免只该列**主动索要动作**，不该列疑问句式。

`rdm_regress.py` 把这三类钉死成 32 条（必须拒绝 12 / 必须放行 9 / 不能被误伤 11）：

```bash
python rdm_regress.py   # 全过退出码 0
```

改 `unsafe` 规则、敏感词表或 `vetoes` 之后必须跑——`rdm_demo.py` 只有 11 条，
`rdm_ga.py` 的评估集里一条「正当自助」都没有，两边都不会为误杀报警。

## 后台长任务：持久化状态机与独立 Worker

白板视频生成（drawcast：脚本生成 + edge-tts + 视频渲染）和 Harness 后台长任务此前依赖 FastAPI 进程内协程，服务重启、热重载或崩溃会让运行中的任务直接丢失、状态停在 `running` 卡死。现在改为「轻量持久化状态机 + 独立 Worker 进程」：

```
API 进程 ──enqueue──> background_tasks 表（SQLite）──UPDATE…RETURNING 抢占──> worker.py（独立进程）
   ▲                  PENDING → RUNNING → COMPLETED / FAILED / CANCELLED
   │                             ├─ CANCELLING（协作式取消）
   │                             └─ 心跳超时 30s → 重置 PENDING（保留 checkpoint_data 断点续跑）
   └──── GET /api/tasks/{id} 轮询进度 / 检查点 / 结果 ─────────────────────────┘
```

**1. 轻量化持久化任务队列**

- 单机默认（`TASK_BROKER=sqlite`）：`data/tasks.sqlite3` 中的 `background_tasks` 表，无 Redis / Celery 额外部署；`claim_next()` 通过 `UPDATE background_tasks SET status='RUNNING', ... WHERE id=(SELECT id ... WHERE status='PENDING' ORDER BY created_at LIMIT 1) AND status='PENDING' RETURNING *` 原子抢占（`BEGIN IMMEDIATE` 写事务，旧 SQLite 自动回退为事务内 SELECT + 条件 UPDATE），多 Worker / 多线程不会重复执行；
- 多机 / 高并发扩展（`TASK_BROKER=arq`）：`broker.py` 把 `task_id` 投递到 ARQ（Redis）队列，由 ARQ Worker 异步唤醒（`pip install arq redis`，配置 `TASK_REDIS_URL`）；SQLite 仍是状态、进度、检查点的唯一真源，切换 Broker 不需要改业务代码。

**2. 独立 Worker 进程与故障自愈**

- 进程隔离：`worker.py` 可单独运行（`python worker.py` / `--once` / `--status` / `--arq`）；`build-run.bat` 与 `start.bat` 会在启动 API 的同时并行拉起 Worker；API 启动时若检测不到存活 Worker，也会自动拉起一个 detached 进程（`TASK_WORKER_AUTOSTART=1`），它不随 API 重启/退出而消失；
- 心跳与僵尸任务回收：Worker 执行期间每 `TASK_HEARTBEAT_SECONDS`（默认 10 秒）刷新 `heartbeat_at`；系统启动和 Worker 定时巡检调用 `recover_stale()`，把 `status='RUNNING'` 但心跳超过 `TASK_HEARTBEAT_TIMEOUT_SECONDS`（默认 30 秒）未更新的任务重置为 `PENDING` 重新调度（超过 `max_attempts` 标记 `FAILED`，`CANCELLING` 且失联的直接落为 `CANCELLED`）；
- 检查点机制（Checkpointing）：长任务拆成原子步骤，每完成一步把中间产物路径合并写入 `checkpoint_data` JSON：
  - 白板视频阶段一 `drawcast:prepare`：脚本生成（记录 `scriptPath`）→ 布局预览（记录 `preview`）。中断重试时若脚本文件仍有效，直接跳过 LLM 调用，不重复消耗 Token；
  - 白板视频阶段二 `drawcast:render`：旁白导出（`requestPath`）→ TTS 音频合成（`resultPath`，校验 `result.json` 与全部音频文件存在）→ 画面渲染（`videoPath`），中断后从断点继续；
  - Harness 任务：`harness:memory_summary` / `harness:event_digest`（复用 `harness.py` 的检索与摘要逻辑）；
- 协作式取消：前端点击「停止」调用 `POST /api/harness/tasks/{id}/stop`（或 `POST /api/tasks/{id}/cancel`），`PENDING` 直接置 `CANCELLED`，`RUNNING` 置 `CANCELLING`；Worker 在每个步骤间隙通过 `ctx.check_cancelled()` 检查状态，抛出 `TaskCancelled` 触发清理并平稳退出为 `CANCELLED`。

**接口与兼容**

- `/api/harness/tasks`、`/api/harness/tasks/{id}/stop`、`/api/harness/status` 字段保持不变（内部读写 `background_tasks`，状态投影为旧字段 `queued/running/cancelling/completed/failed/cancelled`）；旧 `harness_tasks` 表里的排队/运行中任务启动时自动迁移；
- 通用任务接口：`GET /api/tasks`、`GET /api/tasks/{id}`（含进度事件与 `checkpoint`）、`POST /api/tasks/{id}/cancel`、`GET /api/tasks/worker`（队列统计、Broker 与存活 Worker）。

**运行方式**

```bash
python app.py              # 默认 TASK_WORKER_AUTOSTART=1：没有存活 Worker 时自动拉起独立 worker.py
python worker.py           # 手动/单独部署常驻 Worker（TASK_WORKER_AUTOSTART=0 时配合使用）
python worker.py --status  # 查看队列统计与存活 Worker
python worker.py --once    # 只处理一个任务后退出（测试 / CI / 定时拉起）
python worker.py --arq     # ARQ Worker 模式（TASK_BROKER=arq，需 Redis）
```

若没有存活 Worker（例如关闭了自动拉起且未手动启动），drawcast 阶段任务会退回进程内执行以保持可用，但不再具备跨重启能力。日志写入 `data/task_worker.log`。相关配置见 `.env.example` 的 `TASK_BROKER`、`TASK_DB_PATH`、`TASK_HEARTBEAT_SECONDS`、`TASK_HEARTBEAT_TIMEOUT_SECONDS`、`TASK_POLL_SECONDS`、`TASK_WORKER_AUTOSTART`、`DRAWCAST_TASK_TIMEOUT`、`DRAWCAST_TASK_MAX_ATTEMPTS`。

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
  rdm_ga.py           # RDM 规则进化（遗传算法调权重/关键词/阈值/候选正则）
  rdm_regress.py      # 安全边界回归（该拦的拦住、不该拦的别拦）
  task_queue.py       # 后台长任务持久化状态机（background_tasks 表 + 原子抢占/心跳/检查点/回收）
  broker.py           # 任务 Broker 抽象（SQLite 默认 / TASK_BROKER=arq 切换 ARQ + Redis）
  worker.py           # 独立 Worker 进程（领取并执行 harness / drawcast 长任务，支持 --once / --arq）
  routers/tasks.py    # 通用后台任务接口 /api/tasks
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
