# Motivation Anchor

**面向 AI 编程 Agent（Antigravity + Codex CLI）的零依赖「初心锚定与防削足适履」护栏。**

[English](README.md) | **简体中文**

现有的 Agent 记忆系统大多只关注召回事实（RAG / 情景记忆）或跟踪防御性清单（`todo.md` / 约束列表）。但在长程多轮任务中，模型仍然会系统性地在两种失败模式下背离最初的**核心动机（Why / Soul）**：

1. **负向反馈下的“削足适履”**——经历数十次工具调用和上下文压缩后，用户的一句局部批评（例如*“这个笑太假了”*、*“这项检查没过”*）会让模型选择用**删掉核心卖点或产品钩子**的方式“解决报错”，换取所有定量指标全绿。
2. **低摩擦工程回音室**——哪怕在零压缩的全新会话中，多模型并行评审也会读取漂移后的最新仓库快照，一起收敛到阻力最小、风险最低的“安全工程化”路径（例如把一个面向用户的视觉产品默默改成 CLI/配置工具，砍掉用户真正关心的灵魂）。

**Motivation Anchor** 用**零外部依赖**、**零向量数据库**、**常态零 Token 开销**的方式解决这一问题：将置顶的正向初心账本与确定性生命周期 Hook 结合起来。

---

## 三层初心锚定架构

| 层级 | 作用范围 | 存储位置 | 核心职责 |
| :--- | :--- | :--- | :--- |
| **L1 · 项目灵魂（Project Soul）** | 跨会话、跨模型、跨 Swarm | `<workspace>/.agent-state/ledger.md`（`M* [global]`） | 不可妥协的产品宪法与审美底线；渲染在所有防御性约束（`C*` / `X*` / `D*`）最上方，并在派发子代理 / Codex 任务时首段注入。 |
| **L2 · 任务锚点（Task Anchor）** | 单个功能、交付物或实验的多轮返修 | `ledger_cli.py add --kind motivation --scope space:<task>` | 锁定当前交付物不可删改的核心爽点；交付后通过 `close` 释放 500-token 活跃预算。 |
| **L3 · 会话锚点（Session Anchor）** | 长单会话（即使无业务仓库） | Antigravity: `<artifactDirectoryPath>/scratch/motivation_anchor.md`<br>Codex: `<tempdir>/motivation-anchor-codex-<uid>/anchor_<session_id>.md` | ≤120-token 四行轻量卡片（`真问题 / 不可牺牲核心爽点 / 禁止削足适履项 / 变更须确认`），按会话隔离，零仓库污染。 |

---

## 确定性生命周期回锚 Hook

两个 Hook 均为单文件 Python 3 标准库脚本（`fail-open`、`<5ms` 快速退出、无锚点时 **0 Token 开销**）：

- **Antigravity**（`hooks/antigravity_motivation_reanchor.py` → `PreInvocation`）：
  - `cold_start`：第 1 轮首次唤醒时呈现项目/任务级 `M*`。
  - `compaction`：增量扫描 `transcript.jsonl` 中新增的 `type: "CHECKPOINT"` 压缩事件，压缩后立即重新钉住核心初心（严格每次压缩只触发一次）。
  - `critique_guard`：识别局部返修/负向反馈信号（带冷却与去重），显式提醒只改实现方式、严禁删砍核心卖点。
  - `horizon`：长程步数超过阈值（55 步）时温和复述。
  - `anchor_updated`：跨轮次同步更新后的 `M*` 条目。
- **Codex CLI**（`hooks/codex_motivation_reanchor.py` → `SessionStart`, `UserPromptSubmit`, `PreCompact`）：
  - `SessionStart`（`startup|resume|compact`）：通过 `hookSpecificOutput.additionalContext` 注入项目/任务 `M*` + 会话锚点。
  - `PreCompact`：在 `<tempdir>` 中静默记录单会话压缩锁存（零仓库写入，不输出不受支持的 `additionalContext`）。
  - `UserPromptSubmit`：消费待处理的压缩锁存、防护负向反馈返修轮次（`critique_guard`），并在每 12 轮触发长程复述（`horizon`）。

---

## 快速开始

### 1. 安装 / 同步到 Antigravity 与 Codex CLI

```bash
# 安全预览变更
python3 scripts/install.py --all --dry-run

# 为双端安装/同步规则、Hook 与账本 CLI（幂等合并，保留现有 Hook）
python3 scripts/install.py --all
```

> **Codex CLI 提示：** 若 Codex 提示需要信任新 Hook，在交互式 Codex 会话中运行一次 `/hooks` 批准 `~/.codex/hooks/motivation_reanchor.py` 即可。

### 2. 添加项目级或任务级初心锚点

```bash
# 初始化工作区轻量账本（≤500 tokens 活跃预算）
python3 ledger/ledger_cli.py init --workspace /path/to/repo --name "My Project"

# 钉住项目级灵魂（永远渲染在所有约束最上方）
python3 ledger/ledger_cli.py add --workspace /path/to/repo \
  --kind motivation --source "founder" \
  --text "核心产品定位与不可妥协的用户爽点；辅助工具绝不可反客为主。"

# 为多轮返修的交付物钉住临时任务锚点
python3 ledger/ledger_cli.py add --workspace /path/to/repo \
  --kind motivation --scope space:launch-demo \
  --text "保留演示前后的视觉反差；修复局部瑕疵时不可削弱对比冲击。"

# 在派发子代理或跨模型盲审前导出紧凑首段约束块
python3 ledger/ledger_cli.py inject --workspace /path/to/repo --format codex --space launch-demo
```

### 3. 运行测试套件

```bash
python3 -m unittest discover -s tests -p "test_*.py" -v
```

---

## 仓库结构

```text
motivation-anchor/
├── ledger/ledger_cli.py                         # ≤500-token 工作态账本 CLI（M* 核心初心置顶）
├── hooks/
│   ├── antigravity_motivation_reanchor.py       # Antigravity PreInvocation 单文件 Hook
│   └── codex_motivation_reanchor.py             # Codex CLI SessionStart / UserPromptSubmit / PreCompact Hook
├── rules/
│   ├── antigravity-motivation-anchor.md         # Antigravity 常驻全局规则
│   └── codex-agents-snippet.md                  # 同步写入 ~/.codex/AGENTS.md 的受管区块
├── scripts/install.py                           # 幂等双端安装器与 hooks.json 合并脚本
└── tests/                                       # 标准库 unittest（账本 + AGY Hook + Codex Hook + 安装器 + 并发/模糊测试）
```

---

## AI 编程提效工具矩阵（Fly-Pluche Agentic Coding Toolkit）

Motivation Anchor 是 **Fly-Pluche Agentic Coding Toolkit** 的一员——一套彼此独立、可组合、面向多 Agent 研发工作流的轻量开源工具矩阵：

| 工具 | 矩阵定位 | 核心价值 | 仓库 |
| :--- | :--- | :--- | :--- |
| **[TokXray](https://github.com/Fly-Pluche/TokXray)** | Token 与缓存诊断 | 透视 Token 浪费、缓存雪崩、闲置 MCP 税与子代理烧钱根因 | `Fly-Pluche/TokXray` |
| **[AgentInbox](https://github.com/Fly-Pluche/AgentInbox)** | 跨端会话收件箱 | 跨端会话收件箱，一眼看清哪个 Agent 正在等你拍板或报错 | `Fly-Pluche/AgentInbox` |
| **[LabTree](https://github.com/Fly-Pluche/LabTree)** | 科研记忆与实验分支树 | 零依赖科研记忆与可视化实验分支树作战台 | `Fly-Pluche/LabTree` |
| **[motivation-anchor](https://github.com/Fly-Pluche/motivation-anchor)** | 目标防漂移与压缩护栏 | 跨压缩防"削足适履"的三层初心锚点护栏 | `Fly-Pluche/motivation-anchor` |
| **[agent-bubbles](https://github.com/Fly-Pluche/agent-bubbles)** | 对话气泡皮肤与专注 HUD | 零依赖 AI 对话气泡换肤引擎与极简专注 HUD | `Fly-Pluche/agent-bubbles` |

---

## License

MIT
