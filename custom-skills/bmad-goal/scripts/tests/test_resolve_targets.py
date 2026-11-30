#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml>=6.0.2,<7"]
# ///
"""Unit tests for resolve_targets.py."""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parents[1]
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import resolve_targets as rt  # noqa: E402


def _make_fake_status() -> dict:
    return {
        "store": "repo",
        "folder": "initiative-demo",
        "epics": [
            {"slug": "epic-core", "id": 1, "after": [], "folder": "epic-core", "status": "", "gated_by": []},
            {"slug": "epic-api", "id": 2, "after": [], "folder": "epic-api", "status": "", "gated_by": []},
        ],
        "tickets": [
            {
                "epic": "epic-core",
                "id": 1,
                "file": None,
                "type": "story",
                "tracker_id": "",
                "title": "Done foundation",
                "status": "done",
                "state": "done",
                "hitl": False,
                "ref": "1.1",
                "after": [],
            },
            {
                "epic": "epic-core",
                "id": 2,
                "file": None,
                "type": "story",
                "tracker_id": "",
                "title": "Awaiting human review",
                "status": "built",
                "state": "review",
                "hitl": True,
                "ref": "1.2",
                "after": [1],
            },
            {
                "epic": "epic-api",
                "id": 1,
                "file": None,
                "type": "story",
                "tracker_id": "ADO-101",
                "title": "Endpoint scaffold",
                "status": "",
                "state": "planned",
                "hitl": False,
                "ref": "2.1",
                "after": ["1.2"],
            },
            {
                "epic": "epic-api",
                "id": 2,
                "file": None,
                "type": "story",
                "tracker_id": "",
                "title": "Endpoint handler",
                "status": "",
                "state": "planned",
                "hitl": False,
                "ref": "2.2",
                "after": [1],
            },
            {
                "epic": "epic-api",
                "id": 3,
                "file": None,
                "type": "story",
                "tracker_id": "",
                "title": "Production rollout",
                "status": "",
                "state": "planned",
                "hitl": True,
                "ref": "2.3",
                "after": [2],
            },
        ],
        "backlog": {
            "folder": "backlog",
            "tickets": [
                {
                    "epic": "backlog",
                    "id": None,
                    "file": "bug-login-crash.md",
                    "type": "bug",
                    "tracker_id": "BUG-42",
                    "title": "Fix login crash",
                    "status": "",
                    "state": "backlog",
                    "hitl": False,
                    "ref": "bug-login-crash.md",
                    "after": [],
                }
            ],
        },
    }


def _default_workflow() -> dict:
    return {
        "protected_branches": ["main", "master"],
        "build_review": "quick",
        "activation_steps_prepend": [],
        "activation_steps_append": [],
        "persistent_facts": [],
        "on_complete": "",
    }


class ResolveTargetsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        tickets_script = self.root / "_bmad" / "method" / "scripts" / "tickets.py"
        tickets_script.parent.mkdir(parents=True)
        tickets_script.write_text("# stub\n", encoding="utf-8")

        out = self.root / "_bmad-output"
        epic_api = out / "initiative-demo" / "tickets" / "epic-api"
        (epic_api / "tickets").mkdir(parents=True)
        (epic_api / "arch-api.md").write_text("# Architecture\n", encoding="utf-8")
        (epic_api / "epic-api.md").write_text(
            "---\ntype: epic\ncompanions:\n  - arch-api.md\n---\n# API Epic\n",
            encoding="utf-8",
        )
        (epic_api / "tickets" / "tickets.toml").write_text(
            '[[entry]]\nid = 1\ntitle = "Endpoint scaffold"\nverify = "dotnet test passes"\n'
            '[[entry]]\nid = 2\ntitle = "Endpoint handler"\nverify = "handler test passes"\n'
            '[[entry]]\nid = 3\ntitle = "Production rollout"\nverify = "health probe 200"\n',
            encoding="utf-8",
        )
        backlog = out / "backlog"
        backlog.mkdir(parents=True)
        (backlog / "bug-login-crash.md").write_text(
            "---\ntype: bug\ntitle: Fix login crash\n---\n# Fix login crash\n\nVerify: login test passes\n",
            encoding="utf-8",
        )
        docs = self.root / "docs"
        docs.mkdir(parents=True)
        (docs / "adhoc-spec.md").write_text(
            "---\ntype: spec\ntitle: Ad-hoc timeout fix\nhitl: true\n---\n# Ad-hoc timeout fix\n\nVerify: timeout test\n",
            encoding="utf-8",
        )
        (self.root / "README.md").write_text("# Project Readme\n", encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run(
        self,
        targets: list[str],
        *,
        status: dict | None = None,
        git_info: dict | None = None,
        check_git: bool = False,
        active_initiative: str | None = "initiative-demo",
    ) -> dict:
        fake_status = _make_fake_status() if status is None else status
        fake_git = git_info or {"branch": "feat/api", "is_protected": False, "dirty_files": []}
        with (
            mock.patch.object(
                rt,
                "resolve_core_config",
                return_value=((self.root / "_bmad-output").resolve(), active_initiative),
            ),
            mock.patch.object(rt, "resolve_workflow_customization", return_value=_default_workflow()),
            mock.patch.object(rt, "run_tickets_status", return_value=fake_status),
            mock.patch.object(rt, "run_git_preflight", return_value=fake_git),
        ):
            return rt.resolve_targets(self.root, targets, check_git=check_git)

    def test_epic_number_expands_companions_and_verify(self) -> None:
        res = self._run(["2"])
        self.assertTrue(res["ok"])
        self.assertEqual([i["ref"] for i in res["queue"]], ["2.1", "2.2", "2.3"])
        self.assertEqual(res["queue"][0]["mark_args"], ["epic-api", "1"])
        self.assertEqual(res["queue"][0]["verify"], "dotnet test passes")
        self.assertEqual(
            res["queue"][0]["companions"],
            ["_bmad-output/initiative-demo/tickets/epic-api/arch-api.md"],
        )
        self.assertEqual(res["unmet_prerequisites"], [])

    def test_skips_done_and_review_stories(self) -> None:
        res = self._run(["1"])
        self.assertTrue(res["ok"])
        self.assertEqual(res["queue"], [])
        self.assertEqual([s["ref"] for s in res["skipped"]], ["1.1", "1.2"])
        self.assertEqual([s["state"] for s in res["skipped"]], ["done", "review"])

    def test_single_story_and_range_and_dedup(self) -> None:
        res = self._run(["2.1-2.2, 2.2"])
        self.assertTrue(res["ok"])
        self.assertEqual([i["ref"] for i in res["queue"]], ["2.1", "2.2"])
        self.assertEqual(res["unmet_prerequisites"], [])

    def test_unmet_external_and_out_of_order_prerequisites_set_ok_false(self) -> None:
        res_missing = self._run(["2.3"])
        self.assertFalse(res_missing["ok"])
        self.assertIn("error", res_missing)
        self.assertEqual(len(res_missing["unmet_prerequisites"]), 1)
        self.assertEqual(res_missing["unmet_prerequisites"][0]["requires"], "2.2")
        self.assertEqual(res_missing["unmet_prerequisites"][0]["reason"], "not_done_and_outside_queue")

        res_reversed = self._run(["2.2, 2.1"])
        self.assertFalse(res_reversed["ok"])
        self.assertEqual(len(res_reversed["unmet_prerequisites"]), 1)
        self.assertEqual(res_reversed["unmet_prerequisites"][0]["requires"], "2.1")
        self.assertEqual(res_reversed["unmet_prerequisites"][0]["reason"], "ordered_later_in_queue")

    def test_unresolved_after_and_protected_branch_block(self) -> None:
        st = _make_fake_status()
        st["tickets"][2]["after"] = ["9.9"]
        res = self._run(["2.1"], status=st)
        self.assertFalse(res["ok"])
        self.assertEqual(res["unmet_prerequisites"][0]["reason"], "unresolved_dependency")

        res_main = self._run(
            ["2.1"],
            git_info={"branch": "main", "is_protected": True, "dirty_files": []},
            check_git=True,
        )
        self.assertFalse(res_main["ok"])
        self.assertIn("protected", res_main["error"])

    def test_backlog_bug_and_untracked_spec_files(self) -> None:
        res = self._run(["bug-login-crash, docs/adhoc-spec.md, README.md"])
        self.assertTrue(res["ok"])
        self.assertEqual(len(res["queue"]), 3)
        bug, spec, readme = res["queue"]
        self.assertEqual(bug["ref"], "bug-login-crash.md")
        self.assertEqual(bug["kind"], "bug")
        self.assertEqual(bug["verify"], "login test passes")
        self.assertEqual(bug["mark_args"], ["backlog", "bug-login-crash.md"])
        self.assertEqual(spec["kind"], "spec")
        self.assertEqual(spec["title"], "Ad-hoc timeout fix")
        self.assertTrue(spec["hitl"])
        self.assertEqual(spec["verify"], "timeout test")
        self.assertIsNone(spec["mark_args"])
        self.assertEqual(readme["ref"], "README.md")
        self.assertIsNone(readme["mark_args"])

    def test_mark_spec_built_round_trip_skips_on_resume(self) -> None:
        marked = rt.mark_spec_frontmatter(self.root, "docs/adhoc-spec.md", "built")
        self.assertTrue(marked["updated"])
        self.assertEqual(marked["state"], "review")
        res = self._run(["docs/adhoc-spec.md"])
        self.assertTrue(res["ok"])
        self.assertEqual(res["queue"], [])
        self.assertEqual(res["skipped"][0]["ref"], "docs/adhoc-spec.md")
        self.assertEqual(res["skipped"][0]["state"], "review")
        self.assertEqual(res["skipped"][0]["status"], "built")

    def test_empty_frontmatter_and_non_utf8_raise_resolve_error(self) -> None:
        empty_fm = self.root / "docs" / "empty-fm.md"
        empty_fm.write_text("---\n---\n# Empty FM\n", encoding="utf-8")
        res = rt.mark_spec_frontmatter(self.root, "docs/empty-fm.md", "done")
        self.assertTrue(res["updated"])
        fm, _ = rt.parse_frontmatter(empty_fm)
        self.assertEqual(fm["status"], "done")

        bad_bin = self.root / "docs" / "binary.md"
        bad_bin.write_bytes(b"\xff\xfe\x80\x81")
        with self.assertRaises(rt.ResolveError):
            rt.parse_frontmatter(bad_bin)
        with self.assertRaises(rt.ResolveError):
            rt.mark_spec_frontmatter(self.root, "docs/binary.md", "done")

    def test_invalid_workflow_customization_types_raise(self) -> None:
        script = self.root / "_bmad" / "scripts" / "resolve_customization.py"
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_text("# stub\n", encoding="utf-8")
        with mock.patch.object(rt, "_run_python_json", return_value={"workflow": {"protected_branches": "release"}}):
            with self.assertRaises(rt.ResolveError):
                rt.resolve_workflow_customization(self.root)
        with mock.patch.object(rt, "_run_python_json", return_value={"workflow": {"persistent_facts": "not-a-list"}}):
            with self.assertRaises(rt.ResolveError):
                rt.resolve_workflow_customization(self.root)
        with mock.patch.object(rt, "_run_python_json", return_value={"workflow": {"on_complete": ["bad"]}}):
            with self.assertRaises(rt.ResolveError):
                rt.resolve_workflow_customization(self.root)
        with mock.patch.object(rt, "_run_python_json", return_value={"workflow": {"build_review": ["quick"]}}):
            with self.assertRaises(rt.ResolveError):
                rt.resolve_workflow_customization(self.root)
        with mock.patch.object(rt, "_run_python_json", return_value={"workflow": {"build_review": "deep"}}):
            with self.assertRaises(rt.ResolveError):
                rt.resolve_workflow_customization(self.root)

    def test_build_review_defaults_to_quick_and_accepts_valid_overrides(self) -> None:
        script = self.root / "_bmad" / "scripts" / "resolve_customization.py"
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_text("# stub\n", encoding="utf-8")
        with mock.patch.object(rt, "_run_python_json", return_value={"workflow": {}}):
            self.assertEqual(rt.resolve_workflow_customization(self.root)["build_review"], "quick")
        for mode in ("none", "quick", "thorough", "auto"):
            with mock.patch.object(rt, "_run_python_json", return_value={"workflow": {"build_review": mode}}):
                self.assertEqual(rt.resolve_workflow_customization(self.root)["build_review"], mode)

    def test_malformed_frontmatter_raises(self) -> None:
        bad = self.root / "docs" / "broken.md"
        bad.write_text("---\ntitle: [unclosed\n---\n# Broken\n", encoding="utf-8")
        with self.assertRaises(rt.ResolveError):
            self._run(["docs/broken.md"])

    def test_epic_file_path_expands_epic(self) -> None:
        res = self._run(["_bmad-output/initiative-demo/tickets/epic-api/epic-api.md"])
        self.assertTrue(res["ok"])
        self.assertEqual([i["ref"] for i in res["queue"]], ["2.1", "2.2", "2.3"])

    def test_invalid_targets_raise(self) -> None:
        with self.assertRaises(rt.ResolveError):
            self._run([])
        with self.assertRaises(rt.ResolveError):
            self._run(["99.9"])
        with self.assertRaises(rt.ResolveError):
            self._run(["1.1-2.2"])
        with self.assertRaises(rt.ResolveError):
            self._run(["2.3-2.1"])

    def test_check_epic_gate_slug_ticket_key_dropped_and_done_vs_review(self) -> None:
        # 1. Epic gate on epic-core fails while 1.2 is only in `review` (not `done`)
        st = _make_fake_status()
        for t in st["tickets"]:
            if t["epic"] == "epic-api":
                t["gated_by"] = ["epic-core"]
        res_review = self._run(["2.1"], status=st)
        self.assertFalse(res_review["ok"])
        self.assertEqual(res_review["unmet_prerequisites"][0]["reason"], "epic_gate_unmet")

        # 2. Dropped ticket in gating epic MUST NOT deadlock downstream gated epic
        st["tickets"][1]["state"] = "dropped"
        st["tickets"][1]["status"] = "dropped"
        st["tickets"][2]["after"] = []
        res_dropped = self._run(["2.1"], status=st)
        self.assertTrue(res_dropped["ok"], msg=res_dropped)

        # 3. Ticket-level gate in tickets.py format `<epic-slug>/<local-id>` resolves cleanly
        st2 = _make_fake_status()
        st2["tickets"][2]["after"] = []
        st2["tickets"][2]["gated_by"] = ["epic-core/1"]  # 1.1 is done
        res_key_done = self._run(["2.1"], status=st2)
        self.assertTrue(res_key_done["ok"], msg=res_key_done)

        st2["tickets"][2]["gated_by"] = ["epic-core/2"]  # 1.2 is review (not done)
        res_key_review = self._run(["2.1"], status=st2)
        self.assertFalse(res_key_review["ok"])
        self.assertEqual(res_key_review["unmet_prerequisites"][0]["reason"], "epic_gate_unmet")
        self.assertEqual(res_key_review["unmet_prerequisites"][0]["requires"], "1.2")

        # 4. Epic container status == "done" satisfies epic gate immediately
        st3 = _make_fake_status()
        st3["epics"][0]["status"] = "done"
        st3["tickets"][2]["after"] = []
        st3["tickets"][2]["gated_by"] = ["epic-core"]
        self.assertTrue(self._run(["2.1"], status=st3)["ok"])

    def test_match_tracked_leaf_by_tracker_id_title_and_ambiguity(self) -> None:
        res_tracker = self._run(["ADO-101"])
        self.assertTrue(res_tracker["ok"])
        self.assertEqual([i["ref"] for i in res_tracker["queue"]], ["2.1"])

        res_bug_tracker = self._run(["BUG-42"])
        self.assertTrue(res_bug_tracker["ok"])
        self.assertEqual([i["ref"] for i in res_bug_tracker["queue"]], ["bug-login-crash.md"])

        res_title = self._run(["Endpoint scaffold"])
        self.assertTrue(res_title["ok"])
        self.assertEqual([i["ref"] for i in res_title["queue"]], ["2.1"])

        # Ambiguous title raises ResolveError
        st = _make_fake_status()
        st["tickets"][3]["title"] = "Endpoint scaffold"
        with self.assertRaises(rt.ResolveError) as ctx:
            self._run(["Endpoint scaffold"], status=st)
        self.assertIn("ambiguous", str(ctx.exception).lower())

    def test_run_git_preflight_real_repo_and_non_git(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            non_git = Path(tmp) / "plain"
            non_git.mkdir()
            with self.assertRaises(rt.ResolveError):
                rt.run_git_preflight(non_git, ["main"])

            repo = Path(tmp) / "repo"
            repo.mkdir()
            subprocess.run(["git", "-C", str(repo), "init", "-b", "main"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True, capture_output=True)
            (repo / "a.txt").write_text("hi\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "a.txt"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)

            info_main = rt.run_git_preflight(repo, ["MAIN", "master"])
            self.assertEqual(info_main["branch"], "main")
            self.assertTrue(info_main["is_protected"])
            self.assertEqual(info_main["dirty_files"], [])

            subprocess.run(["git", "-C", str(repo), "checkout", "-b", "feat/work"], check=True, capture_output=True)
            (repo / "dirty.txt").write_text("untracked\n", encoding="utf-8")
            info_feat = rt.run_git_preflight(repo, ["main"])
            self.assertEqual(info_feat["branch"], "feat/work")
            self.assertFalse(info_feat["is_protected"])
            self.assertEqual(len(info_feat["dirty_files"]), 1)

    def test_unmocked_tickets_py_integration_with_epic_gate(self) -> None:
        repo_root = Path(__file__).resolve().parents[4]
        real_tickets = repo_root / "upstream" / "skills" / "bmod-method" / "scripts" / "tickets.py"
        bmad_scripts_src = repo_root / "upstream" / "skills" / "bmad" / "scripts"
        real_config_utils = bmad_scripts_src / "config_utils.py"
        if not real_tickets.is_file() or not real_config_utils.is_file():
            self.skipTest("upstream tickets.py or config_utils.py not present")

        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp)
            # Install real tickets.py + core helper scripts + minimal _bmad/config.toml
            t_dst = proj / "_bmad" / "method" / "scripts" / "tickets.py"
            t_dst.parent.mkdir(parents=True)
            shutil.copy2(real_tickets, t_dst)
            scripts_dst = proj / "_bmad" / "scripts"
            scripts_dst.mkdir(parents=True)
            for helper in ("config_utils.py", "frontmatter.py"):
                src = bmad_scripts_src / helper
                if src.is_file():
                    shutil.copy2(src, scripts_dst / helper)
            (proj / "_bmad" / "config.toml").write_text(
                '[core]\nproject_name = "GateTest"\noutput_folder = "{project-root}/_bmad-output"\n',
                encoding="utf-8",
            )
            (proj / "_bmad" / "custom").mkdir(parents=True)
            (proj / "_bmad" / "custom" / "config.toml").write_text(
                '[core]\nactive_initiative = "initiative-gate"\n',
                encoding="utf-8",
            )
            # Build a real BMad ticket tree where epic-two is gated on epic-one/1 (1.1)
            init_dir = proj / "_bmad-output" / "initiative-gate"
            (init_dir / "tickets").mkdir(parents=True)
            (init_dir / "initiative-gate.md").write_text("---\ntype: initiative\ntitle: Gate\n---\n# Gate\n", encoding="utf-8")
            (init_dir / "tickets" / "tickets.toml").write_text(
                '[[epic]]\nid = 1\nslug = "epic-one"\ntitle = "One"\n'
                '[[epic]]\nid = 2\nslug = "epic-two"\ntitle = "Two"\n',
                encoding="utf-8",
            )
            e1 = init_dir / "tickets" / "epic-one"
            (e1 / "tickets").mkdir(parents=True)
            (e1 / "epic-one.md").write_text("---\ntype: epic\ntitle: One\nafter: []\n---\n# One\n", encoding="utf-8")
            (e1 / "tickets" / "tickets.toml").write_text(
                '[[entry]]\nid = 1\ntype = "story"\ntitle = "First"\n',
                encoding="utf-8",
            )
            e2 = init_dir / "tickets" / "epic-two"
            (e2 / "tickets").mkdir(parents=True)
            (e2 / "epic-two.md").write_text("---\ntype: epic\ntitle: Two\nafter:\n  - '1.1'\n---\n# Two\n", encoding="utf-8")
            (e2 / "tickets" / "tickets.toml").write_text(
                '[[entry]]\nid = 1\ntype = "story"\ntitle = "Second"\n',
                encoding="utf-8",
            )

            with (
                mock.patch.object(
                    rt,
                    "resolve_core_config",
                    return_value=((proj / "_bmad-output").resolve(), "initiative-gate"),
                ),
                mock.patch.object(rt, "resolve_workflow_customization", return_value=_default_workflow()),
            ):
                # Before marking 1.1 done, tickets.py emits gated_by=["epic-one/1"] which resolves to 1.1 (unmet)
                res_blocked = rt.resolve_targets(proj, ["2"], check_git=False)
                self.assertFalse(res_blocked["ok"])
                self.assertEqual(res_blocked["unmet_prerequisites"][0]["requires"], "1.1")
                self.assertEqual(res_blocked["unmet_prerequisites"][0]["reason"], "epic_gate_unmet")

                # Mark 1.1 done using real tickets.py and verify epic-two is now unblocked
                subprocess.run(
                    [sys.executable, str(t_dst), "--project-root", str(proj), "mark", "epic-one", "1", "done"],
                    check=True,
                    capture_output=True,
                    text=True,
                )
                res = rt.resolve_targets(proj, ["2"], check_git=False)
            self.assertTrue(res["ok"], msg=res)
            self.assertEqual([i["ref"] for i in res["queue"]], ["2.1"])


if __name__ == "__main__":
    unittest.main()
