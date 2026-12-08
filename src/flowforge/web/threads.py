"""Thread registry loading, workspace slash-command discovery, and conversation helpers."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

from flowforge.agy.ids import validate_conversation_id
from flowforge.agy.runner import resolve_agy_executable
from flowforge.config import FlowForgeConfig

WORKBENCH_COMMANDS: tuple[dict[str, Any], ...] = (
    {
        "command": "/help",
        "name": "help",
        "category": "workbench",
        "description": "查看所有可用 / 命令（工作台命令、当前工作区技能与 AGY 原生命令）及快捷键",
        "usage": "/help",
        "source_path": None,
    },
    {
        "command": "/reload",
        "name": "reload",
        "category": "workbench",
        "description": "重新加载当前线程历史记录、可用技能列表与线程注册表",
        "usage": "/reload",
        "source_path": None,
    },
    {
        "command": "/mode",
        "name": "mode",
        "category": "workbench",
        "description": "切换本会话执行模式（plan / auto / accept-edits / default）",
        "usage": "/mode plan",
        "source_path": None,
    },
    {
        "command": "/model",
        "name": "model",
        "category": "workbench",
        "description": "切换本会话使用的模型（输入 /model default 恢复默认）",
        "usage": "/model default",
        "source_path": None,
    },
    {
        "command": "/compact",
        "name": "compact",
        "category": "workbench",
        "description": "调用 agy conversations compact 压缩当前空闲会话磁盘体积",
        "usage": "/compact",
        "source_path": None,
    },
    {
        "command": "/switch",
        "name": "switch",
        "category": "workbench",
        "description": "按线程名称快速切换到左侧边栏中的另一个线程",
        "usage": "/switch <name>",
        "source_path": None,
    },
    {
        "command": "/harness",
        "name": "harness",
        "category": "workbench",
        "description": "热切换当前线程的底层 Harness 引擎（同步历史不断流）",
        "usage": "/harness <agy|codex|claude|kimi|deepseek>",
        "source_path": None,
    },
    {
        "command": "/plan-import",
        "name": "plan-import",
        "category": "workbench",
        "description": "跳转到「计划编排」并打开当前项目 PLANS.md 导入弹窗",
        "usage": "/plan-import",
        "source_path": None,
    },
    {
        "command": "/tui",
        "name": "tui",
        "category": "workbench",
        "description": "复制当前线程对应活跃 Harness 的原生 TUI 续聊命令到剪贴板",
        "usage": "/tui",
        "source_path": None,
    },
)

AGY_PROMPT_COMMANDS: tuple[dict[str, Any], ...] = (
    {
        "command": "/plan",
        "name": "plan",
        "category": "agy",
        "description": "在执行前制定分步实现计划",
        "usage": "/plan <需求描述>",
        "source_path": None,
    },
    {
        "command": "/grill-me",
        "name": "grill-me",
        "category": "agy",
        "description": "通过交互式追问澄清需求边界与设计决策",
        "usage": "/grill-me <主题>",
        "source_path": None,
    },
    {
        "command": "/goal",
        "name": "goal",
        "category": "agy",
        "description": "启动长程深度目标执行模式",
        "usage": "/goal <目标描述>",
        "source_path": None,
    },
    {
        "command": "/boost",
        "name": "boost",
        "category": "agy",
        "description": "针对复杂任务启用多视角深度思考与严格核验",
        "usage": "/boost <任务描述>",
        "source_path": None,
    },
    {
        "command": "/learn",
        "name": "learn",
        "category": "agy",
        "description": "把本轮修正或最佳做法沉淀为持久化规则或技能",
        "usage": "/learn <要点>",
        "source_path": None,
    },
    {
        "command": "/schedule",
        "name": "schedule",
        "category": "agy",
        "description": "创建定时或周期执行的自动化任务",
        "usage": "/schedule <定时要求>",
        "source_path": None,
    },
)


def _parse_frontmatter(text: str) -> dict[str, str]:
    """Parse top-level YAML frontmatter keys cleanly without third-party dependencies."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}
    end_idx: int | None = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break
    if end_idx is None:
        return {}

    data: dict[str, str] = {}
    current_key: str | None = None
    buf: list[str] = []

    def _flush() -> None:
        nonlocal current_key, buf
        if current_key is not None:
            data[current_key] = " ".join(part.strip() for part in buf if part.strip()).strip()
        current_key = None
        buf = []

    for line in lines[1:end_idx]:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if not line[0].isspace() and ":" in line:
            _flush()
            key, val = line.split(":", 1)
            k = key.strip()
            v = val.strip()
            if v in (">-", ">", "|", "|-"):
                current_key = k
                buf = []
            else:
                if len(v) >= 2 and v[0] == v[-1] and v[0] in {"'", '"'}:
                    v = v[1:-1]
                data[k] = v.strip()
        elif current_key is not None:
            buf.append(line)
    _flush()
    return data


def _collect_skill_ancestors(cwd: Path) -> list[Path]:
    """Collect directories walking up from cwd to the nearest .git root."""
    resolved = cwd.expanduser().resolve()
    if not resolved.exists():
        return []
    if resolved.is_file():
        resolved = resolved.parent

    candidates = [resolved, *resolved.parents]
    chain: list[Path] = []
    for folder in candidates:
        chain.append(folder)
        if (folder / ".git").exists():
            return chain
    return [resolved]


def discover_slash_commands(cwd: Path | None) -> list[dict[str, Any]]:
    """Return workbench commands, discovered workspace skills, and native AGY commands."""
    commands: list[dict[str, Any]] = [dict(item) for item in WORKBENCH_COMMANDS]
    seen_commands = {item["command"] for item in commands}

    if cwd is not None:
        seen_skills: set[str] = set()
        for ancestor in _collect_skill_ancestors(cwd):
            for skill_folder_name in (".agents", ".agent"):
                skills_dir = ancestor / skill_folder_name / "skills"
                if not skills_dir.is_dir():
                    continue
                for entry in sorted(skills_dir.iterdir(), key=lambda p: p.name):
                    if not entry.is_dir():
                        continue
                    skill_md = entry / "SKILL.md"
                    if not skill_md.is_file():
                        continue
                    try:
                        fm = _parse_frontmatter(skill_md.read_text(encoding="utf-8", errors="replace"))
                    except OSError:
                        continue
                    skill_name = (fm.get("name") or entry.name).strip()
                    if not skill_name or skill_name in seen_skills:
                        continue
                    seen_skills.add(skill_name)
                    cmd = f"/{skill_name}"
                    if cmd in seen_commands:
                        continue
                    seen_commands.add(cmd)
                    commands.append(
                        {
                            "command": cmd,
                            "name": skill_name,
                            "category": "skill",
                            "description": fm.get("description") or f"激活工作区技能 {skill_name}",
                            "usage": f"{cmd} [附加说明]",
                            "source_path": str(skill_md),
                        }
                    )

    for item in AGY_PROMPT_COMMANDS:
        if item["command"] not in seen_commands:
            seen_commands.add(item["command"])
            commands.append(dict(item))

    return commands


def load_threads_registry(threads_file: Path | None) -> dict[str, Any]:
    """Read and normalize the external threads.json registry file."""
    if threads_file is None:
        return {
            "path": None,
            "exists": False,
            "updated_at": None,
            "threads": [],
            "error": None,
        }
    resolved = Path(threads_file).expanduser()
    if not resolved.is_file():
        return {
            "path": str(resolved),
            "exists": False,
            "updated_at": None,
            "threads": [],
            "error": None,
        }
    try:
        raw = json.loads(resolved.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("threads.json 顶层必须是 JSON 对象。")
        raw_threads = raw.get("threads", [])
        if not isinstance(raw_threads, list):
            raise ValueError("threads.json 的 threads 字段必须是数组。")

        schema_version = raw.get("schema_version", 1)
        normalized: list[dict[str, Any]] = []
        for idx, item in enumerate(raw_threads):
            if not isinstance(item, dict):
                raise ValueError(f"threads[{idx}] 必须是 JSON 对象。")
            name = item.get("name")
            conv_id = item.get("conversation_id")
            cwd = item.get("cwd")
            if not isinstance(name, str) or not name.strip():
                raise ValueError(f"threads[{idx}].name 不能为空。")
            if not isinstance(cwd, str) or not cwd.strip():
                raise ValueError(f"threads[{idx}].cwd 不能为空。")

            active_harness = str(item.get("active_harness") or "agy").strip() or "agy"
            raw_bindings = item.get("bindings")
            bindings: dict[str, Any] = {}
            if isinstance(raw_bindings, dict):
                for hk, hv in raw_bindings.items():
                    bindings[str(hk)] = dict(hv) if isinstance(hv, dict) else None
            if (not isinstance(conv_id, str) or not conv_id.strip()) and isinstance(bindings.get(active_harness), dict):
                conv_id = bindings[active_harness].get("session_id")
            if not isinstance(conv_id, str) or not conv_id.strip():
                raise ValueError(f"threads[{idx}].conversation_id 不能为空。")

            norm_conv = validate_conversation_id(conv_id.strip())
            if not bindings:
                bindings = {active_harness: {"session_id": norm_conv, "synced_up_to_seq": 0, "native_cursor": {}, "injected_keys": [], "pending_delta_from_seq": None}}
            active_b = bindings.get(active_harness) if isinstance(bindings.get(active_harness), dict) else {}
            pending_seq = active_b.get("pending_delta_from_seq") if isinstance(active_b, dict) else None

            normalized.append(
                {
                    "name": name.strip(),
                    "thread_type": item.get("thread_type"),
                    "group": item.get("group"),
                    "conversation_id": norm_conv,
                    "cwd": cwd.strip(),
                    "plans_md": item.get("plans_md"),
                    "plans_js": item.get("plans_js"),
                    "created_at": item.get("created_at"),
                    "active_harness": active_harness,
                    "ledger_file": item.get("ledger_file"),
                    "bindings": bindings,
                    "pending_delta_from_seq": pending_seq,
                    "registered": True,
                }
            )

        return {
            "path": str(resolved),
            "exists": True,
            "schema_version": schema_version,
            "updated_at": raw.get("updated_at"),
            "threads": normalized,
            "error": None,
        }
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        return {
            "path": str(resolved),
            "exists": True,
            "updated_at": None,
            "threads": [],
            "error": str(exc),
        }


def resolve_thread_entry(threads_file: Path | None, identifier: str) -> dict[str, Any] | None:
    """Resolve a thread entry by thread name, active conversation_id, or any bound session_id."""
    if not identifier:
        return None
    reg = load_threads_registry(threads_file)
    for item in reg["threads"]:
        if item["name"] == identifier or item["conversation_id"] == identifier:
            return item
        bindings = item.get("bindings") or {}
        if isinstance(bindings, dict):
            for b in bindings.values():
                if isinstance(b, dict) and b.get("session_id") == identifier:
                    return item
    return None


def resolve_thread_cwd(threads_file: Path | None, conversation_id: str) -> Path | None:
    """Look up a conversation's registered cwd in threads.json when omitted."""
    entry = resolve_thread_entry(threads_file, conversation_id)
    if entry is not None:
        return Path(entry["cwd"]).expanduser()
    return None


def compact_conversation(
    config: FlowForgeConfig,
    conversation_id: str,
    *,
    timeout: float = 60.0,
) -> dict[str, Any]:
    """Run `agy conversations compact <conversation_id>` on an idle conversation."""
    conv_id = validate_conversation_id(conversation_id)
    exe = resolve_agy_executable(config.agy_executable)
    try:
        proc = subprocess.run(
            [exe, "conversations", "compact", conv_id],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
        return {
            "ok": proc.returncode == 0,
            "conversation_id": conv_id,
            "returncode": proc.returncode,
            "stdout": proc.stdout.strip(),
            "stderr": proc.stderr.strip(),
        }
    except (OSError, subprocess.SubprocessError) as exc:
        return {
            "ok": False,
            "conversation_id": conv_id,
            "returncode": 1,
            "stdout": "",
            "stderr": str(exc),
        }
