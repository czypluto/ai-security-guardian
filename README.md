# 🛡️ AI 网络安全管家（Windows 系统安全智能体）

> **桌面安全监控 + LangGraph 多智能体（总控 + 专门子智能体）+ 纵深防御**
>
> 面向 Windows 的安全智能体：实时监控网络连接、进程、防火墙与安全事件日志；
> 由总控 (supervisor) 将任务委派给病毒扫描、恶意进程检测、漏洞修复、安全隔离等
> 专门子智能体，汇总它们的分析结果完成威胁研判、情报查询、自助审计与受控命令执行。

<p align="center">
  <img src="https://img.shields.io/badge/python-3.10+-green" alt="python">
  <img src="https://img.shields.io/badge/platform-Windows-lightgrey" alt="platform">
  <img src="https://img.shields.io/badge/license-MIT-brightgreen" alt="license">
</p>

---

## 📸 效果预览

### Vue 3 + Electron 桌面界面

极简桌面应用（浅色/深色随系统）：概览页只保留安全状态、四项核心指标与系统行；
对话页只保留消息流与输入框，子智能体调用过程以单行状态提示，敏感操作弹出确认；
设置页支持 DeepSeek 预设与自定义 OpenAI 兼容端点。界面通过本地 HTTP/NDJSON API 与 Python 后端通信。

---

## 🏗️ 系统架构

```
┌──────────────────────────────────────────────────────────────┐
│                      Windows PC                              │
│                                                              │
│  ┌────────────────────────────────────────────────────────┐  │
│  │              PC Agent — 安全监控引擎                     │  │
│  │                                                        │  │
│  │  Network       Process       Firewall      Security    │  │
│  │  Monitor       Monitor       Checker       Monitor     │  │
│  │  (psutil)      (psutil)      (netsh+PS)    (EventLog)  │  │
│  │     │              │             │             │       │  │
│  │     └──────────────┼─────────────┼─────────────┘       │  │
│  │                    ▼             ▼                      │  │
│  │              GuardianController                         │  │
│  │           (状态聚合 + 安全等级计算 + 定时扫描)             │  │
│  │     │           │            │                          │  │
│  │     ▼           ▼            ▼                          │  │
│  │  Electron UI  System Tray   LLM Client                 │  │
│  │  (Vue 3)      (Tray)        (多模型故障转移)             │  │
│  │      │                                                 │  │
│  │      ▼  HTTP/NDJSON (pc_agent/api_server.py)           │  │
│  └────────────────────────────────────────────────────────┘  │
│                                                              │
│  ┌────────────────────────────────────────────────────────┐  │
│  │      AI Agent — LangGraph 多智能体编排 (Supervisor)      │  │
│  │                                                        │  │
│  │   prepare ──▶ compress ──▶ supervisor ─┬─(无委派)──▶ END │
│  │                              ▲          └─(delegate_to_*) │
│  │                              │                ▼           │
│  │                         finish_subagent ◀── <subagent>    │
│  │                              ▲               │  ▲         │
│  │                              │        approval → tools    │
│  │                                                │          │
│  │                              │   子智能体: 病毒扫描 / 恶意进程 │
│  │                              │   检测 / 漏洞修复 / 安全隔离 /  │
│  │                              └── 网络威胁 / 威胁情报 / 日志态势 /│
│  │                                  自身审计 / 受控命令 / 扩展安全 /│
│  │                                  历史回查 / 外部 MCP 工具     │
│  │  技能匹配 + KB 检索        SqliteSaver 检查点 (可续跑)    │
│  │                                                        │  │
│  │              Tool Registry (31 + query_history)           │  │
│  │  ┌─────────┐ ┌──────────┐ ┌──────────┐ ┌───────────┐  │  │
│  │  │Security │ │Defender  │ │OTX Threat│ │NVD CVE    │  │  │
│  │  │Sandbox  │ │Scanner   │ │Intel     │ │Lookup     │  │  │
│  │  └─────────┘ └──────────┘ └──────────┘ └───────────┘  │  │
│  │                                                        │  │
│  │  MCP Client (外部工具) / MCP Server Mode (暴露给外部)    │  │
│  │  Knowledge Base (Markdown 事实源 + 中文 BM25 检索)         │  │
│  └────────────────────────────────────────────────────────┘  │
└──────────────────────────────────────────────────────────────┘
```

---

## 🎯 核心功能

### 🔒 安全监控 (PC Agent)
- ✅ **网络监控** — 活跃连接、可疑 IP 段识别、C2/后门端口检测
- ✅ **进程监控** — 黑客工具特征检测、CPU/内存异常告警
- ✅ **终止可疑进程** — `terminate_process` 工具，执行前必过审批闸门；
  另有一层不依赖用户批准的硬保护：`lsass` / `csrss` / `winlogon` 等系统关键进程
  即使批准也一律拒绝
- ✅ **防火墙检查** — netsh + PowerShell + 服务查询三级降级、30s 缓存防抖
- ✅ **安全事件** — Windows EventLog 分析
- ✅ **Defender 状态** — 实时杀毒状态 + 快速/全盘扫描

### 🤖 AI Agent (LangGraph 多智能体编排)
- ✅ **总控 + 专门子智能体** — 总控只负责理解需求、委派任务、汇总结果；
  12 个专门子智能体各管一块能力，只绑定并只能执行自己名下的工具
- ✅ **状态图编排** — `START → prepare → compress → supervisor → dispatch → <subagent> → approval → tools → finish_subagent → supervisor → END`
- ✅ **多模型支持** — DeepSeek 预设 + 自定义 OpenAI 兼容端点（URL / API Key / 模型 / 参数），按 priority 自动故障转移
- ✅ **31 个内置工具 + `query_history`** — 安全扫描、威胁情报、CVE 查询、命令沙箱、
  自审计、下载扫描、历史回查
- ✅ **人工审批闸门** — `run_command` / `install_skill` / `recommend_mcp_server`
  等执行前暂停等用户确认（桌面端弹确认对话框）
- ✅ **崩溃可恢复** — 图状态落在 SQLite，审批中断后重启用同一 `thread_id` 可续跑
- ✅ **上下文压缩** — 按 token 预算把较早的 turn 压成结构化摘要；
  完整历史保存在 JSONL 长期副本中
- ✅ **会话历史** — turn 级 append-only JSONL + 会话索引；桌面端「历史」抽屉可打开、续聊或删除旧会话
- ✅ **逐 token 流式输出** — 桌面端逐字显示

### 🌐 威胁情报
- ✅ **AlienVault OTX** — IP/域名/文件哈希信誉查询（免费 API，5 分钟缓存）
- ✅ **NIST NVD** — CVE 漏洞查询与关键词搜索（免费 API）
- ✅ **DuckDuckGo** — 无追踪搜索 + 网页抓取

### 🔌 MCP 协议 (Model Context Protocol)
- ✅ **MCP Client** — 连接外部 MCP Server，自动发现工具 (stdio + HTTP)
- ✅ **MCP Server** — 将本项目的安全工具暴露给外部客户端
- ✅ **JSON-RPC 2.0** — 符合 MCP 2024-11-05 规范

### 📦 Skills 技能系统
- ✅ **文件即技能** — 带 `triggers` 的 `.md` 文件放入 `skills/` 目录自动加载
- ✅ **触发匹配** — 连续子串优先，中文允许字符按序散落；多技能命中取最高分
- ✅ **8 个内置技能** — 全面审计、网络扫描、进程检查、进程白名单、
  勒索软件检测、误报忽略、自审计、下载安全

### 🧠 知识库系统
- ✅ **纯中文 BM25** — 自研 CJK bigram 分词 + BM25，精确命中进程名、端口号、CVE 编号等术语
- ✅ **Markdown 事实源** — 对话存为可读的 `.md`，索引是进程内派生物，删掉可按需重建
- ✅ **零外部服务** — 不需要嵌入模型、GPU、向量库或容器

### 🔒 安全沙箱
`run_command` 的执行路径上实际生效的防护：

- ✅ **命令白名单** — 白名单之外的命令一律拒绝
- ✅ **命令黑名单** — 破坏性操作、管道、重定向、管理类命令
- ✅ **Job Object 进程围栏** — `KILL_ON_JOB_CLOSE`（守护进程崩溃时连带清理子进程）
  + 进程内存上限 + 桌面隔离
- ✅ **超时与输出截断** — 默认 30s、16KB
- ✅ **审计日志** — 每次执行落盘

> 诚实说明：早期文档里的「6 层隔离」表述并不成立 —— 受限令牌层从未实现，
> 文件写入守卫规则已删除。Job Object 层是尽力而为：若本进程已身处不允许
> breakaway 的作业中，会降级为无围栏并记录告警。

### 🛡️ 运行时自审计
- ✅ **启动自检 (`quick_check`, ~1s)** — 每次启动自动跑：关键文件存在性、
  代码注入扫描、配置与解释器/环境检查
- ✅ **完整审计 (`--full`, ~3s)** — 文件哈希 → 依赖审计 → 配置守卫 → 运行时完整性
  → 代码注入扫描 → 网络自查 → 沙箱测试
- ✅ **完整性清单** — SHA256 基线，`python generate_integrity_manifest.py` 重建
- ✅ **启动熔断（opt-in）** — 开启后自检发现 CRITICAL 问题拒绝启动（退出码 2）

### 🔍 下载前置扫描
- ✅ **Skill 安装前扫描** — 提示注入、隐藏 Unicode、代码执行模式检测；命中即拒绝安装
- ⚠️ **MCP 推荐前扫描** — 会扫描并告警，但不自动安装
- ✅ **curl|bash 拦截** — 管道到 shell 的命令直接拒绝

### 💻 用户界面
| 界面 | 启动方式 | 说明 |
|------|----------|------|
| Electron 桌面界面 | `python pc_agent/main.py` | Vue 3 + Vite；概览 + 对话 + 审批确认 + 模型配置 |
| 开发模式界面 | `cd ui && npm run dev` | Vite dev server + Electron，自动拉起 Python 后端 |
| 本地 HTTP API | `python pc_agent/main.py --api-server` | 后端内部接口，NDJSON 流式，Electron 自动调用 |

---

## 🕸️ 多智能体架构 (LangGraph)

```
START → prepare → compress → supervisor ─┬─(无 delegate tool_calls)──────────→ END
                                         └─(delegate_to_*)→ dispatch
                                                              │
                    ┌───────────────┬──────────────┬─────────┴─────────┬── … ──┐
                    ▼               ▼              ▼                   ▼        ▼
               virus_scan     process_scan   vulnerability       isolation   network
                    │               │              │                   │        │
                    └── 子智能体内部 ReAct: <subagent> → approval → tools → <subagent>
                                                                 │
                                                          (无 tool_calls)
                                                                 ▼
                                                         finish_subagent → compress → supervisor
                                                         （多个委派排队时继续 dispatch 下一个）
```

| 节点 | 职责 |
|---|---|
| `prepare` | 技能触发匹配 + 知识库检索（带超时预算） |
| `compress` | 检查 token 预算；超阈值时把较早 turn 压成结构化摘要 |
| `supervisor` | 总控：绑定 `delegate_to_*` 委派工具，决定委派对象或直接输出最终答复（流式） |
| `dispatch` | 解析总控的委派调用；多个委派按顺序排队，逐个交给对应子智能体 |
| `<subagent>` | 某个专门子智能体的 ReAct 循环节点，只绑定自己名下的工具 |
| `approval` | 纯函数，对敏感工具调 `interrupt()` 等人工批准（全图唯一 interrupt） |
| `tools` | 顺序执行工具并校验工具归属；被拒绝/越权调用回填错误结果 |
| `finish_subagent` | 把子智能体最终报告作为 ToolMessage 回填给总控 |

### 子智能体分工 (agent/subagents.py)

| 子智能体 | 中文名 | 负责工具 |
|---|---|---|
| `virus_scan` | 病毒扫描 | `defender_status` `defender_update` `defender_quick_scan` `defender_full_scan` `defender_threat_list` `scan_file` |
| `process_scan` | 恶意进程检测 | `scan_processes` `terminate_process` |
| `vulnerability` | 漏洞修复 | `cve_lookup` `cve_search` |
| `isolation` | 安全隔离 | `check_firewall` `get_listening_ports` `check_command` `self_check_network` |
| `network` | 网络威胁检测 | `scan_network` |
| `threat_intel` | 威胁情报 | `threat_check_ip` `threat_check_domain` `threat_check_hash` `threat_pulse_search` |
| `web_research` | 网络检索 | `web_search` `web_fetch` |
| `security_logs` | 安全日志与系统态势 | `read_security_logs` `security_summary` `get_system_state` |
| `self_audit` | 自身完整性审计 | `self_audit` `self_verify_files` |
| `command` | 受控命令执行 | `run_command` |
| `supply_chain` | 下载与扩展安全 | `scan_download` `list_skills` `install_skill` `recommend_mcp_server` |
| `history` | 会话历史回查 | `query_history` |
| `external_tools` | 外部工具 (MCP) | 运行期动态注册的 MCP 工具（自动归组） |

关键设计：

- **工具所有权单点声明**：`agent/subagents.py` 是分工唯一真相源；每个内置工具归属
  且仅归属一个子智能体（测试 `test_subagents.py` 钉住完整性）。
- **两层隔离**：总控只绑定委派工具，子智能体只绑定自己名下的工具 schema；
  执行层 `tools` 节点还会再次校验工具归属，越权调用直接返回错误，不进入审批或执行。
- **独立的子智能体上下文**：子智能体中间工具消息存放在 `sub_messages` 通道，
  只有最终报告以 ToolMessage 回给总控，避免总控上下文被过程细节淹没。
- **审批机制不变**：敏感工具仍经过唯一的 `interrupt()` 纯节点 `approval`，
  `tools` 节点永不重放，副作用恰好发生一次。
- 拒绝不抛异常，而是作为工具结果回给子智能体/总控，模型可改方案或解释。
- 无交互环境（如 `--api-server` 后端）自动降级为 `auto_reject`，由桌面端审批接口显式提交决策。
- checkpointer 默认落盘到 SQLite；`agent.checkpoint_backend: memory` 可用于测试。
- 事件流兼容原契约并新增 `agent_start` / `agent_end` 展示总控到子智能体的委派过程
  （桌面端对话窗口显示「子智能体:xxx」）。
- `graph_model.GuardianChatModel` 与 `graph_tools.GuardianTool` 是薄适配层：
  保留自研 `LLMRouter` 的多 provider 故障转移与 `ToolRegistry.execute` 语义。

---

## 🚀 快速开始

### 1. 环境要求

- Windows 10/11
- Python 3.10+
- 建议以管理员身份运行（安全事件日志、Defender 详细信息、部分网络信息需要）

### 2. 安装依赖

```bash
git clone https://github.com/czypluto/ai-security-guardian.git
cd ai-security-guardian

# 创建虚拟环境 (推荐)
python -m venv .venv
.venv\Scripts\activate

# 安装 Python 依赖
pip install -r pc_agent/requirements.txt

# 安装并构建桌面界面 (Vue 3 + Vite + Electron)
cd ui
npm install
npm run build
cd ..
```

也可以使用 Poetry 安装 Python 部分：

```bash
poetry install --with tray
```

### 3. 配置 LLM API Key

在项目根目录创建 `.env`（或设置系统环境变量），通过 `${ENV_VAR}` 在配置文件中引用：

```bash
DEEPSEEK_API_KEY=sk-xxxx
```

然后按需创建 `config.yaml`（由 `agent/config.py` 读取，放在 pc_agent 目录下）。

> 💡 不配置 API Key 也可运行基础监控与本地安全扫描，AI 对话功能受限。

### 4. 启动桌面端

```bash
# 桌面界面（Electron，连接已构建的 ui/dist）
python pc_agent/main.py

# 前端开发模式（Vite dev server + Electron，自动拉起 Python 后端）
cd ui && npm run dev
```

### 5. 安全基线 (首次运行建议执行)

```bash
# 生成完整性基线 (记录所有文件的 SHA256 哈希)
python generate_integrity_manifest.py

# 运行完整自审计 (验证系统未被篡改)
python agent/self_audit.py --full
```

---

## 🧩 模块边界（解耦）

```
ui/ (Vue 3)  ──HTTP/NDJSON──▶  pc_agent/api_server.py     协议层：路由 / 流 / 错误码
                                      │
                                      ▼
                              pc_agent/bridge.py           编排层：会话 / Agent / 审批 / 历史
                                 │           │
                                 ▼           ▼
                pc_agent/controller.py   agent/ (多智能体核心)
                pc_agent/llm_settings.py agent/providers.py (供应商元数据唯一来源)
                                         agent/tool_registry.py (工具框架)
```

- `api_server.py` 不包含业务逻辑；`bridge.py` 不依赖 HTTP，可独立测试/替换传输层
- `llm_settings.py` 不依赖 HTTP / Controller，只负责配置校验与持久化
- `controller.py` / `logging_setup.py` / `desktop_launcher.py` 与入口 `main.py` 分离
- 工具框架 `tool_registry.py` 与内置工具实现 `tools.py` 分离；Agent 只依赖框架
- 供应商元数据集中在 `agent/providers.py`，配置加载、设置面板、LLM 客户端共用

---

## 📂 项目结构

```
ai-security-guardian/
├── README.md                          # 本文件
├── generate_integrity_manifest.py     # 完整性清单生成脚本
├── pyproject.toml                     # 依赖与入口 (poetry)
├── requirements-lock.txt              # 依赖快照 (完整性清单哈希用)
├── pytest.ini                         # pytest 配置
│
├── agent/                             # 🧠 AI Agent 子系统
│   ├── graph.py                       #   LangGraph 状态图 —— 主循环
│   ├── graph_model.py                 #   LLMRouter → BaseChatModel 适配
│   ├── graph_tools.py                 #   ToolDef → BaseTool 适配
│   ├── subagents.py                   #   子智能体分工表 (工具所有权 + 提示词)
│   ├── providers.py                   #   LLM 供应商元数据 (唯一来源)
│   ├── tool_registry.py               #   工具框架 (ToolDef / ToolRegistry)
│   ├── core.py                        #   AgentCore: 装配 + 事件翻译 + 历史归档
│   ├── config.py                      #   Agent 配置 + 系统提示词
│   ├── context.py                     #   token 估算 / 安全窗口 / 工具结果压缩
│   ├── transcript.py                  #   turn 级 append-only 长期副本 (JSONL)
│   ├── conversations.py               #   会话索引 (conversation_id ↔ thread_id)
│   ├── llm.py                         #   LLM 路由器 (function calling)
│   ├── tools.py                       #   工具注册表 + 31 个内置工具
│   ├── c2_ports.py                    #   C2 端口知识库 (唯一来源)
│   ├── mcp_client.py                  #   MCP JSON-RPC 客户端
│   ├── mcp_server_mode.py             #   MCP Server 模式
│   ├── sandbox.py                     #   命令沙箱 (白名单 + Job Object + 审计)
│   ├── self_audit.py                  #   运行时自审计引擎
│   ├── download_scanner.py            #   下载前置安全扫描
│   ├── skill_loader.py                #   .md 技能自动加载
│   ├── knowledge_base.py              #   知识库 (Markdown + 中文 BM25)
│   ├── bm25.py                        #   CJK bigram BM25
│   ├── defender_tools.py              #   Defender + NVD CVE
│   ├── otx_tools.py                   #   AlienVault OTX 威胁情报
│   ├── web_tools.py                   #   DuckDuckGo 搜索 + 抓取
│   └── installer.py                   #   技能安装 + MCP 推荐 (含扫描)
│
├── pc_agent/                          # 💻 PC 端安全引擎
│   ├── main.py                        #   桌面端入口 (Electron 启动)
│   ├── controller.py                  #   监控引擎 GuardianController
│   ├── desktop_launcher.py            #   Electron 启动器
│   ├── logging_setup.py               #   日志配置 (轮转文件)
│   ├── api_server.py                  #   HTTP/NDJSON 协议层 (路由/流)
│   ├── bridge.py                      #   UI ↔ Controller/Agent 编排 + 审批握手
│   ├── llm_settings.py                #   模型配置持久化 (.env + config.yaml)
│   ├── quick_actions.py               #   快速扫描/病毒/漏洞/修复本地报告
│   ├── requirements.txt               #   pip 安装用的依赖清单
│   ├── security_monitor.py            #   安全事件监控 (EventLog)
│   ├── network_monitor.py             #   网络威胁检测
│   ├── process_monitor.py             #   可疑进程检测
│   ├── firewall_checker.py            #   防火墙/Defender 检查
│   ├── llm_client.py                  #   多模型 LLM 客户端
│   └── ai_status.py                   #   AI 状态追踪
│
├── ui/                                # 🖥️ 桌面界面 (Vue 3 + Vite + Electron)
│   ├── package.json
│   ├── vite.config.js
│   ├── index.html
│   ├── electron/main.cjs              #   Electron 主进程 (连接/拉起 Python 后端)
│   ├── scripts/dev.mjs                #   一键开发: Vite + Electron
│   └── src/
│       ├── main.js
│       ├── App.vue
│       ├── api.js                     #   HTTP + NDJSON 客户端
│       ├── styles.css
│       └── components/
│           ├── OverviewView.vue
│           ├── ChatView.vue
│           ├── ApprovalDialog.vue
│           └── Icon.vue
│
├── skills/                            # 📦 Agent 技能文件 (.md, 需带 triggers)
│   ├── full_audit.md                  #   全面安全审计
│   ├── network_scan.md                #   网络扫描分析
│   ├── process_check.md               #   进程行为检查
│   ├── process-whitelist.md           #   进程白名单
│   ├── ransomware_check.md            #   勒索软件检测
│   ├── ignore-false-positives.md      #   误报忽略规则
│   ├── self_audit.md                  #   自审计触发规则
│   └── download_safety.md             #   下载前置扫描规则
│
└── tests/                             # 🧪 单元测试
    ├── agent/                         #   agent/ 子系统 (图/工具/沙箱/检索...)
    ├── test_api_server.py             #   HTTP/NDJSON 后端与审批握手
    ├── test_readme_paths.py           #   校验本文件里的路径真的存在
    └── ...                            #   pc_agent 各模块
```

运行时目录（不入库）：

- `data/` — 图检查点 SQLite、transcripts、会话索引
- `knowledge_base/` — 本地知识库对话 Markdown

---

## ⚙️ 配置说明

`config.yaml` 的示例（所有键均有默认值，写在 `agent/config.py`）：

```yaml
# 安全监控
security:
  scan_interval: 5    # 扫描间隔(秒)
  network:
    suspicious_ports: [4444, 1337, 31337, 6666, 6667, 8080, 8888, 9001]
  process:
    suspicious_names: ["nmap", "mimikatz", "metasploit", "cobalt"]
    cpu_threshold: 80
    mem_threshold: 80

# 大模型 API —— DeepSeek 预设或自定义 OpenAI 兼容端点，可同时配置；
# 配多家时按 priority 自动故障转移（数字小的先试）
llm:
  enabled: true
  deepseek:
    enabled: true
    api_key: "${DEEPSEEK_API_KEY}"
    model: "deepseek-chat"
  custom:
    enabled: false
    api_key: "${CUSTOM_LLM_API_KEY}"
    base_url: "https://your-endpoint.example.com/v1"
    model: "your-model"
    max_tokens: 1024
    temperature: 0.7
    timeout: 30

# MCP 服务器 (扩展工具, 安装前自动安全扫描)
mcp_servers: []

# 知识库
knowledge_base:
  enabled: true
  top_k: 3

# Agent 编排 (可选；不写就用默认值)
agent:
  max_iterations: 10
  subagent_max_iterations: 6      # 单个子智能体每次委派内的工具循环上限
  context_budget: 24000
  context_compress_trigger: 0.8
  context_compress_target: 0.5
  summary_max_tokens: 1200
  min_recent_turns: 3
  tool_result_max_chars: 4000
  approval_mode: interactive      # interactive | auto_approve | auto_reject
  approval_required_tools: []
  approval_timeout_seconds: 300
  checkpoint_backend: sqlite      # sqlite | memory
  lockdown_on_critical: false
```

> ⚠️ 放在 pc_agent 目录下的 `config.yaml` 被 `.gitignore` 忽略且仓库里没有模板；
> 缺失时所有键使用代码内默认值。

---

## 🛠️ 技术栈

| 层 | 技术 | 说明 |
|---|---|---|
| **PC Agent** | Python 3.10+ | 主控程序 |
| **系统监控** | psutil, pywin32, Windows EventLog | 进程/网络/事件日志 |
| **LLM** | OpenAI-compatible API | DeepSeek 预设 / 自定义端点（URL、Key、模型、参数） |
| **Agent 编排** | LangGraph 1.x (LTS) + langchain-core | 多智能体状态图 + 检查点 + 人工中断 |
| **多智能体协作** | Supervisor + 12 个专门子智能体 | 工具所有权隔离 + 顺序委派 |
| **上下文管理** | token 估算 + 滚动摘要 + turn 级 JSONL | 80% 触发 / 50% 目标 |
| **图状态持久化** | SQLite (langgraph-checkpoint-sqlite) | 崩溃后可按 thread_id 续跑 |
| **桌面界面** | Vue 3 + Vite + Electron | 极简界面；本地 HTTP/NDJSON 通信；系统托盘 |
| **本地 API** | Python 标准库 ThreadingHTTPServer | 流式对话、审批、历史、快捷报告 |
| **知识库检索** | 自研 CJK bigram BM25 | 进程内、零依赖，Markdown 为事实源 |
| **MCP 协议** | JSON-RPC 2.0 | 工具扩展 |
| **威胁情报** | AlienVault OTX + NIST NVD | 免费 API |
| **搜索** | DuckDuckGo Lite | 免费无 Key |
| **安全沙箱** | 命令白名单 + Job Object + 超时/截断 + 审计日志 | — |
| **自审计** | SHA256 哈希 + 依赖扫描 + 代码注入检测 | 启动 quick_check，--full 完整审计 |
| **前置扫描** | Regex 模式库 + Unicode 隐藏检测 + Typo 检测 | 安装前自动拦截 |
| **测试** | pytest + unittest.mock | 单元测试 |

---

## 🤝 MCP 集成

### 作为 MCP Client (调用外部工具)

```yaml
# config.yaml
mcp_servers:
  - name: my-tools
    transport: stdio
    command: "python -m my_mcp_server"
  - name: remote-api
    transport: http
    url: "http://localhost:9000/mcp"
```

### 作为 MCP Server (被外部调用)

```bash
# 将本项目的安全工具暴露给外部 MCP 客户端
python -m agent.mcp_server_mode
```

在 MCP 客户端中配置：

```json
{
  "mcpServers": {
    "guardian": {
      "command": "python",
      "args": ["-m", "agent.mcp_server_mode"],
      "cwd": "/path/to/ai-security-guardian"
    }
  }
}
```

---

## 🔌 本地 API（界面与自动化共用）

Electron 界面只通过本地 HTTP API 与 Python 通信，自动化脚本 / Agent 也使用同一套接口：

```bash
python pc_agent/main.py --api-server --api-port 8765
curl http://127.0.0.1:8765/api
```

- `GET /api` — 自描述端点目录与流事件类型（AX）
- `GET /api/state` — 实时安全状态
- `GET /api/agent/status` — Agent 就绪状态、LLM 可用性、会话 ID、摘要
- `GET /api/settings/llm` / `POST /api/settings/llm` — 查看模型配置状态、写入 DeepSeek 或自定义端点参数（URL / API Key / 模型 / max_tokens / temperature / timeout）并热重载
- `GET /api/conversations` / `POST /api/conversations/open` / `POST /api/conversations/delete` / `POST /api/conversations/new`
- `POST /api/chat` — 流式对话，返回 `application/x-ndjson`：
  `text` / `agent_start` / `agent_end` / `tool_start` / `tool_result` / `approval_request` / `error` / `done`
- `POST /api/chat/approval` — 提交审批决策（默认拒绝，超时/取消均为拒绝）
- `POST /api/chat/cancel` — 取消当前对话流
- `POST /api/quick` — 快速扫描 / 病毒检测 / 漏洞检查 / 安全报告 / 修复建议

---

## 🧪 运行测试

```bash
pytest tests/ -v
```

---

## 🐛 故障排除

### LLM 调用失败
1. 检查 API Key 是否正确设置
2. 检查网络是否能访问对应 API 端点
3. 查看 `guardian.log` 获取详细错误信息
4. 不配置 LLM 也可使用基础监控功能

### 部分功能不可用
- 需要 **管理员权限** 运行：安全事件日志、Defender 详细信息、进程终止
- 右键启动程序 → "以管理员身份运行"

---

## ⚠️ 已知限制

| 项 | 状态 |
|---|---|
| **受限令牌层** | 未实现。非提权进程调用 `CreateRestrictedToken` 会返回 `ERROR_PRIVILEGE_NOT_HELD`，当前用 Job Object + 命令白名单覆盖主要风险 |
| **文件写入守卫** | 未实现 |
| **知识库检索** | 纯中文 BM25：强于精确术语，弱于同义改写/跨语言检索 |
| **上下文压缩** | 摘要是有损的；token 数是保守估算而非 provider 精确计数 |
| **平台** | 仅 Windows |
| **技能触发匹配** | 启发式而非语义匹配，没有做分词或向量相似度 |

## 🗺️ 路线图

- [x] LangGraph 状态图编排 — 合并多套手写 ReAct 循环
- [x] 多智能体重构 — 总控 + 病毒扫描 / 恶意进程检测 / 漏洞修复 / 安全隔离等 12 个专门子智能体
- [x] 界面重构 — Vue 3 + Vite + Electron 取代 PyQt5；本地 HTTP/NDJSON API 同时服务 UI 与自动化
- [x] 敏感工具人工审批闸门 — `interrupt()` + SQLite 检查点
- [x] 多 provider 自动故障转移
- [x] 运行时自审计 + 启动熔断（opt-in）
- [x] 下载前置扫描
- [x] 技能触发匹配
- [x] 终止可疑进程工具
- [ ] Linux/macOS 跨平台支持

---

## 📜 许可证

MIT License — 自由使用、修改、分发
