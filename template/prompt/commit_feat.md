按上下文中指定的目标仓库与单元边界，核对本次 feat 分支改动并按以下模板直接执行本地 `git commit`（完成后汇报 commit hash 与 `git status --short`）。

执行规范：
- 依据项目 `STATE.md` / `SERVERS.md` 在目标仓库目录操作（支持本地目录或远端 SSH 主机）。
- 先只读执行 `git branch --show-current`、`git status --short`、`git diff --stat`，确认当前分支为上下文指定的 `source_branch`（且符合 `feat/*` 命名）。
- 仅暂存本单元涉及的文件（`feat/*` 严禁包含 `smoke/` 下测试脚本），路径相对于命令执行目录并逐个做好 Bash 引号处理；若已有正确暂存内容或无须新增 `git add`，省略 `git add` 及其后的 `&&`；若工作区和暂存区均无任何可提交改动，直接汇报情况并跳过提交，禁止造空提交。
- `Source-Branch` 填写实际分支名，`scope` 使用上下文给定值（未指定则按改动作用域填写）。
- 严禁执行 `git push`。
- 提交后运行 `git log -1 --stat` 与 `git status --short` 确认工作区状态干净并汇报。
- **例外覆写**：若上下文 `note` 中明确包含「仅草拟不执行」或「仅生成命令供审核」，则只填写并输出完整 Bash 命令，不要执行 `git commit`。

命令模板：
```bash
{{command/commit_feat}}
```
