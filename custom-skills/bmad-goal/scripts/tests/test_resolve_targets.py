#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml>=6.0.2,<7"]
# ///
"""Unit tests for resolve_targets.py."""

from __future__ import annotations

import io
import json
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
from contextlib import redirect_stdout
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
        "build_review": "low",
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
        for bad in ("deep", "LOW", "", "xhigh"):
            with mock.patch.object(rt, "_run_python_json", return_value={"workflow": {"build_review": bad}}):
                with self.assertRaisesRegex(rt.ResolveError, "expected one of none, low, medium, high"):
                    rt.resolve_workflow_customization(self.root)

    def test_build_review_defaults_to_low_and_accepts_current_and_legacy_values(self) -> None:
        script = self.root / "_bmad" / "scripts" / "resolve_customization.py"
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_text("# stub\n", encoding="utf-8")
        with mock.patch.object(rt, "_run_python_json", return_value={"workflow": {}}):
            self.assertEqual(rt.resolve_workflow_customization(self.root)["build_review"], "low")
        expected = {
            "none": "none",
            "low": "low",
            "medium": "medium",
            "high": "high",
            "quick": "medium",
            "auto": "medium",
            "thorough": "high",
        }
        for value, level in expected.items():
            with mock.patch.object(rt, "_run_python_json", return_value={"workflow": {"build_review": value}}):
                self.assertEqual(rt.resolve_workflow_customization(self.root)["build_review"], level, msg=value)
        shipped = tomllib.loads((rt.skill_root() / "customize.toml").read_text(encoding="utf-8"))
        self.assertEqual(shipped["workflow"]["build_review"], "low")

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
            # Install real tickets.py + sibling frontmatter.py + core helper scripts + minimal _bmad/config.toml
            t_dst = proj / "_bmad" / "method" / "scripts" / "tickets.py"
            t_dst.parent.mkdir(parents=True)
            shutil.copy2(real_tickets, t_dst)
            method_fm = real_tickets.parent / "frontmatter.py"
            if method_fm.is_file():
                shutil.copy2(method_fm, t_dst.parent / "frontmatter.py")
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

    def test_unmocked_tickets_py_v720_metadata_and_main_json(self) -> None:
        repo_root = Path(__file__).resolve().parents[4]
        real_tickets = repo_root / "upstream" / "skills" / "bmod-method" / "scripts" / "tickets.py"
        bmad_scripts_src = repo_root / "upstream" / "skills" / "bmad" / "scripts"
        real_config_utils = bmad_scripts_src / "config_utils.py"
        if not real_tickets.is_file() or not real_config_utils.is_file():
            self.skipTest("upstream tickets.py or config_utils.py not present")

        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp)
            t_dst = proj / "_bmad" / "method" / "scripts" / "tickets.py"
            t_dst.parent.mkdir(parents=True)
            shutil.copy2(real_tickets, t_dst)
            method_fm = real_tickets.parent / "frontmatter.py"
            if method_fm.is_file():
                shutil.copy2(method_fm, t_dst.parent / "frontmatter.py")
            scripts_dst = proj / "_bmad" / "scripts"
            scripts_dst.mkdir(parents=True)
            for helper in ("config_utils.py", "frontmatter.py"):
                src = bmad_scripts_src / helper
                if src.is_file():
                    shutil.copy2(src, scripts_dst / helper)
            (proj / "_bmad" / "config.toml").write_text(
                '[core]\nproject_name = "V720Test"\noutput_folder = "{project-root}/_bmad-output"\n',
                encoding="utf-8",
            )
            (proj / "_bmad" / "custom").mkdir(parents=True)
            (proj / "_bmad" / "custom" / "config.toml").write_text(
                '[core]\nactive_initiative = "initiative-v720"\n',
                encoding="utf-8",
            )
            (proj / "DESIGN.md").write_text("# Design\n", encoding="utf-8")
            init_dir = proj / "_bmad-output" / "initiative-v720"
            (init_dir / "tickets").mkdir(parents=True)
            (init_dir / "initiative-v720.md").write_text(
                "---\ntype: initiative\ntitle: V720\n---\n# V720\n",
                encoding="utf-8",
            )
            (init_dir / "tickets" / "tickets.toml").write_text(
                '[[epic]]\nid = 1\nslug = "epic-v720"\ntitle = "V720 Epic"\n',
                encoding="utf-8",
            )
            e1 = init_dir / "tickets" / "epic-v720"
            (e1 / "tickets").mkdir(parents=True)
            (e1 / "epic-v720.md").write_text(
                "---\ntype: epic\ntitle: V720 Epic\n---\n# V720 Epic\n",
                encoding="utf-8",
            )
            (e1 / "tickets" / "tickets.toml").write_text(
                '[[entry]]\nid = 1\ntype = "story"\ntitle = "Refined leaf"\n'
                'covers = ["E01-REQ-01"]\nokrs = ["OKR-1"]\ninvariants = ["INV-1"]\n'
                'context = ["{project-root}/DESIGN.md#tokens"]\n'
                '[[entry]]\nid = "02"\ntype = "story"\ntitle = "Inline v720 entry"\n'
                'covers = ["E01-REQ-02"]\nokrs = ["OKR-2"]\ninvariants = ["INV-2"]\n'
                'context = ["DESIGN.md"]\nverify = "inline verify passes"\n'
                '[[entry]]\nid = 3\ntype = "story"\ntitle = "Untargeted malformed toml entry"\n'
                'okrs = [123]\n',
                encoding="utf-8",
            )
            (e1 / "tickets" / "story-refined-leaf.md").write_text(
                "---\n"
                "id: 1\n"
                "type: story\n"
                "title: Refined leaf\n"
                "covers:\n  - E01-REQ-01\n  - E01-REQ-03\n"
                "okrs: ''\n"
                "invariants:\n  - INV-1\n  - INV-9\n"
                "context:\n  - '{project-root}/DESIGN.md#section'\n"
                "---\n"
                "# Refined leaf\n\nVerify: leaf verify passes\n",
                encoding="utf-8",
            )

            buf = io.StringIO()
            with (
                mock.patch.object(
                    rt,
                    "resolve_core_config",
                    return_value=((proj / "_bmad-output").resolve(), "initiative-v720"),
                ),
                mock.patch.object(rt, "resolve_workflow_customization", return_value=_default_workflow()),
                redirect_stdout(buf),
            ):
                rc = rt.main(["--project-root", str(proj), "--skip-git-check", "1.1, 1.2"])
            self.assertEqual(rc, 0, msg=buf.getvalue())
            payload = json.loads(buf.getvalue())
            self.assertTrue(payload["ok"])
            by_ref = {it["ref"]: it for it in payload["queue"]}

            leaf = by_ref["1.1"]
            self.assertEqual(leaf["covers"], ["E01-REQ-01", "E01-REQ-03"])
            # Empty string okrs in leaf frontmatter falls back to tickets.toml entry okrs
            self.assertEqual(leaf["okrs"], ["OKR-1"])
            self.assertEqual(leaf["invariants"], ["INV-1", "INV-9"])
            self.assertEqual(leaf["context"], ["DESIGN.md#section"])
            self.assertEqual(leaf["verify"], "leaf verify passes")

            # Zero-padded digit-only entry id = "02" normalizes to "2" and retains its metadata
            inline = by_ref["1.2"]
            self.assertEqual(inline["covers"], ["E01-REQ-02"])
            self.assertEqual(inline["okrs"], ["OKR-2"])
            self.assertEqual(inline["invariants"], ["INV-2"])
            self.assertEqual(inline["context"], ["DESIGN.md"])
            self.assertEqual(inline["verify"], "inline verify passes")

            # Targeting malformed entry 1.3 directly raises ResolveError via deferred hydration
            buf_bad = io.StringIO()
            with (
                mock.patch.object(
                    rt,
                    "resolve_core_config",
                    return_value=((proj / "_bmad-output").resolve(), "initiative-v720"),
                ),
                mock.patch.object(rt, "resolve_workflow_customization", return_value=_default_workflow()),
                redirect_stdout(buf_bad),
            ):
                rc_bad = rt.main(["--project-root", str(proj), "--skip-git-check", "1.3"])
            self.assertEqual(rc_bad, 1, msg=buf_bad.getvalue())
            self.assertIn("okrs", buf_bad.getvalue())

    def test_v720_frontmatter_context_okrs_invariants_and_legacy_defaults(self) -> None:
        out = self.root / "_bmad-output"
        init_dir = out / "initiative-demo"
        epic_api = init_dir / "tickets" / "epic-api"
        tickets_dir = epic_api / "tickets"

        # Context files at each resolution base: leaf.parent, epic_dir, initiative_dir, project_root
        (tickets_dir / "local-notes.md").write_text("# Local notes\n", encoding="utf-8")
        (init_dir / "DESIGN.md").write_text("# Design\n", encoding="utf-8")
        (self.root / "contract.yaml").write_text("openapi: 3.1.0\n", encoding="utf-8")

        (tickets_dir / "story-endpoint-scaffold.md").write_text(
            "---\n"
            "id: 1\n"
            "type: story\n"
            "title: Endpoint scaffold\n"
            "context:\n"
            "  - '  local-notes.md  '\n"
            "  - arch-api.md\n"
            "  - DESIGN.md\n"
            "  - contract.yaml\n"
            "  - missing/ref.md\n"
            "  - https://example.com/spec\n"
            "  - '   '\n"
            "okrs:\n"
            "  - OKR-1\n"
            "  - '  OKR-2  '\n"
            "  - ''\n"
            "invariants:\n"
            "  - INV-1\n"
            "  - INV-3\n"
            "---\n"
            "# Endpoint scaffold\n\n"
            "Verify: scaffold test passes\n",
            encoding="utf-8",
        )
        # Legacy story file lacking v7.2.0 keys
        (tickets_dir / "story-endpoint-handler.md").write_text(
            "---\nid: 2\ntype: story\ntitle: Endpoint handler\n---\n# Endpoint handler\n",
            encoding="utf-8",
        )
        # Backlog bug with v7.2.0 context/invariants (resolves against leaf.parent and project_root)
        backlog = out / "backlog"
        (backlog / "repro.log").write_text("boom\n", encoding="utf-8")
        (backlog / "bug-login-crash.md").write_text(
            "---\n"
            "type: bug\n"
            "title: Fix login crash\n"
            "context:\n"
            "  - repro.log\n"
            "  - contract.yaml\n"
            "  - unfound.md\n"
            "okrs: []\n"
            "invariants:\n"
            "  - INV-2\n"
            "---\n"
            "# Fix login crash\n\n"
            "Verify: login test passes\n",
            encoding="utf-8",
        )
        # Standalone spec file with v7.2.0 metadata
        (self.root / "docs" / "v720-spike.md").write_text(
            "---\n"
            "type: spike\n"
            "title: Cache benchmark\n"
            "context:\n"
            "  - adhoc-spec.md\n"
            "  - contract.yaml\n"
            "okrs:\n"
            "  - OKR-9\n"
            "invariants: null\n"
            "---\n"
            "# Cache benchmark\n",
            encoding="utf-8",
        )

        st = _make_fake_status()
        st["tickets"][2]["file"] = "story-endpoint-scaffold.md"
        st["tickets"][3]["file"] = "story-endpoint-handler.md"
        # ticket 2.3 stays inline (file=None) to prove empty list defaults on inline entries

        res = self._run(["2, bug-login-crash, docs/v720-spike.md, docs/adhoc-spec.md"], status=st)
        self.assertTrue(res["ok"], msg=res)
        by_ref = {item["ref"]: item for item in res["queue"]}

        s1 = by_ref["2.1"]
        self.assertEqual(
            s1["context"],
            [
                "_bmad-output/initiative-demo/tickets/epic-api/tickets/local-notes.md",
                "_bmad-output/initiative-demo/tickets/epic-api/arch-api.md",
                "_bmad-output/initiative-demo/DESIGN.md",
                "contract.yaml",
                "missing/ref.md",
                "https://example.com/spec",
            ],
        )
        self.assertEqual(s1["okrs"], ["OKR-1", "OKR-2"])
        self.assertEqual(s1["invariants"], ["INV-1", "INV-3"])
        self.assertEqual(s1["companions"], ["_bmad-output/initiative-demo/tickets/epic-api/arch-api.md"])
        self.assertEqual(s1["verify"], "scaffold test passes")

        # Legacy story and inline entry both expose empty lists
        for legacy_ref in ("2.2", "2.3", "docs/adhoc-spec.md"):
            self.assertEqual(by_ref[legacy_ref]["context"], [], msg=legacy_ref)
            self.assertEqual(by_ref[legacy_ref]["okrs"], [], msg=legacy_ref)
            self.assertEqual(by_ref[legacy_ref]["invariants"], [], msg=legacy_ref)

        bug = by_ref["bug-login-crash.md"]
        self.assertEqual(
            bug["context"],
            ["_bmad-output/backlog/repro.log", "contract.yaml", "unfound.md"],
        )
        self.assertEqual(bug["okrs"], [])
        self.assertEqual(bug["invariants"], ["INV-2"])

        spike = by_ref["docs/v720-spike.md"]
        self.assertEqual(spike["kind"], "spike")
        self.assertEqual(spike["context"], ["docs/adhoc-spec.md", "contract.yaml"])
        self.assertEqual(spike["okrs"], ["OKR-9"])
        self.assertEqual(spike["invariants"], [])

    def test_v720_malformed_frontmatter_fields_raise_resolve_error(self) -> None:
        cases = [
            ("context: not-a-list\n", "context"),
            ("okrs: 123\n", "okrs"),
            ("invariants:\n  - INV-1\n  - 42\n", "invariants"),
            ("context:\n  - nested: value\n", "context"),
        ]
        for idx, (yaml_snippet, field) in enumerate(cases):
            spec_path = self.root / "docs" / f"bad-v720-{idx}.md"
            spec_path.write_text(f"---\ntype: story\ntitle: Bad {idx}\n{yaml_snippet}---\n# Bad\n", encoding="utf-8")
            with self.assertRaises(rt.ResolveError) as ctx:
                self._run([f"docs/bad-v720-{idx}.md"])
            msg = str(ctx.exception)
            self.assertIn(spec_path.name, msg)
            self.assertIn(field, msg)

        # Also verify malformed frontmatter on a tracked initiative story raises ResolveError
        tickets_dir = self.root / "_bmad-output" / "initiative-demo" / "tickets" / "epic-api" / "tickets"
        bad_story = tickets_dir / "story-bad.md"
        bad_story.write_text("---\nid: 1\ntype: story\nokrs: OKR-1\n---\n# Bad story\n", encoding="utf-8")
        st = _make_fake_status()
        st["tickets"][2]["file"] = "story-bad.md"
        with self.assertRaises(rt.ResolveError) as ctx:
            self._run(["2.1"], status=st)
        self.assertIn("story-bad.md", str(ctx.exception))
        self.assertIn("okrs", str(ctx.exception))

    def test_v720_context_normalization_precedence_empty_str_and_deferred_validation(self) -> None:
        out = self.root / "_bmad-output"
        init_dir = out / "initiative-demo"
        epic_api = init_dir / "tickets" / "epic-api"
        tickets_dir = epic_api / "tickets"

        # Same filename at project_root AND leaf.parent -> project_root MUST win
        (self.root / "shared.md").write_text("# Root shared\n", encoding="utf-8")
        (tickets_dir / "shared.md").write_text("# Leaf shared\n", encoding="utf-8")
        (self.root / "contract.yaml").write_text("openapi: 3.1.0\n", encoding="utf-8")

        # Put entry-level fallbacks on 2.1 in tickets.toml
        (tickets_dir / "tickets.toml").write_text(
            '[[entry]]\nid = 1\ntitle = "Endpoint scaffold"\nverify = "dotnet test passes"\n'
            'covers = ["E02-REQ-01"]\nokrs = ["OKR-10"]\ninvariants = ["INV-10"]\n'
            'context = ["{project-root}/contract.yaml#v1"]\n'
            '[[entry]]\nid = 2\ntitle = "Endpoint handler"\nverify = "handler test passes"\n'
            '[[entry]]\nid = 3\ntitle = "Production rollout"\nverify = "health probe 200"\n',
            encoding="utf-8",
        )
        # 2.1 leaf uses {project-root}/, #anchor, leading '/', project_root precedence, and "" fallback
        (tickets_dir / "story-ctx.md").write_text(
            "---\n"
            "id: 1\n"
            "type: story\n"
            "covers: ''\n"
            "okrs: ''\n"
            "invariants: ''\n"
            "context:\n"
            "  - '{project-root}/contract.yaml#paths'\n"
            "  - /contract.yaml\n"
            "  - shared.md#top\n"
            "  - https://example.com/doc#frag\n"
            "---\n"
            "# Ctx story\n",
            encoding="utf-8",
        )
        # Untargeted 2.2 AND done 1.1 have malformed frontmatter -> resolve_targets itself defers
        # hydration to queued items so it never adds eager failures beyond upstream tickets.py status.
        # (Unmocked tickets.py deferred hydration on malformed tickets.toml entries is tested above.)
        (tickets_dir / "story-broken-untargeted.md").write_text(
            "---\nid: 2\ntype: story\ncontext: not-a-list\nokrs: bad\n---\n# Broken\n",
            encoding="utf-8",
        )
        epic_core_tickets = init_dir / "tickets" / "epic-core" / "tickets"
        epic_core_tickets.mkdir(parents=True)
        (epic_core_tickets / "story-done-bad.md").write_text(
            "---\nid: 1\ntype: story\nokrs: not-a-list\n---\n# Done bad\n",
            encoding="utf-8",
        )

        st = _make_fake_status()
        st["tickets"][0]["file"] = "story-done-bad.md"
        st["tickets"][2]["file"] = "story-ctx.md"
        st["tickets"][3]["file"] = "story-broken-untargeted.md"

        # Targeting 2.1 succeeds despite malformed 2.2 (untargeted) and 1.1 (done)
        res = self._run(["2.1"], status=st)
        self.assertTrue(res["ok"], msg=res)
        item = res["queue"][0]
        self.assertEqual(item["covers"], ["E02-REQ-01"])
        self.assertEqual(item["okrs"], ["OKR-10"])
        self.assertEqual(item["invariants"], ["INV-10"])
        self.assertEqual(
            item["context"],
            [
                "contract.yaml#paths",
                "contract.yaml",
                "shared.md#top",
                "https://example.com/doc#frag",
            ],
        )

        # Targeting done ticket 1.1 directly skips it cleanly without crashing on malformed frontmatter
        res_done = self._run(["1.1"], status=st)
        self.assertTrue(res_done["ok"], msg=res_done)
        self.assertEqual(res_done["queue"], [])
        self.assertEqual([s["ref"] for s in res_done["skipped"]], ["1.1"])

        # Targeting an unrelated standalone spec file also succeeds
        res_spec = self._run(["docs/adhoc-spec.md"], status=st)
        self.assertTrue(res_spec["ok"], msg=res_spec)
        self.assertEqual(res_spec["queue"][0]["covers"], [])

        # Targeting the malformed 2.2 directly (with 2.1 as prereq) DOES raise ResolveError
        with self.assertRaises(rt.ResolveError) as ctx:
            self._run(["2.1, 2.2"], status=st)
        self.assertIn("story-broken-untargeted.md", str(ctx.exception))

    def test_unmocked_tickets_py_v721_sole_container_fallback_and_multi_container_backlog(self) -> None:
        repo_root = Path(__file__).resolve().parents[4]
        real_tickets = repo_root / "upstream" / "skills" / "bmod-method" / "scripts" / "tickets.py"
        bmad_scripts_src = repo_root / "upstream" / "skills" / "bmad" / "scripts"
        real_config_utils = bmad_scripts_src / "config_utils.py"
        if not real_tickets.is_file() or not real_config_utils.is_file():
            self.skipTest("upstream tickets.py or config_utils.py not present")

        def _install_real_tickets(proj: Path) -> None:
            t_dst = proj / "_bmad" / "method" / "scripts" / "tickets.py"
            t_dst.parent.mkdir(parents=True)
            shutil.copy2(real_tickets, t_dst)
            method_fm = real_tickets.parent / "frontmatter.py"
            if method_fm.is_file():
                shutil.copy2(method_fm, t_dst.parent / "frontmatter.py")
            scripts_dst = proj / "_bmad" / "scripts"
            scripts_dst.mkdir(parents=True)
            for helper in ("config_utils.py", "frontmatter.py", "resolve_config.py"):
                src = bmad_scripts_src / helper
                if src.is_file():
                    shutil.copy2(src, scripts_dst / helper)
            (proj / "_bmad" / "config.toml").write_text(
                '[core]\nproject_name = "V721Test"\noutput_folder = "{project-root}/_bmad-output"\n',
                encoding="utf-8",
            )
            (proj / "_bmad" / "custom").mkdir(parents=True)
            # active_initiative intentionally unset
            (proj / "_bmad" / "custom" / "config.toml").write_text("[core]\n", encoding="utf-8")

        # 1. Zero containers -> backlog works cleanly with unmocked resolve_core_config
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp)
            _install_real_tickets(proj)
            backlog_dir = proj / "_bmad-output" / "backlog"
            backlog_dir.mkdir(parents=True)
            (backlog_dir / "bug-zero.md").write_text(
                "---\ntype: bug\ntitle: Zero container bug\n---\n# Zero container bug\n", encoding="utf-8"
            )
            with mock.patch.object(rt, "resolve_workflow_customization", return_value=_default_workflow()):
                res_zero = rt.resolve_targets(proj, ["bug-zero"], check_git=False)
            self.assertTrue(res_zero["ok"], msg=res_zero)
            self.assertIsNone(res_zero["initiative"])
            self.assertEqual([i["ref"] for i in res_zero["queue"]], ["bug-zero.md"])

        # 2. Sole top-level initiative container auto-selected (ignoring incomplete dir without <name>.md)
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp)
            _install_real_tickets(proj)
            (proj / "_bmad-output" / "epic-incomplete").mkdir(parents=True)
            init_dir = proj / "_bmad-output" / "initiative-solo"
            (init_dir / "tickets").mkdir(parents=True)
            (init_dir / "initiative-solo.md").write_text(
                "---\ntype: initiative\ntitle: Solo\n---\n# Solo\n", encoding="utf-8"
            )
            (init_dir / "tickets" / "tickets.toml").write_text(
                '[[epic]]\nid = 1\nslug = "epic-one"\ntitle = "Epic One"\n', encoding="utf-8"
            )
            e1 = init_dir / "tickets" / "epic-one"
            (e1 / "tickets").mkdir(parents=True)
            (e1 / "epic-one.md").write_text("---\ntype: epic\ntitle: Epic One\n---\n# Epic One\n", encoding="utf-8")
            (e1 / "tickets" / "tickets.toml").write_text(
                '[[entry]]\nid = 1\ntype = "story"\ntitle = "Solo story"\nverify = "solo passes"\n',
                encoding="utf-8",
            )
            backlog_dir = proj / "_bmad-output" / "backlog"
            backlog_dir.mkdir(parents=True)
            (backlog_dir / "bug-fallback.md").write_text(
                "---\ntype: bug\ntitle: Fallback bug\n---\n# Fallback bug\n", encoding="utf-8"
            )

            with mock.patch.object(rt, "resolve_workflow_customization", return_value=_default_workflow()):
                res = rt.resolve_targets(proj, ["1.1"], check_git=False)
                res_backlog = rt.resolve_targets(proj, ["bug-fallback"], check_git=False)
            self.assertTrue(res["ok"], msg=res)
            self.assertEqual(res["initiative"], "initiative-solo")
            self.assertEqual([i["ref"] for i in res["queue"]], ["1.1"])
            self.assertEqual(res["queue"][0]["verify"], "solo passes")
            self.assertTrue(res_backlog["ok"], msg=res_backlog)
            self.assertEqual([i["ref"] for i in res_backlog["queue"]], ["bug-fallback.md"])

            # Adding a second valid top-level container disables sole-container fallback; backlog still works
            init2 = proj / "_bmad-output" / "initiative-two"
            init2.mkdir(parents=True)
            (init2 / "initiative-two.md").write_text(
                "---\ntype: initiative\ntitle: Two\n---\n# Two\n", encoding="utf-8"
            )
            with mock.patch.object(rt, "resolve_workflow_customization", return_value=_default_workflow()):
                res_multi = rt.resolve_targets(proj, ["bug-fallback"], check_git=False)
            self.assertTrue(res_multi["ok"], msg=res_multi)
            self.assertIsNone(res_multi["initiative"])
            self.assertEqual([i["ref"] for i in res_multi["queue"]], ["bug-fallback.md"])

        # 3. Sole standalone top-level epic-* container: pulled leaf, after prereq, bare id precedence over backlog,
        #    .md path expansion, and unmocked tickets.py mark
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp)
            _install_real_tickets(proj)
            (proj / "SPEC.md").write_text("# Spec\n", encoding="utf-8")
            solo_epic = proj / "_bmad-output" / "epic-standalone"
            (solo_epic / "tickets").mkdir(parents=True)
            (solo_epic / "epic-standalone.md").write_text(
                "---\ntype: epic\ntitle: Standalone Epic\n---\n# Standalone Epic\n", encoding="utf-8"
            )
            (solo_epic / "tickets" / "tickets.toml").write_text(
                '[[entry]]\nid = 1\ntype = "story"\ntitle = "First standalone story"\n'
                'context = ["SPEC.md"]\nverify = "first passes"\n'
                '[[entry]]\nid = 2\ntype = "story"\ntitle = "Second standalone story"\n'
                'after = [1]\nverify = "second passes"\n',
                encoding="utf-8",
            )
            (solo_epic / "tickets" / "story-first-standalone-story.md").write_text(
                "---\nid: 1\ntype: story\ntitle: First standalone story\ncontext:\n  - SPEC.md\n---\n"
                "# First standalone story\n\nVerify: leaf first passes\n",
                encoding="utf-8",
            )
            # Both inline backlog id = 1 and an actual backlog/1.md file must NOT shadow bare "1",
            # while explicit "backlog/1.md" still targets that file directly
            backlog_dir = proj / "_bmad-output" / "backlog"
            backlog_dir.mkdir(parents=True)
            (backlog_dir / "tickets.toml").write_text(
                '[[entry]]\nid = 1\ntype = "bug"\ntitle = "Backlog entry one"\n', encoding="utf-8"
            )
            (backlog_dir / "1.md").write_text(
                "---\ntype: bug\ntitle: Shadowing backlog file\n---\n# Shadowing backlog file\n", encoding="utf-8"
            )

            with mock.patch.object(rt, "resolve_workflow_customization", return_value=_default_workflow()):
                res_epic = rt.resolve_targets(proj, ["epic-standalone"], check_git=False)
                res_md = rt.resolve_targets(proj, ["_bmad-output/epic-standalone/epic-standalone.md"], check_git=False)
                res_one = rt.resolve_targets(proj, ["1"], check_git=False)
                res_explicit_backlog_md = rt.resolve_targets(proj, ["backlog/1.md"], check_git=False)
                res_blocked = rt.resolve_targets(proj, ["2"], check_git=False)

            self.assertTrue(res_epic["ok"], msg=res_epic)
            self.assertEqual(res_epic["initiative"], "epic-standalone")
            self.assertEqual([i["ref"] for i in res_epic["queue"]], ["1", "2"])
            self.assertEqual([i["ref"] for i in res_md["queue"]], ["1", "2"])
            self.assertTrue(res_explicit_backlog_md["ok"], msg=res_explicit_backlog_md)
            self.assertEqual(res_explicit_backlog_md["queue"][0]["spec_file"], "_bmad-output/backlog/1.md")

            self.assertTrue(res_one["ok"], msg=res_one)
            item1 = res_one["queue"][0]
            self.assertEqual(item1["epic_file"], "_bmad-output/epic-standalone/epic-standalone.md")
            self.assertEqual(item1["story_file"], "_bmad-output/epic-standalone/tickets/story-first-standalone-story.md")
            self.assertEqual(item1["context"], ["SPEC.md"])
            self.assertEqual(item1["verify"], "leaf first passes")
            self.assertEqual(item1["mark_args"], ["epic-standalone", "1"])

            # Targeting 2 alone blocks on unmet prerequisite 1
            self.assertFalse(res_blocked["ok"])
            self.assertEqual(res_blocked["unmet_prerequisites"][0]["requires"], "1")

            # Run unmocked tickets.py mark using item1["mark_args"], then story 2 unblocks
            mark_proc = subprocess.run(
                [
                    sys.executable,
                    str(proj / "_bmad" / "method" / "scripts" / "tickets.py"),
                    "--project-root",
                    str(proj),
                    "mark",
                    *item1["mark_args"],
                    "done",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(mark_proc.returncode, 0, msg=mark_proc.stdout + mark_proc.stderr)
            with mock.patch.object(rt, "resolve_workflow_customization", return_value=_default_workflow()):
                res_unblocked = rt.resolve_targets(proj, ["2"], check_git=False)
            self.assertTrue(res_unblocked["ok"], msg=res_unblocked)
            self.assertEqual([i["ref"] for i in res_unblocked["queue"]], ["2"])

        # 4. Empty standalone epic raises ResolveError (never queues container .md as spec_file)
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp)
            _install_real_tickets(proj)
            empty_epic = proj / "_bmad-output" / "epic-empty"
            (empty_epic / "tickets").mkdir(parents=True)
            (empty_epic / "epic-empty.md").write_text(
                "---\ntype: epic\ntitle: Empty Epic\n---\n# Empty Epic\n", encoding="utf-8"
            )
            (empty_epic / "tickets" / "tickets.toml").write_text("# no entries yet\n", encoding="utf-8")
            with mock.patch.object(rt, "resolve_workflow_customization", return_value=_default_workflow()):
                with self.assertRaises(rt.ResolveError) as ctx_slug:
                    rt.resolve_targets(proj, ["epic-empty"], check_git=False)
                self.assertIn("no stories/tickets", str(ctx_slug.exception))
                with self.assertRaises(rt.ResolveError) as ctx_md:
                    rt.resolve_targets(proj, ["_bmad-output/epic-empty/epic-empty.md"], check_git=False)
                self.assertIn("no stories/tickets", str(ctx_md.exception))

        # 5. Sole program-* container: backlog still resolves; targeting program .md or story ref errors clearly
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp)
            _install_real_tickets(proj)
            prog = proj / "_bmad-output" / "program-suite"
            (prog / "tickets").mkdir(parents=True)
            (prog / "program-suite.md").write_text(
                "---\ntype: program\ntitle: Suite Program\n---\n# Suite Program\n", encoding="utf-8"
            )
            (prog / "tickets" / "tickets.toml").write_text(
                '[[initiative]]\nid = 1\nslug = "initiative-child"\ntitle = "Child"\n', encoding="utf-8"
            )
            child = prog / "tickets" / "initiative-child"
            child.mkdir(parents=True)
            (child / "initiative-child.md").write_text(
                "---\ntype: initiative\ntitle: Child\n---\n# Child\n", encoding="utf-8"
            )
            backlog_dir = proj / "_bmad-output" / "backlog"
            backlog_dir.mkdir(parents=True)
            (backlog_dir / "bug-prog.md").write_text(
                "---\ntype: bug\ntitle: Program backlog bug\n---\n# Program backlog bug\n", encoding="utf-8"
            )
            with mock.patch.object(rt, "resolve_workflow_customization", return_value=_default_workflow()):
                res_prog_backlog = rt.resolve_targets(proj, ["bug-prog"], check_git=False)
                self.assertTrue(res_prog_backlog["ok"], msg=res_prog_backlog)
                self.assertEqual([i["ref"] for i in res_prog_backlog["queue"]], ["bug-prog.md"])
                with self.assertRaises(rt.ResolveError) as ctx_prog_md:
                    rt.resolve_targets(proj, ["_bmad-output/program-suite/program-suite.md"], check_git=False)
                self.assertIn("program container", str(ctx_prog_md.exception))
                with self.assertRaises(rt.ResolveError) as ctx_prog_ref:
                    rt.resolve_targets(proj, ["1.1"], check_git=False)
                self.assertIn("program container", str(ctx_prog_ref.exception))


if __name__ == "__main__":
    unittest.main()
