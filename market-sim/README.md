<p align="center">
  <img src="web/public/rehearsal.svg" width="96" alt="彩排 logo">
</p>
<h1 align="center">彩排 Rehearsal</h1>
<p align="center">上线前的最后一次彩排：20 位模拟买家提前演一遍你的商品，告诉你他们会买还是会走</p>

# market-sim：跨境电商上线前用户决策模拟

> 在商品上线之前，用 AI 低成本地模拟一批不同类型的海外买家，看他们会在哪一步离开、为什么离开、真正想要什么，然后输出给**产品**和**运营**看的结构化报告。

## 一句话演示（最终目标）

```
老板在飞书里：@市场模拟助手 分析一下榨汁杯在美国亚马逊的表现
助手：收到，正在模拟 20 位美国买家，大约 3 分钟。
（3 分钟后）
助手：[报告卡片] 模拟下单率 15%｜最大流失在「评价区」｜Top 顾虑：续航、漏水、清洗……
      [附件] 完整报告.md
```

## 文档导航

| 文档 | 内容 | 谁该读 |
|---|---|---|
| [docs/PRD.md](docs/PRD.md) | 产品需求：解决什么问题、给谁用、做什么不做什么 | 所有人先读 |
| [docs/PROTOTYPE.md](docs/PROTOTYPE.md) | 产品原型：飞书交互流程 + 报告长什么样 | 产品视角 |
| [docs/design/](docs/design/README.md) | **前端设计稿（已定稿）**：发起模拟、总览、买家、报告、飞书卡片 | 产品 / 开发 |
| [docs/F2_PLAN.md](docs/F2_PLAN.md) | 前端阶段计划：目标、分工、开发顺序、完成标准 | 开发 |
| [docs/FRONTEND_SPEC.md](docs/FRONTEND_SPEC.md) | 前端规格 v2：页面、路由、数据格式、固定文案、测试标记 | 开发 |
| [docs/F2_TEST_STANDARD.md](docs/F2_TEST_STANDARD.md) | 前端测试标准：四层检查、锁定文件、通过标准 | 开发 / 验收 |
| [docs/B1_PLAN.md](docs/B1_PLAN.md) | 知识库阶段计划：目标、分工、开发顺序、完成标准 | 开发 |
| [docs/B1_SPEC.md](docs/B1_SPEC.md) | 知识库规格：数据结构、加载函数、报错规则、安全 | 开发 |
| [docs/B1_TEST_STANDARD.md](docs/B1_TEST_STANDARD.md) | 知识库测试标准：锁定文件、54 条验收测试、通过标准 | 开发 / 验收 |
| [docs/B2_PLAN.md](docs/B2_PLAN.md) | 数据库阶段计划：目标、交付物、开发顺序、安全边界 | 开发 |
| [docs/B2_SPEC.md](docs/B2_SPEC.md) | 数据库规格：运行数据结构、5 张表、函数、隐私和安全规则 | 开发 |
| [docs/B2_TEST_STANDARD.md](docs/B2_TEST_STANDARD.md) | 数据库测试标准：SQLite/PostgreSQL 验收、租户隔离、purge 和保留期 | 开发 / 验收 |
| [docs/B3A_PLAN.md](docs/B3A_PLAN.md) | 模拟引擎阶段计划：fake 流水线目标、交付物、开发顺序 | 开发 |
| [docs/B3A_SPEC.md](docs/B3A_SPEC.md) | 模拟引擎规格：fake client、抽样、并发、统计、报告、pipeline | 开发 |
| [docs/B3A_TEST_STANDARD.md](docs/B3A_TEST_STANDARD.md) | 模拟引擎测试标准：至少 58 条验收测试、数据合同一致性和 CI 通过标准 | 开发 / 验收 |
| [docs/B3B_PLAN.md](docs/B3B_PLAN.md) | 接口与联调阶段计划：FastAPI + 容器化目标、范围、顺序 | 开发 |
| [docs/B3B_SPEC.md](docs/B3B_SPEC.md) | 接口与联调规格：API 设计、后台任务、前端开关、Docker、CI | 开发 |
| [docs/B3B_TEST_STANDARD.md](docs/B3B_TEST_STANDARD.md) | 接口与联调测试标准：至少 41 条验收测试、compose 冒烟和 Trivy 标准 | 开发 / 验收 |
| [docs/A1_PLAN.md](docs/A1_PLAN.md) | 真实模型阶段计划：接入目标、范围、花费控制纪律 | 开发 |
| [docs/A1_SPEC.md](docs/A1_SPEC.md) | 真实模型规格：客户端装配、思考模式、用量记账、评估台架 | 开发 |
| [docs/A1_TEST_STANDARD.md](docs/A1_TEST_STANDARD.md) | 真实模型测试标准：离线验收 + 手动真实验证 + 费用同意流程 | 开发 / 验收 |
| [docs/A2_PLAN.md](docs/A2_PLAN.md) | 飞书阶段计划：通道+智能体目标、范围、五个待审决定 | 开发 |
| [docs/A2_SPEC.md](docs/A2_SPEC.md) | 飞书规格：工具调用、智能体循环、通道、卡片、compose | 开发 |
| [docs/A2_TEST_STANDARD.md](docs/A2_TEST_STANDARD.md) | 飞书测试标准：33 条离线验收 + 真实飞书手动清单 | 开发 / 验收 |
| [docs/FEISHU_SETUP.md](docs/FEISHU_SETUP.md) | **飞书应用配置手把手**：零基础 15 分钟配好机器人（创建应用、权限、长连接、发布） | 部署 / 验收 |
| [docs/DEMO.md](docs/DEMO.md) | **演示视频脚本**：从飞书一句话到网页报告，每句台词和兜底预案 | 演示 / 验收 |
| [docs/A3_PLAN.md](docs/A3_PLAN.md) | 加分项计划：对照实验闭环+部署指南、菜单逐项取舍 | 开发 |
| [docs/A3_SPEC.md](docs/A3_SPEC.md) | 加分项规格：实验实体、人设复用、噪声诚实、API/CLI/卡片 | 开发 |
| [docs/A3_TEST_STANDARD.md](docs/A3_TEST_STANDARD.md) | 加分项测试标准：31 条离线验收 + 真实验证清单 | 开发 / 验收 |
| [docs/EVAL.md](docs/EVAL.md) | **质量评估**：真实模型四个实验的证据和结论——免费模型哪里能用、哪里不能信 | 决策参考 |
| [docs/DATABASE.md](docs/DATABASE.md) | **数据库说明**：5 张表、连接方式、保留期、删除和部署安全 | 开发 / 运维 |
| [docs/ENGINE.md](docs/ENGINE.md) | **模拟引擎说明**：流水线怎么跑、每个文件负责什么、失败怎么排查 | 开发 / 排查问题 |
| [docs/API.md](docs/API.md) | **后端接口说明**：8 个端点、错误形状、并发和重启语义、手动验证步骤 | 开发 / 联调 |
| [docs/KNOWLEDGE.md](docs/KNOWLEDGE.md) | **新公司接入指南**：三类知识库文件怎么填、常见报错怎么改 | 接入新公司的人 |
| [docs/UI_RESEARCH.md](docs/UI_RESEARCH.md) | 同类产品前端调研 | 产品 |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | 技术架构：模块、数据结构、调用流程 | 开发 |
| [docs/TECH_STACK.md](docs/TECH_STACK.md) | 技术栈、三套环境、部署在哪里、决策记录 | 开发 |
| [docs/SECURITY.md](docs/SECURITY.md) | 容器与数据安全规范：上线前必须满足的规定 | 开发 / 运维 |
| [docs/ROADMAP.md](docs/ROADMAP.md) | 阶段与验收标准：先前端 → 知识库 → 数据库 → 后端 → API（每个阶段 = 一个 PR） | 开发 |
| [docs/DEVIN_TASKS.md](docs/DEVIN_TASKS.md) | 可直接粘贴给 Devin 的任务指令 | 仓库主人 |
| [prompts/](prompts/) | 系统运行时用到的大模型提示词 | 开发 / 调优 |

## 本地开发（M0）

```powershell
# 在 market-sim/ 目录下；先确认 python --version 是 3.11.x（仓库规则要求 Python 3.11）
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"
copy .env.example .env   # 然后填入你实际使用的模型密钥
python scripts/hello_llm.py
```

质量检查：

```powershell
ruff check .
ruff format --check .
pytest
```

## 知识库（B1）

租户配置、商品资料和平台规则都放在 `tenants/`、`platforms/` 里。接入新公司前先读 [docs/KNOWLEDGE.md](docs/KNOWLEDGE.md)，然后运行：

```powershell
python -m market_sim check --tenant demo_company
```

检查通过时会列出租户、平台和商品，并输出「全部通过校验」；配置写错时会用中文指出具体文件和字段。

## 数据库（B2）

本地默认使用 SQLite（`outputs/market_sim.db`），部署时用 PostgreSQL。数据库地址从 `DATABASE_URL_FILE` 或 `DATABASE_URL` 读取，不要写进代码。表结构、租户隔离、保留期和删除命令见 [docs/DATABASE.md](docs/DATABASE.md)。

```powershell
python -m market_sim purge --tenant demo_company          # 只预览，不删除
python -m market_sim purge --tenant demo_company --yes    # 确认删除
python -m market_sim cleanup-chat --tenant demo_company   # 清理过期对话
```


## 模拟引擎（B3a）

用离线假模型完整跑通「生成买家 → 逐环节模拟 → 统计 → 分析 → 报告」流水线，不联网、不花钱、结果可复现：

```powershell
python -m market_sim run --tenant demo_company --product pulppal-juicer --platform amazon_us --n 20 --fake-llm --seed 42
```

报告写到 `outputs/demo_company/<run_id>/`（report.md 给人看，run_view.json 给前端用），同时存入数据库。原理和排查指南见 [docs/ENGINE.md](docs/ENGINE.md)。

## 接口 + 前端联调（B3b）

FastAPI 后端 + Docker 容器化。接口细节见 [docs/API.md](docs/API.md)。

本地开发（推荐，不用装 Docker）：

```powershell
# 终端 1：启动后端（SQLite，端口 8000）
python -m market_sim serve

# 终端 2：启动前端，并切到真后端模式
cd market-sim/web
$env:VITE_USE_MOCK='false'; npm run dev
```

前端默认用假数据；`VITE_USE_MOCK=false` 后通过 vite 代理访问 `http://localhost:8000/api`。真后端模式下「导出 Markdown」按钮可用，发起模拟后会显示进度。

Docker（需要本机装 Docker）：

```powershell
docker compose up -d --build   # web(8080) + api + PostgreSQL 一次起来
curl http://localhost:8080/api/products
```

首次启动时数据库表自动建好；密钥从 `.env` 或环境变量读，不要写进 `docker-compose.yml`。

## 核心设计（30 秒版）

- **外层是智能体，内层是流水线。** 外层智能体负责听懂老板的一句话、查商品资料、启动模拟、把报告发回飞书；内层模拟引擎按固定步骤运行（生成人设 → 逐个模拟浏览 → 汇总），保证结果稳定、可统计、可对比。
- **数字由代码算，解读由模型写。** 漏斗转化率、顾虑排名这些数字全部由代码统计；大模型只负责归纳和写建议，不编数字。
- **做一次，多家复用。** 通用核心 + 每家公司一份配置 + 入口/数据适配器。新公司接入时只加配置，不改核心代码。
- **模型可替换。** 通过 OpenAI 兼容接口调用国产大模型（默认阿里云百炼：千问 / DeepSeek），换厂商只改配置。

## 局限（务必对使用者说清楚）

AI 模拟的买家**不是真实用户**。它的价值是低成本、快速地把"可能存在的顾虑和需求"摊开，帮助提前优化商品页和形成假设；**结论要用真实数据或小规模真实用户测试来验证**。

## 状态

设计文档已完成，按 [ROADMAP](docs/ROADMAP.md) 开发中。

## 前端（F2 假数据）

需要先安装 Node.js LTS（版本见 `market-sim/web/.nvmrc`）。

```powershell
cd market-sim/web
npm ci
npm run dev
```

浏览器打开终端里显示的地址（通常是 `http://localhost:5173`）。当前 4 个页面和 404 状态都使用假数据，不会调用后端或大模型。

常用检查：

```powershell
npm run lint       # ESLint
npm test           # Vitest：数据一致性和工具函数验收
npm run build      # TypeScript + 生产构建
npx playwright install chromium
npx playwright test  # 端到端验收；会自动启动开发服务器并生成截图
```

本机已经安装 Chrome、但无法下载 Playwright 浏览器时，可以运行：

```powershell
$env:PW_CHANNEL='chrome'
npx playwright test
```
