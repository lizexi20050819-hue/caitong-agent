# 财通Agent — A 股 LLM 投研助手

自研 **LLM Agent**：用户用自然语言提问，Agent 自主编排工具拉取真实数据，支持多轮追问，输出 Markdown 研报式结论。

投研维度与 fetcher 设计**参考** [UZI-Skill](https://github.com/wbh604/UZI-Skill)，主应用独立实现，**运行时不会调用** `skill/` 目录。

| 层级 | 技术 |
|------|------|
| 后端 | Python 3.11 + FastAPI + Function Calling（DeepSeek / OpenAI 兼容） |
| 工具层 | LangChain `@tool`，13 个领域工具 |
| 数据 | 东方财富直连为主 + 新浪/腾讯备用（`backend/app/services/fetchers/`） |
| 前端 | **Vue 3 + Vite**（主）；Streamlit（旧版保留） |
| 会话 | SQLAlchemy + PostgreSQL / SQLite，支持访客对话绑定账号 |

> 本项目为研究辅助工具，不构成任何投资建议。

---

## 部署与迁移

直接启动 Python 且未配置 `DATABASE_URL` 时使用 SQLite。首次访问时在原库创建新表并导入旧会话，保留旧表。升级前先停写，使用 SQLite 备份工具备份数据库。原表不再接收新消息，恢复旧版程序不会自动同步升级后的写入。

### 本机 Docker 环境

已配置 PostgreSQL 时，在仓库根目录执行以下命令。服务列表应包含 `postgres`、`redis`、`backend`、`worker` 和 `frontend`。

```powershell
docker compose config --services
docker compose up -d --build --wait
docker compose ps
```

配置 `FRONTEND_BIND=127.0.0.1:80` 后打开 [http://127.0.0.1](http://127.0.0.1)。访客历史与浏览器及主机名关联，请保持原有主机名。Docker 和单独启动的 Python 可能连接不同数据库，切换前请检查配置。

默认使用 DeepSeek V4.1 Flash（`DEEPSEEK_MODEL=deepseek-flash`），工具调用和流式审查使用非思考模式。模型标识见 [DeepSeek 官方说明](https://api-docs.deepseek.com/zh-cn/news/news260910/)。

### PostgreSQL

- 独立部署时配置 `DATABASE_URL`，在项目根目录执行 `python -m alembic upgrade head`，再执行 `python -m scripts.migrate_sessions data/sessions.db`。全新安装可跳过导入。
- Compose 部署时在服务器 `.env` 配置长随机十六进制 `POSTGRES_PASSWORD` 和 `COMPOSE_FILE=docker-compose.yml:docker-compose.postgres.yml`（Windows 使用分号分隔）。停掉旧服务后执行 `docker compose up -d --build`。后端启动前会升级表结构并导入挂载的 SQLite 文件。保留这两项配置，避免后续发布切回 SQLite。
- 旧库按会话 ID 导入，重复导入不会覆盖新数据或恢复已删除记录。新版 SQLite 含账号、登录和额度等信息，只允许一次性复制到空 PostgreSQL 库。迁移时保持源库停止写入，不支持双向同步。导入失败会回滚该次导入。核对会话及账号后再开放写入。
- 生产环境应在 HTTPS 入口设置 `COOKIE_SECURE=true`、`CORS_ORIGINS=https://实际域名`。Compose 后端仅供内部 Nginx 访问，勿将信任转发头的后端端口直接公开。存活检查为 `/health`，后端数据库就绪检查为 `/ready`。

### 账号与用量

Vue 侧栏提供注册、登录和退出。用户名为 3–32 位英文、数字或下划线，忽略大小写。密码 10–128 位。登录或注册会绑定当前访客的全部对话。登录令牌 30 天有效，退出时撤销。接口为 `POST /api/auth/register`、`POST /api/auth/login`、`POST /api/auth/logout` 和 `GET /api/auth/me`。

默认每 IP 每分钟 120 次分析相关写请求、10 次登录或注册请求。每日每访客 5 次、每账号 50 次分析，访客另有每 IP 每日 30 次执行请求限制。固定窗口以 UTC 零点重置，同一身份最多并行 2 次，同一对话仅 1 次。已受理的任务即使失败也计入额度。单次最长 900 秒。配置项见 `.env.example`。监控未设置令牌时返回 403。

流式客户端以 `done.response` 为最终正文，`delta` 仅供预览。模型须返回正常停止标识及 `[DONE]`。中断或截断时不保存残缺结论，使用原对话的 `POST /api/chat/{id}/stream` 可重新执行待回答的问题。

## 第二阶段 · 后台分析与恢复

Vue 提交问题后可以选择“后台运行”，从历史列表重新打开即可查看进度。同一标签页刷新后会尝试恢复当前会话。网络断开时，页面从最后收到的完整事件继续读取，最多自动重连 5 次。“取消分析”会终止任务，已发给供应商的请求仍可能产生费用。失败、取消或超时后可以重新生成，重新生成会另计一次额度。访客有未完成任务时请先完成或取消，再登录或注册。

### 运行方式

- 第一次从旧版升级前先检查没有进行中的任务并备份 PostgreSQL。使用上面的 Compose 命令会自动执行迁移 `0002`。Redis 仅在容器网络内开放，启用 AOF。数据库记录任务和事件，Redis 队列仅传递任务 ID。
- 独立运行时，API 和 Worker 共用 `DATABASE_URL` 和 `REDIS_URL`，升级数据库后另起 `python -m backend.app.worker`。不配置 Redis 时 API 进程直接执行任务，供单进程开发使用。
- 默认每个 Worker 同时执行 3 个任务（`WORKER_CONCURRENCY`）。`RUN_TIMEOUT_SECONDS` 默认 900 秒，包含排队时间。Worker 每 4 秒核对待处理任务，Redis 丢失队列后会自动补投。运行中丢失心跳超过 45 秒的任务标为失败，避免自动重复调用付费模型。
- `/ready` 检查数据库。可通过 `docker compose ps` 和 `docker compose logs --tail 50 worker` 排查积压。带 Bearer 令牌的 `GET /api/metrics` 返回最近一次 Worker 快照，多实例时仅展示最近上报的实例。

### 任务接口

请求沿用访客或登录 Cookie。提交时建议传入唯一的 `Idempotency-Key`（最长 128 字符）。同一身份和同一请求重试时复用任务，内容不同返回 409。删除会话会清除关联任务的事件和幂等记录。

| 接口 | 用法 |
|---|---|
| `POST /api/runs` | 新对话传 `{"message":"分析贵州茅台"}`，追问再传 `conversation_id`，重试仅传 `conversation_id`。返回 202 和任务信息 |
| `GET /api/runs/{run_id}` | 返回状态、用量及结束后的结果。状态为 queued、running、succeeded、failed、cancelled 或 timeout |
| `GET /api/runs/{run_id}/events` | SSE 事件从 1 编号，使用 `?after=序号` 或 `Last-Event-ID` 从下一条继续，两者取较大值 |
| `POST /api/runs/{run_id}/cancel` | 取消排队或运行中的任务，重复调用返回现有状态 |
| `GET /api/chat/{conversation_id}` | 恢复历史及 `active_run_id`，有活动任务时可重新订阅 |

`usage` 包含调用次数、输入和输出 token 数、未报告完整用量的调用数 `unreported` 及估算费用 `estimated_cny`。费用估算见第三阶段说明。

### 验证

在项目根目录执行 `python -m pytest -q`、`node --test frontend-vue/src/utils/runStream.test.js` 和 `npm --prefix frontend-vue run build`。在独立本机测试环境执行 `python scripts/benchmark_runs.py --port 18764 --runs 24 --clients 8`，端口替换为测试前端端口。脚本用本地规则可直接回复的问题验证排队、幂等重试、事件与历史一致性，最后删除创建的测试会话。测试消耗访客额度，结果仅衡量任务链路，不代表真实投研耗时。

## 第三阶段 · 可核对的投研数据

已启用 PostgreSQL 的环境执行 `docker compose up -d --build --wait`。本次沿用已有的消息及事件 JSON，不需要新增表。已有报告不回填来源。单独运行 Python 且不设置 `REDIS_URL` 时只使用本地缓存。

### 股票数据排查

运行 `docker compose exec -T worker python -m scripts.audit_feeds 600519` 可在执行分析的容器内检查 8 个股票工具。将代码替换为其他 A 股代码即可复查。命令会访问公开数据接口，沿用应用缓存，输出字段、来源、耗时及警告，不调用模型。排查时请区分接口采集时间和交易日期，并查看备用源是否已补齐字段。

- 五年估值使用东方财富逐日 PE(TTM) 和 PB(MRQ)，按正值样本中低于最新值的比例计算分位。行情 PB 单独展示。周末显示周五行情时会标注休市。
- 行业排名按同一交易日、同一行业的总市值计算。行业 PE 同时提供正值样本数、均值和中位数。旧报告中的固定行业增速、生命周期和 TAM 已停用，历史消息保留原文。
- [贵州茅台数据核查记录](docs/data-audit-600519.md)列出了旧字段缺失的原因和复查结果。

### 报告与校验

- 新报告下方的“数据依据”按工具和标的展示标量字段、上游域名、采集时间、缓存状态和缺失项。采集时间、行情时间和财报截止日含义不同。来源记录反映该工具请求过的接口，具体价格以“报价来源”为准。
- 11 个行情、ETF 和投研数据工具接入校验。代码搜索与投资人评审不作为原始金融数据。股票行情同时尝试东方财富与腾讯，优先采用时间较新的有效报价。两源价差超过 1% 时提示复核，若无法按时间区分则放弃该实时价。仅取得历史 K 线时标明复权收盘价。ETF 缺少可靠参考净值时不计算溢价。
- 只按年报截止日匹配利润表和资产负债表，跨年缺口不计算同比。ROE 使用归母净利润除以期末总权益，口径不同于加权平均 ROE。缺少投入资本等数据时不由 ROE 推算 ROIC。资金净流入窗口不完整时留空。
- 完成事件和任务结果中的 `evidence.snapshots` 随最终回复保存，历史接口也返回该字段。系统对明确表述的最新价、涨跌幅、PE(TTM)、PB、ROE、净利率和毛利率作数字比对。冲突或缺乏支持时显示“数字待复核”，保留原文。该规则不理解完整语义，不能可靠覆盖区间、表格、不同年度、预测或多标的比较。请以最终回复为准，流式预览尚未经过核对。

### 缓存和刷新

- 交互式代码查询优先读取本地 `data/stock_list.json` 和 `data/fund_list.json`，更新文件后自动重载。未命中时向腾讯财经查询单个名称或代码，成功的查询在进程内缓存 6 小时。需要刷新完整名单时另行执行 `python scripts/refresh_stock_lists.py`，对话不再等待全市场下载。
- 页面通过 `progress` 事件显示分析阶段。证券查询最多等待 6 秒，其他单项工具最多等待 35 秒，超时会将缺失信息反馈给模型。等待 SSE 响应超过 20 秒或连续 35 秒没有收到数据及心跳时，页面从上次事件编号重新连接。

金融接口先查进程内缓存和 Redis，再按请求参数合并并发读取。Redis 出错时仍可直接请求上游。内存和 Redis 都保留原采集时间。上游失败时最多额外复用一个缓存周期且不超过 1 小时，过期回退会在报告中标明。Redis 存放公共行情响应，使用 `caitong:feed:v3:` 前缀，与任务队列共用实例，部署时需监控内存使用量。

可在 `.env` 设置 `WARM_TICKERS=600519,000001`，留空时关闭预热。Worker 在北京时间周一至周五 09:30–11:30、13:00–15:00 约每 30 秒刷新一次，最多 10 个代码。时段按工作日近似，不含完整交易所休市日历。

### 模型费用和软预算

[DeepSeek 价格表](https://api-docs.deepseek.com/zh-cn/quick_start/pricing/) 核对于 2026-12-19。默认 `deepseek-flash` 每百万 Token 高峰缓存命中输入 0.04 元、未命中输入 2 元、输出 8 元，空闲时段减半。北京时间周一至周五 09:00–12:00、14:00–18:00 按高峰估算，法定节假日可在 `LLM_HOLIDAYS` 填写逗号分隔的 YYYY-MM-DD 日期，默认未填写。按调用结束时刻计价。缺少命中数时按未命中估算，缺少完整用量时不计入估算。真实扣费以供应商账单为准。

| 配置项 | 默认值 | 作用 |
|---|---|---|
| `LLM_PRICE_CACHED_PER_M` | 0.04 | Flash 高峰缓存命中输入单价 |
| `LLM_PRICE_INPUT_PER_M` / `LLM_PRICE_OUTPUT_PER_M` | 2 / 8 | Flash 高峰未命中输入及输出单价，其他模型按这两项固定计价，需按套餐自行调整 |
| `RUN_LLM_CALLS` | 24 | 单次分析最多发起的模型调用数 |
| `RUN_TOKEN_LIMIT` | 200000 | 已报告输入和输出总量达到阈值后停止发起新调用 |
| `RUN_COST_CNY` | 2 | 估算金额达到阈值后停止发起新调用 |

在途请求仍可能使总量超出阈值。离线执行 `python -m pytest -q tests/test_phase3.py` 检查价格精度、财报对齐、缓存、计费、报告与历史一致性。其中 168 个参数组合用于测试数字比对，与 41 条工具评测契约分开统计。

## 踩坑日志

| 日期 | 模块 | 现象 | 原因 | 处理 |
|------|------|------|------|------|
| 2026-06-10 | 上下文压缩 | 首诊 4 轮工具拉完后，**第一次追问**就触发压缩；追问「ROE / 股息率具体多少」时数字不准或让 Agent 重复调工具 | ① 保留窗口仅 **3 轮**，典型完整首诊正好 **4 轮**，累计 >3 即压；② 摘要仅 **200 字**，输入节选 **400 字符/条**，财务类 tool JSON（近 2000 字）信息损失大；③ 与 System Prompt「追问优先用已有 tool 结果」冲突 | **方案 B**（`agent.py`）：`MAX_TOOL_ROUNDS_KEPT` **3→5**（首诊 4 轮 + 1 次追问内不压）；`SUMMARY_MAX_CHARS` **200→600**；`TOOL_SNIPPET_CHARS` **400→800**；`MAX_TOOL_SNIPPETS` **8→12**。基准见下文「上下文压缩 → 效果」 |
| 2026-06-16 | 流式输出 | 用户发消息后等 30-90s 才有完整回复，期间只显示「思考中…」 | Agent 全流程（Plan → 多轮工具 → Verify → 格式修正）全部完成后一次性返回 JSON，前端无中间进度 | 新增 SSE 流式端点（`/api/chat/{id}/stream`、`/api/chat/stream/continue`），保留原 REST 端点兼容。`llm.py` 新增 `async_stream_llm()` 用 httpx.stream() 调用 DeepSeek；`agent.py` 新增 `_run_chat_loop_stream()` 将 Plan/工具/推理进度以 SSE 事件实时推送，最终结论逐 token 流式输出；`App.vue` 改用 ReadableStream 消费 SSE，增量渲染 Markdown。跳过 Verify + Format enforcement（省 10-20s），靠 System Prompt 保证输出质量 |
| 2026-06-16 | 追问记忆 | 同一对话里追问同一支股票（如「贵州茅台现在能买吗」），Agent **重新调用 resolve_stock_code → 全量拉数据**，完全忽略上轮已获取的数据 | System Prompt 内部指令冲突：「你必须先调用 resolve_stock_code」（强制）vs「追问优先用已有 tool 结果」（弱建议）。LLM 优先服从强制指令，每次都重新 resolve 触发全量链条。Plan Prompt 也未检查已有数据 | ① System Prompt「确定标的」拆为三种场景：首次分析（resolve）/ 追问同一标的（**禁止 resolve**，直接复用）/ 切换标的（重新 resolve）；追问行改为「**禁止调用工具**」。② Plan Prompt 新增「第一步：检查上下文已有数据」。③ Plan 注入时追加 `⚠️ 上下文已有该标的的代码和工具数据` 提醒。④ `_needs_plan` 阈值 24→80 字符，追问时更激进跳过 Plan |
| 2026-06-16 | 数据源迁移 | akshare 接口频繁超时、版本升级导致函数名/列名变动；baostock 需登录且仅覆盖 K 线 | akshare 本质是爬东方财富网页再封装，baostock 功能有限。两套依赖增加维护负担 | **全部替换为东方财富 HTTP API 直连**。改动 14 个文件：`utils.py` 新增 `em_kline`/`em_realtime`/`em_datacenter` 等 10 个东方财富 API 封装函数；12 个 fetcher + `market_data.py` + `tools.py` 全部改为直连 push2/datacenter API。删除 `akshare`/`baostock` 依赖。结果：零年费、响应更快、覆盖完整（含实时 ETF 折溢价/IOPV），55 个测试全部通过 |
| 2026-06-17 | 数据源全面修复 | ① `resolve_stock_code("贵州茅台")` 找不到；② 代码 `600519` 返回 `security_type:unknown`；③ ROE/净利率/毛利率/营收增速/负债率全部为空；④ PE/PB/行情/K线/资金流全挂 | **A. 股票列表分页不足**：东方财富 clist API 无视 `pz=600`，实际每页只返回 100 条，9 页 ×100 = 900 只股票，贵州茅台在第 24 页永远取不到。翻页扩至 60 页，加延时重试防反爬。**B. 财务 API 整体迁移**：数据中心废弃 `RPT_DMSK_FN_MAININDICATOR`（主指标）和 `RPT_DIVIDEND_HISTORY`（分红），改用 `RPT_DMSK_FN_INCOME`（利润表）+ `RPT_DMSK_FN_BALANCE`（资产负债表）按 `REPORT_DATE` 对齐自行计算 ROE/净利率/毛利率/ROIC；分红改用 F10 `BonusFinancing/PageAjax`。**C. K线字段缩减**：push2 K线 API 不再返回 f116(市值)/f162(PE)/f167(PB)，`EM_KLINE_FIELDS2` 从 14 字段减至 11 字段，PE/PB 改为从实时 API 获取。**D. PE/PB 缩放修复**：`_em_parse_num` 阈值 `v>10000` 才除以 divisor，导致 PE=14.25（原始 1425）不被缩放返回 1425。PE/PB 改用 `to_num()/100` 直接换算。**E. 资金流 + 支撑阻力位重写**：原 4 个数据中心 API 全部废弃，每日资金流向改用 push2his `fflow/daykline`（主力/超大单/大单/中单/小单净流入），北向资金/股东人数/限售解禁改用 F10 `ShareHolderResearch/PageAjax`。新增 `get_support_resistance` 工具（均线/布林带/枢轴点/高低点）。**F. push2 域名被封 → 腾讯备用源**：push2.eastmoney.com 被网络层封禁（ConnectionError），`em_kline`/`em_realtime` 新增腾讯财经 API（`web.ifzq.gtimg.cn`）自动降级切换 | 6 个文件：`utils.py`（分页+字段+缩放+腾讯备用）、`fetch_financials.py`（重写）、`fetch_capital_flow.py`（重写+支撑阻力位）、`tools.py`（新增工具+代码查找到实时 API 回退+分红标签修正） |
| 2026-08-13 | push2/push2his 仍被封 → 新浪备用源 | 实测 push2/push2his 域名级封锁（TCP 可连、TLS 握手后被掐、换 IP 无效；datacenter/F10/腾讯均通）。资金流向、行业、同行对比、ETF 折溢价返回空；股票列表回落至 6-17 本地缓存，新股解析不到；且 `safe_fetch` 静默吞错，LLM 可能拿空数据编结论 | **A. 资金流向 → 新浪**：`MoneyFlow.ssl_qsfx_lscjfb`（r0_net~r3_net 四档 + 主力=超大+大单，日频全历史，一次请求拿全），`_parse_sina_flow_rows` 纯函数可测。**B. 股票/基金列表 → 新浪**：`Market_Center.getHQNodeData`（node=hs_a / etf_hq_fund，100/页分页），成功后写回 `data/stock_list.json`/`fund_list.json` 保持离线缓存新鲜；新增 `scripts/refresh_stock_lists.py` 定时刷新。**C. 系统提示词**：新增「数据缺失必须明说」规则（结果为空/error/failed/null 时须写明该数据不可用，禁止编造）。**D. NO_PROXY 补上 gtimg.cn**（腾讯备用源此前会走系统代理） | `utils.py`（新浪 helper + 列表重写 + 缓存写回）、`fetch_capital_flow.py`（资金流重写）、`data/prompts/system.md`、`scripts/refresh_stock_lists.py`（新增）、`tests/test_sina_fetchers.py`（新增 8 测试，63 个全过）。行业/同行/ETF 折溢价（仍依赖 push2）待后续处理 |

---
## 架构概览

```text
用户浏览器（Vue SPA）
       │  /api/* 同源（开发：Vite proxy；生产：Nginx 反代）
       ▼
  FastAPI 后端 :8001
       │
       ▼
  Agent 循环（首轮最多 6 轮，追问 4 轮）
  ┌──────────────────────────────────┐
  │  📋 计划 → LLM 推理 → 选择工具   │
  │              ↓                   │
  │        执行工具 → 结构化数据      │
  │              ↓                   │
  │        LLM 综合 → 草稿结论        │
  │              ↓                   │
  │        🔍 自检验证 → 修正输出     │
  └──────────────────────────────────┘
       │
       ▼
  PostgreSQL / SQLite（会话、消息、执行记录）
```

**Agent 能力：**

- 名称/简称 → 代码解析（个股 / 场内基金）
- 个股：行情、财务、估值分位、行业、北向资金、研报、龙虎榜
- ETF：成交行情、持仓穿透、复权价格表现
- 投资人评审：巴菲特、格雷厄姆、段永平、彼得林奇、张坤、赵老哥、利弗莫尔、达里奥
- 多轮追问：基于上下文增量回答，不重复整篇报告
- **自检验证**：结论输出前审查数据支撑、内部一致性、评分合理性，修正后再输出
- **上下文压缩**：多轮追问时自动将早期工具结果提炼为摘要，控制 token 消耗（详见下文）

---

## 上下文压缩

多轮追问时，历史 `tool` 返回会快速撑大 LLM 上下文。Agent 在每次进入对话循环前自动压缩早期轮次，在保留关键信息的同时降低 token 成本。

### 机制

实现位于 `backend/app/services/agent.py`（`_compact_context` / `_build_compaction_summary`）：

| 规则 | 说明 |
|------|------|
| 触发条件 | 历史工具轮次 **> 5**（一轮 = 一次带 `tool_calls` 的 assistant 消息） |
| 保留策略 | **最近 5 轮** tool 结果完整保留 |
| 压缩方式 | 更早轮次由 LLM 提炼为 **600 字以内**摘要（输入节选 800 字符/条，最多 12 条），写入 `messages` |
| 单条 tool 上限 | 写入上下文时单条结果最高 **2000 字符**（`_execute_tools` 截断） |
| 持久化 | 压缩后的 `messages` 写回 `data/sessions.db` 的 `messages_json` |
| 有损性 | 早期原始 tool JSON 被替换后不可恢复，仅保留摘要中的关键数字 |

压缩后 LLM 仍能「看到」摘要（作为普通 `user` 消息），无需额外工具调用；前端 thinking 会显示 `📦 上下文压缩：…`。

### 效果（基准测试）

运行 `python scripts/benchmark_context_compaction.py` 实测（2026-06-10，内置 token 估算器；与 `tiktoken/cl100k_base` 趋势一致）。模拟真实 tool 体积（单条最高 2000 字符，与 `_execute_tools` 一致），摘要 LLM 调用在基准中用固定 mock 替代。

**触发压缩的场景平均：全量上下文约省 27.0% token（约 1643 tokens/次）；被压缩的历史片段约省 92.2% token。**

| 场景 | 工具轮次 | 压缩前 tokens | 压缩后 tokens | 节省 tokens | 全量节省 | 被压缩片段节省 |
|------|----------|---------------|---------------|-------------|----------|----------------|
| 阈值内（不触发） | 5 | 3,712 | 3,712 | 0 | 0% | — |
| 轻度 | 6 | 4,670 | 4,304 | 366 | 7.8% | 80.4% |
| 中度 | 7 | 5,481 | 4,157 | 1,324 | 24.2% | 93.7% |
| 重度 | 10 | 7,391 | 4,307 | 3,084 | 41.7% | 97.2% |
| 首诊 4 轮 + 追问 1 轮 | 5 | 3,903 | 3,903 | 0 | 0% | — |
| 首诊 4 轮 + 追问 3 轮 | 7 | 5,008 | 3,716 | 1,292 | 25.8% | 93.6% |
| 首诊 4 轮 + 追问 5 轮 | 9 | 5,946 | 3,126 | 2,820 | 47.4% | 96.9% |
| 首诊 4 轮 + 每轮 3 工具 | 6 | 6,338 | 5,366 | 972 | 15.3% | 91.6% |
两个百分比的含义：

- **全量上下文节省**：整份 `messages`（含 system、最近 5 轮、用户消息）送入 LLM 前后的 token 变化。
- **被压缩片段节省**：仅「第 5 轮以前」那段历史 → 替换成摘要后的缩减比例（通常 90%+）。

对话越长、tool 轮次越多，全量节省越明显；最近 5 轮始终不压，保证首诊 4 轮 + 1 次追问内不触发压缩。

### 如何复现测试

```powershell
# 查看完整基准报告（多场景对比表）
python scripts/benchmark_context_compaction.py

# 可选：精确 token 计数（需能 pip install tiktoken）
pip install tiktoken
python scripts/benchmark_context_compaction.py

# 自动化断言（阈值、压缩率下限等，无需网络）
python -m pytest tests/test_compaction_benchmark.py -v
```

相关文件：

| 文件 | 用途 |
|------|------|
| `scripts/benchmark_context_compaction.py` | 基准测试主程序，输出各场景 token/字符节省百分比 |
| `tests/test_compaction_benchmark.py` | pytest：验证触发阈值、压缩率下限 |
| `tests/test_agent.py` | 验证压缩逻辑（摘要写入 messages、保留最近 N 轮） |

---

## 工程化：缓存 · 可观测性 · 评测

Demo 与系统的差别不在功能多少，而在这三件事：同样的数据会不会重复拉、出了问题能不能看见、
改了 Prompt 之后怎么知道是变好还是变坏。

### 1. 缓存 / 重试 / 熔断

实现位于 `backend/app/services/fetchers/cache.py`。所有上游请求收敛到 `utils._request_json()`
一个出口，在 HTTP 边界统一治理，12 个 fetcher 无需改动即自动受益：

| 机制 | 策略 |
|------|------|
| TTL 缓存 | 按 endpoint 语义分级：实时行情交易时段 10s、周末或盘外 60s、K线/资金流 5min、财报 1h、股票列表 6h |
| 重试 | 5xx / 连接重置等瞬时错误指数退避重试 1 次；**超时不重试**——重试被封的域名只会让等待翻倍 |
| 熔断 | 按 host 计数，连续 3 次失败开闸 60s，期间直接短路返回 |

熔断器**按 host 隔离**：`push2.eastmoney.com` 被封时，`datacenter.eastmoney.com` 仍应正常工作，
用一个全局 "eastmoney" 熔断器会把健康的数据源一起拖死。

实测（模拟上游单次 200ms，20 次相同请求，`scripts/benchmark_resilience.py`）：

| 场景 | 改造前 | 改造后 | 提升 |
|------|--------|--------|------|
| 重复请求去重 | 4006ms / 20 次上游 | 201ms / 1 次上游 | **20×**，命中率 95% |
| 上游全超时 | 4008ms / 20 次尝试 | 603ms / 3 次尝试 | **7×**，短路 17 次 |
| 抖动重试 | 直接失败 | 自动重试成功 | 5 次调用全部恢复 |

### 2. 可观测性

配置 `METRICS_TOKEN` 后，`GET /api/metrics` 一次返回三类信息，无需部署 Prometheus：

- **工具**：每个工具的调用次数、错误率、P50/P95/max 耗时（按 P95 倒序）
- **LLM**：调用次数、错误率、prompt/completion token、估算成本（元）
- **数据源**：缓存命中率、各 host 熔断状态

```bash
curl -s -H "Authorization: Bearer $METRICS_TOKEN" http://127.0.0.1:8001/api/metrics | python -m json.tool
```

成本按 DeepSeek 价目估算，可用 `LLM_PRICE_INPUT_PER_M` / `LLM_PRICE_OUTPUT_PER_M` 覆盖。

### 3. 评测

41 条标注样本（`eval/golden.jsonl`），覆盖行情、财务、估值、资金、行业、研报、ETF、
投资人评审、边界拒答、追问十类。

**评的是工具选择，不是文风**——LLM 措辞不可复现，但「问 ROE 时有没有调 `get_financials`」
是稳定、可复核的信号；不拉数据就下结论，等于凭空编造。

| 模式 | 命令 | 是否需要 Key |
|------|------|--------------|
| 契约校验 | `python scripts/run_eval.py` | 否，CI 每次跑 |
| 真实评测 | `python scripts/run_eval.py --mode live` | 是 |

契约模式校验样本引用的工具名与返回字段是否真实存在，防止评测集与代码脱节；
live 模式输出覆盖率、完整召回率、顺序正确率、平均多余调用，低于 85% 退出码非 0。

#### 实测结果（37 条非追问样本，deepseek-chat）

| 指标 | 数值 |
|------|------|
| 工具覆盖率 | **100%**（期望工具全部被调用到） |
| 完整召回率 | **100%**（37/37 条无漏调用） |
| 顺序正确率 | **100%**（按首次出现顺序） |
| 平均多余调用 | 0.78 个/问 |
| 平均重复调用 | 0.16 个/问 |

覆盖 26 种不同的工具序列，说明模型确实按问题在选工具，而不是固定流水线。

#### 评测驱动的一次真实优化

第一版评测跑出 5 条样本「顺序不正确」，一查发现是 `resolve_stock_code` 在**同一个问题里被调了两次**、
`get_etf_holdings` 连调 3 次。顺着这条线做了三步：

1. **加同轮去重**：同一轮响应里出现完全相同的 `(工具, 参数)`，只执行一次、其余复用结果。
2. **重测发现拦不到**——抓参数才看清，重复调用的**参数并不相同**（先按名称 `五粮液`、再按代码 `000858`；
   「半导体ETF」有 3 只候选，模型挨个试）。同参去重命中 0 次。
3. **改提示词约束歧义**：名称有歧义时只取最匹配的一只并注明代码，禁止逐个尝试。

结果：工具调用总数 **104 → 99**，重复调用 **8 → 6**，多余调用 0.86 → 0.78。
剩下的 6 次是「名称 + 代码各 resolve 一次」的防御性复核，成本极低（内存查表，无网络），暂不处理。

这轮下来最有价值的产出不是那几个百分点，而是**先量化、再归因、最后才改**的顺序——
如果一开始就凭直觉去做同参去重，会写一堆永远不会命中的代码。

---

## 功能与 API

| 模式 | 接口 | 说明 |
|------|------|------|
| 一次性分析 | `POST /api/analyze` | 单轮完整分析 |
| 多轮（Vue 推荐） | `POST /api/chat/begin` → `POST /api/chat/{id}/stream` | 先发问落库，再跑 Agent；侧栏即时显示「生成中…」 |
| 多轮（单请求） | `POST /api/chat/start` | 创建 + 跑 Agent 一步完成（Streamlit 兼容） |
| 追问 | `POST /api/chat/stream/continue` 或 `POST /api/chat/continue` | 传入 `conversation_id` |
| 历史列表 | `GET /api/chat/list` | **仅当前账号或访客**的对话 |
| 加载历史 | `GET /api/chat/{id}` | 含 `status`: `pending` / `ready` / `failed` |
| 删除 | `DELETE /api/chat/{id}` | |
| 健康检查 | `GET /health` | |
| 运行指标 | `GET /api/metrics` | 工具耗时 P50/P95、LLM token 成本、缓存命中率、熔断状态 |

匿名访客通过 HttpOnly Cookie 区分。账号登录后，服务端依据会话令牌验证身份并检查对话归属。

**输入示例：**

- `分析一下贵州茅台`
- `沪深300ETF 值得买吗`
- `600519 北向资金怎么看`（追问）

---

## 本地开发

### 环境要求

- Python 3.11+
- Node.js 22.12+（Vue 前端）
- **必须配置 LLM API Key**

### 安装

```powershell
git clone https://github.com/lizexi20050819-hue/caitong-agent.git
cd caitong-agent

python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
copy .env.example .env
```

编辑 `.env`（至少一种 LLM）：

```env
LLM_PROVIDER=deepseek
DEEPSEEK_API_KEY=你的key
DEEPSEEK_MODEL=deepseek-flash
```

Vue 依赖：

```bash
cd frontend-vue
npm install
```

### 启动

**一键（Windows）：**

```powershell
.\scripts\run_all.ps1
```

**分别启动：**

```powershell
# 终端 1 — 后端
.\scripts\run_backend.ps1

# 终端 2 — Vue
.\scripts\run_frontend_vue.ps1
```

**手动：**

```powershell
$env:PYTHONPATH = (Get-Location).Path
python -m uvicorn backend.app.main:app --host 127.0.0.1 --port 8001
```

```bash
cd frontend-vue && npm run dev
```

| 地址 | 用途 |
|------|------|
| http://localhost:5173 | Vue 前端 |
| http://127.0.0.1:8001/health | 健康检查 |
| http://127.0.0.1:8001/docs | Swagger API 文档 |

Streamlit 旧版：`streamlit run frontend/streamlit_app.py`（通常 http://localhost:8501）

### 测试

```powershell
.\.venv\Scripts\python.exe -m pytest
```

共 143 个测试，覆盖 Session、fetcher、LLM 配置、FastAPI 路由、上下文压缩基准、
缓存 / 重试 / 熔断层、可观测性聚合与评测打分（LLM 全部 mock，无需联网与 API Key）。

评测与基准专项：

```powershell
# 评测集契约校验（离线，CI 默认跑这个）
python scripts/run_eval.py

# 真跑 Agent，输出工具选择准确率（需配置 API Key）
python scripts/run_eval.py --mode live

# 缓存 / 熔断基准
python scripts/benchmark_resilience.py
```

上下文压缩专项：

```powershell
python scripts/benchmark_context_compaction.py
python -m pytest tests/test_compaction_benchmark.py -v
```

---

## 项目结构

```text
backend/app/
  main.py                 # FastAPI、异常处理、健康检查和监控
  api/                    # auth、chat、limits
  db.py                   # SQLAlchemy 数据模型与连接管理
  config.py               # 运行环境配置
  models.py               # Pydantic 模型
  services/
    agent.py              # Agent 主循环、上下文压缩、begin/run/start/continue
    session_store.py      # SQLAlchemy 会话与消息存储
    tools.py              # 13 个 LangChain 工具
    llm.py                # DeepSeek / OpenAI 配置
    market_data.py        # 行情
    observability.py      # 工具耗时 / token 成本 / 缓存命中 指标聚合
    eval_harness.py       # 评测集加载、契约校验、工具选择打分
    fetchers/
      cache.py            # TTL 缓存 + 指数退避重试 + 按 host 熔断
      utils.py            # 上游 HTTP 统一出口（含缓存/重试/熔断接入）
      # 财务、估值、行业、资金、研报等 fetcher

eval/golden.jsonl         # 41 条评测样本

frontend-vue/             # Vue 3 主前端
  src/App.vue             # 多轮对话 UI
  src/components/MarkdownContent.vue
  src/utils/markdown.js   # Markdown 渲染、综合评分置顶
  Dockerfile              # Node 构建 + Nginx
  nginx.conf              # 静态资源 + /api 反代

frontend/
  streamlit_app.py        # Streamlit 旧前端

Dockerfile                # 后端镜像（Python + uvicorn）
docker-compose.yml        # 前后端服务
docker-compose.postgres.yml # PostgreSQL 和启动迁移
backend/migrations/       # Alembic 版本记录
requirements/backend.txt  # 容器运行依赖
scripts/
  run_all.ps1             # 一键启动后端 + Vue
  run_backend.ps1
  run_frontend_vue.ps1
  run_frontend.ps1        # Streamlit
  migrate_sessions.py     # 导入旧版会话或新版 SQLite 快照
  run_eval.py             # 评测入口（contract / live）
  benchmark_resilience.py # 缓存 / 熔断基准
  benchmark_context_compaction.py  # 上下文压缩 token 基准测试
  refresh_stock_lists.py  # 从新浪刷新 data/ 股票/基金离线缓存

tests/                    # pytest（143 个）
  test_cache_layer.py           # 缓存 / 重试 / 熔断
  test_observability.py         # 指标聚合与 /api/metrics
  test_eval_harness.py          # 评测契约与打分
  test_compaction_benchmark.py  # 压缩率断言
data/                     # sessions.db（运行时生成，gitignore）
.github/workflows/deploy.yml
```

---

## Agent 工具列表

| 工具 | 用途 |
|------|------|
| `resolve_stock_code` | 名称/简称 → 代码，区分 stock / fund |
| `get_market_data` | 实时行情、PE、PB |
| `get_financials` | ROE、利润率、负债率、分红 |
| `get_valuation` | PE/PB 5 年历史分位 |
| `get_industry` | 行业分类、景气度 |
| `get_capital_flow` | 资金流向（主力/超大单/大单/中单/小单）、北向资金 |
| `get_support_resistance` | 支撑位/阻力位（均线、布林带、枢轴点） |
| `get_research` | 券商研报共识 |
| `get_lhb_data` | 龙虎榜 |
| `get_etf_info` | ETF 价格、成交量及成交额，缺少可信 IOPV 时折溢价留空 |
| `get_etf_holdings` | 持仓穿透 |
| `get_etf_performance` | 收益、波动 |
| `role_play_investor` | 投资人 persona 评审 |

---

## 上线部署（Docker）

后端默认从清华 PyPI 镜像安装运行依赖。若本地已有完整的 Linux Python 3.11 安装包，可放入 `requirements/wheels/`，构建时会离线安装并运行 `pip check`。依赖变更时需同步更新该目录，或移走它以使用在线安装。

| 文件 | 构建 |
|------|------|
| 根目录 `Dockerfile` | 后端 `caitong-backend`（pip 清华源，无 apt） |
| `frontend-vue/Dockerfile` | 前端 `caitong-frontend`（npm 构建 + Nginx） |

`docker-compose.yml` 只对外暴露 **80**；Nginx 托管 Vue 并将 `/api`、`/health` 反代到后端内网。

### 首次部署

```bash
git clone https://github.com/lizexi20050819-hue/caitong-agent.git
cd caitong-agent

cp .env.example .env
nano .env          # 填写 DEEPSEEK_API_KEY 等

mkdir -p data
docker compose up -d --build
```

默认示例仅绑定本机。公网部署请通过 HTTPS 反向代理转发到本机前端端口，并设置对应的 `CORS_ORIGINS`。

### 环境变量

| 变量 | 说明 |
|------|------|
| `LLM_PROVIDER` | `deepseek` 或 `openai` |
| `DEEPSEEK_API_KEY` | 必填其一 |
| `SESSION_DB_PATH` | compose 已映射 `./data/sessions.db` |

**切勿**将 `.env` 提交 Git。

### 代码更新

```bash
# 本机：git push 后，在服务器
cd ~/caitong-agent
git pull
docker compose up -d --build
```

更新 `.env` 后执行 `docker compose up -d --build --wait`，使配置变更生效。

### 运维

```bash
docker compose ps
docker compose logs -f backend
curl -s http://127.0.0.1/health
```

启用 PostgreSQL 后，账号和对话位于 `caitong-pg` 命名卷。请使用 `pg_dump` 备份，保留命名卷，避免执行 `docker compose down -v`。SQLite 模式建议使用 SQLite 在线备份接口。

### 自动部署（可选）

推送 `main` 触发 `.github/workflows/deploy.yml`，需在 GitHub Secrets 配置 `SERVER_HOST`、`SERVER_USER`、`SERVER_SSH_KEY`、`DEEPSEEK_API_KEY` 等；服务器需先 `git clone` 到 `/home/<用户>/caitong-agent`。

### HTTPS（建议）

宿主机 Nginx/Caddy 做 443 终止，或 Cloudflare 代理。

### 常见构建问题

| 现象 | 处理 |
|------|------|
| 卡在 `deb.debian.org` / `apt-get` | 使用当前 Dockerfile（无 apt）；`docker compose build --no-cache` |
| 卡在 `resolving provenance` | 检查 BuildKit 版本和网络连接 |
| `ENV requires at least one argument` | Dockerfile 粘贴损坏，用 `cat > Dockerfile << 'EOF'` 重写 |
| 外网打不开 | 检查 `FRONTEND_BIND` 和 HTTPS 反向代理 |
| 服务器改了文件与 GitHub 不一致 | 以 GitHub 为准：本地改 → push → 服务器 pull |

---

## 会话与隐私

- 访客对话仅能在保留原 Cookie 的浏览器中访问。注册或登录会将本机访客对话绑定到当前账号。
- 已绑定的历史可在其他设备登录后查看。退出登录会撤销当前设备的会话令牌。
- 数据库备份、模型密钥和监控令牌均应保存在 Git 仓库之外或已忽略的本地路径中。

---

## 与 UZI-Skill 的关系

| | 财通Agent | UZI-Skill |
|--|-----------|-----------|
| 定位 | Web LLM Agent | IDE 技能包 |
| 架构 | Function Calling + 多轮 | 固定 Pipeline |
| 投资人 | 8 位 persona | 51 位 |
| 输出 | 对话 Markdown | HTML 研报 |
| 集成 | — | **未接入** |

仓库可不包含 `skill/`；需对照时自行 clone [UZI-Skill](https://github.com/wbh604/UZI-Skill)。

---

## 已知限制

- SQLite 用于本地开发，多实例请使用共享 PostgreSQL
- 主要覆盖 **A 股个股与场内 ETF**
- 东方财富 API 受网络环境影响（push2/push2his 被域名级封锁时,K线/实时/资金流/股票列表自动降级到腾讯/新浪备用源;行业/同行对比/ETF 折溢价暂无备用）
- 长分析可能数分钟，Nginx `proxy_read_timeout` 已设 920s

## 后续方向

- 账号恢复与设备管理
- 异步任务 + 分析进度推送
- 更多投资人 persona
- 自包含 HTML 研报导出
