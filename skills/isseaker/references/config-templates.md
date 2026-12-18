# `isseaker` 配置模板与环境变量速查

## 1. Stage 1 YAML 配置模板

参考 `/home/lrk/isseaker/configs/search_example.yaml`，建议按任务保存到 `/home/lrk/isseaker/configs/<topic>.yaml`：

```yaml
query: "spatial_reasoning_2025_2026"

query_groups:
  - ["spatial reasoning"]
  - ["geometric reasoning"]
  - ["3d", "spatial", "reasoning"]

sources:
  - arxiv
  - cvpr
  - iccv
  - eccv
  - neurips
  - nmi
  - tpami
  - tip
  - aij
  - aaai

exclude_title_terms:
  - "medical"
  - "clinical"
  - "survey"

years: [2025, 2026]
display_mode: virtual
web_monitor: true
web_port: 6080
human_verify: true
human_verify_timeout: 300
limit: 10
group_retries: 2
output_dir: /home/lrk/isseaker/cache/stage1/spatial_reasoning_2025_2026

# 可选：按源切换内核（cloakbrowser 或 camoufox）
# source_engines:
#   aij: camoufox
#   aaai: camoufox

# 可选：按源透传特定参数
# source_args:
#   cvpr: ["--venue=CVPR2025"]
#   iccv: ["--venue=ICCV2025"]
```

## 2. Stage 3 粗筛 YAML 模板

```yaml
screening:
  objective: "保留与目标研究主题明显相关的候选论文（仅基于标题与摘要）。"
  scope: "早期粗筛，宁可保守保留边界样本（keep/uncertain），只剔除明确无关的论文。"
  keep_rules:
    - "标题或摘要明确涉及目标任务、方法或核心数据集。"
  reject_rules:
    - "明显属于无关领域或仅字面关键词巧合。"
  uncertain_rules:
    - "标题与摘要信息不足以判断核心贡献是否匹配。"
  notes:
    - "仅依据提供的标题与摘要判断，不使用外部猜测。"
```

## 3. Stage 4 全文判定 YAML 模板

```yaml
fulltext:
  max_context_chars: 16000
  download_retries: 3

screening:
  objective: "结合提取的论文全文（及可选的审稿意见），严格筛选真正满足研究要求的论文。"
  scope: "深度精筛，标准严于 Stage 3。"
  keep_rules:
    - "方法与实验章节证实具备真实且匹配目标的技术贡献。"
  reject_rules:
    - "全文表明实质不符（如仅做简单应用、评测或与目标机制无关）。"
  uncertain_rules:
    - "全文抽取不完整导致关键技术细节无法确认。"
  notes:
    - "优先以论文正文提取文本为主要依据，Peer review context 仅作辅助风险参考。"
```

## 4. `source/browser_factory.py` 支持的环境变量

| 环境变量 | 说明 | 默认值 |
| :--- | :--- | :--- |
| `ISSEAKER_ENGINE` | 全局引擎：`cloakbrowser`（Chromium）或 `camoufox`（Firefox） | `cloakbrowser` |
| `ISSEAKER_ENGINE_<SOURCE>` | 按源覆盖引擎，如 `ISSEAKER_ENGINE_AIJ=camoufox` | 未设置 |
| `ISSEAKER_DISPLAY_MODE` | 显示模式：`virtual` / `headed` / `headless` / `auto` | `auto` |
| `ISSEAKER_WEB_MONITOR` | 设为 `1` 启动 `noVNC` 网页监控（`[::]:6080`） | `0` |
| `ISSEAKER_WEB_PORT` | `noVNC` 本地监听端口 | `6080` |
| `ISSEAKER_VNC` | 设为 `1` 仅启动 `x11vnc`（`127.0.0.1:5900`） | `0` |
| `ISSEAKER_HUMAN_VERIFY` | 设为 `1` 遇保护页暂停等人手动验证；`0` 强制关闭 | 开 `web_monitor`/`headed` 时自动为 `1` |
| `ISSEAKER_HUMAN_VERIFY_TIMEOUT` | 人工验证最长等待秒数 | `300` |
| `ISSEAKER_PROXY` | 浏览器全局代理 URL（或 `direct` 强制直连） | 直连（剥离 Shell 代理） |
| `ISSEAKER_PROXY_<SOURCE>` | 按源指定代理，如 `ISSEAKER_PROXY_AIJ=http://...` | 未设置 |
| `ISSEAKER_USE_ENV_PROXY` | 设为 `1` 允许浏览器继承 Shell `HTTPS_PROXY`/`HTTP_PROXY` | `0` |
| `ISSEAKER_IGNORE_HTTPS_ERRORS` | 设为 `1` 允许浏览器忽略证书错误 | `0` |

## 5. 持久化 Profile 目录约定

- IEEE Xplore（`tpami` / `tip`）：`/home/lrk/isseaker/browser_profiles/ieee_xplore`
- ScienceDirect（`aij`）：`/home/lrk/isseaker/browser_profiles/sciencedirect`
- AAAI OJS（`aaai`）：`/home/lrk/isseaker/browser_profiles/aaai_ojs`
- OpenReview（浏览器兜底）：`/home/lrk/isseaker/browser_profiles/openreview`
- 使用 `camoufox` 时自动隔离至 `/home/lrk/isseaker/browser_profiles/firefox/<profile_name>`，不与 Chromium 混用。
