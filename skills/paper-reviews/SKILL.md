---
name: paper-reviews
description: >-
  Look up, parse, and optionally summarize peer review records (OpenReview v2/v1
  submissions, ratings, official reviews, author rebuttals, meta-reviews/decisions,
  and Nature/NMI Transparent Peer Review PDFs) either standalone by paper title,
  OpenReview forum URL/ID, Nature article URL, or titles file, or after isseaker
  Stage 3 screening before Stage 4 full-text judgment. Use whenever the user asks to
  check peer reviews, OpenReview scores/decisions/rebuttals, or invokes /paper-reviews.
invocation: auto
---

# `paper-reviews` 学术论文审稿记录检索与提炼

本技能调用 `/home/lrk/isseaker/scripts/fetch_reviews.py`（底层模块 `/home/lrk/isseaker/source_reviews/`），支持**脱离流水线独立单查/批查**，也支持**接在 `isseaker` Stage 3 之后为候选论文补全审稿记录并生成 Markdown 审稿报告**。

- **Python 解释器**：`/home/lrk/isseaker/.venv-cloakbrowser/bin/python`
- **统一入口脚本**：`/home/lrk/isseaker/scripts/fetch_reviews.py`
- **Schema 与输出样例**：需要精确解析输出 JSON 字段或编写过滤脚本时，读取 `references/schema-and-examples.md`。

---

## Dependencies

- **`watch`**（FFa 内置技能）：单篇或少量（<= 10 篇）纯 API 查询通常几秒到十几秒完成，直接同步执行；若批量查询 **超过 20 篇** 或同时开启 `--summarize`（逐篇调 Codex 提炼中文审稿摘要，耗时 > 60 秒），**必须**后台落盘日志并挂 `ffa-watch add --kind process_log` 释放回合。
- **`isseaker`**（FFa 全局技能）：复用其统一浏览器工厂（`source/browser_factory.py`）和 `noVNC` 网页监控；输出 JSON 可直接传给 `scripts/stage4/judge_fulltext.py --include-reviews`。

---

## 审稿覆盖范围（向用户客观说明，勿编造）

- **OpenReview（v2 + v1 双栈，官方 `openreview-py`）**：覆盖 NeurIPS、ICLR、ICML、TMLR、CoRL、COLM、ACL ARR 等；对 arXiv 论文按标题反查常能挖出对应的顶会投稿、录用/拒稿/撤稿状态与审稿意见，且**保留同篇论文多轮投稿历史**（如去年 ICLR 被拒、今年 NeurIPS 录用）。
- **Nature / NMI（Transparent Peer Review）**：自动检测 Nature 文章页是否附带公开 `Peer Review File` PDF，有则下载缓存并用 `pdftotext` 提取审稿与作者回复文本。
- **闭源审稿期刊/会议**：IEEE（TPAMI/TIP）、Elsevier（AIJ）、AAAI 及多数年份 CVPR/ICCV 主会本身不公开官方审稿记录；若反查 OpenReview 无命中，如实报告 `not_found`（并可展示 `near_matches` 供复核），严禁臆造审稿意见。

---

## Quick Start：独立查询与流水线接入

### 1. 独立查单篇或多篇标题

```bash
/home/lrk/isseaker/.venv-cloakbrowser/bin/python -u /home/lrk/isseaker/scripts/fetch_reviews.py \
  --title "Spatial Reasoning with Denoising Models" \
  --output /home/lrk/isseaker/outputs/reviews/single.json \
  --markdown /home/lrk/isseaker/outputs/reviews/single.md
```

- 支持多次传 `--title`，或用 `--titles-file <papers.txt>`（每行一篇标题，`#` 开头为注释）。
- 已知链接时直接精确查：
  - OpenReview：`--forum "https://openreview.net/forum?id=GE0hpTC6ke"`（或直接传 Forum ID `GE0hpTC6ke`）
  - Nature / NMI：`--url "https://www.nature.com/articles/s42256-..."`

### 2. 接在 `isseaker` Stage 3 之后批量补全（可选 AI 中文审稿提炼）

```bash
/home/lrk/isseaker/.venv-cloakbrowser/bin/python -u /home/lrk/isseaker/scripts/fetch_reviews.py \
  --input /home/lrk/isseaker/outputs/stage3/final_kept.json \
  --output /home/lrk/isseaker/cache/reviews/stage3_with_reviews.json \
  --markdown /home/lrk/isseaker/outputs/reviews/stage3_reviews.md \
  --summarize
```

- 若 `--input` 传的是包含所有决定的 `final_screened.json`，可加 `--only-decisions keep,uncertain` 只查入围论文。
- 不需要 LLM 提炼时去掉 `--summarize`（纯 API 零 Token 消耗）。
- 下游 Stage 4 接入方式：
  ```bash
  /home/lrk/isseaker/.venv-cloakbrowser/bin/python -u /home/lrk/isseaker/scripts/stage4/judge_fulltext.py \
    --input /home/lrk/isseaker/cache/reviews/stage3_with_reviews.json \
    --config /home/lrk/isseaker/configs/<stage4_cfg>.yaml \
    --include-reviews
  ```

---

## OpenReview 鉴权与人机协同兜底（关键！）

OpenReview 的标题检索接口（`search_notes`）匿名可用，可直接拿到 `venue`、`status` 和 `forum_url`；但拉取完整审稿正文（`/notes?forum=...`）在未登录时会返回 `403 ChallengeRequiredError`（在输出里记为 `reviews_status: "auth_or_challenge_required"`）。

处理顺序（**严禁尝试绕过或破解验证码**）：

1. **优先纯 API 鉴权（最快、免浏览器）**：客户端会自动读取环境变量 `OPENREVIEW_USERNAME` / `OPENREVIEW_PASSWORD` / `OPENREVIEW_TOKEN` 以及用户家目录的 `~/.openreview.env`（严禁把密码写入代码、YAML 或提交进仓库）；若未配置且返回 `auth_or_challenge_required`，明确提醒用户配置 `~/.openreview.env` 或改用下方浏览器兜底。
2. **持久化浏览器 + `noVNC` 人机协同兜底**：
   ```bash
   /home/lrk/isseaker/.venv-cloakbrowser/bin/python -u /home/lrk/isseaker/scripts/fetch_reviews.py \
     --title "..." \
     --browser-fallback \
     --web-monitor \
     --output /home/lrk/isseaker/outputs/reviews/out.json \
     --markdown /home/lrk/isseaker/outputs/reviews/out.md
   ```
   - 遇到验证页时日志会输出 `[human-verify][openreview]` 并暂停；立刻通知用户打开 http://localhost:6080/ 手动完成一次验证，随后脚本自动在同一已验证浏览器上下文中拉取完整审稿 JSON。

---

## 速率控制与缓存

- OpenReview API 客户端内置 `0.6s` 请求间隔，默认走校园网直连（如需走 Shell 代理加 `--use-env-proxy`）。
- 所有查询结果自动缓存在 `/home/lrk/isseaker/cache/reviews/items/`，NMI PDF 缓存在 `/home/lrk/isseaker/cache/reviews/nmi_pdfs/`；只有明确需要重拉最新审稿或补拉之前缺鉴权的记录时才加 `--refresh`。
- 始终通过 `--output` 和 `--markdown` 将完整内容落盘，再按需摘取核心结论汇报给用户。

---

## Common Mistakes

1. **匿名模式下看到 `status=partial` 误以为没找到论文**：`partial` 表示已精准匹配到 OpenReview 投稿和录用状态，但 `/notes` 正文因未登录/需验证未拉到——提示用户配置 `OPENREVIEW_USERNAME`/`OPENREVIEW_PASSWORD` 或使用 `--browser-fallback --web-monitor` 即可补齐（配合 `--refresh`）。
2. **用 `CoRR` 预印本条目当成已审稿会议**：客户端已自动将正式会议排在 `CoRR` 之前并对 `CoRR` 标记 `preprint_no_reviews`，汇报时应以正式会议条目为主。
3. **调低 `--min-match-score` 过度导致错配**：默认 `0.92` 已兼容大小写与标点差异；仅当用户提供的是简写标题且 `near_matches` 中确认有目标论文时，才用 `--forum <forum_id>` 精确重查，不要盲目压低全局阈值。
4. **同篇论文存在多个 OpenReview Forum（如 `ICML 2025` 展示页 0 审稿 + `ICML 2025 poster` 含完整审稿）**：脚本默认拉取前 3 个匹配 Forum，汇总给用户时务必优先取 `official_reviews` 或 `meta_reviews_and_decisions` 非空的投稿条目，不要只看 `matched_submissions[0]` 就误判为无审稿。
