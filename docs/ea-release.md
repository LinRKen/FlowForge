# FlowForge EA：开发与发布

`VERSION` 是产品版本的唯一来源。EA 使用 `0.MINOR.PATCH`：功能增加 MINOR，修复增加 PATCH；预发布后缀为 `-beta.N` / `-rc.N`。标签在版本前加 `v`。构建脚本将版本写入 Electron 包和 Windows 可执行文件。

| 通道 | 源码 | Windows 解包版 | WSL 单元 / 端口 | WSL 数据目录 |
| --- | --- | --- | --- | --- |
| Stable | `main` | FlowForge | `flowforge-web.service` / 8765 | `~/.flowforge`（已有 Stable 可保留旧目录） |
| Beta | `develop` | FlowForge Beta | `flowforge-beta.service` / 8766 | `~/.flowforge-beta` |
| RC | `release/0.x.y` | FlowForge RC | `flowforge-rc.service` / 8767 | `~/.flowforge-rc` |

同一仓库用 `git worktree` 维护独立源码目录。Windows 安装路径在 `%LOCALAPPDATA%\Programs`，各通道使用独立的 Electron 配置目录和快捷键。WSL 各实例使用同一 Linux 用户，AI CLI 的登录和配置照常共用；FF 的会话、配置、日志和数据库分别保存。Beta 没有自动更新。

## 日常开发

1. 在 Stable（8765）进入「项目线程 → FlowForge EA → 项目主线」讨论需求。该对话属于 Stable，绑定 Beta 的 `develop` 源码目录供只读查看。首次接入时，在 Stable 的 Build 创建 Git Flow 项目，仓库指向 Beta 的 `develop` 工作树，并配置批准检查。若 Beta 已有批准检查，可运行 `PYTHONPATH=src python3 scripts/prepare-ea-build.py --stable-config /path/to/stable/config.yaml --beta-config /path/to/beta/config.yaml`，只复制检查设置。新版服务启动时会补建项目主线；运行中的新版也可在 Build 点击「打开项目主线」。在共享仓库安装 `bash scripts/install-git-hooks.sh`。
2. 在项目主线点「打开 Build → 新建开发任务」。Build 从 `develop` 创建 `feature/*` 工作树，打开绑定该目录的任务对话。开发后可推送功能分支。合并时选择至少一条批准检查，Build 验证合成后的提交；通过后非快进合入 `develop` 并尝试推送，失败可重试。结果写进项目主线，已完成的任务在「项目线程」里可以回看。撤回功能时，从新分支提交 revert。
3. 在 Beta（8766）运行和测试产品。按需更新 Beta：退出 Windows 托盘中的 Beta，再在 Windows PowerShell 运行 `.\desktop\scripts\build-win.ps1 -Channel beta -Launch`。服务首次安装执行 `bash desktop/wsl/install-service.sh beta --start`。更新源码后，在无 Beta 任务运行时重启 `flowforge-beta.service`。

Git hook 与 Build Git Graph 拦截对受管分支的日常推送。这些是本地防误操作措施；新克隆需安装 hook，团队服务端规则应另行配置。发布时仅对经过验收的明确引用使用 `FLOWFORGE_RELEASE_PUSH=1`；Build 不用该开关。

## 冻结、验收与发布

1. 从验收后的 `develop` 为本次功能版本创建 `release/0.x.y` worktree，把 `VERSION` 改为对应 RC 版本并提交。发布分支只做回归修复。在干净的发布 worktree 运行 `bash scripts/check-ea-release.sh`，记录提交和结果。
2. 可在该工作树执行 `bash desktop/wsl/install-service.sh rc --start`，在 Windows 运行 `.\desktop\scripts\build-win.ps1 -Channel rc -Launch`，和 Beta 并行预演。RC 冒烟不能代替 Stable + Beta 发布门槛。
3. 在发布分支准备最终 `VERSION` 和安装包，记录确切提交。在可停机的窗口、或另一套隔离的 Windows + WSL 环境，安装该候选提交的 Stable 和当前 Beta。检查两窗口各自加载 8765 或 8766，Windows 本机访问各自的 `/api/meta` 应返回对应的 `channel`、预期 `version`、不同的仓库和数据目录。依次在桌面端启动、重启、停止每个后端，确认另一方仍能访问且 `runtime.boot_id` 未变。在 Windows PowerShell 运行 `.\desktop\scripts\record-windows-smoke.ps1`，提供 `-StableCommit`、`-BetaCommit` 的完整提交 SHA 和 `-EvidencePath`，并按提示执行桌面操作。脚本核对实例版本、端口、数据目录、停止状态及启动标识，并生成 JSON 证据。回到发布工作树运行 `bash scripts/check-ea-release.sh --windows-evidence /path/to/report.json`，只有输出 `Release gate passed` 才进入下一步。升级前备份旧版；涉及当前会话时先安排切换窗口。
4. 全量回归和 Windows 实测均通过后，才把经验证的最终发布提交非快进合入 `main`。确认合并的文件树与候选一致，打与 `VERSION` 一致的带注释标签（例如 `v0.1.0`），由发布步骤推送 `main` 和这个标签。将发布修复作为独立功能分支回流 `develop`，保留 Beta 正在使用的版本号，经 Build 检查合并。
5. 紧急修复从 `main` 建 `hotfix/0.x.y`，走同样的发布门槛，合回 `main` 并打 PATCH 标签；然后回流 `develop` 和进行中的发布分支。

## 首次 Stable 切换与回退

切换前保存旧 Windows 解包目录、旧 systemd 单元文件、旧源码引用和旧数据的可恢复副本。先停止 Stable 再备份数据目录，确保 SQLite 与 WAL 一起保存。原实例如果已使用 `~/.flowforge-v2-preview`，可保留原目录及会话：在 Stable 源码目录运行 `FLOWFORGE_STABLE_STATE_DIR="$HOME/.flowforge-v2-preview" bash desktop/wsl/install-service.sh stable --start`。脚本保留原有配置；启动前确认所有 FF 路径仍指向 Stable 的数据。若升级失败，退出新版 Stable、停止其单元，恢复已备份的 Windows 解包目录、旧单元及必要的数据，再执行 `systemctl --user daemon-reload` 并启动旧单元。
