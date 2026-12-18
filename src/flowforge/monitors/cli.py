"""Cross-harness CLI (`ffa-watch`) for registering and managing FFa monitors."""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Any


def _base_url(override: str | None = None) -> str:
    return (override or os.environ.get("FFA_BASE_URL") or "http://127.0.0.1:8765").rstrip("/")


def _actor_headers() -> dict[str, str]:
    headers: dict[str, str] = {"Content-Type": "application/json"}
    room_id = os.environ.get("FFA_ROOM_ID", "").strip()
    chat_id = os.environ.get("FFA_CHAT_ID", "").strip()
    member = os.environ.get("FFA_MEMBER", "").strip()
    role = os.environ.get("FFA_ROLE", "").strip()
    if room_id or chat_id or member or role:
        headers["X-FFA-Actor-Source"] = "agent"
        if room_id:
            headers["X-FFA-Room-Id"] = room_id
        if chat_id:
            headers["X-FFA-Chat-Id"] = chat_id
        if member:
            headers["X-FFA-Member"] = member
        if role:
            headers["X-FFA-Role"] = role
    return headers


def _request(method: str, path: str, body: dict[str, Any] | None = None, *, base_url: str | None = None) -> Any:
    url = f"{_base_url(base_url)}{path}"
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, headers=_actor_headers(), method=method)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        print(f"HTTP {exc.code}: {detail}", file=sys.stderr)
        sys.exit(1)
    except Exception as exc:
        print(f"请求 FFa 失败（{url}）：{exc}", file=sys.stderr)
        sys.exit(1)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="ffa-watch", description="FFa 通用零 Token 后台监控 CLI")
    p.add_argument("--base-url", default=None, help="FFa 服务地址（默认读取 FFA_BASE_URL 或 http://127.0.0.1:8765）")
    sub = p.add_subparsers(dest="cmd", required=True)

    # add
    add_p = sub.add_parser("add", help="注册一个后台监控项")
    add_p.add_argument("--kind", required=True, choices=["process_log", "artifact", "http", "room_watchdog", "timer", "command"])
    add_p.add_argument("--name", default="", help="监控名称")
    add_p.add_argument("--note", default="", help="附加说明或唤醒提示")
    add_p.add_argument("--room-id", default="", help="目标作战群 ID（默认自动读取 FFA_ROOM_ID）")
    add_p.add_argument("--chat-id", default="", help="目标单聊/线程 ID（默认自动读取 FFA_CHAT_ID）")
    add_p.add_argument("--member", default="", help="作战群唤醒成员（默认自动读取 FFA_MEMBER）")
    add_p.add_argument("--task-id", default="", help="关联任务 ID（默认自动读取 FFA_TASK_ID）")
    # process_log / artifact / command common
    add_p.add_argument("--host", default="", help="远端 SSH 主机别名（如 955），留空为本机")
    add_p.add_argument("--pid", type=int, default=None, help="process_log: 监控的 PID")
    add_p.add_argument("--log", dest="log_path", default="", help="process_log: 日志绝对路径")
    add_p.add_argument("--gpus", default="", help="process_log: 逗号分隔 GPU 编号（如 6 或 6,7）")
    add_p.add_argument("--done-re", default=None, help="process_log: 完赛正则")
    add_p.add_argument("--error-re", default=None, help="process_log: 异常正则")
    add_p.add_argument("--stall-sec", type=int, default=900, help="process_log: 日志静默假死阈值（秒，0 为关闭）")
    # artifact
    add_p.add_argument("--path", default="", help="artifact: 单文件路径")
    add_p.add_argument("--dir", default="", help="artifact: 目录路径")
    add_p.add_argument("--glob", default="", help="artifact: 目录 glob 通配符（如 *.json）")
    add_p.add_argument("--min-count", type=int, default=1, help="artifact: 期望文件数")
    add_p.add_argument("--min-bytes", type=int, default=1, help="artifact: 单文件最小字节数")
    add_p.add_argument("--stable-sec", type=int, default=0, help="artifact: 文件静默稳定秒数")
    # http
    add_p.add_argument("--url", default="", help="http: 探测 URL")
    add_p.add_argument("--expect-status", default="200", help="http: 期望状态码（逗号分隔）")
    add_p.add_argument("--expect-text", default="", help="http: 响应必须包含关键字")
    add_p.add_argument("--forbid-text", default="", help="http: 响应禁止包含关键字")
    # timer
    add_p.add_argument("--delay-sec", type=int, default=300, help="timer: 延迟秒数")
    add_p.add_argument("--repeat", action="store_true", help="timer: 周期重复")
    add_p.add_argument("--prompt", default="", help="timer: 唤醒提示词")
    # room_watchdog
    add_p.add_argument("--watch-room-id", default="", help="room_watchdog: 被巡检的作战群 ID")
    add_p.add_argument("--member-stall-sec", type=int, default=600, help="room_watchdog: 成员卡死阈值（秒）")
    # command
    add_p.add_argument("--cmd", dest="command", default="", help="command: 只读探测命令（rc 0=继续 10=完赛 20=告警）")
    add_p.add_argument("--cwd", default="", help="command: 工作目录")
    add_p.add_argument("--timeout-sec", type=int, default=15, help="探测单次超时（秒，上限 15）")
    # schedule & policy
    add_p.add_argument("--interval-sec", type=int, default=None, help="固定探测间隔（秒）；不传则启用三段式自适应")
    add_p.add_argument("--max-wakes", type=int, default=None, help="最大唤醒次数（上限 20）")
    add_p.add_argument("--cooldown-sec", type=int, default=None, help="同类告警冷却秒数")
    add_p.add_argument("--ttl-sec", type=int, default=None, help="最长存活秒数（上限 259200）")
    add_p.add_argument("--on-done", choices=["wake_agent", "banner_only", "silent"], default="wake_agent")
    add_p.add_argument("--on-error", choices=["wake_agent", "banner_only", "silent"], default="wake_agent")
    add_p.add_argument("--on-stall", choices=["wake_agent", "banner_only", "silent"], default="wake_agent")
    add_p.add_argument("--keep-alive", action="store_true", help="完赛后不自动撤防")
    add_p.add_argument("--webhook-url", default="", help="单监控覆盖 Webhook URL")

    # list
    ls_p = sub.add_parser("list", help="列出监控项")
    ls_p.add_argument("--all", action="store_true", help="列出全站所有监控（含终态）")
    ls_p.add_argument("--active-only", action="store_true", help="仅列出活跃/暂停监控")

    # show / probe / pause / resume / cancel
    for act, hlp in (
        ("show", "查看监控详情"),
        ("probe", "立刻执行一次探测"),
        ("pause", "暂停监控"),
        ("resume", "恢复监控"),
        ("cancel", "取消并撤防监控"),
    ):
        sp = sub.add_parser(act, help=hlp)
        sp.add_argument("monitor_id", help="监控 ID")

    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.cmd == "add":
        room_id = args.room_id or os.environ.get("FFA_ROOM_ID", "").strip()
        chat_id = args.chat_id or os.environ.get("FFA_CHAT_ID", "").strip()
        member = args.member or os.environ.get("FFA_MEMBER", "").strip()
        task_id = args.task_id or os.environ.get("FFA_TASK_ID", "").strip()
        target: dict[str, Any] = {}
        if room_id:
            target = {"type": "room", "room_id": room_id, "member": member or None, "task_id": task_id or None}
        elif chat_id:
            target = {"type": "chat", "chat_id": chat_id, "task_id": task_id or None}

        probe: dict[str, Any] = {"kind": args.kind}
        if args.host:
            probe["host"] = args.host
        if args.kind == "process_log":
            if args.pid is not None:
                probe["pid"] = args.pid
            if args.log_path:
                probe["log_path"] = args.log_path
            if args.gpus:
                probe["gpus"] = [int(x.strip()) for x in args.gpus.split(",") if x.strip().isdigit()]
            if args.done_re is not None:
                probe["done_regex"] = args.done_re
            if args.error_re is not None:
                probe["error_regex"] = args.error_re
            probe["stall_sec"] = args.stall_sec
        elif args.kind == "artifact":
            if args.path:
                probe["path"] = args.path
            if args.dir:
                probe["dir"] = args.dir
            if args.glob:
                probe["glob"] = args.glob
            probe["min_count"] = args.min_count
            probe["min_bytes"] = args.min_bytes
            probe["stable_sec"] = args.stable_sec
        elif args.kind == "http":
            probe["url"] = args.url
            probe["expect_status"] = [int(x.strip()) for x in args.expect_status.split(",") if x.strip().isdigit()]
            if args.expect_text:
                probe["expect_text"] = args.expect_text
            if args.forbid_text:
                probe["forbid_text"] = args.forbid_text
            probe["timeout_sec"] = args.timeout_sec
        elif args.kind == "timer":
            probe["delay_sec"] = args.delay_sec
            probe["repeat"] = bool(args.repeat)
            if args.prompt:
                probe["prompt"] = args.prompt
        elif args.kind == "room_watchdog":
            probe["room_id"] = args.watch_room_id or room_id
            probe["member_stall_sec"] = args.member_stall_sec
        elif args.kind == "command":
            probe["command"] = args.command
            if args.cwd:
                probe["cwd"] = args.cwd
            probe["timeout_sec"] = args.timeout_sec

        schedule: dict[str, Any] = {}
        if args.interval_sec is not None:
            schedule = {"mode": "fixed", "interval_sec": args.interval_sec}

        policy: dict[str, Any] = {
            "on_done": args.on_done,
            "on_error": args.on_error,
            "on_stall": args.on_stall,
        }
        if args.max_wakes is not None:
            policy["max_wakes"] = args.max_wakes
        if args.cooldown_sec is not None:
            policy["cooldown_sec"] = args.cooldown_sec
        if args.ttl_sec is not None:
            policy["ttl_sec"] = args.ttl_sec
        if args.keep_alive:
            policy["auto_disarm_on_done"] = False
        if args.webhook_url:
            policy["webhook_url"] = args.webhook_url

        payload = {
            "name": args.name,
            "note": args.note,
            "target": target,
            "probe": probe,
            "schedule": schedule,
            "policy": policy,
        }
        res = _request("POST", "/api/monitors", payload, base_url=args.base_url)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "list":
        params: dict[str, str] = {}
        if not args.all:
            if os.environ.get("FFA_ROOM_ID"):
                params["room_id"] = os.environ["FFA_ROOM_ID"].strip()
            elif os.environ.get("FFA_CHAT_ID"):
                params["chat_id"] = os.environ["FFA_CHAT_ID"].strip()
        if args.active_only:
            params["active_only"] = "1"
        qs = f"?{urllib.parse.urlencode(params)}" if params else ""
        res = _request("GET", f"/api/monitors{qs}", base_url=args.base_url)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    mid = urllib.parse.quote(args.monitor_id, safe="")
    if args.cmd == "show":
        res = _request("GET", f"/api/monitors/{mid}", base_url=args.base_url)
    elif args.cmd == "probe":
        res = _request("POST", f"/api/monitors/{mid}/probe", {}, base_url=args.base_url)
    elif args.cmd == "pause":
        res = _request("POST", f"/api/monitors/{mid}/pause", {}, base_url=args.base_url)
    elif args.cmd == "resume":
        res = _request("POST", f"/api/monitors/{mid}/resume", {}, base_url=args.base_url)
    elif args.cmd == "cancel":
        res = _request("POST", f"/api/monitors/{mid}/cancel", {}, base_url=args.base_url)
    else:
        return 2
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
