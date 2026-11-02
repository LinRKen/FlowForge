# notify 回调实验

`notify_probe.py` 使用 Python 3 标准库，将每次调用保存到同目录的 `events/` 中。每次调用生成独立的 UTF-8 JSON 文件，文件名包含接收时间和随机编号，输出位置不受调用时工作目录影响。

每条记录包含：

- `received_at`：脚本开始处理通知的时间，包含时区。
- `raw_argument`：收到的原始 JSON 字符串；缺少参数时为 `null`。
- `payload`：完整解析结果，保留所有字段；解析失败时为 `null`。
- `parse_error`：缺少参数或 JSON 解析失败的原因；正常时为 `null`。

脚本保留所有事件和重复调用。退出码：`0` 表示记录成功，`1` 表示写入失败，`2` 表示已记录参数错误。写入失败和参数错误会输出到标准错误。

## 临时启用

在终端启动一次用于实验的 Codex CLI：

```bash
codex -c 'notify=["python3","/home/lrk/FlowForge/experiments/notify/notify_probe.py"]'
```

恢复指定会话时：

```bash
codex -c 'notify=["python3","/home/lrk/FlowForge/experiments/notify/notify_probe.py"]' resume "<会话 ID>"
```

官方文档将 `notify` 描述为接收单个 JSON 参数的外部命令，当前事件为 `agent-turn-complete`；实际通知字段、触发时机及当前环境中的行为仍需实测。上述命令的临时配置是否作用于目标会话，也以实际回调为准。

## 查看结果

```bash
ls -lt /home/lrk/FlowForge/experiments/notify/events/
```

打开对应 JSON 文件，比较 `payload` 中的 `thread-id`、`turn-id`、`input-messages` 和 `last-assistant-message`。建议依次观察手动输入、空闲时 queue 输入、忙碌时 queue 输入。接收时间表示脚本启动时间，不能直接当作消息投递顺序或任务成功依据。

本地自检结果保存在 `self-check.json`。其中列出的事件由模拟参数调用脚本生成，正常模拟事件的 `type` 为 `synthetic-local-check`；这些记录不代表真实 Codex 回调。`events/` 和自检结果保留在本地，由此目录的 `.gitignore` 排除。
