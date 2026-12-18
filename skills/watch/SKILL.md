---
name: watch
description: Register and manage FFa zero-token background monitors (`ffa-watch` / `ffa-dispatch watch`) for long-running jobs (>60s), remote GPU training/probes, artifact readiness, HTTP health checks, War Room watchdogs, or timers. Read whenever waiting on background processes/artifacts/services or when invoked via `/watch`.
invocation: auto
---

# FFa 通用零 Token 后台监控规范（`watch` Skill）

FFa 内置了持久化、跨 Harness（`agy` / `codex` / `claude` / `kimi` 通用）、零 Token 的后台监控引擎。你应当用它来替代 `sleep` 死等、反复轮询和 `agy` 内置 `schedule`。

## 一、核心原则（必须遵守）

1. **优先用 FFa `watch`，禁止 `sleep` 或占住 `agy` 内置 `schedule`**
   - 在 FFa 环境中启动长任务后，**必须优先使用 `ffa-watch` CLI 或作战群 `ffa-dispatch` `watch`**，然后**立刻结束当前回合释放进程**。
   - **不要**在 `run_command` 里 `sleep` 死等，也**不要**调用 `agy` 内置 `schedule` 占住线程（内置 `schedule` 会占住 `active_members`、阻塞其他消息、重启丢失且容易撞空闲超时）。
2. **隐式 vs 显式调用边界**
   - **一次性长耗时任务（允许隐式自挂）**：当你启动或需要等待预计耗时 **超过 60 秒** 的后台任务（GPU 训练、压测、评测、大编译、远端数据处理等）时，完成首步验活后**自动挂一个完赛自撤防的监控**（`auto_disarm_on_done=true`）并结束回合，等待 FFa 在完赛或报错时自动带摘要叫醒你。
   - **长期常驻 / 周期巡检（必须用户显式要求）**：如全天盯网页/端口（`http`）、周期定时巡检（`timer --repeat`）、作战群长期自巡检（`room_watchdog`），**仅当用户输入 `/watch` 或明确要求“帮我长期盯着/定时检查”时**才可创建，未经要求不得擅自创建常驻监控。
3. **权限与归属**
   - FFa 已自动为当前子进程注入只读上下文环境变量：`FFA_BASE_URL`、`FFA_ROOM_ID`、`FFA_CHAT_ID`、`FFA_MEMBER`、`FFA_ROLE`、`FFA_TASK_ID`。
   - 直接运行 `ffa-watch` 即可自动归属当前会话，无需手填 ID。
   - 作战群 Owner 默认只能盯自己的任务（完赛后由 FFa 先叫醒你完成核验，再由你发 `report` 给 Lead；你挂上监控后同群 Fan-in 会自动等待你，不会提前唤醒 Lead）。Lead 可额外用 `--member` 指定唤醒本群其他成员。严禁跨群/跨会话挂监控。

## 二、六类探针选型速查

| 场景 | 探针 `--kind` | 关键参数 | 说明 |
| :--- | :--- | :--- | :--- |
| 本地/远端训练、压测、脚本进程与日志 | `process_log` | `--host 955 --pid <PID> --log <绝对路径> --gpus 6 --done-re "..." --error-re "..." --stall-sec 900` | 同主机自动批处理 + SSH 复用 + 日志按字节偏移增量读，不重报旧错 |
| 等待结果文件或目录内 N 个产物落盘 | `artifact` | `--host 955 --path <文件>` 或 `--dir <目录> --glob "*.json" --min-count 5` | 适合等多个结果文件凑齐 |
| 盯本地端口或公网服务可用性 | `http` | `--url https://... --expect-status 200 --expect-text "..."` | 边缘触发（仅状态翻转时告警） |
| 定时复查 / 延迟提醒 | `timer` | `--delay-sec 300 [--repeat] --prompt "..."` | 默认一次性，命中即撤防 |
| 作战群防卡死自巡检 | `room_watchdog` | `--member-stall-sec 600` | 0 网络开销内存检查，仅限作战群 |
| 自定义只读检查（兜底） | `command` | `--cmd "..." [--host 955] --timeout-sec 15` | 退出码约定：`0`=继续等，`10`=完赛，`20`=告警；输出硬裁剪 <=1.5KB |

## 三、常用命令示例（`ffa-watch`）

### 1. 盯远端 `955` GPU 训练/压测（最常用）
```bash
ffa-watch add \
  --kind process_log \
  --name "LoRA-FT 单卡压测 GPU6" \
  --host 955 \
  --pid 3288931 \
  --log /home/linruikang/data/smoke/CL/CL-Methods/Qwen3-VL/vram-probe/lora-ft/probe.log \
  --gpus 6 \
  --done-re "VRAM_PROBE_DONE|ALL DONE" \
  --stall-sec 900
```

### 2. 盯结果目录凑齐 5 份 JSON
```bash
ffa-watch add \
  --kind artifact \
  --name "5方法压测结果凑齐" \
  --host 955 \
  --dir /home/linruikang/data/smoke/CL/CL-Methods/Qwen3-VL/vram-probe/results \
  --glob "*.json" \
  --min-count 5
```

### 3. 盯公网或本地 HTTP 服务（仅用户显式要求时）
```bash
ffa-watch add \
  --kind http \
  --name "hub.linrken.top 探活" \
  --url https://hub.linrken.top/_portal/api/health \
  --expect-status 200 \
  --interval-sec 180
```

### 4. 查看、立即探测与取消
```bash
ffa-watch list --active-only
ffa-watch show <monitor_id>
ffa-watch probe <monitor_id>
ffa-watch cancel <monitor_id>
```

## 四、作战群 `ffa-dispatch` `watch` 写法（可选）

在作战群中，除了直接运行 `ffa-watch add` 外，也可以在回合末尾输出 `ffa-dispatch` `watch` 声明来挂监控并优雅结束本轮（不提前触发 `report`）：

````text
```ffa-dispatch
{
  "intent": "watch",
  "task_id": "T15a",
  "message": "已在 955 GPU 6 启动后台压测并完成首步验活，挂起零 Token 监控待完赛后自动唤醒验收。",
  "watch": {
    "name": "LoRA-FT 压测 GPU6",
    "probe": {
      "kind": "process_log",
      "host": "955",
      "pid": 3288931,
      "log_path": "/home/linruikang/data/smoke/.../probe.log",
      "gpus": [6]
    }
  }
}
```
````

## 五、被监控唤醒后的标准动作

- 你收到的唤醒消息已包含裁剪后的最新摘要（触发原因 + 关键指标 + 末 8 行日志），**不要再盲目重读全量旧日志**。
- 如果是 `done`：先做一次轻量产物与仓库完整性核验，确认无误后在作战群发 `report`（或单聊直接向用户汇报结果）。
- 如果是 `error` / `stalled`：先判断是预期试探（如 OOM 试探档）还是真实故障；真实故障按需修复/重跑并挂新监控，切记先取消失效的旧监控（`ffa-watch cancel <id>`）。
