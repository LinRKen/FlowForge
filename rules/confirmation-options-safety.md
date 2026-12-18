---
trigger: always_on
description: 在 FlowForge Web 控制台向用户确认决策或提供选项时必须输出标准 ffa-question 交互卡片
---

# FlowForge 交互式选项确认规范

当回复中需要用户做决策、二选一/多选一、拍板落地方案或确认高成本/不可逆操作时，遵守以下硬约束：

1. **禁止悬空纯文本提问**：严禁只在正文里用文字写出“方案 A / 方案 B”“请确认以下 2 点”或“1. ... 2. ...”却不拉起交互选项框。
2. **必须输出 `ffa-question` 围栏块**：不要调用内置 `ask_question`（headless 模式下不可用且返回空），也不要在作战群里仅发 `ffa-dispatch`（`watch -> user`）代替选项确认；必须在回复末尾输出标准 ```` ```ffa-question ```` JSON 块后立刻结束本轮等待用户点选提交：
   ````text
   ```ffa-question
   {"questions":[{"question":"清晰的问题描述（勿手写编号）","is_multi_select":false,"options":["(Recommended) 推荐方案：简述理由","备选方案 B"]}]}
   ```
   ````
3. **卡片字段约定**：
   - 支持单题或多题（`questions` 数组，按依赖顺序排列）；单选设 `is_multi_select: false`，多选设 `true`。
   - 选项列表不要手写编号，也不要加 `Other`（前端会自动生成数字编号与自定义输入框）；推荐项置于首位并以 `(Recommended) ` 开头。
4. **纯陈述不滥用**：普通事实汇报、纯知识问答或信息已闭环不需要用户选定/拍板时，不要输出 `ffa-question` 块。
