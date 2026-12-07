按上下文中指定的目标仓库与分支参数（`source_branch` -> `target_branch`），完成本地合并检查并按以下模板直接执行 `git commit`（完成后汇报 commit hash 与 `git status --short`）。

执行规范：
- 依据项目 `STATE.md` / `SERVERS.md` 在目标仓库目录操作（支持本地目录或远端 SSH 主机）。
- 严格安全护栏：绝不允许将 `test/*` 分支合并进任何主线或生产分支；严禁执行 `git push` 或改写历史。
- 先只读检查仓库状态（当前分支、`git status --short`、是否存在 `.git/MERGE_HEAD`）：
  1. **若已处于合并待提交状态（`MERGE_HEAD` 存在）**：核对当前分支等于上下文指定的 `target_branch`，确认无任何未解决的冲突标记，按需要补充暂存已确认的冲突解决文件后，直接按模板执行 `git commit`。
  2. **若尚未发起合并（无 `MERGE_HEAD`）**：先确认当前工作区干净，切换到 `target_branch`（`git checkout <target_branch>`），执行 `git merge --no-ff --no-commit <source_branch>`；若无冲突则直接按模板执行 `git commit`；**一旦发生任何合并冲突，立即停机并完整汇报冲突文件列表，严禁强行提交**。
- 模板中 `<target_branch>` 替换为上下文指定的实际 `target_branch`，`Source-Branch` 填写被合并的 `<source_branch>`。
- 提交后运行 `git log -1 --stat` 与 `git status --short` 核验并汇报。
- **例外覆写**：若上下文 `note` 中明确包含「仅草拟不执行」或「仅生成命令供审核」，则只填写并输出完整 Bash 命令，不要执行合并或 `git commit`。

命令模板：
```bash
{{command/commit_merge}}
```
