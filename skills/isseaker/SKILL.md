---
name: isseaker
description: >-
  Run and manage the local isseaker 4-stage academic literature pipeline
  (multi-source paper search across AAAI/AIJ/arXiv/CVPR/ECCV/ICCV/NeurIPS/NMI/TIP/TPAMI,
  Stage 2 abstract enrichment, Stage 3 Codex coarse screening, and Stage 4 full-text
  judgment) using CloakBrowser/Camoufox, campus-network direct routing, hidden Xvfb
  headed display, noVNC web monitor, and FFa watch for long-running jobs. Use whenever
  the user asks to search papers across venues, build a literature dataset/report, or
  run Stage 1–4 of isseaker, or invokes /isseaker.
invocation: auto
---

# `isseaker` 学术文献四阶段检索与筛选流水线

`/home/lrk/isseaker` 是本地多源学术论文检索、摘要补全、初筛与全文判定流水线。所有命令**必须**使用固定虚拟环境解释器与绝对路径，确保跨工作区、跨 Harness（`agy` / `codex` / `claude` / `kimi`）行为一致：

- **Python 解释器**：`/home/lrk/isseaker/.venv-cloakbrowser/bin/python`
- **项目根目录**：`/home/lrk/isseaker`
- **参考模板**：需要编写 Stage 1 / Stage 3 / Stage 4 YAML 配置或查询环境变量时，先读取 `references/config-templates.md`。

---

## Dependencies

- **`watch`**（FFa 内置技能）：任何预计耗时 **超过 60 秒** 的检索、摘要补全或批量判定任务（如多源 Stage 1、Stage 2、Stage 3/4 批处理），**必须**后台重定向日志运行并挂 `ffa-watch add --kind process_log` 立刻释放当前回合，严禁在工具里 `sleep` 死等。
- **`paper-reviews`**（FFa 全局技能）：当用户希望在 Stage 3 初筛后补充 OpenReview / Nature NMI 审稿意见再进入 Stage 4 判定时，先调用 `paper-reviews`，随后给 Stage 4 传入 `--include-reviews`。

---

## 核心纪律与安全边界（必须遵守）

1. **严禁绕过或破解人机验证**：
   - 若 `aij`（ScienceDirect）或 `aaai`（OJS AAAI）触发保护页，绝不尝试自动点击、脚本破解或绕过验证。
   - 开启 `--web-monitor`（或 `ISSEAKER_WEB_MONITOR=1`）时，脚本会自动暂停并在日志打印 `[human-verify][<source>]`，同时在 http://localhost:6080/ 暴露实时画面。**立刻通知用户打开 http://localhost:6080/ 手动完成一次验证**，验证通过后脚本自动继续，并把合法会话保存到持久化 Profile。
2. **默认校园网直连，不改动全局代理与 WSLg**：
   - `source/browser_factory.py` 默认剥离浏览器子进程的 `HTTP(S)_PROXY` 并传 `--no-proxy-server`，优先直连校园网，同时保留父进程环境变量供 Codex/LLM 调用。
   - 使用 `--display-mode virtual` 或 `--web-monitor` 时，仅在浏览器子进程隔离 `Xvfb` 虚拟屏并清空 `WAYLAND_DISPLAY`，不会在 Windows 桌面弹窗，也不会影响其他 WSL2 GUI 应用。
3. **默认输出落盘，不刷屏 stdout**：
   - 所有检索结果、失败记录与筛选产物均写入指定 JSON 文件，汇报给用户时只读取统计摘要与关键条目，不要把整份大 JSON 原样倾倒进对话。
4. **严禁把拦截失败误报为“没查到论文”**：
   - 每次 Stage 1 / Stage 2 结束后，**必须**检查对应的 `failures_*.json` 或 `*_failed.json`；若存在失败源或保护页拦截，必须如实向用户列出失败项及原因。

---

## Quick Start & 四阶段命令速查

### Stage 1：多源论文检索与合并去重

优先创建或复用 YAML 配置（见 `references/config-templates.md`），再通过 `run_sources.py` 统一执行：

```bash
/home/lrk/isseaker/.venv-cloakbrowser/bin/python -u /home/lrk/isseaker/scripts/run_sources.py \
  --config /home/lrk/isseaker/configs/<run_name>.yaml \
  --web-monitor
```

- **支持的 10 个源**：`aaai`、`aij`、`arxiv`、`cvpr`、`eccv`、`iccv`、`neurips`、`nmi`、`tip`、`tpami`。
- **单浏览器批处理源**：`aaai`、`aij`、`cvpr`、`iccv`、`tpami`、`tip` 会自动在单个持久化/复用会话内顺序跑完全部 `query_groups`。
- **常用覆盖参数**：
  - `--sources arxiv,neurips,cvpr`：仅跑指定子集；
  - `--engine cloakbrowser|camoufox`：切换 Chromium / Firefox 补丁内核（也可在 YAML 用 `source_engines` 按源混用）；
  - `--display-mode virtual|headed|headless`：控制后台有头 / WSLg 前台 / 纯无头；
  - `--web-monitor`（默认端口 `6080`，可用 `--web-port` 修改）：隐含 `--display-mode virtual` 与 `--human-verify`，在 http://localhost:6080/ 提供实时监控与人工接管；
  - `--reuse-group-results`：跳过抓取，直接基于已有 `_group_runs/` 重新合并与过滤。

### Stage 2：摘要补全

```bash
ISSEAKER_DISPLAY_MODE=virtual ISSEAKER_WEB_MONITOR=1 \
/home/lrk/isseaker/.venv-cloakbrowser/bin/python -u /home/lrk/isseaker/scripts/stage2/enrich_abstracts.py \
  --input <stage1_merged.json> \
  --output <stage2_enriched.json> \
  --failed-output <stage2_failed.json>
```

- `tpami` / `tip` 复用 `/home/lrk/isseaker/browser_profiles/ieee_xplore`，`aij` 复用 `browser_profiles/sciencedirect`，`aaai` 复用 `browser_profiles/aaai_ojs`。
- 调试时可加 `--limit 5` 或 `--sources aij,tpami`。

### Stage 3：标题+摘要粗筛（Codex CLI）

```bash
/home/lrk/isseaker/.venv-cloakbrowser/bin/python -u /home/lrk/isseaker/scripts/stage3/screen_papers.py \
  --input <stage2_enriched.json> \
  --config /home/lrk/isseaker/configs/<stage3_cfg>.yaml \
  --output <stage3_screened.json> \
  --kept-output <stage3_kept.json> \
  --rejected-output <stage3_rejected.json> \
  --uncertain-output <stage3_uncertain.json> \
  --failed-output <stage3_failed.json>
```

### （可选衔接）Stage 3.5：审稿记录补全

如果用户想把 OpenReview / Nature NMI 审稿意见纳入最终筛选或调研报告，切换到 **`paper-reviews`** 技能对 `<stage3_kept.json>` 执行 `scripts/fetch_reviews.py`（可选 `--summarize`），生成带 `reviews` 字段的 JSON 后传给 Stage 4。

### Stage 4：临时全文抽取与深度判定（Codex CLI）

```bash
/home/lrk/isseaker/.venv-cloakbrowser/bin/python -u /home/lrk/isseaker/scripts/stage4/judge_fulltext.py \
  --input <stage3_kept_or_with_reviews.json> \
  --config /home/lrk/isseaker/configs/<stage4_cfg>.yaml \
  --output <stage4_judged.json> \
  --kept-output <stage4_keep.json> \
  --rejected-output <stage4_reject.json> \
  --uncertain-output <stage4_uncertain.json> \
  --failed-output <stage4_failed.json> \
  --include-reviews
```

*(未跑审稿补全时去掉 `--include-reviews`。)*

### 辅助工具：手动登录 IEEE 与源连通性自检

- **手动更新 IEEE 登录态**（前台弹出 WSLg 窗口）：
  ```bash
  /home/lrk/isseaker/.venv-cloakbrowser/bin/python /home/lrk/isseaker/scripts/ieee_login.py
  ```
- **全源截图审计**：
  ```bash
  ISSEAKER_DISPLAY_MODE=virtual \
  /home/lrk/isseaker/.venv-cloakbrowser/bin/python -u /home/lrk/isseaker/scripts/validate_browser_sources.py
  ```

---

## FFa 长任务监控模式（配合 `watch` Skill）

凡是预计超过 60 秒的运行（如全量 Stage 1、几十篇以上的 Stage 2/3/4），按以下标准范式后台启动并挂 `ffa-watch`：

```bash
LOG=/home/lrk/isseaker/cache/logs/run_$(date +%Y%m%d_%H%M%S).log
mkdir -p /home/lrk/isseaker/cache/logs
nohup /home/lrk/isseaker/.venv-cloakbrowser/bin/python -u /home/lrk/isseaker/scripts/run_sources.py \
  --config /home/lrk/isseaker/configs/<run_name>.yaml \
  --web-monitor > "$LOG" 2>&1 &
PID=$!
sleep 3 && ps -p "$PID" -o pid,cmd && tail -n 20 "$LOG"
```

验活确认进程正常启动后，立刻注册零 Token 监控并结束回合：

```bash
ffa-watch add \
  --kind process_log \
  --name "isseaker Stage 1 检索" \
  --pid "$PID" \
  --log "$LOG" \
  --done-re "all selected sources completed|wrote merged json|wrote judged json|wrote screened json" \
  --error-re "human-verify|codex_auth_expired|Traceback|CloakBrowserLicenseError" \
  --stall-sec 600
```

- **关键点**：把 `human-verify` 放进 `--error-re`，这样一旦 `aij` 或 `aaai` 暂停等待人工验证，FFa 会立刻唤醒你去提醒用户打开 http://localhost:6080/ 点一次确认！

---

## Common Mistakes

1. **忘记用 `.venv-cloakbrowser/bin/python`**：系统默认 `python3` 缺少 `cloakbrowser`、`camoufox`、`openreview-py` 和 `websockify`。
2. **忘记加 `-u`（无缓冲输出）**：后台重定向到日志时，不加 `-u` 会导致日志长时间空白，延误 `ffa-watch` 捕获 `[human-verify]` 提示。
3. **不检查 `failures_*.json` 直接总结**：`run_sources.py` 在部分源失败时仍会继续合并其余成功源，必须核对失败文件再汇报覆盖度。
4. **IEEE 登录态失效仍反复重跑**：若 `tpami`/`tip` 抓不到摘要或全文，先检查登录状态并提示用户运行 `scripts/ieee_login.py`，不要盲目死循环重试。
