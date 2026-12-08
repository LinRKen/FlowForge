from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from flowforge.executor.plan import PlanError, UNIT_KEYS, load_plan, validate_plan_mapping


def _make_unit(**overrides):
    base = {
        "id": 1,
        "scope": "feat(test)",
        "source_branch": "feat/a",
        "target_branch": "test/a",
        "caption": "step one",
        "prompt": "do something",
        "script": None,
        "note": None,
    }
    base.update(overrides)
    return base


class ExecutorPlanTests(unittest.TestCase):
    def test_valid_plan_preserves_eight_keys_and_lookup(self) -> None:
        raw = {
            "units": [
                _make_unit(id=1, prompt="hello", script=None),
                _make_unit(id=2, prompt=None, script="echo ok"),
            ]
        }
        plan = validate_plan_mapping(raw)
        self.assertEqual(len(plan.units), 2)
        self.assertEqual(tuple(plan.units[0].as_dict().keys()), UNIT_KEYS)
        self.assertEqual(plan.index_of_id(2), 1)
        self.assertEqual(plan.unit_by_id(2).script, "echo ok")

    def test_rejects_requires_extra_missing_duplicate_or_ambiguous_prompt_script(self) -> None:
        bad_plans = [
            {"units": []},
            {"units": [_make_unit()], "breakpoints": [1]},
            {"units": [{**_make_unit(), "requires": [1]}]},
            {"units": [{k: v for k, v in _make_unit().items() if k != "note"}]},
            {"units": [_make_unit(id=True)]},
            {"units": [_make_unit(id="1")]},
            {"units": [_make_unit(id=1), _make_unit(id=1)]},
            {"units": [_make_unit(prompt=None, script=None)]},
            {"units": [_make_unit(prompt="a", script="b")]},
            {"units": [_make_unit(caption="")]},
        ]
        for idx, raw in enumerate(bad_plans):
            with self.subTest(idx=idx, raw=raw):
                with self.assertRaises(PlanError):
                    validate_plan_mapping(raw)

    def test_load_plan_from_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            p = Path(tmpdir) / "plan.json"
            p.write_text(json.dumps({"units": [_make_unit()]}), encoding="utf-8")
            plan = load_plan(p)
            self.assertEqual(plan.units[0].id, 1)
