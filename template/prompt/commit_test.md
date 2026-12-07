按上下文中指定的目标仓库与实际验证结果，按以下模板填写校验结论并直接执行本地 `git commit`（完成后汇报 commit hash 与 `git status --short`）。

执行规范：
- 依据项目 `STATE.md` / `SERVERS.md` 在目标仓库目录操作（支持本地目录或远端 SSH 主机）。
- 先只读执行 `git branch --show-current`、`git status --short`，确认当前分支为上下文指定的 `source_branch`（且符合 `test/*` 命名）。
- `test` 分支自身修改仅限 `smoke/` 目录，路径相对于命令执行目录并逐个做好 Bash 引号处理（从代码分支合法合并引入的历史变化不受此限制）；无须新增暂存时省略 `git add` 及其后的 `&&`；若无任何可提交改动则跳过并如实汇报。
- `Tests` 如实写明验证内容、方法和范围；`Passed` 仅记录实际通过项，`Issues` 单独记录问题；未完成的验证绝不能写成通过；`Passed` 或 `Issues` 无对应项时保留标题并留空。
- `Source-Branch` 填写实际 `test` 分支名，严禁执行 `git push`。
- 提交后运行 `git log -1 --stat` 与 `git status --short` 核验并汇报。
- **例外覆写**：若上下文 `note` 中明确包含「仅草拟不执行」或「仅生成命令供审核」，则只填写并输出完整 Bash 命令，不要执行 `git commit`。

命令模板：
```bash
{{command/commit_test}}
```
