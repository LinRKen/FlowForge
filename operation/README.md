# operation

`operation/` 保留 notify 接收、回复提取、每日历史记录，以及兼容旧用法的 prompt 命令。prompt 投递实现现位于 `src/flowforge/scripts/prompt.py`。以下 Python 模块命令在 FlowForge 根目录执行；脚本也可通过绝对路径从其他目录调用。

`prompt.py` 使用：

```bash
# 直接传入 prompt
python3 -m operation.prompt \
  --thread '<thread-id>' \
  --message '请检查当前状态。'

# 从 UTF-8 文件读取 prompt
python3 -m operation.prompt \
  --thread '<thread-id>' \
  --file '/path/to/prompt.txt'

# 与模板渲染脚本连接
python3 template/scripts/render_template.py commit_feat |
python3 -m operation.prompt --thread '<thread-id>'
```

`--thread` 必须提供真实 thread ID（UUID），不接受会话名称。UUID 会规范化为带连字符的小写形式，避免同一 ID 对应多个历史目录。FF 不负责将名称解析为 ID，也不检查该会话是否存在。

不使用 `--message` 或 `--file` 时，脚本从标准输入读取完整 UTF-8 prompt。文件和标准输入都保留原有空格、LF 和 CRLF。prompt 作为单个参数传给 `codex queue --thread <thread-id> --message <prompt>`，不经过 shell 展开，也不添加 FF 标记。

脚本先记录输入，再调用 queue，返回后记录退出码及 stdout、stderr，并将两个输出写回对应终端流。queue 输出按 UTF-8 解码，非法字节以替换字符显示；输出会在 queue 退出后显示。投递脚本不等待 Codex 回复，也不判断任务是否完成。正常返回 queue 的退出码；FF 参数或历史写入错误返回 `2`，找不到 Codex 可执行文件返回 `127`，投递期间收到键盘中断返回 `130`。

输入历史写入失败时不会调用 queue。queue 已运行后若投递结果写入失败，会明确报告 queue 的退出码及记录失败；不能据此直接重发。调用异常或中断也会尝试记录，未能记录时通过标准错误报告。

运行单元测试：

```bash
python3 -m unittest discover -s operation/tests -v
```

## 每日历史

历史保存在 `runtime/history/<thread-id>/YYYY-MM-DD.jsonl`，日期和时间统一使用 `Asia/Shanghai`：

```text
runtime/
└── history/
    ├── <thread-id>/
    │   ├── 2026-11-02.jsonl
    │   └── 2026-11-03.jsonl
    └── _unassigned/
        └── 2026-11-02.jsonl
```

每行一个 JSON 对象，分别追加三类记录，不等待输入输出配对：

| type | 记录内容 |
| --- | --- |
| `input` | `request_id`、原始 prompt（`message`），在调用 queue 前写入 |
| `delivery` | 同一个 `request_id`、queue 调用结果；不代表 Codex 已执行任务 |
| `output` | `turn_id`、`event_type`、回复正文（`message`）及完整 notify 信息（`notify`） |

三类记录都含 `recorded_at`（带 `+08:00` 时区的时间）和 `thread_id`。`delivery.status` 为 `exited` 时含 `returncode`、`stdout`、`stderr`；调用异常时为 `call_failed`，键盘中断时为 `interrupted`，后两者含异常说明 `error`，`returncode` 为 null。

`input` 只说明 FF 已保存待投递内容。`request_id` 仅保存在本地，用来关联输入与 queue 结果，不进入 prompt；当前不为 `output` 猜测请求 ID。跨天的输入、queue 结果和回复各自按发生日期归档。回复以接收 notify 的时间为准。

`output.notify` 直接包含原先独立事件文件中的全部内容：

```json
{
  "received_at": "接收时间，包含时区",
  "raw_argument": "收到的原始 JSON 字符串；缺少参数时为 null",
  "payload": "完整 JSON 解析结果；解析失败时为 null",
  "parse_error": null
}
```

原始参数、解析后的所有字段和未知字段完整保留；不会生成独立事件文件或写入 `event_file` 引用。消息中的换行在 JSONL 中以转义形式保存，解析后恢复原文。

没有文本或字段不完整的回调也记录为 `output`，包含 `validation_error`。无法提取合法回复时 `message` 为 null；空字符串回复保留为空字符串。缺少安全 thread ID 的回调写入 `_unassigned/`，其顶层 `thread_id` 为 null，原始 thread-id 仍保留在 `notify.payload` 中。

多个进程使用文件锁追加，每次追加后 flush 和 fsync，读取脚本也使用文件锁。强制终止留下不完整末行时，再次写入会报错并保留现场。记录顺序是文件追加顺序，不能用来推断并发请求的执行顺序。

历史只覆盖 FF 投递入口收到的输入和 notify 收到的回调，不等于完整 Codex 会话备份。重复回调仍分别记录。当前不做请求与回复关联、去重或 workflow 自动接续。

`prompt.py` 和 `notify.py` 都读取 FlowForge 根目录的 `config.yaml`；也可通过 `--config` 选择配置文件，或用 `--history-dir` 单独覆盖历史根目录。两端应使用相同配置，确保写入同一历史目录。未创建配置文件时，默认路径根据脚本位置确定，与调用工作目录无关。运行时历史通过 Git 忽略。

## 接收 notify

启用接收入口的命令保持不变：

```bash
codex -c 'notify=["python3","/home/lrk/FlowForge/operation/notify.py"]'
```

`notify.py` 接收单个 JSON 参数，直接将原始信息和回复追加到每日历史。接收器不会改写 Codex 配置。原有 `--events-dir` 参数已移除。

接收器退出码：`0` 表示保存成功，`1` 表示历史保存失败，`2` 表示已保存参数解析错误。合法 JSON 中的结构问题通过 `validation_error` 记录，稍后可由读取端检查。成功时不向标准输出写入内容，错误写入标准错误。

## 读取回复

从每日历史读取最后一条 `output` 的回复，可选检查目标线程：

```bash
python3 -m operation.output \
  --history '/home/lrk/FlowForge/runtime/history/<thread-id>/YYYY-MM-DD.jsonl' \
  --thread '<thread-id>'
```

使用 `--line` 选择文件中的实际行号（从 1 开始，包含 input 和 delivery 行）；选择的行必须是 output：

```bash
python3 -m operation.output \
  --history 'runtime/history/<thread-id>/YYYY-MM-DD.jsonl' \
  --line 3
```

默认从内嵌的 `notify.payload` 提取 `last-assistant-message` 原文，保留空格和换行，不补末尾换行。读取时检查 type、thread-id、turn-id 和 input-messages 的字段类型；回复缺失、为 null 或非字符串时报告错误。

添加 `--json` 查看历史路径、选中行号和完整 output 记录，也可检查无法提取文本的通知：

```bash
python3 -m operation.output \
  --history 'runtime/history/<thread-id>/YYYY-MM-DD.jsonl' \
  --json
```

JSON 输出包含 `history_file`、`line` 和 `record`。读取成功返回 `0`，文件、行号、字段或线程检查失败返回 `2`，失败时标准输出为空。读取不会追加历史，也不会执行回复中的命令。原有 `--event` 参数已替换为 `--history`。

Python 可复用 `operation.notify.receive_event`、`operation.output.load_output` 和 `operation.output.assistant_message`。`receive_event` 返回每日历史文件路径；`load_output` 返回行号和 output 记录，原始通知位于该记录的 `notify` 字段。

测试使用模拟通知，临时文件全部位于项目内。模拟样例和结果保存在 `experiments/operation/`。旧版 operation 事件的合并脚本为 `experiments/operation/migrate_event_history.py`；它先核对并写入完整原始信息，再删除已归档的独立事件文件。
