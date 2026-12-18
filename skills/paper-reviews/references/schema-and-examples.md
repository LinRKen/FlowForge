# `paper-reviews` 输出 Schema 与示例参考

## 1. 单篇论文 `reviews` 字段 JSON Schema

独立查询与 Stage 3 流水线增强共享同一套 `reviews` 结构：

```json
{
  "query_title": "Spatial Reasoning with Denoising Models",
  "lookup_status": "found",
  "openreview": {
    "matched_submissions": [
      {
        "forum_id": "GE0hpTC6ke",
        "forum_url": "https://openreview.net/forum?id=GE0hpTC6ke",
        "api_version": "v2",
        "matched_title": "Spatial Reasoning with Denoising Models",
        "match_score": 1.0,
        "venue": "ICML 2025",
        "venueid": "ICML.cc/2025/Conference",
        "year": "2025",
        "status": "accepted",
        "reviews_status": "ok",
        "reviews_error": "",
        "scores_summary": {
          "rating": { "count": 3, "mean": 6.67, "min": 6.0, "max": 8.0, "values": [6.0, 6.0, 8.0] },
          "confidence": { "count": 3, "mean": 3.67, "min": 3.0, "max": 4.0, "values": [3.0, 4.0, 4.0] }
        },
        "official_reviews": [
          {
            "note_id": "...",
            "reviewer": "Reviewer_XXXX",
            "rating": 6.0,
            "rating_raw": "6: Weak Accept",
            "soundness": 3.0,
            "presentation": 3.0,
            "contribution": 3.0,
            "confidence": 4.0,
            "summary": "...",
            "strengths": "...",
            "weaknesses": "...",
            "questions": "...",
            "limitations": "..."
          }
        ],
        "rebuttals_and_comments": [
          { "note_id": "...", "replyto": "...", "author_role": "Authors", "title": "...", "text": "..." }
        ],
        "meta_reviews_and_decisions": [
          { "note_id": "...", "kind": "decision", "author_role": "Program_Chairs", "decision": "Accept (poster)", "metareview": "...", "comment": "..." }
        ]
      }
    ],
    "near_matches": []
  },
  "nmi_peer_review": {
    "article_url": "",
    "has_transparent_peer_review": false,
    "peer_review_pdf_url": "",
    "local_pdf_path": "",
    "extracted_text_path": "",
    "extracted_text_preview": "",
    "error": ""
  },
  "ai_summary": {
    "overall_verdict": "...",
    "strengths_consensus": ["..."],
    "weaknesses_consensus": ["..."],
    "rebuttal_effectiveness": "...",
    "risk_flags": ["..."],
    "stage4_hint": "..."
  }
}
```

## 2. 状态枚举速查

- **`lookup_status`**：
  - `found`：拿到至少一条完整审稿正文/决策，或成功抽取到 Nature/NMI Transparent Peer Review PDF；
  - `partial`：已精准匹配到 OpenReview 投稿元数据（Venue、状态、Forum 链接），但无正文审稿（例如 `preprint_no_reviews` 或 `auth_or_challenge_required`）；
  - `not_found`：OpenReview 与 NMI 均未命中达到阈值的记录。
- **Submission `status`**：`accepted` | `rejected` | `withdrawn` | `desk_rejected` | `under_review` | `preprint` | `unknown`。
- **Submission `reviews_status`**：`ok` | `preprint_no_reviews` | `auth_or_challenge_required` | `empty_or_error`。

## 3. FFa 批量任务 `ffa-watch` 模板（>20 篇或带 `--summarize`）

```bash
LOG=/home/lrk/isseaker/cache/logs/reviews_$(date +%Y%m%d_%H%M%S).log
mkdir -p /home/lrk/isseaker/cache/logs
nohup /home/lrk/isseaker/.venv-cloakbrowser/bin/python -u /home/lrk/isseaker/scripts/fetch_reviews.py \
  --input /home/lrk/isseaker/outputs/stage3/final_kept.json \
  --output /home/lrk/isseaker/cache/reviews/stage3_with_reviews.json \
  --markdown /home/lrk/isseaker/outputs/reviews/stage3_reviews.md \
  --summarize > "$LOG" 2>&1 &
PID=$!
sleep 3 && ps -p "$PID" -o pid,cmd && tail -n 15 "$LOG"
```

挂监控：

```bash
ffa-watch add \
  --kind process_log \
  --name "paper-reviews 批量审稿补全" \
  --pid "$PID" \
  --log "$LOG" \
  --done-re "wrote markdown report|wrote json" \
  --error-re "human-verify|codex_auth_expired|Traceback" \
  --stall-sec 600
```
