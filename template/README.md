提交模板分为三层：prompt 描述任务和执行边界，command 描述 Bash 命令结构，message 描述提交说明格式。

## FF 计划模板

从 [plan/example.json](plan/example.json) 复制一份 JSON，替换其中的填写说明，作为 FF 执行计划的起点。计划模板独立于下文的提交模板，不需要使用模板渲染脚本。模板中的字符串是填写说明，不是可以直接执行的计划值。

- 顶层的 `units` 按数组顺序执行；`id` 是计划内唯一的整数，只用来标识单元。
- 每个单元保留相同的八个键，按示例顺序书写。不适用的字段填 JSON 的 `null`。`caption` 是给人看的标题，`note` 是备注，默认填 `null`。
- `scope` 记录提交说明首行的前缀，例如 `feat(schema)`；`source_branch` 和 `target_branch` 记录实际分支名。不涉及 Git 时，这三个字段可以填 `null`。
- 直接给 Antigravity（agy）发送文本时填 `prompt`，把 `script` 设为 `null`；由脚本处理时填 `script`，把 `prompt` 设为 `null`。`script` 是一条完整的 Bash 命令行，参数和引号都写在同一个 JSON 字符串中。其他字段不会自动加入 prompt 或作为命令参数。

复制单元对象即可扩展计划。填写时，`id` 应改为不带引号的整数，不适用的值应改为不带引号的 `null`，其余内容保留为 JSON 字符串。目前这里只记录计划格式，FF 尚未实现计划执行。

## 提交模板

引用关系：

```text
prompt/commit_feat.md
    -> {{command/commit_feat}}
        -> {{message/feat}}
```

引用统一以 template/ 为根目录，支持 prompt、command 和 message 三类及其子目录；省略后缀时自动补 .md。引用不能超出对应类别目录。双花括号保留给模板引用，<scope> 等待填写项保持原样。

在 FlowForge 根目录运行：

```bash
python3 template/scripts/render_template.py commit_feat
python3 template/scripts/render_template.py commit_fix
python3 template/scripts/render_template.py commit_test
python3 template/scripts/render_template.py commit_merge
```

模板名默认在 template/prompt/ 下查找，也接受带 .md 的名称。相对文件路径以调用时的工作目录为准，绝对路径可从任意目录使用：

```bash
python3 template/scripts/render_template.py ./template/prompt/commit_feat.md
python3 template/scripts/render_template.py /home/lrk/FlowForge/template/prompt/commit_feat.md
```

原有 command 入口仍可使用，只输出拼接后的命令模板：

```bash
python3 template/scripts/render_command.py commit_feat
```

脚本逐层展开引用，在全部成功后将结果输出到标准输出；文件缺失、无效引用、引用越界或循环引用会报告到标准错误并返回非零状态，不输出部分结果。

脚本只处理文本，不运行模板中的 Bash 命令。在 FlowForge-agy 执行计划遇到 `@commit_*` 单元时，执行引擎会渲染对应模板并附带该单元的 `scope`、`source_branch`、`target_branch`、`note` 上下文，通过原生活动 `agy` 会话全自动核验并执行本地 `git commit`（默认不执行 `git push`）；仅当 `note` 中明确写明「仅草拟不执行」时才停留在生成命令阶段。

feat、fix 和 test 的命令结构为分支检查、git add、git commit，通过 && 连接。文件路径列表由 Antigravity（agy）按本次提交范围填写，每个路径分别进行 Bash 引号处理，路径以命令执行目录为准。已有暂存内容也会进入提交，需要一并检查；无须新增暂存内容时，生成的命令应省略 git add 步骤。

test 自身修改的验证内容和主动暂存的文件应位于 smoke/ 内；从代码分支合法合并引入的生产代码变化需单独区分。

commit_merge 同时兼容「已处于 MERGE_HEAD 待提交」与「从干净工作区切换到 `<target_branch>` 执行无冲突 `--no-ff --no-commit` 合并后提交」两种状态；命令检查当前分支等于单元指定的 `<target_branch>`，一旦发生合并冲突立即停机汇报。
