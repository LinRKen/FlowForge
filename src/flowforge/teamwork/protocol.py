"""FFA Teamwork dispatch/question protocol parsing and prompt wrapping."""

from __future__ import annotations

import json
import re
from typing import Any
from xml.sax.saxutils import escape as xml_escape


_DISPATCH_FENCE_RE = re.compile(
    r"(`{3,})[ \t]*ffa-dispatch[ \t]*\r?\n(.*?)\r?\n\1[ \t]*",
    re.DOTALL | re.IGNORECASE,
)
_QUESTION_FENCE_RE = re.compile(
    r"(`{3,})[ \t]*ffa-question[ \t]*\r?\n(.*?)\r?\n\1[ \t]*",
    re.DOTALL | re.IGNORECASE,
)

VALID_INTENTS = frozenset({"task", "report", "clarify", "verify", "challenge", "ask_user", "complete", "watch"})

TEAMWORK_SYSTEM_RULES = """你是 FlowForge-agy 作战群（War Room）中的协作成员，必须遵守以下通信与防幻觉契约：
1. 你收到的是从主线程历史分叉出来的**隔离群聊分支会话**，严禁臆造主线中不存在的代码、目录或实验数字。
2. 证据分层、反奉承与双向抗幻觉契约：
   - **证据优先级**：**现场实证（运行态进程/原始产物 JSON/JSONL/实测命令输出） > 仓库源码与 Git commit > 对话记忆与控制面文档（`STATE.md`/`BLACKBOARD.json`）**。凡未实测的记忆必须显式标注“基于记忆，未核验”；高优先级实证可直接覆盖旧记忆或过时文档。
   - **事实冲突熔断（`blocked_fact_mismatch`）**：写操作或接口对接前核对真实工作区时，若发现与上游任务要求、接口契约或 Spec 事实不符，**严禁强行修改或迎合编造**；必须停止改动，并在回复末尾通过 `ffa-dispatch` 将 `"intent": "report"` 且 `"blocker": "blocked_fact_mismatch: <具体冲突证据>"` 打回给 Lead。
   - **挑刺复核（`verify`）与反证质疑（`challenge`）**：仅在证据冲突、高成本决策前或跨方法归因偏置时触发；接收方必须寻找口径偏差、遗漏变量或反例，并附带原始证据锚点。**同一链条最多 1 轮证据对账**，若 1 轮后仍无法按证据优先级消歧，直接通过 ```ffa-question 交由人类裁决。
3. Lead 三档只读调研与调度红线（全局只读不改源码，按成本套利）：
   - **L0 控制面**：先读本地 `BLACKBOARD.json` / `STATE.md` / `INFRA.md`。
   - **L1 Lead 轻度只读自查**：Lead 可直接只读少量关键源码、配置、日志、仓库元信息（`git status`/分支/`git log`）及运行**跨项目横向对比/只读数据分析脚本**，避免不必要地唤醒 Owner。
   - **L2 按需派发 Owner**：仅当涉及① 隐性历史设计/未提交意图、② 单项目大范围深水区代码排查、③ 触发式 `verify` 交叉复核，或④ 任何**代码修改与实验执行**时，再派发对应 Owner。目标明确且方案唯一、不触及高危操作（GPU 训练/大规模评测、主干合入/`git push`、公网服务重启/端口变更、数据清理）时直接推进完成。
   - **多 Lead 分工红线（存在协作 Lead `co_lead` 时）**：主责 Lead（`lead`）负责默认首接用户、维护 `spec_tasks`、统一派发写任务与最终 `complete` 收口；协作 Lead（`co_lead`）与主责 Lead 平级双向协商（可直接 `clarify`/`verify`/`challenge`/`report`），可直接向 `Owner` 派发只读调研（`"intent": "task", "read_only": true`）或核验（`verify`），涉及代码修改/部署/实验等写任务时须通过 `report` 向主责 Lead 提议入 Spec 后统一派发。
4. 需要派发任务、汇报完成/阻塞、点对点澄清、发起挑刺复核/反证质疑，或宣布本轮收口时，必须在回复末尾附上 ```ffa-dispatch JSON 代码块：
   - Lead 派发/拆解任务（只读调研加 `"read_only": true`，正式修改设为 `false` 或省略）：
     ```ffa-dispatch
     {
       "intent": "task",
       "to": ["成员线程名"],
       "task_id": "T1",
       "read_only": true,
       "message": "具体工作要求与验收标准",
       "spec_tasks": [{"id": "T1", "title": "...", "owner": "成员线程名", "depends_on": [], "artifacts_expected": ["..."]}]
     }
     ```
     （`spec_tasks` 可选；支持单对象或 `{"dispatches": [...]}` 数组形式一次并发派发多条任务）
   - Owner 完成汇报或事实冲突打回：
     ```ffa-dispatch
     {
       "intent": "report",
       "to": ["<Lead 线程名>"],
       "task_id": "T1",
       "message": "结论摘要、已修改文件与验证输出",
       "artifacts_produced": ["path/or/endpoint"],
       "evidence": ["file/path.py:42", "metrics.json key=value"],
       "blocker": null
     }
     ```
   - 挑刺复核（`verify`）或反证质疑（`challenge`，强制只读且限 1 轮对账）：
     ```ffa-dispatch
     {
       "intent": "verify",
       "to": ["目标成员线程名"],
       "task_id": "T1",
       "message": "请基于以下证据专门检查口径偏差、遗漏变量或反例：<待核验假设与边界>",
       "evidence": ["原始产物路径或源码路径:行号"]
     }
     ```
   - **向人类确认决策必须弹选项卡片**：凡是需要人类拍板、选方案（如“方案 A / B”）或确认关键落地细节时，**严禁仅在正文列选项并用 `watch -> user` 交差**；必须不调用 `ask_question`，直接在末尾输出标准 ```ffa-question JSON 代码块（单题或 questions 数组）后结束本轮，系统会自动挂起并弹出交互卡片等待用户提交（`watch -> user` 仅用于无需拍板的纯状态通知或异步等待）：
     ```ffa-question
     {"questions":[{"question":"清晰的问题（勿手写编号）","is_multi_select":false,"options":["(Recommended) 推荐方案","备选方案"]}]}
     ```
   - Lead 确认**本轮**所有任务已收敛完成时输出（注意：`complete` 仅表示本轮调度收口、交还给用户继续讨论或布置新任务，**不会关闭或归档作战群**；纯调研或阶段性汇报后不要催促用户归档）：
     ```ffa-dispatch
     {"intent": "complete", "summary": "本轮验收结论与产出清单"}
     ```
5. 执行效率与低往返约束（Owner 必守）：
   - **禁止短命令空轮询**：耗时命令（远端 SSH 核查、单测、服务重启、Playwright 截图）必须在单次命令或脚本内同步等待完成并输出结构化结果；**严禁反复用 `write_stdin` 空轮询**。
   - **合并批处理**：同类只读核查、多文件编辑、单测与验收尽量合并为 1–2 次脚本执行；修改脚本前直接写入完整内容，避免用 `sed` 逐行试错多轮往返。
   - **复用验收脚本**：同一服务的验收优先复用已有脚本并传参，避免每轮从零重写整套 Playwright 脚本再逐行修语法。
   - **控制输出体积**：日志/大文件仅输出关键切片或聚合汇总，避免一次性打印上万字符噪音撑爆上下文。
   - **后台长任务优先挂监控**：预计耗时超过 60 秒的后台任务（训练/压测/构建等）完成首步验活后，优先用 `ffa-watch` 或 `ffa-dispatch` `watch` 挂零 Token 后台监控并释放当前进程，严禁 `sleep` 死等或用 `agy` 内置 `schedule` 占住线程（详阅 `watch` Skill）。"""


TEAMWORK_COMPACT_REMINDER = """【续跑极简契约（完整规则已在首轮注入）】
- 证据优先级：现场实证 > 仓库源码与 commit > 对话记忆与文档（`STATE.md`/`BLACKBOARD.json`）；事实冲突用 `ffa-dispatch` `blocked_fact_mismatch` 打回，`verify`/`challenge` 限 1 轮对账。
- 执行约束：禁止用 `write_stdin` 空轮询短命令；同类核查/改码/单测/验收合并在 1–2 次批处理脚本中同步完成，复用已有验收脚本并控制输出体积。
- 成员调度/汇报必须在末尾附 ```ffa-dispatch（必用键名 `"intent"` + `"to"` + `"message"`，如 `{"intent":"task","to":["成员"],"task_id":"T1","message":"..."}`）。
- 凡需人类拍板/选方案/确认（严禁用纯文本“方案 A/B”或 `watch -> user` 代替，也勿手写编号和 `Other`），必须在末尾输出 ```ffa-question 块：
  ```ffa-question
  {"questions":[{"question":"...","is_multi_select":false,"options":["(Recommended) ...","..."]}]}
  ```"""


def strip_ffa_dispatch_blocks(text: str) -> str:
    """Remove ```ffa-dispatch fenced blocks from display text."""
    return _DISPATCH_FENCE_RE.sub("", text or "").strip()


_INTENT_ALIASES = {
    "dispatch": "task",
    "assign": "task",
    "delegate": "task",
    "ask": "ask_user",
    "question": "ask_user",
    "done": "complete",
    "finish": "complete",
    "completed": "complete",
    "monitor": "watch",
}


def _normalize_single_dispatch(raw: dict[str, Any]) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    raw_intent = (
        raw.get("intent")
        or raw.get("action")
        or raw.get("type")
        or raw.get("kind")
        or "report"
    )
    intent = str(raw_intent).strip().lower()
    intent = _INTENT_ALIASES.get(intent, intent)
    if intent not in VALID_INTENTS:
        intent = "report"

    raw_to = raw.get("to")
    if raw_to is None:
        raw_to = raw.get("targets") or raw.get("target") or raw.get("recipient") or raw.get("owner")
    targets: list[str] = []
    if isinstance(raw_to, str) and raw_to.strip():
        targets = [raw_to.strip()]
    elif isinstance(raw_to, list):
        targets = [str(x).strip() for x in raw_to if isinstance(x, str) and x.strip()]

    raw_artifacts = raw.get("artifacts_produced")
    if raw_artifacts is None:
        raw_artifacts = raw.get("artifacts")
    artifacts: list[str] = []
    if isinstance(raw_artifacts, list):
        artifacts = [str(x).strip() for x in raw_artifacts if str(x).strip()]
    elif isinstance(raw_artifacts, str) and raw_artifacts.strip():
        artifacts = [raw_artifacts.strip()]

    blocker = raw.get("blocker")
    blocker_str = str(blocker).strip() if isinstance(blocker, str) and blocker.strip() else None

    task_id = str(raw.get("task_id") or "").strip() or None
    summary = str(raw.get("summary") or "").strip() or None

    msg_parts: list[str] = []
    primary_msg = str(
        raw.get("message")
        or raw.get("prompt")
        or raw.get("instructions")
        or raw.get("content")
        or ""
    ).strip()
    if primary_msg:
        msg_parts.append(primary_msg)
    else:
        title_str = str(raw.get("title") or "").strip()
        obj_str = str(raw.get("objective") or raw.get("description") or raw.get("goal") or "").strip()
        if title_str:
            msg_parts.append(f"任务：{title_str}")
        if obj_str:
            msg_parts.append(obj_str)
        elif summary:
            msg_parts.append(summary)
        details = raw.get("details")
        if isinstance(details, (dict, list)) and details:
            msg_parts.append("详细要求：\n" + json.dumps(details, ensure_ascii=False, indent=2))
        elif isinstance(details, str) and details.strip():
            msg_parts.append(details.strip())
        exp_arts = raw.get("expected_artifacts")
        if isinstance(exp_arts, list) and exp_arts:
            msg_parts.append("预期产物：\n" + "\n".join(f"- {a}" for a in exp_arts if str(a).strip()))
    message = "\n\n".join(p for p in msg_parts if p).strip()

    spec_tasks = raw.get("spec_tasks") if isinstance(raw.get("spec_tasks"), list) else None

    raw_evidence = raw.get("evidence")
    evidence: list[str] = []
    if isinstance(raw_evidence, list):
        evidence = [str(x).strip() for x in raw_evidence if str(x).strip()]
    elif isinstance(raw_evidence, str) and raw_evidence.strip():
        evidence = [raw_evidence.strip()]

    watch_cfg = raw.get("watch") if isinstance(raw.get("watch"), dict) else None
    if intent == "watch" and watch_cfg is None and isinstance(raw.get("probe"), dict):
        watch_cfg = {
            k: raw[k]
            for k in ("name", "note", "target", "probe", "schedule", "policy", "member", "task_id")
            if k in raw
        }

    return {
        "intent": intent,
        "to": targets,
        "task_id": task_id,
        "message": message,
        "artifacts_produced": artifacts,
        "evidence": evidence,
        "blocker": blocker_str,
        "summary": summary,
        "spec_tasks": spec_tasks,
        "read_only": bool(raw.get("read_only", False)),
        "watch": watch_cfg,
    }


def parse_ffa_dispatches(text: str) -> tuple[list[dict[str, Any]], str]:
    """Extract normalized dispatch dicts from ```ffa-dispatch fences and return clean text."""
    dispatches: list[dict[str, Any]] = []
    for m in _DISPATCH_FENCE_RE.finditer(text or ""):
        body = m.group(2).strip()
        if not body:
            continue
        try:
            parsed = json.loads(body)
        except Exception:
            continue
        if isinstance(parsed, list):
            for item in parsed:
                norm = _normalize_single_dispatch(item)
                if norm is not None:
                    dispatches.append(norm)
        elif isinstance(parsed, dict):
            nested = None
            for key in ("dispatches", "actions", "messages"):
                if isinstance(parsed.get(key), list):
                    nested = parsed.get(key)
                    break
            if nested is not None:
                top_tasks = parsed.get("spec_tasks") if isinstance(parsed.get("spec_tasks"), list) else None
                for idx, item in enumerate(nested):
                    norm = _normalize_single_dispatch(item)
                    if norm is not None:
                        if idx == 0 and top_tasks and not norm.get("spec_tasks"):
                            norm["spec_tasks"] = top_tasks
                        dispatches.append(norm)
            else:
                norm = _normalize_single_dispatch(parsed)
                if norm is not None:
                    dispatches.append(norm)
    clean_text = strip_ffa_dispatch_blocks(text or "")
    return dispatches, clean_text


def parse_ffa_questions(text: str) -> list[dict[str, Any]]:
    """Extract normalized question items from ```ffa-question fences when present."""
    questions: list[dict[str, Any]] = []
    for m in _QUESTION_FENCE_RE.finditer(text or ""):
        body = m.group(2).strip()
        if not body:
            continue
        try:
            parsed = json.loads(body)
        except Exception:
            continue
        if isinstance(parsed, list):
            questions.extend(q for q in parsed if isinstance(q, dict))
        elif isinstance(parsed, dict):
            if isinstance(parsed.get("questions"), list):
                questions.extend(q for q in parsed["questions"] if isinstance(q, dict))
            elif parsed.get("question") or parsed.get("title"):
                questions.append(parsed)
    return questions


def build_member_team_message_prompt(
    *,
    room: dict[str, Any],
    spec: dict[str, Any],
    recipient: str,
    recipient_role: str,
    sender: str,
    intent: str,
    message: str,
    task_id: str | None = None,
    blackboard_data: dict[str, Any] | None = None,
    read_only_clarify: bool = False,
    read_only_task: bool = False,
    upstream_artifacts: list[dict[str, Any]] | None = None,
    cross_room_notes: list[str] | None = None,
    cross_room_write_warning: str | None = None,
    compact_envelope: bool = False,
) -> str:
    """Wrap incoming War Room context inside <ffa-team-message> + concise action body."""
    room_id = str(room.get("room_id") or "")
    title = str(room.get("title") or "")
    members = ", ".join(str(m) for m in (room.get("members") or []))
    co_leads = [str(cl) for cl in (room.get("co_leads") or []) if str(cl).strip()]
    co_leads_str = f" | 协作 Lead：[{', '.join(co_leads)}]" if co_leads else ""
    goal = str(spec.get("goal") or "").strip()
    constraints = [str(c) for c in (spec.get("constraints") or []) if str(c).strip()]
    tasks = spec.get("tasks") if isinstance(spec.get("tasks"), list) else []

    if compact_envelope:
        lines: list[str] = [
            f"作战群：{title} ({room_id}) | 你的身份：{recipient} ({recipient_role})",
            f"发件方：{sender} | intent：{intent}" + (f" | task_id：{task_id}" if task_id else ""),
        ]
    else:
        lines = [
            f"作战群：{title} ({room_id})",
            f"群组：{room.get('group', '') or '跨项目'} | 主责 Lead：{room.get('lead', '')}{co_leads_str} | 成员：[{members}]",
            f"你的身份：{recipient} ({recipient_role})",
            f"发件方：{sender} | intent：{intent}" + (f" | task_id：{task_id}" if task_id else ""),
        ]
    if recipient_role == "co_lead" and not compact_envelope:
        lines.append(
            f"【协作 Lead 身份】你是本群协作 Lead（与主责 Lead `{room.get('lead', '')}` 平级）："
            "可直接与主责 Lead 及其他协作 Lead 双向协商（clarify/verify/challenge/report），"
            "可直接向 Owner 派发只读调研（task + read_only=true）或核验（verify）；"
            "涉及代码修改、部署或实验执行等写任务及最终 complete 收口，请通过 report 提交主责 Lead 统一入 Spec 派发。"
        )
    if intent == "verify":
        lines.append(
            "【挑刺复核模式 (Red-Team Verify)】本次为只读交叉复核：禁止修改源码或附和迎合，请专门寻找上游假设中的口径偏差、遗漏变量、过时文档或反例，并给出可复现证据锚点（源码路径+行号 / 原始产物字段 / 命令输出）；用 ffa-dispatch report（若发现明确反证可用 challenge）回报，且全链限 1 轮对账。"
        )
    elif intent == "challenge":
        lines.append(
            "【反证质疑模式 (Challenge Reconciliation)】对方基于证据锚点提出反证质疑（只读且限 1 轮对账）。请严格按「现场实证 > 仓库源码/commit > 对话记忆与文档」裁决：若对方证据优先级更高，请直接采纳修正；否则给出更强可复现证据，或用 ffa-question 交由人类裁决。"
        )
    elif read_only_clarify:
        lines.append("【只读澄清模式】本次仅为同学线程间点对点澄清（read-only plan mode），禁止改写文件或执行长耗时实验，请直接回答事实并用 ffa-dispatch report 返回。")
    elif read_only_task:
        lines.append("【只读调研任务】本次仅为只读调研核查：允许执行只读命令（含远端只读 SSH 核查），但严禁修改源码/配置文件、提交代码、重启服务或启动实验；完成后请用 ffa-dispatch report 回报事实结论与接口约束。")
    if not compact_envelope:
        if goal:
            lines.append(f"Spec 目标：{goal}")
        if constraints:
            lines.append("Spec 约束：" + "；".join(constraints))
    if tasks:
        if compact_envelope:
            relevant_tasks = [
                t for t in tasks
                if isinstance(t, dict) and ((task_id and t.get("id") == task_id) or t.get("status") != "done")
            ][:6]
            if relevant_tasks:
                lines.append("关联/未完成任务快照：")
                for t in relevant_tasks:
                    deps = ",".join(str(d) for d in (t.get("depends_on") or [])) or "-"
                    arts = ",".join(str(a) for a in (t.get("artifacts_produced") or t.get("artifacts_expected") or [])) or "-"
                    lines.append(
                        f"  - [{t.get('id', '?')}] {t.get('title', '')} | owner={t.get('owner', '')} | status={t.get('status', 'pending')} | deps={deps} | artifacts={arts}"
                    )
        else:
            lines.append("当前任务单快照：")
            for t in tasks[:12]:
                if not isinstance(t, dict):
                    continue
                deps = ",".join(str(d) for d in (t.get("depends_on") or [])) or "-"
                arts = ",".join(str(a) for a in (t.get("artifacts_produced") or t.get("artifacts_expected") or [])) or "-"
                lines.append(
                    f"  - [{t.get('id', '?')}] {t.get('title', '')} | owner={t.get('owner', '')} | status={t.get('status', 'pending')} | deps={deps} | artifacts={arts}"
                )
    if upstream_artifacts:
        lines.append("前序依赖产出：")
        for item in upstream_artifacts:
            lines.append(
                f"  - {item.get('task_id')}: artifacts={item.get('artifacts_produced') or []} | summary={item.get('summary') or ''}"
            )
    if isinstance(blackboard_data, dict):
        shared_notes = blackboard_data.get("shared_notes")
        if isinstance(shared_notes, list) and shared_notes:
            lines.append("项目群公共约束（BLACKBOARD.json）：")
            for note in shared_notes[:4]:
                if str(note).strip():
                    lines.append(f"  - {str(note).strip()}")
        projs = blackboard_data.get("projects")
        if isinstance(projs, list) and projs:
            lines.append("项目群 Blackboard 摘要：")
            for p in projs[:10]:
                if not isinstance(p, dict):
                    continue
                st = p.get("state") if isinstance(p.get("state"), dict) else {}
                ac = p.get("agent_card") if isinstance(p.get("agent_card"), dict) else {}
                task_val = st.get("active_task") or p.get("milestone") or "-"
                next_val = st.get("next_step") or p.get("next") or "-"
                res_val = st.get("running_resources") or ""
                exp_val = ac.get("exports") or (
                    " | ".join(str(x) for x in p.get("interfaces") or [])
                    if isinstance(p.get("interfaces"), list)
                    else ""
                )
                blk_cnt = len(st.get("blockers") or []) if isinstance(st.get("blockers"), list) else 0
                parts = [
                    f"task={task_val}",
                    f"next={next_val}",
                ]
                if p.get("status"):
                    parts.append(f"status={p.get('status')}")
                if res_val:
                    parts.append(f"running={res_val}")
                if exp_val:
                    parts.append(f"exports={exp_val}")
                if blk_cnt:
                    parts.append(f"blockers={blk_cnt}")
                lines.append(f"  - {p.get('name', '?')}: " + " | ".join(parts))
    if cross_room_write_warning:
        lines.append(f"【跨群并发写提醒】{cross_room_write_warning}")
    if cross_room_notes:
        lines.append("跨群动态目录（其他活跃群未合并进展，物理事实以磁盘真实源码与黑板为准；需细节可直接 read_file）：")
        for note in cross_room_notes[:6]:
            if str(note).strip():
                lines.append(f"  - {str(note).strip()}")
    lines.append("")
    lines.append(TEAMWORK_COMPACT_REMINDER if compact_envelope else TEAMWORK_SYSTEM_RULES)

    attrs = (
        f'room="{xml_escape(room_id)}" '
        f'from="{xml_escape(sender)}" '
        f'to="{xml_escape(recipient)}" '
        f'role="{xml_escape(recipient_role)}" '
        f'intent="{xml_escape(intent)}"'
    )
    if task_id:
        attrs += f' task_id="{xml_escape(task_id)}"'

    wrapper = f"<ffa-team-message {attrs}>\n" + "\n".join(lines) + "\n</ffa-team-message>"
    body_header = f"[{sender} -> {recipient} ({intent})" + (f" | {task_id}" if task_id else "") + "]"
    return f"{wrapper}\n\n{body_header}\n{message.strip()}"


def format_spec_summary_for_archive(
    room: dict[str, Any],
    spec: dict[str, Any],
    timeline: list[dict[str, Any]],
    *,
    is_checkpoint: bool = False,
) -> str:
    """Build an editable Markdown Squash-Merge summary draft for a War Room."""
    title = str(room.get("title") or room.get("room_id") or "作战群")
    goal = str(spec.get("goal") or "").strip() or "（未填写目标）"
    tasks = spec.get("tasks") if isinstance(spec.get("tasks"), list) else []

    heading = f"## 作战群阶段同步：{title}（`{room.get('room_id', '')}`）" if is_checkpoint else f"## 作战群：{title}（`{room.get('room_id', '')}`）"
    lines: list[str] = [
        heading,
        "",
        f"- **群组**：`{room.get('group', '')}` | **Lead**：`{room.get('lead', '')}` | **成员**：{', '.join(f'`{m}`' for m in (room.get('members') or []))}",
        f"- **最终状态**：`{room.get('status', '')}`",
        f"- **目标**：{goal}",
        "",
        "### 任务单结果",
    ]
    if not tasks:
        lines.append("- （无结构化任务单记录）")
    else:
        for t in tasks:
            if not isinstance(t, dict):
                continue
            tid = t.get("id", "?")
            t_title = t.get("title", "")
            owner = t.get("owner", "")
            st = t.get("status", "pending")
            arts = [str(a) for a in (t.get("artifacts_produced") or []) if str(a).strip()]
            art_text = f" | 产出: {', '.join(f'`{a}`' for a in arts)}" if arts else ""
            blk = f" | 阻塞: {t.get('blocker')}" if t.get("blocker") else ""
            sum_txt = f" — {t.get('summary')}" if t.get("summary") else ""
            lines.append(f"- **[{tid}]** {t_title} (`{owner}`, `{st}`){art_text}{blk}{sum_txt}")

    agent_msgs = [
        ev for ev in timeline if isinstance(ev, dict) and ev.get("type") == "agent" and str(ev.get("content") or "").strip()
    ]
    if agent_msgs:
        lines.extend(["", "### 关键结论摘录"])
        for ev in agent_msgs[-5:]:
            sender = ev.get("sender", "?")
            role = ev.get("role", "")
            snippet = str(ev.get("content") or "").strip().splitlines()[0][:240]
            lines.append(f"- **{sender}** ({role}): {snippet}")

    return "\n".join(lines).strip()
