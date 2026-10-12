"""Markdown Skills: the method layer written as a reviewable document.

A Skill teaches a model how to judge and handle a class of task, so it is authored as
Markdown the same way a system prompt is. Prose sections render into `instructions`;
machine sections carry a fenced ```json block and land on the definition field of the
same name.

A Skill carries no DAG - that is a Workflow - so `skill.register` refuses a definition
that still has a `workflow` key.
"""
import tempfile
import unittest
from pathlib import Path

from aios.control.core import Core
from aios.infra.errors import AiosError
from aios.agent.skills.definitions import skill as validate_skill
from aios.agent.skills.markdown import to_definition
from tests.test_core import ADMIN, manifest

DOCUMENT = """---
name: air.quality
version: 1.0.0
description: 查询城市空气质量
applies_to: agent
---

## purpose

遇到空气质量提问时，先用城市名拿到坐标，再取该坐标的 PM2.5 与 AQI。

## criteria

拿不到数值就明说拿不到，不猜。单位和指数名以返回数据为准。

## tools

```json
["builtin.network.request"]
```

## input_schema

```json
{"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]}
```
"""


class SkillMarkdownTests(unittest.TestCase):
    def test_prose_sections_render_into_instructions(self):
        definition = to_definition(DOCUMENT.encode("utf-8"))
        instructions = definition["instructions"]
        self.assertIn("遇到空气质量提问时", instructions)
        self.assertIn("拿不到数值就明说", instructions)
        # Section order is deterministic, and the machine sections are not prose.
        self.assertIn("## purpose", instructions)
        self.assertNotIn("## tools", instructions)
        self.assertNotIn("network.request", instructions)

    def test_machine_sections_land_on_the_matching_field(self):
        definition = to_definition(DOCUMENT.encode("utf-8"))
        self.assertEqual(definition["tools"], ["builtin.network.request"])
        self.assertEqual(definition["input_schema"]["required"], ["city"])
        self.assertEqual(definition["description"], "查询城市空气质量")

    def test_missing_fence_is_refused(self):
        for broken in ("## tools\nnetwork.request\n",
                       "## tools\n```json\n[\"a\"]\n",
                       "## tools\n```json\n\n```\n",
                       "## tools\n```json\nnot json\n```\n"):
            with self.assertRaises(AiosError) as caught:
                to_definition(("---\nname: x\nversion: 1.0.0\n---\n" + broken).encode("utf-8"))
            self.assertEqual(caught.exception.code, "INVALID_ARGUMENT", broken[:30])

    def test_machine_lists_must_be_lists_of_strings(self):
        body = DOCUMENT.replace('["builtin.network.request"]', '{"a": 1}')
        with self.assertRaises(AiosError) as caught:
            to_definition(body.encode("utf-8"))
        self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")

    def test_duplicate_machine_section_is_refused(self):
        body = DOCUMENT + "\n## tools\n\n```json\n[]\n```\n"
        with self.assertRaises(AiosError) as caught:
            to_definition(body.encode("utf-8"))
        self.assertIn("duplicate", caught.exception.message)

    def test_a_skill_still_cannot_carry_a_dag(self):
        body = DOCUMENT + "\n## workflow\n\n```json\n{\"nodes\": []}\n```\n"
        definition = to_definition(body.encode("utf-8"))
        # `workflow` is not a machine section, so it lands in prose here; this guard is
        # what refuses a DAG smuggled in as a definition field.
        with self.assertRaises(AiosError) as caught:
            validate_skill(dict(definition, workflow={"nodes": []}))
        self.assertEqual(caught.exception.code, "NOT_SUPPORTED")


class SkillMarkdownRegistrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.core = Core(Path(self.temp.name) / "core.db", ADMIN, simulate_vehicle=True)
        m = manifest(permissions=["skill.read", "skill.register", "skill.run",
                                  "agent.run", "agent.register", "agent.read",
                                  "network.request"])
        self.token = self.core.dispatch(ADMIN, "admin.apps.install",
                                        {"manifest": m, "grants": m["permissions"]})["token"]
        self.core.dispatch(self.token, "app.transition", {"state": "foreground"})

    def tearDown(self):
        self.core.close()
        self.temp.cleanup()

    def compile_as_platform(self, definition):
        self.core.skills.validate(definition)
        return definition

    def test_skill_register_accepts_markdown_content(self):
        asset = self.core.dispatch(self.token, "skill.register",
                                   {"name": "air.quality", "version": "1.0.0",
                                    "content": DOCUMENT})
        definition = asset["definition"]
        self.assertEqual(definition["tools"], ["builtin.network.request"])
        self.assertIn("拿不到数值就明说", definition["instructions"])
        # It is a normal Skill asset afterwards: discoverable through skill.list and
        # executable. (skill.catalog is built-in Skills only, and none ship in code now.)
        listed = {s["name"]: s for s in self.core.dispatch(self.token, "skill.list", {})}
        self.assertIn("air.quality", listed)
        self.assertEqual(listed["air.quality"]["owner"], "com.example.test")
        self.assertEqual(listed["air.quality"]["definition"]["tools"], ["builtin.network.request"])

    def test_markdown_content_is_refused_for_a_workflow(self):
        with self.assertRaises(AiosError) as caught:
            self.core.dispatch(self.token, "workflow.register",
                               {"name": "f", "version": "1.0.0", "content": DOCUMENT})
        self.assertEqual(caught.exception.code, "NOT_SUPPORTED")

    def test_content_and_definition_are_mutually_exclusive(self):
        with self.assertRaises(AiosError) as caught:
            self.core.dispatch(self.token, "skill.register",
                               {"name": "both", "version": "1.0.0", "content": DOCUMENT,
                                "definition": {"instructions": "x"}})
        self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")


if __name__ == "__main__":
    unittest.main()
