#!/usr/bin/env python3
"""Unit tests for sync_stories_to_ado.py (zero network calls)."""

from __future__ import annotations

import argparse
import io
import json
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parents[1]
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import sync_stories_to_ado as ado  # noqa: E402


class FakeAdoClient:
    """In-memory Azure DevOps client for testing sync() reconciliation and guardrails."""

    def __init__(self, project: str = "DemoProj", parents: dict[int, list[int]] | None = None) -> None:
        self.project = project
        self.next_id = 5000
        self.items: dict[int, dict] = {}
        self.parents: dict[int, list[int]] = dict(parents or {4000: []})
        self.calls: list[tuple[str, object]] = []
        for pid in self.parents:
            self.items.setdefault(
                pid,
                {
                    "id": pid,
                    "fields": {"System.Title": f"Parent {pid}", "System.TeamProject": project, "System.WorkItemType": "Feature"},
                    "relations": [],
                },
            )

    def add_existing_child(self, parent_id: int, item_id: int, fields: dict, work_item_type: str = "User Story") -> None:
        full_fields = {
            "System.TeamProject": self.project,
            "System.WorkItemType": work_item_type,
            **fields,
        }
        self.items[item_id] = {"id": item_id, "fields": full_fields, "relations": []}
        self.parents.setdefault(parent_id, []).append(item_id)

    def get_work_item(self, work_item_id: int, expand: str | None = None) -> dict:
        if work_item_id not in self.items:
            raise ado.AdoError(f"Work item {work_item_id} not found")
        item = dict(self.items[work_item_id])
        if expand == "relations" and work_item_id in self.parents:
            item["relations"] = [
                {
                    "rel": "System.LinkTypes.Hierarchy-Forward",
                    "url": f"https://dev.azure.com/Org/_apis/wit/workItems/{cid}",
                }
                for cid in self.parents[work_item_id]
            ]
        return item

    def get_work_items_batch(self, ids: list[int], fields: list[str]) -> list[dict]:
        out = []
        for wid in ids:
            if wid in self.items:
                raw = self.items[wid]
                filtered = {k: v for k, v in raw["fields"].items() if k in fields}
                out.append({"id": wid, "fields": filtered})
        return out

    def create_work_item(self, work_item_type: str, operations: list[dict], bypass_rules: bool = False) -> dict:
        self.calls.append(("create", (work_item_type, list(operations))))
        new_id = self.next_id
        self.next_id += 1
        fields: dict = {"System.WorkItemType": work_item_type, "System.TeamProject": self.project, "System.State": "New"}
        for op in operations:
            if op["path"].startswith("/fields/"):
                fields[op["path"].removeprefix("/fields/")] = op["value"]
        item = {"id": new_id, "fields": fields, "relations": []}
        self.items[new_id] = item
        return item

    def update_work_item(self, work_item_id: int, operations: list[dict], bypass_rules: bool = False) -> dict:
        self.calls.append(("update", (work_item_id, list(operations))))
        item = self.items[work_item_id]
        for op in operations:
            if op["path"].startswith("/fields/"):
                item["fields"][op["path"].removeprefix("/fields/")] = op["value"]
        return item


def _make_args(**overrides) -> argparse.Namespace:
    base = {
        "org_url": "https://dev.azure.com/Org",
        "project": "DemoProj",
        "work_item_type": "auto",
        "tag_prefix": "bmad",
        "extra_tag": [],
        "area_path": None,
        "iteration_path": None,
        "assigned_to": None,
        "points_field": ado.DEFAULT_POINTS_FIELD,
        "points": "",
        "points_file": None,
        "points_default": None,
        "points_only": False,
        "no_context": False,
        "no_state": False,
        "no_write_metadata": False,
        "bypass_rules": False,
        "force": False,
        "dry_run": False,
    }
    base.update(overrides)
    return argparse.Namespace(**base)


class SyncStoriesToAdoTests(unittest.TestCase):
    def test_url_parsing_git_detection_and_store_resolution(self) -> None:
        cases = [
            ("https://dev.azure.com/MyOrg/MyProj/_git/MyRepo", ("https://dev.azure.com/MyOrg", "MyProj")),
            ("https://dev.azure.com/MyOrg/_git/SameNameProj", ("https://dev.azure.com/MyOrg", "SameNameProj")),
            ("https://MyOrg.visualstudio.com/_git/LegacyShort", ("https://dev.azure.com/MyOrg", "LegacyShort")),
            ("https://MyOrg.visualstudio.com/DefaultCollection/_git/DefShort", ("https://dev.azure.com/MyOrg", "DefShort")),
            ("https://MyOrg.visualstudio.com/DefaultCollection/LegacyProj/_git/Repo", ("https://dev.azure.com/MyOrg", "LegacyProj")),
            ("git@ssh.dev.azure.com:v3/MyOrg/SshProj/Repo", ("https://dev.azure.com/MyOrg", "SshProj")),
        ]
        for url, expected in cases:
            self.assertEqual(ado.parse_ado_remote_url(url), expected, msg=url)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(["git", "-C", str(root), "init", "-b", "main"], check=True, capture_output=True)
            subprocess.run(
                ["git", "-C", str(root), "remote", "add", "origin", "https://dev.azure.com/ExampleOrg/_git/AutoProj"],
                check=True,
                capture_output=True,
            )
            self.assertEqual(ado.detect_ado_from_git(root), ("https://dev.azure.com/ExampleOrg", "AutoProj"))

            (root / "_bmad").mkdir()
            (root / "_bmad" / "config.toml").write_text(
                '[core]\noutput_folder = "{project-root}/my-output"\n',
                encoding="utf-8",
            )
            nested = root / "src" / "pkg"
            nested.mkdir(parents=True)
            self.assertEqual(ado.find_project_root(nested), root.resolve())
            self.assertEqual(ado.resolve_default_store(root), (root / "my-output").resolve())

    def test_markdown_to_html_links_and_dedented_lists(self) -> None:
        html_out = ado.markdown_to_html("See [report](https://example.com/view?a=1&b=2) for details.")
        self.assertIn('href="https://example.com/view?a=1&amp;b=2"', html_out)
        self.assertNotIn("&amp;amp;", html_out)

        list_md = "- Outer\n    - Deep\n  - Mid\n"
        list_html = ado.markdown_to_html(list_md)
        self.assertEqual(list_html.count("<li>"), list_html.count("</li>"), msg=list_html)
        self.assertEqual(list_html.count("<ul>"), list_html.count("</ul>"), msg=list_html)

    def test_write_ado_metadata_preserves_bom_crlf_body_and_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "plan-demo.md"
            original = (
                b"\xef\xbb\xbf"
                b"---\r\n"
                b"title: Demo\r\n"
                b"ado_parent_id: 4000\r\n"
                b"---\r\n"
                b"<frozen-after-approval>\r\n"
                b"Keep verbatim\r\n"
                b"</frozen-after-approval>\r\n"
            )
            p.write_bytes(original)

            wrote = ado.write_ado_metadata(p, 9001, "https://dev.azure.com/Org/Proj/_workitems/edit/9001", None)
            self.assertTrue(wrote)
            raw_after = p.read_bytes()
            self.assertTrue(raw_after.startswith(b"\xef\xbb\xbf"))
            self.assertIn(b"\r\n", raw_after)
            self.assertIn(b"<frozen-after-approval>\r\nKeep verbatim\r\n</frozen-after-approval>\r\n", raw_after)
            wid, url, pid = ado._read_ado_frontmatter(raw_after.decode("utf-8-sig"))
            self.assertEqual((wid, url, pid), (9001, "https://dev.azure.com/Org/Proj/_workitems/edit/9001", 4000))

            # Second identical call is a no-op returning False
            self.assertFalse(ado.write_ado_metadata(p, 9001, "https://dev.azure.com/Org/Proj/_workitems/edit/9001", None))
            self.assertEqual(p.read_bytes(), raw_after)

            # File with no frontmatter gets clean prepended frontmatter
            plain = Path(tmp) / "plain.md"
            plain.write_text("# Plain Doc\nBody\n", encoding="utf-8")
            self.assertTrue(ado.write_ado_metadata(plain, 9002, "https://dev.azure.com/Org/Proj/_workitems/edit/9002", 4000))
            txt = plain.read_text(encoding="utf-8")
            self.assertTrue(txt.startswith("---\n"))
            self.assertIn("# Plain Doc\nBody\n", txt)

    def test_discovery_epics_standalone_forged_suppression_backlog_pairing_and_sync_filter(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = root / "_bmad-output"
            init_dir = store / "initiative-alpha"
            (init_dir / "tickets" / "epic-one" / "tickets").mkdir(parents=True)
            (init_dir / "tickets" / "tickets.toml").write_text(
                '[[epic]]\nid = 1\nslug = "epic-one"\ntitle = "Epic One"\n',
                encoding="utf-8",
            )
            (init_dir / "tickets" / "epic-one" / "tickets" / "tickets.toml").write_text(
                '[[entry]]\nid = 1\ntitle = "Build API"\nstatus = "ready-for-dev"\n',
                encoding="utf-8",
            )
            (init_dir / "tickets" / "epic-one" / "tickets" / "1-plan.md").write_text(
                "---\ntitle: Build API\nstatus: ready-for-dev\n---\n## Intent\nBuild API.\n",
                encoding="utf-8",
            )
            # Standalone plan + bug plan + superseded forged brief + unplanned forged brief
            (init_dir / "plan-login.md").write_text("---\ntitle: Login feature\ntype: feature\n---\n# Login\n", encoding="utf-8")
            (init_dir / "plan-bug-crash.md").write_text("---\ntitle: Fix crash\ntype: bug\n---\n# Fix crash\n", encoding="utf-8")
            (init_dir / "forge-login").mkdir()
            (init_dir / "forge-login" / "forge-login.md").write_text("---\ntitle: Superseded forge\n---\n# Forge\n", encoding="utf-8")
            (init_dir / "forge-fresh").mkdir()
            (init_dir / "forge-fresh" / "forge-fresh.md").write_text("---\ntitle: Fresh forge\n---\n# Fresh\n", encoding="utf-8")
            # Backlog paired item (<stem>.md synced + <stem>-plan.md primary inherits ado_work_item_id)
            backlog = store / "backlog"
            backlog.mkdir(parents=True)
            (backlog / "bug-mem.md").write_text("---\ntitle: Memory leak\ntype: bug\nado_work_item_id: 7777\n---\n# Mem\n", encoding="utf-8")
            (backlog / "bug-mem-plan.md").write_text("---\ntitle: Memory leak\ntype: bug\n---\n# Plan\n", encoding="utf-8")
            (backlog / "story-cache.md").write_text("---\ntitle: Add cache\ntype: story\n---\n# Cache\n", encoding="utf-8")

            with mock.patch.object(ado, "REPO_ROOT", root):
                all_items = ado.discover_all_items(store)

            titles = {item.title: item for item in all_items}
            self.assertIn("Build API", titles)
            self.assertIn("Login feature", titles)
            self.assertIn("Fix crash", titles)
            self.assertEqual(titles["Fix crash"].group, "standalone-bugs")
            self.assertNotIn("Superseded forge", titles)  # suppressed by plan-login.md
            self.assertIn("Fresh forge", titles)
            self.assertEqual(titles["Fresh forge"].group, "forged")
            # Paired backlog emitted ONCE and inherited ado_work_item_id from secondary
            mem_items = [i for i in all_items if i.title == "Memory leak"]
            self.assertEqual(len(mem_items), 1)
            self.assertEqual(mem_items[0].ado_work_item_id, 7777)
            self.assertTrue(mem_items[0].is_synced)
            self.assertIn("Add cache", titles)
            self.assertFalse(titles["Add cache"].is_synced)

    def test_points_and_parent_mapping_rules(self) -> None:
        self.assertEqual(ado.parse_points_value("5h", "t"), 1)
        self.assertEqual(ado.parse_points_value("14h", "t"), 3)
        self.assertEqual(ado.parse_points_value("0.5", "t"), 0.5)
        with self.assertRaises(ado.EstimateError):
            ado.parse_points_value("35h", "t")
        with self.assertRaises(ado.EstimateError):
            ado.parse_points_value("8", "t")

        story = ado.Story(
            epic=1,
            number="1",
            title="Alpha",
            status="ready-for-dev",
            story_statement="body",
            context="",
            acceptance_criteria="",
            source="plan.md",
            points_hint="2",
        )
        args = _make_args(points="1.1=5", points_default="1")
        ado.assign_points([story], args)
        self.assertEqual(story.points, 5)  # --points beats points_hint & --points-default

        pids, missing = ado.resolve_parent_ids([story], None, {"epic-1": 4010})
        self.assertEqual((pids, missing), ([4010], []))
        pids2, missing2 = ado.resolve_parent_ids([story], None, {})
        self.assertEqual((pids2, missing2), ([], ["epic-1"]))

    def test_http_203_and_retry_after_parsing(self) -> None:
        client = ado.AdoClient("https://dev.azure.com/Org", "Proj", "Basic x", "PAT")

        class _Resp203:
            status = 203
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self): return b"<html>Sign in</html>"

        with mock.patch("urllib.request.urlopen", return_value=_Resp203()):
            with self.assertRaises(ado.AdoError) as ctx:
                client._request("GET", "https://dev.azure.com/Org/Proj/_apis/wit/workitems/1")
        self.assertIn("401/203", str(ctx.exception))

        self.assertEqual(ado._parse_retry_after(None, 2.0), 2.0)
        self.assertEqual(ado._parse_retry_after({"Retry-After": "-5"}, 2.0), 0.0)
        self.assertEqual(ado._parse_retry_after({"Retry-After": "4.5"}, 2.0), 4.5)
        # Past HTTP-date clamps safely to 0.0 without ValueError
        self.assertEqual(ado._parse_retry_after({"Retry-After": "Wed, 21 Oct 2015 07:28:00 GMT"}, 2.0), 0.0)
        self.assertEqual(ado._parse_retry_after({"Retry-After": "garbage"}, 3.0), 3.0)

    def test_sync_create_update_ac_preservation_points_only_and_guardrails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rec_path = Path(tmp) / "bug-fix.md"
            rec_path.write_text("---\ntitle: Crash on save\ntype: bug\nstatus: done\n---\n# Crash\n", encoding="utf-8")

            bug = ado.Story(
                epic=None,
                number="bug-fix",
                title="Crash on save",
                status="done",
                story_statement="Steps to repro.",
                context="",
                acceptance_criteria="",  # Empty local AC must NOT wipe manual ADO AC on update
                source="bug-fix.md",
                kind="standalone",
                record_type="bug",
                group="standalone-bugs",
                record_path=rec_path,
                points=2,
            )
            client = FakeAdoClient(project="DemoProj", parents={4000: []})
            args = _make_args()

            # 1. Create path: Bug uses ReproSteps, no System.State in POST, metadata written before state PATCH
            buf = io.StringIO()
            with mock.patch.object(ado, "REPO_ROOT", Path(tmp)), redirect_stdout(buf):
                rc = ado.sync(client, [bug], args, [4000])
            self.assertEqual(rc, 0)
            self.assertEqual(client.calls[0][0], "create")
            wi_type, create_ops = client.calls[0][1]
            self.assertEqual(wi_type, "Bug")
            create_paths = {op["path"] for op in create_ops}
            self.assertIn("/fields/" + ado.FIELD_REPRO_STEPS, create_paths)
            self.assertNotIn("/fields/" + ado.FIELD_STATE, create_paths)
            # Follow-up state PATCH happened in a second call
            self.assertEqual(client.calls[1][0], "update")
            self.assertEqual(client.calls[1][1][1][0]["path"], "/fields/" + ado.FIELD_STATE)
            self.assertEqual(client.calls[1][1][1][0]["value"], "Closed")
            # Metadata recorded in local file
            wid, _, pid = ado._read_ado_frontmatter(rec_path.read_text(encoding="utf-8"))
            self.assertEqual((wid, pid), (5000, 4000))

            # 2. Second sync is idempotent (no API writes)
            client.calls.clear()
            with mock.patch.object(ado, "REPO_ROOT", Path(tmp)), redirect_stdout(io.StringIO()):
                self.assertEqual(ado.sync(client, [bug], args, [4000]), 0)
            self.assertEqual(client.calls, [])

            # 3. Update path preserves manual ADO tags and NEVER sends empty AcceptanceCriteria ""
            client.items[5000]["fields"][ado.FIELD_TAGS] += "; manual-tag"
            client.items[5000]["fields"][ado.FIELD_ACCEPTANCE] = "<p>Manual AC</p>"
            bug.story_statement = "Updated repro steps."
            with mock.patch.object(ado, "REPO_ROOT", Path(tmp)), redirect_stdout(io.StringIO()):
                self.assertEqual(ado.sync(client, [bug], args, [4000]), 0)
            update_ops = client.calls[0][1][1]
            update_paths = {op["path"] for op in update_ops}
            self.assertNotIn("/fields/" + ado.FIELD_ACCEPTANCE, update_paths)
            self.assertIn("manual-tag", client.items[5000]["fields"][ado.FIELD_TAGS])
            self.assertEqual(client.items[5000]["fields"][ado.FIELD_ACCEPTANCE], "<p>Manual AC</p>")

            # 4. --points-only refuses to create missing items
            missing_story = ado.Story(
                epic=None,
                number="new-one",
                title="Missing",
                status="ready-for-dev",
                story_statement="x",
                context="",
                acceptance_criteria="",
                source="new.md",
                kind="standalone",
                group="standalone",
                points=1,
            )
            with self.assertRaises(ado.AdoError):
                ado.sync(client, [missing_story], _make_args(points_only=True), [4000])

            # 5. Direct ado_work_item_id rejects cross-project overwrite
            client.items[9999] = {
                "id": 9999,
                "fields": {"System.TeamProject": "OtherProject", "System.WorkItemType": "User Story"},
                "relations": [],
            }
            cross_story = ado.Story(
                epic=None,
                number="cross",
                title="Cross",
                status="ready-for-dev",
                story_statement="x",
                context="",
                acceptance_criteria="",
                source="cross.md",
                kind="standalone",
                group="standalone",
                ado_work_item_id=9999,
            )
            with self.assertRaises(ado.AdoError) as ctx:
                ado.sync(client, [cross_story], args, [4000])
            self.assertIn("OtherProject", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
