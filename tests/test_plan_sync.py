from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from zoneinfo import ZoneInfo

from aiohttp.test_utils import TestClient, TestServer

from flowforge.config import FlowForgeConfig
from flowforge.defaults import REPOSITORY_ROOT
from flowforge.executor.plan import PlanError
from flowforge.executor.plan_sync import (
    collapse_script_to_command,
    compile_plans_md,
    expand_command_to_script,
    sync_plan_to_plans_md,
)
from flowforge.scripts.plan_sync import main as plan_sync_cli
from flowforge.web.server import create_app

from tests.test_web_api import _write_fake_agy


SAMPLE_TWO_PHASE_PLANS = """# Demo 项目阶段计划（PLANS）

> 说明头保持不变。

## 阶段：`阶段一：初始化`

- **状态**：`已完成`
- **涉及服务器与仓库**：`885` : `/tmp/repo`
- **阶段目标**：完成基础环境准备
- **验收标准**：
  1. 环境检查通过

### 执行单元

> 这里是阶段一的执行单元说明，回写时必须保留。

#### Unit 1: 环境检查
- **scope**: `null`
- **source_branch**: `main`
- **target_branch**: `null`
- **command**: `echo ready`
- **note**: `null`
- **prompt**: `null`

## 阶段：`阶段二：核心开发`

- **状态**：`进行中`
- **涉及服务器与仓库**：`955` : `/tmp/repo`
- **阶段目标**：完成功能开发并提交
- **验收标准**：
  1. 单元测试全部通过
  2. 提交命令格式正确

### 执行单元

> 语义占位词约定：`@commit_feat` 等自动展开。

#### Unit 1: 实现核心逻辑
- **scope**: `feat(core)`
- **source_branch**: `feat/core`
- **target_branch**: `null`
- **command**: `null`
- **note**: `null`
- **prompt**:
  > 第一行指令
  >
  > 第二段指令

#### Unit 2: 生成提交命令
- **scope**: `feat(core)`
- **source_branch**: `feat/core`
- **target_branch**: `null`
- **command**: `@commit_feat`
- **note**: `人工确认节点：仅生成提交命令，不直接执行`
- **prompt**: `null`
"""


class PlanSyncTests(unittest.TestCase):
    def test_placeholder_roundtrip(self) -> None:
        for key in ("commit_feat", "commit_fix", "commit_test", "commit_merge"):
            expanded = expand_command_to_script(f"@{key}")
            expected_script = REPOSITORY_ROOT / "template" / "scripts" / "render_template.py"
            self.assertEqual(expanded, f"python3 {expected_script} {key}")
            self.assertEqual(collapse_script_to_command(expanded), f"@{key}")

        self.assertEqual(collapse_script_to_command("python template/scripts/render_template.py commit_test.md"), "@commit_test")
        self.assertEqual(expand_command_to_script("pytest -q"), "pytest -q")
        self.assertEqual(collapse_script_to_command("pytest -q"), "pytest -q")
        with self.assertRaises(PlanError):
            expand_command_to_script("@unknown_tpl")

    def test_compile_real_remote_agy_template(self) -> None:
        tpl_path = Path("/home/lrk/remote-agy/templates/project/PLANS.md")
        if not tpl_path.is_file():
            self.skipTest("remote-agy template PLANS.md not present")
        compiled = compile_plans_md(tpl_path)
        self.assertEqual(len(compiled.plan.units), 2)
        self.assertEqual(compiled.suggested_breakpoints, (2,))
        u1, u2 = compiled.plan.units
        self.assertIsNotNone(u1.prompt)
        self.assertIsNone(u1.script)
        self.assertIsNone(u2.prompt)
        self.assertIn("render_template.py commit_feat", u2.script or "")

    def test_bidirectional_roundtrip_preserves_context_and_other_phases(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            md_path = Path(tmp) / "PLANS.md"
            md_path.write_text(SAMPLE_TWO_PHASE_PLANS, encoding="utf-8", newline="\n")

            # Auto-selects the single `进行中` phase
            compiled = compile_plans_md(md_path)
            self.assertIn("阶段二", compiled.phase_title)
            self.assertEqual(compiled.suggested_breakpoints, (2,))
            self.assertEqual(compiled.plan.units[0].prompt, "第一行指令\n\n第二段指令")

            # Modify Unit 1 multiline prompt (with blank line) and append Unit 3 (@commit_merge)
            modified_raw = json.loads(json.dumps(compiled.plan.raw))
            modified_raw["units"][0]["prompt"] = "更新后的第一行\n\n带空行的第三行"
            modified_raw["units"].append(
                {
                    "id": 3,
                    "scope": "merge(core)",
                    "source_branch": "feat/core",
                    "target_branch": "main",
                    "caption": "生成合并提交命令",
                    "prompt": None,
                    "script": f"python3 {REPOSITORY_ROOT / 'template' / 'scripts' / 'render_template.py'} commit_merge",
                    "note": "人工确认节点：合并前审核",
                }
            )

            dry = sync_plan_to_plans_md(md_path, modified_raw, dry_run=True)
            self.assertTrue(dry.changed)
            self.assertIn("+#### Unit 3: 生成合并提交命令", dry.diff)
            self.assertEqual(md_path.read_text(encoding="utf-8"), SAMPLE_TWO_PHASE_PLANS)

            applied = sync_plan_to_plans_md(md_path, modified_raw, dry_run=False)
            self.assertTrue(applied.changed)
            synced_text = md_path.read_text(encoding="utf-8")

            # Phase 1, guidance notes, and acceptance criteria remain intact
            self.assertIn("这里是阶段一的执行单元说明，回写时必须保留。", synced_text)
            self.assertIn("2. 提交命令格式正确", synced_text)
            self.assertIn("- **command**: `@commit_merge`", synced_text)

            # Re-compile yields identical semantics
            recompiled = compile_plans_md(md_path)
            self.assertEqual(len(recompiled.plan.units), 3)
            self.assertEqual(recompiled.plan.units[0].prompt, "更新后的第一行\n\n带空行的第三行")
            self.assertEqual(recompiled.suggested_breakpoints, (2, 3))

            # Cross-check against remote-agy check_workspace.validate_plans_file if available
            checker_dir = Path("/home/lrk/remote-agy/scripts")
            if (checker_dir / "check_workspace.py").is_file():
                sys.path.insert(0, str(checker_dir))
                try:
                    import check_workspace  # type: ignore

                    errs: list[str] = []
                    warns: list[str] = []
                    check_workspace.validate_plans_file(md_path, "PLANS.md", errs, warns)
                    self.assertEqual(errs, [])
                finally:
                    sys.path.remove(str(checker_dir))

    def test_error_cases(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "PLANS.md"

            # Duplicate unit ID
            p.write_text(
                "## 阶段 A\n### 执行单元\n"
                "#### Unit 1: a\n- **scope**: `null`\n- **source_branch**: `null`\n- **target_branch**: `null`\n- **command**: `null`\n- **note**: `null`\n- **prompt**: `hi`\n"
                "#### Unit 1: b\n- **scope**: `null`\n- **source_branch**: `null`\n- **target_branch**: `null`\n- **command**: `null`\n- **note**: `null`\n- **prompt**: `hi`\n",
                encoding="utf-8",
            )
            with self.assertRaises(PlanError):
                compile_plans_md(p)

            # Both prompt and command non-null
            p.write_text(
                "## 阶段 A\n### 执行单元\n"
                "#### Unit 1: a\n- **scope**: `null`\n- **source_branch**: `null`\n- **target_branch**: `null`\n- **command**: `echo 1`\n- **note**: `null`\n- **prompt**: `hi`\n",
                encoding="utf-8",
            )
            with self.assertRaises(PlanError):
                compile_plans_md(p)

            # Missing field
            p.write_text(
                "## 阶段 A\n### 执行单元\n"
                "#### Unit 1: a\n- **scope**: `null`\n- **command**: `null`\n- **note**: `null`\n- **prompt**: `hi`\n",
                encoding="utf-8",
            )
            with self.assertRaises(PlanError):
                compile_plans_md(p)

            # Multi-phase without explicit phase when none or multiple are 进行中
            p.write_text(
                "## 阶段 A\n- **状态**：`待启动`\n### 执行单元\n"
                "#### Unit 1: a\n- **scope**: `null`\n- **source_branch**: `null`\n- **target_branch**: `null`\n- **command**: `null`\n- **note**: `null`\n- **prompt**: `hi`\n"
                "## 阶段 B\n- **状态**：`待启动`\n### 执行单元\n"
                "#### Unit 1: b\n- **scope**: `null`\n- **source_branch**: `null`\n- **target_branch**: `null`\n- **command**: `null`\n- **note**: `null`\n- **prompt**: `hi`\n",
                encoding="utf-8",
            )
            with self.assertRaises(PlanError):
                compile_plans_md(p)
            compiled_b = compile_plans_md(p, phase="阶段 B")
            self.assertEqual(compiled_b.plan.units[0].caption, "b")

    def test_cli_compile_sync_and_review(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            md = root / "PLANS.md"
            md.write_text(SAMPLE_TWO_PHASE_PLANS, encoding="utf-8", newline="\n")
            out_json = root / "plan.json"

            rc = plan_sync_cli(["compile", str(md), "--out", str(out_json)])
            self.assertEqual(rc, 0)
            self.assertTrue(out_json.is_file())

            data = json.loads(out_json.read_text(encoding="utf-8"))
            data["units"][0]["caption"] = "实现核心逻辑（CLI修改）"
            out_json.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

            rc_dry = plan_sync_cli(["sync-back", str(out_json), "--to", str(md), "--dry-run"])
            self.assertEqual(rc_dry, 0)
            self.assertNotIn("CLI修改", md.read_text(encoding="utf-8"))

            rc_rev = plan_sync_cli(["review", str(out_json), "--plans-md", str(md), "--dry-run"])
            self.assertEqual(rc_rev, 0)

            rc_apply = plan_sync_cli(["sync-back", str(out_json), "--to", str(md)])
            self.assertEqual(rc_apply, 0)
            self.assertIn("实现核心逻辑（CLI修改）", md.read_text(encoding="utf-8"))


class PlanSyncWebTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.proj = self.root / "proj"
        self.proj.mkdir()
        self.md_path = self.proj / "PLANS.md"
        self.md_path.write_text(SAMPLE_TWO_PHASE_PLANS, encoding="utf-8", newline="\n")
        self.fake_agy = _write_fake_agy(self.root / "fake_agy.py")

        self.cfg = FlowForgeConfig(
            agy_executable=str(self.fake_agy),
            agy_data_dir=self.root / "agy_data",
            protocol_log_dir=self.root / "logs",
            runs_dir=self.root / "runs",
            plans_dir=self.root / "plans",
            timezone=ZoneInfo("Asia/Shanghai"),
        )
        self.app = create_app(self.cfg)
        self.server = TestServer(self.app)
        await self.server.start_server()
        self.client = TestClient(self.server)

    async def asyncTearDown(self) -> None:
        await self.client.close()
        await self.server.close()
        self._tmp.cleanup()

    async def test_web_import_sync_and_review_endpoints(self) -> None:
        # 1. import-md
        resp = await self.client.post(
            "/api/plans/import-md",
            json={"plans_md_path": str(self.md_path)},
        )
        self.assertEqual(resp.status, 200)
        imported = await resp.json()
        self.assertEqual(imported["unit_count"], 2)
        self.assertEqual(imported["suggested_breakpoints"], [2])

        # Modify a unit and preview sync-md (dry_run=true)
        raw = imported["raw"]
        raw["units"][0]["caption"] = "Web 修改后的标题"
        resp = await self.client.post(
            "/api/plans/sync-md",
            json={"plans_md_path": str(self.md_path), "raw": raw, "dry_run": True},
        )
        self.assertEqual(resp.status, 200)
        preview = await resp.json()
        self.assertTrue(preview["changed"])
        self.assertTrue(preview["dry_run"])
        self.assertIn("Web 修改后的标题", preview["diff"])

        # 2. review-md (send=false preview)
        resp = await self.client.post(
            "/api/plans/review-md",
            json={"plans_md_path": str(self.md_path), "raw": raw, "send": False},
        )
        self.assertEqual(resp.status, 200)
        rev_preview = await resp.json()
        self.assertFalse(rev_preview["sent"])
        self.assertIn("Web 修改后的标题", rev_preview["review_prompt"])

        # 3. review-md (send=true via fake_agy, PLANS.md stays unchanged)
        resp = await self.client.post(
            "/api/plans/review-md",
            json={
                "plans_md_path": str(self.md_path),
                "raw": raw,
                "conversation_id": "conv-sync-1",
                "project_root": str(self.proj),
                "send": True,
            },
        )
        self.assertEqual(resp.status, 200)
        rev_sent = await resp.json()
        self.assertTrue(rev_sent["sent"])
        self.assertEqual(rev_sent["outcome"], "completed")
        self.assertIn("OK:", rev_sent["response_text"])
        self.assertNotIn("Web 修改后的标题", self.md_path.read_text(encoding="utf-8"))

        # 4. sync-md (dry_run=false writes back)
        resp = await self.client.post(
            "/api/plans/sync-md",
            json={"plans_md_path": str(self.md_path), "raw": raw, "dry_run": False},
        )
        self.assertEqual(resp.status, 200)
        applied = await resp.json()
        self.assertFalse(applied["dry_run"])
        self.assertIn("Web 修改后的标题", self.md_path.read_text(encoding="utf-8"))
