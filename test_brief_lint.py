#!/usr/bin/env python3
"""Tests for brief_lint.py. Run: python3 -m unittest test_brief_lint -v"""
import tempfile
import unittest
from pathlib import Path

import brief_lint as bl


class TestBriefLint(unittest.TestCase):
    def test_artifact_brief_missing_line_fails(self):
        ok, reason = bl.lint_text("Build a dashboard of Q3 spend by category.")
        self.assertFalse(ok)
        self.assertIn("missing", reason)

    def test_artifact_brief_with_line_passes(self):
        ok, _ = bl.lint_text("Build a dashboard.\n\n" + bl.STANDING_LINE + "\n" + bl.CHART_VERIFY_LINE)
        self.assertTrue(ok)

    def test_dash_and_whitespace_drift_still_passes(self):
        drifted = bl.STANDING_LINE.replace(" — ", "--").replace("; ", ";\n  ")
        ok, _ = bl.lint_text("Make a tracker page.\n" + drifted + "\n" + bl.CHART_VERIFY_LINE)
        self.assertTrue(ok)

    def test_plain_coding_brief_out_of_scope(self):
        ok, reason = bl.lint_text("Fix the flaky retry test in governor.py.")
        self.assertTrue(ok)
        self.assertIn("out of scope", reason)

    def test_artifact_scope_no_longer_exempts(self):
        # The artifact_scope exemption was stripped (Nov 26, 2026):
        # a brief showing artifact signals is in scope regardless.
        text = "---\nartifact_scope: runbook\n---\nWrite a runbook artifact for HA restores."
        ok, reason = bl.lint_text(text)
        self.assertFalse(ok)
        self.assertIn("missing", reason)

    def test_output_type_overrides_keywords(self):
        text = "---\noutput_type: code\n---\nRefactor the UI layer."
        self.assertTrue(bl.lint_text(text)[0])
        text2 = "---\noutput_type: dashboard\n---\nSummarize spend."
        self.assertFalse(bl.lint_text(text2)[0])

    def test_force_flags(self):
        self.assertFalse(bl.lint_text("Fix a bug.", force=True)[0])
        self.assertTrue(bl.lint_text("Build a dashboard.", force=False)[0])

    def test_fix_appends_after_body_and_is_idempotent(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "brief.md"
            p.write_text("User style: dark mode, big numbers.\nBuild a wishlist page.\n", encoding="utf-8")
            self.assertTrue(bl.fix_file(p))
            out = p.read_text(encoding="utf-8")
            self.assertLess(out.index("User style"), out.index("Standing instruction from the user"))
            self.assertTrue(bl.lint_file(p)[0])
            self.assertFalse(bl.fix_file(p))  # second run changes nothing

    def test_fix_block_carries_port_pool_rule(self):
        self.assertIn("45211-45220", bl.FIX_BLOCK)
        self.assertIn("never", bl.PORT_LINE.lower())
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "brief.md"
            p.write_text("Build a dashboard.\n", encoding="utf-8")
            self.assertTrue(bl.fix_file(p))
            self.assertIn(bl.PORT_LINE, p.read_text(encoding="utf-8"))

    def test_fix_block_carries_direct_build_rule(self):
        self.assertIn(bl.DIRECT_BUILD_LINE, bl.FIX_BLOCK)
        self.assertIn("direct-build", bl.DIRECT_BUILD_LINE)

    def test_cli_exit_codes(self):
        with tempfile.TemporaryDirectory() as d:
            bad = Path(d) / "bad.md"
            bad.write_text("Build a dashboard.", encoding="utf-8")
            good = Path(d) / "good.md"
            good.write_text("Fix a bug.", encoding="utf-8")
            self.assertEqual(bl.main([str(good), "--quiet"]), 0)
            self.assertEqual(bl.main([str(bad), "--quiet"]), 1)
            self.assertEqual(bl.main([str(bad), "--fix", "--quiet"]), 0)
            self.assertEqual(bl.main([str(Path(d) / "nope.md")]), 2)

    def test_owner_frontmatter_parsed_case_preserved(self):
        text = ("---\nowner_chat_id: HA-Chat-9\n"
                "owner-chat-name: Home Assistant\n---\nFix a bug.\n")
        self.assertEqual(bl.parse_owner_metadata(text),
                         {"owner_chat_id": "HA-Chat-9",
                          "owner_chat_name": "Home Assistant"})
        self.assertTrue(bl.lint_text(text, require_owner=True)[0])

    def test_require_owner_rejects_missing_placeholder_and_conflict(self):
        for text in ("Fix a bug.\n",
                     "---\nowner_chat_id: <id>\n---\nFix a bug.\n",
                     "---\nsystem_owner: refill\nowner_chat_id: c1\n"
                     "---\nFix a bug.\n",
                     "---\nsystem_owner: not a name!\n---\nFix a bug.\n"):
            ok, reason = bl.lint_text(text, require_owner=True)
            self.assertFalse(ok, text)
            self.assertIn("owner", reason)
        # Without --require-owner the artifact lint is unchanged.
        self.assertTrue(bl.lint_text("Fix a bug.\n")[0])

    def test_system_owner_frontmatter_passes_require_owner(self):
        text = "---\nsystem_owner: janitor-refill\n---\nFix a bug.\n"
        self.assertTrue(bl.lint_text(text, require_owner=True)[0])
        ok, reason = bl.validate_owner_metadata(
            bl.parse_owner_metadata(text))
        self.assertTrue(ok)
        self.assertIn("system:janitor-refill", reason)

    def test_cli_require_owner_and_fix_never_invents_owner(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "brief.md"
            p.write_text("Build a dashboard.\n", encoding="utf-8")
            self.assertEqual(bl.main([str(p), "--require-owner",
                                      "--quiet"]), 1)
            # --fix appends the standing block but cannot invent an
            # owner, so the brief still fails --require-owner.
            self.assertEqual(bl.main([str(p), "--fix",
                                      "--require-owner", "--quiet"]), 1)
            self.assertIn("Standing instruction", p.read_text())
            p.write_text("---\nowner_chat_name: Home Assistant\n---\n"
                         + p.read_text(), encoding="utf-8")
            self.assertEqual(bl.main([str(p), "--require-owner",
                                      "--quiet"]), 0)


if __name__ == "__main__":
    unittest.main()
