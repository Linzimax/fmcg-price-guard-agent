# FMCG Price Guard Agent

[![CI](https://github.com/Linzimax/fmcg-price-guard-agent/actions/workflows/ci.yml/badge.svg)](https://github.com/Linzimax/fmcg-price-guard-agent/actions/workflows/ci.yml)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue)
![MCP Ready](https://img.shields.io/badge/MCP-FastMCP-7c3aed)
![License: MIT](https://img.shields.io/badge/license-MIT-green)

**快消电商控价与渠道合规 Agent 系统（MCP 编排 + Hybrid 规则/LLM 混合裁决 + Mobile-Use 跨端取证 + HITL 熔断）**

> **脱敏说明**：本仓库为开源架构与工程演示版本。所有内置示例数据（`examples/demo_data/`）均为合成脱敏数据，不包含任何真实企业底价、真实店铺名单、登录态或设备证书。

---

## 1. 核心架构设计

针对快消品线上渠道控价巡检中「**电商标题杂乱高误报、PC 详情页价格打码、纯 VLM 操控高延迟易触发风控、跨期证据链难追溯**」四大痛点，本项目落地了 **「确定性跨端底座 + Hybrid 规则/LLM 语义裁决 + HITL 熔断」** 混合 Agent 架构，严格遵守 **稳定 > 准确 > 速率** 工程铁律。

```mermaid
flowchart TD
    U["用户 / MCP Client (自然语言或范围指令)"] --> MCP["FastMCP Server (6 个幂等原子工具 + Stateful Workflow)"]

    MCP --> T1["1. index_sync\n核心单品基准同步 + HTTP 307 mall_id 资产库"]
    T1 --> T2["2. light_scan\nPC CDP 零搜索直连扫店 (SearchBudget + 随机抖动)"]
    T2 --> T3["3. schedule_queue\n条件路由: 识别打码价 / 多SKU最低价陷阱 (<0.72x)"]

    T3 -- "命中打码 / 多SKU陷阱" --> T4["4. mobile_sku_proof\nAndroid Deep Link 直达 + 纯Python TLS 1.3 ADB + UI树遍历 + 截图留证"]
    T3 -- "高置信样本直接放行" --> T5
    T4 --> T5["5. hybrid_adjudicate\nHybrid 混合裁决引擎 + 同 mall_id 跨店去重"]

    T2 -. "检测到验证/登录失效" .-> HITL["HITL 熔断器 (exit 42 / exit 3)\n原地挂起 + JSONL 断点续跑零丢数"]
    T4 -. "检测到滑块/验证码" .-> HITL

    subgraph Hybrid ["Hybrid 混合路由 (Token 消耗降低 ~90%)"]
        R["确定性规则引擎 (~90% 样本, 0 Token)\n子系列排除 / 组合装拦截 / 安全价带"]
        L["LLM Structured Output (~10% 长尾模糊 SKU)\n拍1发2 / 买赠语义消歧 + Pydantic 强校验 + 低置信安全降级"]
        R -- "长尾模糊促销" --> L
    end

    T5 --- Hybrid
    T5 --> T6["6. export_and_diff\nruns/<YYYYMMDD>/ 批次隔离 + 双表台账导出 + 跨期增量 Diff + Trace 观测"]
```

---

## 2. 核心工程亮点

### 2.1 Agentic Workflow 与 6 个幂等 MCP 原子工具
将人工巡检 SOP 抽象为 6 个支持 **FastMCP** 协议的幂等原子工具，严格执行 `runs/<YYYYMMDD>/` 批次隔离与 `trace.jsonl` 全链路观测：

| # | MCP Tool | 职责 | 幂等与容错机制 |
| :-: | :--- | :--- | :--- |
| 1 | `tool_index_sync` | 同步官方核心单品基准 + 维护永久 `mall_id` 映射库 | 原子写替换 + 无鉴权 HTTP 307 重定向解析 |
| 2 | `tool_light_scan` | PC CDP 零搜索直连扫店（支持 `tier1/active/all`） | JSONL 断点续跑 + `SearchBudget` 限流 + 随机抖动 |
| 3 | `tool_schedule_queue` | 条件路由：识别 PC 打码价与多 SKU 最低价陷阱 | 按 `goods_id` 去重入队，仅在有待核项时触发移动端 |
| 4 | `tool_mobile_sku_proof` | Android Deep Link 直达 + UI 树遍历多规格 + 截图留证 | 遇验证码立即 `exit 42` 挂起不触屏，已核 SKU 实时落盘 |
| 5 | `tool_hybrid_adjudicate` | 确定性规则 (~90%) + LLM Structured Output (~10%) | 置信度阈值防幻觉校验 + 同 `mall_id` 跨店去重 |
| 6 | `tool_export_and_diff` | 自动回填双表合规台账 Excel + 跨期增量 Diff | `safe_save` 防文件占用崩溃 + 自动揪出虚假下架重开店 |

### 2.2 Hybrid 混合裁决引擎 & Golden Eval 闭环
- **确定性防误判护栏（`rule_engine.py`）**：
  - 排除非核心子系列（`0添加 / 有机 / 淡盐 / 蒸鱼豉油` 等）与多品组合装/多规格混卖；
  - **多 SKU 最低价陷阱拦截**：标题含 `*N/整箱` 但折合单价 `< 0.72 × unit_min` 时严禁直接判一级，强制路由至移动端实测；
  - **单瓶安全价带**：无明确件数时 `[1.00, 1.65] × unit_min` 判合规单瓶，杜绝将 1.5 倍单瓶高价误推为 2 瓶低价；
  - **临期降级保护**：仅临期商品低价的店铺按规降为二级，不冤枉正常清仓店铺。
- **LLM Structured Output（`llm_arbiter.py`）**：仅对 `拍1发2 / 买1送1 / 非标促销` 等 ~10% 长尾模糊样本触发 Pydantic 强校验结构化输出；置信度 `< 0.80` 自动安全降级为 `pending_mobile`，彻底杜绝幻觉误罚。
- **离线 Eval 评测（`eval_suite.py`）**：内置 20 条边界 SKU 黄金评测集（覆盖 `拍1发2 / 买1送1 / 组合装 / 0添加 / 薄盐串台 / 多SKU陷阱 / 临期清仓 / 单瓶1.45x安全价带`），实测对比如下（运行 `price-guard eval` 一键复现）：

| 策略 | 边界集准确率 | 误报 (FP) | 漏报 (FN) | 待移动端复核 | LLM 路由数 | Token 节省率 (vs 全量 LLM) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| **Rule-Only（纯规则）** | 85.0% | **0** | 2 | 6 | 0 | 100.0% |
| **Hybrid（规则 + LLM Structured Output）** | **100.0%** | **0** | **0** | **3（减半）** | 4 / 20 | **81.7%**（千店实测 ~90%） |

> 注：低置信度（`< 0.80`）或触发 `< 0.72x` 多 SKU 陷阱的样本绝不自动判低价，而是安全降级至 `pending_mobile` 交由移动端 Deep Link 实锤取证。

### 2.3 跨端 Mobile-Use 执行层 & HITL 熔断
- **放弃高延迟纯 VLM 方案**：采用 `PC 轻扫 + Android Deep Link (goods_id 唤起) + uiautomator 无障碍 UI 树动态定位`，单次取证耗时由数十秒降至秒级。
- **纯 Python TLS 1.3 ADB 直连（`adb_tls.py`）**：直接实现 Android 11+ 无线调试 `CNXN -> STLS -> TLS 1.3` 握手协议，彻底摆脱 Windows `adb.exe` 会话隔离崩溃问题。
- **无鉴权 HTTP 307 协议解析（`shortlink_307.py`）**：无需登录态，拦截 307/302 `Location` 响应头 0.1s 提取永久数字 `mall_id`。
- **HITL 熔断机制（`hitl.py`）**：任意端检测到滑块/拼图/安全验证，立即抛出 `HitlCircuitBreaker(exit_code=42)` 停机交人处理，人工过验证后同 `run_id` 一键续跑零丢数。

---

## 3. 快速体验（零外部依赖，离线 3 秒跑通全链路）

无需登录电商账号、无需连接手机、无需配置 API Key，即可完整运行 2 期批次对比 Demo、Golden Eval 评测与单元测试：

```bash
# 1. 创建隔离环境并安装依赖（推荐 uv）
uv venv && .venv\Scripts\activate   # macOS/Linux: source .venv/bin/activate
uv pip install -e ".[dev]"

# 2. 运行离线 2 期全链路 Demo（自动生成 runs/20261201 与 runs/20261208 双表 Excel、Trace 与跨期 Diff）
price-guard demo

# 3. 运行 Golden Eval 评测（对比 Rule-Only vs Hybrid 准确率、误报率与 Token 节省率）
price-guard eval

# 4. 运行全套单元测试
pytest -v
```

### 作为 MCP Server 接入（Cursor / Claude Desktop / Antigravity）
```json
{
  "mcpServers": {
    "fmcg-price-guard": {
      "command": "price-guard-mcp"
    }
  }
}
```

---

## 4. 项目结构

```text
fmcg-price-guard-agent/
├── src/price_guard/
│   ├── config.py                  # 零硬编码路径配置与 runs/<YYYYMMDD>/ 批次隔离
│   ├── schemas.py                 # Pydantic v2 模型（工具 I/O、LLM Structured Output、Diff）
│   ├── hitl.py                    # Exit 42 / Exit 3 HITL 熔断器与 JSONL 断点续跑
│   ├── trace.py                   # 全链路结构化 Trace 日志 (trace.jsonl)
│   ├── workflow.py                # 条件路由状态机编排器
│   ├── mcp_server.py              # FastMCP 服务入口（暴露 6 原子工具 + 编排 + Eval）
│   ├── cli.py                     # CLI 入口（demo / eval / run / mcp）
│   ├── adjudicator/
│   │   ├── rule_engine.py         # 确定性规则引擎（~90% 样本，0 Token）
│   │   ├── llm_arbiter.py         # OpenAI 兼容 Structured Output + 离线 Mock Arbiter
│   │   ├── hybrid.py              # Hybrid 混合路由器 + 同 mall_id 跨店去重 + Token 统计
│   │   └── eval_suite.py          # Golden Eval 评测脚本
│   ├── executors/
│   │   ├── pc_cdp.py              # PC Chrome CDP 轻扫器 + SearchBudget 限流
│   │   ├── adb_tls.py             # 纯 Python TLS 1.3 ADB 无线调试客户端
│   │   ├── mobile_deeplink.py     # Android Deep Link 直达 + UI 树遍历 + 截图留证
│   │   └── shortlink_307.py       # 无鉴权 HTTP 307 mall_id 解析器
│   └── tools/
│       └── atomic.py              # 6 个幂等原子工具实现
├── examples/demo_data/            # 100% 脱敏合成数据集 + 20 条 Golden Eval 边界用例
└── tests/test_price_guard.py      # 核心逻辑与端到端闭环单元测试
```

---

## 5. License

MIT License. 本项目仅用于 AI Agent 工程架构、MCP 工具编排与端到端合规工作流技术展示。
