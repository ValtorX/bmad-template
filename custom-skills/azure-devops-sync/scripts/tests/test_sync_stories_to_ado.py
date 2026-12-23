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

    def __init__(
        self,
        project: str = "DemoProj",
        parents: dict[int, list[int]] | None = None,
        parent_fields: dict[int, dict] | None = None,
    ) -> None:
        self.project = project
        self.next_id = 5000
        self.items: dict[int, dict] = {}
        self.parents: dict[int, list[int]] = dict(parents or {4000: []})
        self.calls: list[tuple[str, object]] = []
        self.get_calls: list[int] = []
        extra_parent_fields = parent_fields or {}
        for pid in self.parents:
            fields = {
                "System.Title": f"Parent {pid}",
                "System.TeamProject": project,
                "System.WorkItemType": "Feature",
                **extra_parent_fields.get(pid, {}),
            }
            self.items.setdefault(
                pid,
                {
                    "id": pid,
                    "fields": fields,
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
        self.get_calls.append(work_item_id)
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
        "offline": False,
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

    def test_extract_identity_value_and_parent_create_defaults(self) -> None:
        self.assertIsNone(ado._extract_identity_value(None))
        self.assertIsNone(ado._extract_identity_value(""))
        self.assertIsNone(ado._extract_identity_value("   "))
        self.assertIsNone(ado._extract_identity_value({}))
        self.assertIsNone(ado._extract_identity_value({"id": "abc", "uniqueName": "   ", "displayName": None}))
        self.assertIsNone(
            ado._extract_identity_value(
                {"uniqueName": "departed@example.com", "displayName": "Departed", "inactive": True}
            )
        )
        self.assertEqual(
            ado._extract_identity_value(
                {"uniqueName": "active@example.com", "inactive": False}
            ),
            "active@example.com",
        )
        self.assertIsNone(ado._extract_identity_value(12345))
        self.assertEqual(ado._extract_identity_value("  alice@example.com  "), "alice@example.com")
        self.assertEqual(
            ado._extract_identity_value(
                {
                    "uniqueName": "alice@example.com",
                    "mailAddress": "alice.mail@example.com",
                    "principalName": "alice.upn@example.com",
                    "displayName": "Alice Smith",
                }
            ),
            "alice@example.com",
        )
        self.assertEqual(
            ado._extract_identity_value(
                {
                    "uniqueName": "  ",
                    "mailAddress": "alice.mail@example.com",
                    "principalName": "alice.upn@example.com",
                    "displayName": "Alice Smith",
                }
            ),
            "alice.mail@example.com",
        )
        self.assertEqual(
            ado._extract_identity_value(
                {
                    "uniqueName": None,
                    "principalName": "alice.upn@example.com",
                    "displayName": "Alice Smith",
                }
            ),
            "alice.upn@example.com",
        )
        self.assertEqual(
            ado._extract_identity_value({"displayName": "  Alice Smith  "}),
            "Alice Smith",
        )

        self.assertEqual(ado._parent_create_defaults(None), {})
        self.assertEqual(ado._parent_create_defaults({"fields": None}), {})
        self.assertEqual(
            ado._parent_create_defaults(
                {
                    "fields": {
                        ado.FIELD_AREA: "  DemoProj\\Core  ",
                        ado.FIELD_ITERATION: "   ",
                        ado.FIELD_ASSIGNED_TO: {"uniqueName": "lead@example.com", "displayName": "Team Lead"},
                    }
                }
            ),
            {
                ado.FIELD_AREA: "DemoProj\\Core",
                ado.FIELD_ASSIGNED_TO: "lead@example.com",
            },
        )

    def test_create_inherits_parent_fields_single_and_multi_parent(self) -> None:
        story_a = ado.Story(
            epic=None,
            number="story-a",
            title="Feature A",
            status="ready-for-dev",
            story_statement="Implement A.",
            context="",
            acceptance_criteria="",
            source="plan-a.md",
            kind="standalone",
            group="standalone",
            points=1,
        )
        story_b = ado.Story(
            epic=None,
            number="story-b",
            title="Bug B",
            status="in-progress",
            story_statement="Fix B.",
            context="",
            acceptance_criteria="",
            source="bug-b.md",
            kind="standalone",
            record_type="bug",
            group="standalone-bugs",
            points=2,
        )
        client = FakeAdoClient(
            project="DemoProj",
            parents={4001: [], 4002: []},
            parent_fields={
                4001: {
                    ado.FIELD_ASSIGNED_TO: {
                        "uniqueName": "alice@example.com",
                        "displayName": "Alice",
                    },
                    ado.FIELD_ITERATION: "DemoProj\\Sprint 10",
                    ado.FIELD_AREA: "DemoProj\\Platform",
                },
                4002: {
                    ado.FIELD_ASSIGNED_TO: "bob@example.com",
                    ado.FIELD_ITERATION: "DemoProj\\Sprint 11",
                    ado.FIELD_AREA: "DemoProj\\Reliability",
                },
            },
        )

        # Single-parent default create
        buf_single = io.StringIO()
        with redirect_stdout(buf_single):
            rc = ado.sync(client, [story_a], _make_args(no_write_metadata=True), [4001])
        self.assertEqual(rc, 0)
        create_ops_a = {op["path"]: op["value"] for op in client.calls[0][1][1]}
        self.assertEqual(create_ops_a["/fields/" + ado.FIELD_ASSIGNED_TO], "alice@example.com")
        self.assertEqual(create_ops_a["/fields/" + ado.FIELD_ITERATION], "DemoProj\\Sprint 10")
        self.assertEqual(create_ops_a["/fields/" + ado.FIELD_AREA], "DemoProj\\Platform")
        out_single = buf_single.getvalue()
        self.assertIn("assignee=alice@example.com (inherited)", out_single)
        self.assertIn("iteration=DemoProj\\Sprint 10 (inherited)", out_single)
        self.assertIn("area=DemoProj\\Platform (inherited)", out_single)

        # Multi-parent create (--parent-map behavior: distinct parents per item)
        client_multi = FakeAdoClient(
            project="DemoProj",
            parents={4001: [], 4002: []},
            parent_fields={
                4001: {
                    ado.FIELD_ASSIGNED_TO: {"mailAddress": "alice@example.com"},
                    ado.FIELD_ITERATION: "DemoProj\\Sprint 10",
                    ado.FIELD_AREA: "DemoProj\\Platform",
                },
                4002: {
                    ado.FIELD_ASSIGNED_TO: "bob@example.com",
                    ado.FIELD_ITERATION: "DemoProj\\Sprint 11",
                    ado.FIELD_AREA: "DemoProj\\Reliability",
                },
            },
        )
        with redirect_stdout(io.StringIO()):
            rc = ado.sync(client_multi, [story_a, story_b], _make_args(no_write_metadata=True), [4001, 4002])
        self.assertEqual(rc, 0)
        creates = [payload[1] for kind, payload in client_multi.calls if kind == "create"]
        self.assertEqual(len(creates), 2)
        ops_first = {op["path"]: op["value"] for op in creates[0]}
        ops_second = {op["path"]: op["value"] for op in creates[1]}
        self.assertEqual(ops_first["/fields/" + ado.FIELD_ASSIGNED_TO], "alice@example.com")
        self.assertEqual(ops_first["/fields/" + ado.FIELD_ITERATION], "DemoProj\\Sprint 10")
        self.assertEqual(ops_first["/fields/" + ado.FIELD_AREA], "DemoProj\\Platform")
        self.assertEqual(ops_second["/fields/" + ado.FIELD_ASSIGNED_TO], "bob@example.com")
        self.assertEqual(ops_second["/fields/" + ado.FIELD_ITERATION], "DemoProj\\Sprint 11")
        self.assertEqual(ops_second["/fields/" + ado.FIELD_AREA], "DemoProj\\Reliability")

    def test_create_cli_overrides_partial_and_full(self) -> None:
        parent_fields = {
            4000: {
                ado.FIELD_ASSIGNED_TO: {"uniqueName": "parent@example.com"},
                ado.FIELD_ITERATION: "DemoProj\\ParentSprint",
                ado.FIELD_AREA: "DemoProj\\ParentArea",
            }
        }
        cases = [
            (
                {"assigned_to": "override@example.com"},
                {
                    ado.FIELD_ASSIGNED_TO: "override@example.com",
                    ado.FIELD_ITERATION: "DemoProj\\ParentSprint",
                    ado.FIELD_AREA: "DemoProj\\ParentArea",
                },
                "assignee=override@example.com (override), iteration=DemoProj\\ParentSprint (inherited), area=DemoProj\\ParentArea (inherited)",
            ),
            (
                {"iteration_path": "DemoProj\\OnlySprint"},
                {
                    ado.FIELD_ASSIGNED_TO: "parent@example.com",
                    ado.FIELD_ITERATION: "DemoProj\\OnlySprint",
                    ado.FIELD_AREA: "DemoProj\\ParentArea",
                },
                "assignee=parent@example.com (inherited), iteration=DemoProj\\OnlySprint (override), area=DemoProj\\ParentArea (inherited)",
            ),
            (
                {"area_path": "DemoProj\\OnlyArea"},
                {
                    ado.FIELD_ASSIGNED_TO: "parent@example.com",
                    ado.FIELD_ITERATION: "DemoProj\\ParentSprint",
                    ado.FIELD_AREA: "DemoProj\\OnlyArea",
                },
                "assignee=parent@example.com (inherited), iteration=DemoProj\\ParentSprint (inherited), area=DemoProj\\OnlyArea (override)",
            ),
            (
                {"assigned_to": "override@example.com", "area_path": "DemoProj\\CustomArea"},
                {
                    ado.FIELD_ASSIGNED_TO: "override@example.com",
                    ado.FIELD_ITERATION: "DemoProj\\ParentSprint",
                    ado.FIELD_AREA: "DemoProj\\CustomArea",
                },
                "assignee=override@example.com (override), iteration=DemoProj\\ParentSprint (inherited), area=DemoProj\\CustomArea (override)",
            ),
            (
                {
                    "assigned_to": "override@example.com",
                    "iteration_path": "DemoProj\\CustomSprint",
                    "area_path": "DemoProj\\CustomArea",
                },
                {
                    ado.FIELD_ASSIGNED_TO: "override@example.com",
                    ado.FIELD_ITERATION: "DemoProj\\CustomSprint",
                    ado.FIELD_AREA: "DemoProj\\CustomArea",
                },
                "assignee=override@example.com (override), iteration=DemoProj\\CustomSprint (override), area=DemoProj\\CustomArea (override)",
            ),
            (
                {
                    "assigned_to": "   ",
                    "iteration_path": "  ",
                    "area_path": "\t",
                },
                {
                    ado.FIELD_ASSIGNED_TO: "parent@example.com",
                    ado.FIELD_ITERATION: "DemoProj\\ParentSprint",
                    ado.FIELD_AREA: "DemoProj\\ParentArea",
                },
                "assignee=parent@example.com (inherited), iteration=DemoProj\\ParentSprint (inherited), area=DemoProj\\ParentArea (inherited)",
            ),
        ]
        for idx, (flag_overrides, expected, expected_summary) in enumerate(cases):
            story = ado.Story(
                epic=None,
                number=f"ovr-{idx}",
                title=f"Override {idx}",
                status="ready-for-dev",
                story_statement="Body",
                context="",
                acceptance_criteria="",
                source=f"ovr-{idx}.md",
                kind="standalone",
                group="standalone",
            )
            client = FakeAdoClient(project="DemoProj", parents={4000: []}, parent_fields=parent_fields)
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = ado.sync(client, [story], _make_args(no_write_metadata=True, **flag_overrides), [4000])
            self.assertEqual(rc, 0)
            ops = {op["path"]: op["value"] for op in client.calls[0][1][1]}
            for field_name, exp_value in expected.items():
                self.assertEqual(ops.get("/fields/" + field_name), exp_value, msg=f"case {idx} field {field_name}")
            self.assertIn(expected_summary, buf.getvalue(), msg=f"case {idx} summary")

        # Direct helper test: whitespace-only desired_fields do not mask inheritance or mislabel summary
        resolved = ado._resolve_create_fields(
            {ado.FIELD_ASSIGNED_TO: "   ", ado.FIELD_AREA: "  DemoProj\\Trimmed  "},
            {ado.FIELD_ASSIGNED_TO: "parent@example.com", ado.FIELD_ITERATION: "DemoProj\\ParentSprint"},
        )
        self.assertEqual(resolved[ado.FIELD_ASSIGNED_TO], "parent@example.com")
        self.assertEqual(resolved[ado.FIELD_AREA], "DemoProj\\Trimmed")
        self.assertEqual(resolved[ado.FIELD_ITERATION], "DemoProj\\ParentSprint")
        summary = ado._format_create_fields_summary(
            resolved,
            {ado.FIELD_ASSIGNED_TO: "   ", ado.FIELD_AREA: "  DemoProj\\Trimmed  "},
        )
        self.assertEqual(
            summary,
            "assignee=parent@example.com (inherited), iteration=DemoProj\\ParentSprint (inherited), area=DemoProj\\Trimmed (override)",
        )

    def test_create_omits_unset_and_blank_parent_fields(self) -> None:
        story_partial = ado.Story(
            epic=None,
            number="partial-1",
            title="Partial Parent",
            status="ready-for-dev",
            story_statement="Body",
            context="",
            acceptance_criteria="",
            source="partial-1.md",
            kind="standalone",
            group="standalone",
        )
        story_empty = ado.Story(
            epic=None,
            number="empty-2",
            title="Empty Parent",
            status="ready-for-dev",
            story_statement="Body",
            context="",
            acceptance_criteria="",
            source="empty-2.md",
            kind="standalone",
            group="standalone",
        )
        client = FakeAdoClient(
            project="DemoProj",
            parents={4010: [], 4011: []},
            parent_fields={
                4010: {
                    ado.FIELD_ASSIGNED_TO: None,
                    ado.FIELD_ITERATION: "   ",
                    ado.FIELD_AREA: "DemoProj\\ValidArea",
                },
                4011: {
                    ado.FIELD_ASSIGNED_TO: {},
                    ado.FIELD_ITERATION: "",
                },
            },
        )
        with redirect_stdout(io.StringIO()):
            rc = ado.sync(client, [story_partial, story_empty], _make_args(no_write_metadata=True), [4010, 4011])
        self.assertEqual(rc, 0)
        creates = [payload[1] for kind, payload in client.calls if kind == "create"]
        ops_partial = {op["path"]: op["value"] for op in creates[0]}
        self.assertNotIn("/fields/" + ado.FIELD_ASSIGNED_TO, ops_partial)
        self.assertNotIn("/fields/" + ado.FIELD_ITERATION, ops_partial)
        self.assertEqual(ops_partial["/fields/" + ado.FIELD_AREA], "DemoProj\\ValidArea")

        ops_empty = {op["path"]: op["value"] for op in creates[1]}
        self.assertNotIn("/fields/" + ado.FIELD_ASSIGNED_TO, ops_empty)
        self.assertNotIn("/fields/" + ado.FIELD_ITERATION, ops_empty)
        self.assertNotIn("/fields/" + ado.FIELD_AREA, ops_empty)

    def test_live_dry_run_preview_via_sync_and_main(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = root / "_bmad-output"
            init_dir = store / "initiative-demo"
            init_dir.mkdir(parents=True)
            plan_a = init_dir / "plan-alpha.md"
            plan_b = init_dir / "plan-bug-beta.md"
            plan_a_orig = "---\ntitle: Alpha Feature\ntype: feature\nstatus: ready-for-dev\n---\n## Intent\nAlpha.\n"
            plan_b_orig = "---\ntitle: Beta Bug\ntype: bug\nstatus: ready-for-dev\n---\n## Intent\nBeta.\n"
            plan_a.write_text(plan_a_orig, encoding="utf-8")
            plan_b.write_text(plan_b_orig, encoding="utf-8")

            fake_client = FakeAdoClient(
                project="DemoProj",
                parents={4001: [], 4002: []},
                parent_fields={
                    4001: {
                        ado.FIELD_ASSIGNED_TO: {"uniqueName": "alice@example.com"},
                        ado.FIELD_ITERATION: "DemoProj\\Sprint 1",
                        ado.FIELD_AREA: "DemoProj\\Core",
                    },
                    4002: {
                        ado.FIELD_ASSIGNED_TO: {"displayName": "Bob Dev"},
                        ado.FIELD_ITERATION: "DemoProj\\Sprint 2",
                        ado.FIELD_AREA: "DemoProj\\QA",
                    },
                },
            )

            # 1. Via main() with live --dry-run, --parent-map, and one CLI override (--area-path)
            buf = io.StringIO()
            with (
                mock.patch.object(ado, "resolve_auth", return_value=("Bearer tok", "Entra")),
                mock.patch.object(ado, "AdoClient", return_value=fake_client),
                mock.patch.object(ado, "detect_ado_from_git", return_value=(None, None)),
                redirect_stdout(buf),
            ):
                rc = ado.main(
                    [
                        "--project-root",
                        str(root),
                        "--store",
                        str(store),
                        "--org-url",
                        "https://dev.azure.com/Org",
                        "--project",
                        "DemoProj",
                        "--parent-map",
                        "standalone=4001,standalone-bugs=4002",
                        "--area-path",
                        "DemoProj\\OverrideArea",
                        "--dry-run",
                    ]
                )
            self.assertEqual(rc, 0)
            out = buf.getvalue()
            # Prefetched each parent exactly once (no duplicate get_work_item calls in sync())
            self.assertEqual(fake_client.get_calls, [4001, 4002])
            self.assertEqual(fake_client.calls, [])
            # Summary banner reflects default inheritance for omitted fields and override for supplied field
            self.assertIn("Iteration : (inherit from parent on create; unchanged on update)", out)
            self.assertIn("Area      : DemoProj\\OverrideArea", out)
            self.assertIn("Assignee  : (inherit from parent on create; unchanged on update)", out)
            # Per-item preview displays resolved inherited and overridden values
            self.assertIn("assignee=alice@example.com (inherited)", out)
            self.assertIn("iteration=DemoProj\\Sprint 1 (inherited)", out)
            self.assertIn("area=DemoProj\\OverrideArea (override)", out)
            self.assertIn("assignee=Bob Dev (inherited)", out)
            self.assertIn("iteration=DemoProj\\Sprint 2 (inherited)", out)
            # Neither local files nor ADO were modified
            self.assertEqual(plan_a.read_text(encoding="utf-8"), plan_a_orig)
            self.assertEqual(plan_b.read_text(encoding="utf-8"), plan_b_orig)

            # 2. Direct sync() dry-run preview without prefetched_parents
            story_direct = ado.Story(
                epic=None,
                number="direct-1",
                title="Direct Preview",
                status="ready-for-dev",
                story_statement="Body",
                context="",
                acceptance_criteria="",
                source="direct.md",
                kind="standalone",
                group="standalone",
            )
            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc2 = ado.sync(fake_client, [story_direct], _make_args(dry_run=True), [4001])
            self.assertEqual(rc2, 0)
            self.assertEqual(fake_client.calls, [])
            out2 = buf2.getvalue()
            self.assertIn("assignee=alice@example.com (inherited)", out2)
            self.assertIn("iteration=DemoProj\\Sprint 1 (inherited)", out2)
            self.assertIn("area=DemoProj\\Core (inherited)", out2)

    def test_resync_idempotence_non_destructive_updates_and_explicit_override_update(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rec_path = Path(tmp) / "plan-idem.md"
            rec_path.write_text("---\ntitle: Idempotent Story\nstatus: ready-for-dev\n---\n# Story\n", encoding="utf-8")
            story = ado.Story(
                epic=None,
                number="idem-1",
                title="Idempotent Story",
                status="ready-for-dev",
                story_statement="Initial statement.",
                context="",
                acceptance_criteria="",
                source="plan-idem.md",
                kind="standalone",
                group="standalone",
                record_path=rec_path,
                points=1,
            )
            client = FakeAdoClient(
                project="DemoProj",
                parents={4000: []},
                parent_fields={
                    4000: {
                        ado.FIELD_ASSIGNED_TO: {"uniqueName": "parent-initial@example.com"},
                        ado.FIELD_ITERATION: "DemoProj\\Sprint 1",
                        ado.FIELD_AREA: "DemoProj\\AreaA",
                    }
                },
            )
            args = _make_args()

            # 1. Create with inherited parent defaults
            with mock.patch.object(ado, "REPO_ROOT", Path(tmp)), redirect_stdout(io.StringIO()):
                self.assertEqual(ado.sync(client, [story], args, [4000]), 0)
            self.assertEqual(client.items[5000]["fields"][ado.FIELD_ASSIGNED_TO], "parent-initial@example.com")
            self.assertEqual(client.items[5000]["fields"][ado.FIELD_ITERATION], "DemoProj\\Sprint 1")
            self.assertEqual(client.items[5000]["fields"][ado.FIELD_AREA], "DemoProj\\AreaA")
            # Register created child under parent 4000 for subsequent discovery
            client.parents[4000].append(5000)

            # 2. Mutate BOTH child and parent fields in ADO; re-sync with omitted flags must report unchanged
            client.items[5000]["fields"][ado.FIELD_ASSIGNED_TO] = {"uniqueName": "child-manual@example.com"}
            client.items[5000]["fields"][ado.FIELD_ITERATION] = "DemoProj\\Sprint 99"
            client.items[5000]["fields"][ado.FIELD_AREA] = "DemoProj\\ManualArea"
            client.items[4000]["fields"][ado.FIELD_ASSIGNED_TO] = {"uniqueName": "parent-moved@example.com"}
            client.items[4000]["fields"][ado.FIELD_ITERATION] = "DemoProj\\Sprint 2"
            client.items[4000]["fields"][ado.FIELD_AREA] = "DemoProj\\AreaB"

            client.calls.clear()
            buf_unchanged = io.StringIO()
            with mock.patch.object(ado, "REPO_ROOT", Path(tmp)), redirect_stdout(buf_unchanged):
                self.assertEqual(ado.sync(client, [story], args, [4000]), 0)
            self.assertEqual(client.calls, [])
            self.assertIn("unchanged #5000", buf_unchanged.getvalue())

            # 3. Content edit with omitted CLI flags must NOT overwrite assignee, sprint, or area path
            story.story_statement = "Edited statement."
            client.calls.clear()
            with mock.patch.object(ado, "REPO_ROOT", Path(tmp)), redirect_stdout(io.StringIO()):
                self.assertEqual(ado.sync(client, [story], args, [4000]), 0)
            self.assertEqual(len(client.calls), 1)
            self.assertEqual(client.calls[0][0], "update")
            patched_paths = {op["path"] for op in client.calls[0][1][1]}
            self.assertNotIn("/fields/" + ado.FIELD_ASSIGNED_TO, patched_paths)
            self.assertNotIn("/fields/" + ado.FIELD_ITERATION, patched_paths)
            self.assertNotIn("/fields/" + ado.FIELD_AREA, patched_paths)
            self.assertEqual(
                client.items[5000]["fields"][ado.FIELD_ASSIGNED_TO], {"uniqueName": "child-manual@example.com"}
            )
            self.assertEqual(client.items[5000]["fields"][ado.FIELD_ITERATION], "DemoProj\\Sprint 99")
            self.assertEqual(client.items[5000]["fields"][ado.FIELD_AREA], "DemoProj\\ManualArea")

            # 4. --force with omitted CLI flags triggers an actual update while leaving assignee/sprint/area untouched
            client.items[5000]["fields"][ado.FIELD_TITLE] = "Manually Drifted Title"
            client.calls.clear()
            with mock.patch.object(ado, "REPO_ROOT", Path(tmp)), redirect_stdout(io.StringIO()):
                self.assertEqual(ado.sync(client, [story], _make_args(force=True), [4000]), 0)
            update_calls = [payload for kind, payload in client.calls if kind == "update"]
            self.assertEqual(len(update_calls), 1)
            force_paths = {op["path"] for op in update_calls[0][1]}
            self.assertIn("/fields/" + ado.FIELD_TITLE, force_paths)
            self.assertNotIn("/fields/" + ado.FIELD_ASSIGNED_TO, force_paths)
            self.assertNotIn("/fields/" + ado.FIELD_ITERATION, force_paths)
            self.assertNotIn("/fields/" + ado.FIELD_AREA, force_paths)

            # 5. Explicit CLI flags on existing item still update those fields
            client.calls.clear()
            explicit_args = _make_args(
                assigned_to="explicit@example.com",
                iteration_path="DemoProj\\Sprint 50",
                area_path="DemoProj\\ExplicitArea",
            )
            with mock.patch.object(ado, "REPO_ROOT", Path(tmp)), redirect_stdout(io.StringIO()):
                self.assertEqual(ado.sync(client, [story], explicit_args, [4000]), 0)
            self.assertEqual(len(client.calls), 1)
            explicit_ops = {op["path"]: op["value"] for op in client.calls[0][1][1]}
            self.assertEqual(explicit_ops["/fields/" + ado.FIELD_ASSIGNED_TO], "explicit@example.com")
            self.assertEqual(explicit_ops["/fields/" + ado.FIELD_ITERATION], "DemoProj\\Sprint 50")
            self.assertEqual(explicit_ops["/fields/" + ado.FIELD_AREA], "DemoProj\\ExplicitArea")

            # 6. Backwards compatibility: prefetched_children without prefetched_parents makes zero extra get_work_item calls
            client.get_calls.clear()
            client.calls.clear()
            new_story = ado.Story(
                epic=None,
                number="compat-2",
                title="Compat Story",
                status="ready-for-dev",
                story_statement="Body",
                context="",
                acceptance_criteria="",
                source="compat.md",
                kind="standalone",
                group="standalone",
            )
            with redirect_stdout(io.StringIO()):
                rc = ado.sync(
                    client,
                    [new_story],
                    _make_args(no_write_metadata=True),
                    [4000],
                    prefetched_children={4000: []},
                )
            self.assertEqual(rc, 0)
            self.assertEqual(client.get_calls, [])
            compat_ops = {op["path"] for op in client.calls[0][1][1]}
            self.assertNotIn("/fields/" + ado.FIELD_ASSIGNED_TO, compat_ops)
            self.assertNotIn("/fields/" + ado.FIELD_ITERATION, compat_ops)
            self.assertNotIn("/fields/" + ado.FIELD_AREA, compat_ops)

    def test_offline_dry_run_and_cli_help_documentation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = root / "_bmad-output"
            init_dir = store / "initiative-sample"
            init_dir.mkdir(parents=True)
            plan = init_dir / "plan-sample.md"
            orig = "---\ntitle: Sample Item\nstatus: ready-for-dev\n---\n## Intent\nSample.\n"
            plan.write_text(orig, encoding="utf-8")

            buf = io.StringIO()
            with (
                mock.patch.object(ado, "detect_ado_from_git", return_value=(None, None)),
                redirect_stdout(buf),
            ):
                rc = ado.main(
                    [
                        "--project-root",
                        str(root),
                        "--store",
                        str(store),
                        "--parent-id",
                        "4000",
                        "--dry-run",
                        "--offline",
                    ]
                )
            self.assertEqual(rc, 0)
            out = buf.getvalue()
            self.assertIn("Iteration : (parent unknown; offline)", out)
            self.assertIn("Area      : (parent unknown; offline)", out)
            self.assertIn("Assignee  : (parent unknown; offline)", out)
            self.assertIn("[dry-run] CREATE", out)
            self.assertIn(
                "assignee=(parent unknown; offline), iteration=(parent unknown; offline), area=(parent unknown; offline)",
                out,
            )
            self.assertEqual(plan.read_text(encoding="utf-8"), orig)

            # Mixed --dry-run --offline + explicit CLI override
            buf_mixed = io.StringIO()
            with (
                mock.patch.object(ado, "detect_ado_from_git", return_value=(None, None)),
                redirect_stdout(buf_mixed),
            ):
                rc_mixed = ado.main(
                    [
                        "--project-root",
                        str(root),
                        "--store",
                        str(store),
                        "--parent-id",
                        "4000",
                        "--area-path",
                        "DemoProj\\ExplicitArea",
                        "--dry-run",
                        "--offline",
                    ]
                )
            self.assertEqual(rc_mixed, 0)
            out_mixed = buf_mixed.getvalue()
            self.assertIn("Area      : DemoProj\\ExplicitArea", out_mixed)
            self.assertIn(
                "assignee=(parent unknown; offline), iteration=(parent unknown; offline), area=DemoProj\\ExplicitArea (override)",
                out_mixed,
            )

        parser = ado.build_parser()
        actions_by_flag = {opt: action for action in parser._actions for opt in action.option_strings}
        for flag in ("--area-path", "--iteration-path", "--assigned-to"):
            self.assertIn(flag, actions_by_flag)
            help_desc = (actions_by_flag[flag].help or "").lower()
            self.assertIn("inherit", help_desc, msg=flag)
            self.assertIn("override", help_desc, msg=flag)
        for flag in ("--area-path", "--iteration-path"):
            self.assertIn("same project", (actions_by_flag[flag].help or "").lower(), msg=flag)

    def test_cross_project_parent_skips_area_and_iteration_but_inherits_assignee(self) -> None:
        cross_parent = {
            "fields": {
                "System.TeamProject": "OtherProj",
                ado.FIELD_AREA: "OtherProj\\Platform",
                ado.FIELD_ITERATION: "OtherProj\\Sprint 7",
                ado.FIELD_ASSIGNED_TO: {"uniqueName": "lead@example.com"},
            }
        }
        # Same project (case-insensitive) inherits all three
        self.assertEqual(
            ado._parent_create_defaults(cross_parent, target_project="otherproj"),
            {
                ado.FIELD_AREA: "OtherProj\\Platform",
                ado.FIELD_ITERATION: "OtherProj\\Sprint 7",
                ado.FIELD_ASSIGNED_TO: "lead@example.com",
            },
        )
        # Different project skips area and iteration, still inherits assignee
        self.assertEqual(
            ado._parent_create_defaults(cross_parent, target_project="DemoProj"),
            {ado.FIELD_ASSIGNED_TO: "lead@example.com"},
        )
        # Missing System.TeamProject still blocks foreign root path segments against target_project
        no_team_project_parent = {
            "fields": {
                ado.FIELD_AREA: "OtherProj\\Platform",
                ado.FIELD_ITERATION: "OtherProj\\Sprint 7",
                ado.FIELD_ASSIGNED_TO: {"uniqueName": "lead@example.com"},
            }
        }
        defaults_no_tp, skipped_no_tp = ado._inspect_parent_create_defaults(
            no_team_project_parent, target_project="DemoProj"
        )
        self.assertEqual(defaults_no_tp, {ado.FIELD_ASSIGNED_TO: "lead@example.com"})
        self.assertEqual(skipped_no_tp, {ado.FIELD_AREA, ado.FIELD_ITERATION})

        story_default = ado.Story(
            epic=None,
            number="xproj-1",
            title="Cross Project Default",
            status="ready-for-dev",
            story_statement="Body",
            context="",
            acceptance_criteria="",
            source="xproj-1.md",
            kind="standalone",
            group="standalone",
        )
        story_explicit = ado.Story(
            epic=None,
            number="xproj-2",
            title="Cross Project Explicit",
            status="ready-for-dev",
            story_statement="Body",
            context="",
            acceptance_criteria="",
            source="xproj-2.md",
            kind="standalone",
            group="standalone",
        )
        client = FakeAdoClient(
            project="DemoProj",
            parents={4050: []},
            parent_fields={
                4050: {
                    "System.TeamProject": "OtherProj",
                    ado.FIELD_AREA: "OtherProj\\Platform",
                    ado.FIELD_ITERATION: "OtherProj\\Sprint 7",
                    ado.FIELD_ASSIGNED_TO: {"uniqueName": "lead@example.com"},
                }
            },
        )

        # Omitted CLI flags (and empty args.project falling back to client.project):
        # inherits assignee only, skips cross-project area & iteration with distinct preview label
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = ado.sync(client, [story_default], _make_args(project="", no_write_metadata=True), [4050])
        self.assertEqual(rc, 0)
        ops_default = {op["path"]: op["value"] for op in client.calls[0][1][1]}
        self.assertEqual(ops_default["/fields/" + ado.FIELD_ASSIGNED_TO], "lead@example.com")
        self.assertNotIn("/fields/" + ado.FIELD_AREA, ops_default)
        self.assertNotIn("/fields/" + ado.FIELD_ITERATION, ops_default)
        self.assertIn(
            "assignee=lead@example.com (inherited), iteration=(skipped; cross-project parent), area=(skipped; cross-project parent)",
            buf.getvalue(),
        )

        # Explicit CLI --area-path and --iteration-path still work alongside inherited assignee
        client.calls.clear()
        with redirect_stdout(io.StringIO()):
            rc2 = ado.sync(
                client,
                [story_explicit],
                _make_args(
                    no_write_metadata=True,
                    area_path="DemoProj\\LocalArea",
                    iteration_path="DemoProj\\Sprint 1",
                ),
                [4050],
            )
        self.assertEqual(rc2, 0)
        ops_explicit = {op["path"]: op["value"] for op in client.calls[0][1][1]}
        self.assertEqual(ops_explicit["/fields/" + ado.FIELD_ASSIGNED_TO], "lead@example.com")
        self.assertEqual(ops_explicit["/fields/" + ado.FIELD_AREA], "DemoProj\\LocalArea")
        self.assertEqual(ops_explicit["/fields/" + ado.FIELD_ITERATION], "DemoProj\\Sprint 1")

    def test_main_live_create_resync_points_only_banner_and_null_parent_fields(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = root / "_bmad-output"
            init_dir = store / "initiative-live"
            init_dir.mkdir(parents=True)
            plan = init_dir / "plan-live.md"
            plan.write_text(
                "---\ntitle: Live End-to-End\ntype: feature\nstatus: ready-for-dev\n---\n## Intent\nLive flow.\n",
                encoding="utf-8",
            )

            fake_client = FakeAdoClient(
                project="DemoProj",
                parents={4001: []},
                parent_fields={
                    4001: {
                        ado.FIELD_ASSIGNED_TO: {"uniqueName": "alice@example.com"},
                        ado.FIELD_ITERATION: "DemoProj\\Sprint 5",
                        ado.FIELD_AREA: "DemoProj\\Backend",
                    }
                },
            )

            # 1. Live apply via main(): prefetches parent once, creates with inherited fields, writes frontmatter
            buf_create = io.StringIO()
            with (
                mock.patch.object(ado, "REPO_ROOT", root),
                mock.patch.object(ado, "resolve_auth", return_value=("Bearer tok", "Entra")),
                mock.patch.object(ado, "AdoClient", return_value=fake_client),
                mock.patch.object(ado, "detect_ado_from_git", return_value=(None, None)),
                redirect_stdout(buf_create),
            ):
                rc1 = ado.main(
                    [
                        "--project-root",
                        str(root),
                        "--store",
                        str(store),
                        "--org-url",
                        "https://dev.azure.com/Org",
                        "--project",
                        "DemoProj",
                        "--parent-id",
                        "4001",
                        "--points-default",
                        "1",
                    ]
                )
            self.assertEqual(rc1, 0)
            self.assertEqual(fake_client.get_calls, [4001])
            self.assertEqual(fake_client.items[5000]["fields"][ado.FIELD_ASSIGNED_TO], "alice@example.com")
            self.assertEqual(fake_client.items[5000]["fields"][ado.FIELD_ITERATION], "DemoProj\\Sprint 5")
            self.assertEqual(fake_client.items[5000]["fields"][ado.FIELD_AREA], "DemoProj\\Backend")
            self.assertIn("CREATED #5000", buf_create.getvalue())
            self.assertIn(
                "assignee=alice@example.com (inherited), iteration=DemoProj\\Sprint 5 (inherited), area=DemoProj\\Backend (inherited)",
                buf_create.getvalue(),
            )
            wid, _, pid = ado._read_ado_frontmatter(plan.read_text(encoding="utf-8"))
            self.assertEqual((wid, pid), (5000, 4001))

            # 2. Second live run via main() with --include-synced reports unchanged with zero API writes
            fake_client.parents[4001].append(5000)
            fake_client.calls.clear()
            buf_resync = io.StringIO()
            with (
                mock.patch.object(ado, "REPO_ROOT", root),
                mock.patch.object(ado, "resolve_auth", return_value=("Bearer tok", "Entra")),
                mock.patch.object(ado, "AdoClient", return_value=fake_client),
                mock.patch.object(ado, "detect_ado_from_git", return_value=(None, None)),
                redirect_stdout(buf_resync),
            ):
                rc2 = ado.main(
                    [
                        "--project-root",
                        str(root),
                        "--store",
                        str(store),
                        "--org-url",
                        "https://dev.azure.com/Org",
                        "--project",
                        "DemoProj",
                        "--parent-id",
                        "4001",
                        "--points-default",
                        "1",
                        "--include-synced",
                    ]
                )
            self.assertEqual(rc2, 0)
            self.assertEqual(fake_client.calls, [])
            self.assertIn("unchanged #5000", buf_resync.getvalue())

            # 3. --points-only --dry-run via main() shows (unchanged) even if field flags are passed
            buf_pts = io.StringIO()
            with (
                mock.patch.object(ado, "REPO_ROOT", root),
                mock.patch.object(ado, "resolve_auth", return_value=("Bearer tok", "Entra")),
                mock.patch.object(ado, "AdoClient", return_value=fake_client),
                mock.patch.object(ado, "detect_ado_from_git", return_value=(None, None)),
                redirect_stdout(buf_pts),
            ):
                rc3 = ado.main(
                    [
                        "--project-root",
                        str(root),
                        "--store",
                        str(store),
                        "--org-url",
                        "https://dev.azure.com/Org",
                        "--project",
                        "DemoProj",
                        "--parent-id",
                        "4001",
                        "--points-default",
                        "2",
                        "--area-path",
                        "DemoProj\\IgnoredInPointsOnly",
                        "--include-synced",
                        "--points-only",
                        "--dry-run",
                    ]
                )
            self.assertEqual(rc3, 0)
            out_pts = buf_pts.getvalue()
            self.assertIn("Iteration : (unchanged)", out_pts)
            self.assertIn("Area      : (unchanged)", out_pts)
            self.assertIn("Assignee  : (unchanged)", out_pts)
            self.assertIn("[dry-run] UPDATE #5000", out_pts)

            # 4. Parent with fields=None does not raise AttributeError in main()
            null_client = FakeAdoClient(project="DemoProj", parents={4099: []})
            null_client.items[4099] = {"id": 4099, "fields": None, "relations": []}
            plan_new = init_dir / "plan-null-parent.md"
            plan_new.write_text(
                "---\ntitle: Null Parent Fields\nstatus: ready-for-dev\n---\n## Intent\nNull.\n",
                encoding="utf-8",
            )
            with (
                mock.patch.object(ado, "REPO_ROOT", root),
                mock.patch.object(ado, "resolve_auth", return_value=("Bearer tok", "Entra")),
                mock.patch.object(ado, "AdoClient", return_value=null_client),
                mock.patch.object(ado, "detect_ado_from_git", return_value=(None, None)),
                redirect_stdout(io.StringIO()),
            ):
                rc4 = ado.main(
                    [
                        "--project-root",
                        str(root),
                        "--store",
                        str(store),
                        "--org-url",
                        "https://dev.azure.com/Org",
                        "--project",
                        "DemoProj",
                        "--file",
                        str(plan_new),
                        "--parent-id",
                        "4099",
                        "--dry-run",
                    ]
                )
            self.assertEqual(rc4, 0)

    def test_v720_root_precommitment_discovery_superseding_initiative_filter_and_duplicate_collision(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = root / "_bmad-output"
            init_dir = store / "initiative-alpha"
            init_dir.mkdir(parents=True)

            # Root-level pre-commitment runs (v7.2.0)
            (store / "plan-root-feature.md").write_text(
                "---\ntitle: Root Feature\ntype: feature\nstatus: ready-for-dev\n---\n## Intent\nRoot plan.\n",
                encoding="utf-8",
            )
            (store / "plan-bug-root-crash.md").write_text(
                "---\ntitle: Root Crash Fix\ntype: bug\nstatus: ready-for-dev\n---\n## Intent\nFix root crash.\n",
                encoding="utf-8",
            )
            # Root forge superseded by root plan-root-feature.md
            (store / "forge-root-feature").mkdir()
            (store / "forge-root-feature" / "forge-root-feature.md").write_text(
                "---\ntitle: Superseded Root Forge\n---\n# Forge\n",
                encoding="utf-8",
            )
            # Root unplanned forged brief
            (store / "forge-root-idea").mkdir()
            (store / "forge-root-idea" / "forge-root-idea.md").write_text(
                "---\ntitle: Unplanned Root Idea\n---\n## Decisions\nKeep it simple.\n",
                encoding="utf-8",
            )
            # Initiative-level forge with same slug as root plan MUST NOT be suppressed by root plan
            (init_dir / "forge-root-feature").mkdir()
            (init_dir / "forge-root-feature" / "forge-root-feature.md").write_text(
                "---\ntitle: Initiative Forge Same Slug\n---\n## Decisions\nScoped to initiative.\n",
                encoding="utf-8",
            )
            (init_dir / "plan-init-only.md").write_text(
                "---\ntitle: Init Only Plan\ntype: feature\n---\n## Intent\nInit only.\n",
                encoding="utf-8",
            )
            # Root-level forge with same slug as initiative plan MUST NOT be suppressed by initiative plan
            (store / "forge-init-only").mkdir()
            (store / "forge-init-only" / "forge-init-only.md").write_text(
                "---\ntitle: Root Forge Same Slug As Init Plan\n---\n## Decisions\nRoot-level brief.\n",
                encoding="utf-8",
            )

            with mock.patch.object(ado, "REPO_ROOT", root):
                all_items = ado.discover_all_items(store)
                init_only_items = ado.discover_all_items(store, initiative="initiative-alpha")

            by_source = {item.source: item for item in all_items}
            self.assertIn("_bmad-output/plan-root-feature.md", by_source)
            self.assertEqual(by_source["_bmad-output/plan-root-feature.md"].group, "standalone")
            self.assertIn("_bmad-output/plan-bug-root-crash.md", by_source)
            self.assertEqual(by_source["_bmad-output/plan-bug-root-crash.md"].group, "standalone-bugs")
            self.assertEqual(ado.resolve_work_item_type(by_source["_bmad-output/plan-bug-root-crash.md"]), "Bug")
            self.assertNotIn("_bmad-output/forge-root-feature/forge-root-feature.md", by_source)
            self.assertIn("_bmad-output/forge-root-idea/forge-root-idea.md", by_source)
            self.assertEqual(by_source["_bmad-output/forge-root-idea/forge-root-idea.md"].group, "forged")
            self.assertIn("_bmad-output/initiative-alpha/forge-root-feature/forge-root-feature.md", by_source)
            self.assertEqual(
                by_source["_bmad-output/initiative-alpha/forge-root-feature/forge-root-feature.md"].group,
                "forged",
            )
            self.assertIn("_bmad-output/forge-init-only/forge-init-only.md", by_source)
            self.assertEqual(by_source["_bmad-output/forge-init-only/forge-init-only.md"].group, "forged")

            # Passing --initiative excludes root-level pre-commitment files
            init_sources = {item.source for item in init_only_items}
            self.assertEqual(
                init_sources,
                {
                    "_bmad-output/initiative-alpha/plan-init-only.md",
                    "_bmad-output/initiative-alpha/forge-root-feature/forge-root-feature.md",
                },
            )

            # Duplicate slug collision across root and initiative is caught by find_duplicate_item_tags
            (store / "plan-init-only.md").write_text(
                "---\ntitle: Colliding Root Plan\ntype: feature\n---\n## Intent\nCollide.\n",
                encoding="utf-8",
            )
            with mock.patch.object(ado, "REPO_ROOT", root):
                colliding_items = ado.discover_all_items(store)
            dups = ado.find_duplicate_item_tags(colliding_items)
            self.assertIn("bmad-item-init-only", dups)
            self.assertEqual(len(dups["bmad-item-init-only"]), 2)

    def test_v720_sections_ears_invariants_verification_and_optional_omission(self) -> None:
        v720_full_md = (
            "---\n"
            "id: 3\n"
            "type: story\n"
            "title: Enforce rate limits\n"
            "status: ready-for-dev\n"
            "---\n"
            "# Enforce rate limits\n\n"
            "## Description\n\n"
            "Applies per-tenant API rate limiting without breaking burst callers.\n\n"
            "## Requirements\n\n"
            "- **E01-REQ-01 — Allow within quota:** WHEN requests stay under quota, the gateway shall return 200.\n"
            "- **E01-REQ-02 — Reject overflow:** IF requests exceed quota, THEN the gateway shall return 429.\n\n"
            "## Invariants & Boundaries\n\n"
            "- Binding invariants: `INV-1` (tenant isolation)\n"
            "- Must not change: health probe endpoint\n\n"
            "## Verification\n\n"
            "| Case / ID | Input / Condition | Expected Observable Output | Check Method |\n"
            "| --- | --- | --- | --- |\n"
            "| E01-REQ-01 | 5 req/s | HTTP 200 | Automated test |\n"
            "| E01-REQ-02 | 500 req/s | HTTP 429 | Negative test |\n\n"
            "Verify: gateway rate limit test suite passes.\n"
        )
        story_epic = ado._story_from_text(v720_full_md, 1, "3", "_bmad-output/e1/3-plan.md", "Fallback")
        self.assertIn("per-tenant API rate limiting", story_epic.story_statement)
        self.assertIn("### Invariants & Boundaries", story_epic.context)
        self.assertIn("INV-1", story_epic.context)
        self.assertIn("E01-REQ-01", story_epic.acceptance_criteria)
        self.assertIn("### Verification", story_epic.acceptance_criteria)

        desired = ado.build_desired(story_epic, _make_args())
        desc_html = desired["fields"][ado.FIELD_DESCRIPTION]
        ac_html = desired["fields"][ado.FIELD_ACCEPTANCE]
        self.assertIn("Invariants &amp; Boundaries", desc_html)
        self.assertIn("<table><thead><tr><th>Case / ID</th>", ac_html)
        self.assertIn("<td>E01-REQ-02</td><td>500 req/s</td><td>HTTP 429</td><td>Negative test</td>", ac_html)
        self.assertIn("Verify: gateway rate limit test suite passes.", ac_html)

        # Optional Invariants & Boundaries and Verification omitted cleanly
        v720_minimal_md = (
            "---\n"
            "id: 4\n"
            "type: story\n"
            "title: Minimal EARS story\n"
            "---\n"
            "# Minimal EARS story\n\n"
            "## Description\n\n"
            "Adds minimal telemetry.\n\n"
            "## Requirements\n\n"
            "- **E01-REQ-03 — Emit metric:** WHEN login succeeds, telemetry shall record `auth.ok`.\n"
        )
        story_min = ado._story_from_text(v720_minimal_md, 1, "4", "_bmad-output/e1/4-plan.md", "Fallback")
        self.assertEqual(story_min.context, "")
        self.assertIn("E01-REQ-03", story_min.acceptance_criteria)
        self.assertNotIn("### Verification", story_min.acceptance_criteria)

        # v7.2.0 bug with EARS Acceptance Criteria
        with tempfile.TemporaryDirectory() as tmp:
            bug_path = Path(tmp) / "bug-timeout.md"
            bug_path.write_text(
                "---\n"
                "type: bug\n"
                "title: Fix worker timeout\n"
                "---\n"
                "# Fix worker timeout\n\n"
                "## Description\n\n"
                "Worker hangs after 30s idle.\n\n"
                "## Acceptance Criteria\n\n"
                "- **BUG-01 — Expected behavior:** WHEN idle exceeds 30s, the worker shall recycle cleanly.\n",
                encoding="utf-8",
            )
            bug_story = ado.parse_standalone_file(bug_path, kind="backlog", slug="bug-timeout")
            self.assertEqual(ado.resolve_work_item_type(bug_story), "Bug")
            bug_desired = ado.build_desired(bug_story, _make_args())
            self.assertIn(ado.FIELD_REPRO_STEPS, bug_desired["fields"])
            self.assertIn("BUG-01", bug_desired["fields"][ado.FIELD_ACCEPTANCE])

    def test_markdown_to_html_gfm_pipe_tables_and_non_table_pipes(self) -> None:
        # Standard GFM 4.10 pipe table with alignment, escaped pipe in inline code, escaped pipe, short/long rows
        table_md = (
            "Intro paragraph.\n"
            "| ID | Command | Note |\n"
            "| :--- | :---: | ---: |\n"
            "| R1 | `a \\| b` | alpha \\| beta |\n"
            "| R2 | **ok** |\n"
            "| R3 | [doc](https://example.com) | keep | extra |\n\n"
            "After paragraph.\n"
        )
        table_html = ado.markdown_to_html(table_md)
        self.assertIn("<p>Intro paragraph.</p>", table_html)
        self.assertIn(
            "<table><thead><tr><th>ID</th><th>Command</th><th>Note</th></tr></thead><tbody>"
            "<tr><td>R1</td><td><code>a | b</code></td><td>alpha | beta</td></tr>"
            "<tr><td>R2</td><td><strong>ok</strong></td><td></td></tr>"
            '<tr><td>R3</td><td><a href="https://example.com">doc</a></td><td>keep</td></tr>'
            "</tbody></table>",
            table_html,
        )
        self.assertIn("<p>After paragraph.</p>", table_html)

        # Table without outer pipes and header-only table
        no_outer = ado.markdown_to_html("Col A | Col B\n--- | ---\n1 | 2\n")
        self.assertEqual(
            no_outer,
            "<table><thead><tr><th>Col A</th><th>Col B</th></tr></thead><tbody><tr><td>1</td><td>2</td></tr></tbody></table>",
        )
        header_only = ado.markdown_to_html("| Only Header |\n| --- |\n")
        self.assertEqual(header_only, "<table><thead><tr><th>Only Header</th></tr></thead></table>")

        # Table inside fenced code block stays <pre><code>
        fenced = ado.markdown_to_html("```\n| A | B |\n| --- | --- |\n| 1 | 2 |\n```\n")
        self.assertNotIn("<table>", fenced)
        self.assertIn("<pre><code>", fenced)

        # Non-table pipes stay <p> (prose, mismatched column counts, bare --- rule)
        prose_pipes = ado.markdown_to_html("Use `--auth auto|entra|pat` or `a | b`.\n")
        self.assertEqual(prose_pipes, "<p>Use <code>--auth auto|entra|pat</code> or <code>a | b</code>.</p>")

        mismatch = ado.markdown_to_html("A | B | C\n--- | ---\n1 | 2 | 3\n")
        self.assertNotIn("<table>", mismatch)
        self.assertIn("<p>A | B | C<br>--- | ---<br>1 | 2 | 3</p>", mismatch)

        pipe_before_hr = ado.markdown_to_html("A | B\n---\n")
        self.assertEqual(pipe_before_hr, "<p>A | B</p><hr>")

    def test_v70_v71_legacy_rendering_and_sync_digest_stability(self) -> None:
        args = _make_args()
        legacy_story_md = (
            "---\n"
            "title: Legacy auth story\n"
            "status: ready-for-dev\n"
            "---\n"
            "# Story 2.1 — Legacy auth story\n\n"
            "## Story\n"
            "As a user I want `--mode committed|local` login.\n\n"
            "## Context\n"
            "Supports `a | b` without table separators.\n\n"
            "## Acceptance Criteria\n"
            "- Given valid creds\n"
            "- When logging in\n"
            "- Then token is issued\n"
        )
        legacy_story = ado._story_from_text(
            legacy_story_md, 2, "1", "_bmad-output/init/tickets/epic/tickets/1-plan.md", "Fallback"
        )
        d_story = ado.build_desired(legacy_story, args)
        self.assertEqual(d_story["hash"], "6282a3085f07")
        self.assertIn(f"{ado.SYNC_TAG_PREFIX}6282a3085f07", d_story["tags"])
        self.assertNotIn("<table>", d_story["fields"][ado.FIELD_DESCRIPTION])
        self.assertIn("<ul><li>Given valid creds</li>", d_story["fields"][ado.FIELD_ACCEPTANCE])

        legacy_plan_md = (
            "---\n"
            "title: Legacy plan\n"
            "type: feature\n"
            "ticket: 2\n"
            "status: in-progress\n"
            "---\n"
            "<frozen-after-approval>\n"
            "## Intent\n"
            "**Problem:** Legacy issue with `x | y` syntax.\n"
            "**Approach:** Fix it cleanly.\n\n"
            "## Boundaries & Constraints\n"
            "- Always keep compatibility.\n"
            "</frozen-after-approval>\n\n"
            "## Tasks & Acceptance\n"
            "**Execution:**\n"
            "- [ ] Update handler\n\n"
            "**Acceptance Criteria:**\n"
            "- Given input A\n"
            "- When executed\n"
            "- Then output B\n"
        )
        legacy_plan = ado._story_from_text(
            legacy_plan_md, 2, "1", "_bmad-output/init/tickets/epic/tickets/1-plan.md", "Fallback"
        )
        d_plan = ado.build_desired(legacy_plan, args)
        self.assertEqual(d_plan["hash"], "07ef76bc18e0")
        self.assertIn(f"{ado.SYNC_TAG_PREFIX}07ef76bc18e0", d_plan["tags"])
        self.assertIn("Boundaries &amp; Constraints", d_plan["fields"][ado.FIELD_DESCRIPTION])
        self.assertIn("<ul><li>Given input A</li>", d_plan["fields"][ado.FIELD_ACCEPTANCE])

        # Build plan with BOTH Tasks & Acceptance (Acceptance Criteria) AND Verification excludes Verification & preserves hash
        plan_with_verification = legacy_plan_md + (
            "\n## Verification\n\n"
            "**Commands:**\n"
            "- `pytest` -- expected: passes\n"
        )
        plan_with_ver_story = ado._story_from_text(
            plan_with_verification, 2, "1", "_bmad-output/init/tickets/epic/tickets/1-plan.md", "Fallback"
        )
        d_plan_ver = ado.build_desired(plan_with_ver_story, args)
        self.assertEqual(d_plan_ver["hash"], d_plan["hash"])
        self.assertEqual(d_plan_ver["fields"][ado.FIELD_ACCEPTANCE], d_plan["fields"][ado.FIELD_ACCEPTANCE])
        self.assertNotIn("pytest", d_plan_ver["fields"][ado.FIELD_ACCEPTANCE])

    def test_v720_epic_leaf_discovery_file_selection_and_plan_precedence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = root / "_bmad-output"
            epic_tickets = store / "initiative-v720" / "tickets" / "epic-core" / "tickets"
            epic_tickets.mkdir(parents=True)
            (store / "initiative-v720" / "tickets" / "tickets.toml").write_text(
                '[[epic]]\nid = 1\nslug = "epic-core"\ntitle = "Core"\n',
                encoding="utf-8",
            )
            (epic_tickets / "tickets.toml").write_text(
                '[[entry]]\nid = 1\ntitle = "Refined leaf only"\n'
                '[[entry]]\nid = 2\ntitle = "Refined bug leaf"\n'
                '[[entry]]\nid = 3\ntitle = "Planned story"\n',
                encoding="utf-8",
            )
            leaf1 = epic_tickets / "story-refined-leaf.md"
            leaf1.write_text(
                "---\nid: 1\ntype: story\ntitle: Refined leaf only\n---\n"
                "# Refined leaf only\n\n"
                "## Description\n\nImplements EARS workflow.\n\n"
                "## Requirements\n\n- **E01-REQ-01:** WHEN invoked, tool shall emit JSON.\n\n"
                "## Invariants & Boundaries\n\n- Binding invariants: `INV-1`\n\n"
                "## Verification\n\n| ID | Check |\n| - | -- |\n| E01-REQ-01 | CLI |\n",
                encoding="utf-8",
            )
            leaf2 = epic_tickets / "bug-refined.md"
            leaf2.write_text(
                "---\nid: 2\ntype: bug\ntitle: Fix parser bug\n---\n"
                "# Fix parser bug\n\n## Description\n\nFix crash.\n\n"
                "## Acceptance Criteria\n\n- **BUG-01:** WHEN empty, parser shall return empty list.\n",
                encoding="utf-8",
            )
            leaf3 = epic_tickets / "story-planned.md"
            leaf3.write_text(
                "---\nid: 3\ntype: story\ntitle: Planned story\n---\n"
                "## Description\n\nLeaf body.\n\n## Requirements\n\n- Leaf req.\n",
                encoding="utf-8",
            )
            plan3 = epic_tickets / "story-planned-plan.md"
            plan3.write_text(
                "---\ntitle: Planned story\nticket: 3\nstatus: in-progress\n---\n"
                "<intent-contract>\n## Intent\nPlan wins over leaf.\n</intent-contract>\n\n"
                "## Tasks & Acceptance\n**Acceptance Criteria:**\n- Plan AC.\n",
                encoding="utf-8",
            )

            with mock.patch.object(ado, "REPO_ROOT", root):
                discovered = ado.discover_all_items(store)
                by_key = {item.key: item for item in discovered}

                s1 = by_key["1.1"]
                self.assertEqual(s1.record_path, leaf1)
                self.assertIn("Implements EARS workflow.", s1.story_statement)
                self.assertIn("INV-1", s1.context)
                self.assertIn("E01-REQ-01", s1.acceptance_criteria)
                self.assertIn("### Verification", s1.acceptance_criteria)

                s2 = by_key["1.2"]
                self.assertEqual(s2.record_path, leaf2)
                self.assertEqual(ado.resolve_work_item_type(s2), "Bug")

                # When *-plan.md exists, plan takes precedence over leaf
                s3 = by_key["1.3"]
                self.assertEqual(s3.record_path, plan3)
                self.assertIn("Plan wins over leaf.", s3.story_statement)
                self.assertNotIn("<intent-contract>", s3.story_statement)
                self.assertIn("Plan AC.", s3.acceptance_criteria)

                # Explicit --file on epic leaf without plan loads with full epic metadata
                f1 = ado.collect_file_items([str(leaf1)], store)
                self.assertEqual(len(f1), 1)
                self.assertEqual(f1[0].key, "1.1")
                self.assertEqual(f1[0].record_path, leaf1.resolve())

                # Explicit --file on epic leaf WITH paired plan uses plan as primary and deduplicates
                f3 = ado.collect_file_items([str(leaf3), str(plan3)], store)
                self.assertEqual(len(f3), 1)
                self.assertEqual(f3[0].key, "1.3")
                self.assertEqual(f3[0].record_path, plan3.resolve())

    def test_markdown_to_html_table_edge_cases_and_v720_fallbacks(self) -> None:
        # 1. Table closing a preceding list directly (no blank line) and indented table under a list item
        list_then_table = (
            "- Item one\n"
            "| A | B |\n"
            "| - | -- |\n"
            "| 1 | 2 |\n"
            "Verify: done\n"
        )
        html_lt = ado.markdown_to_html(list_then_table)
        self.assertEqual(
            html_lt,
            "<ul><li>Item one</li></ul>"
            "<table><thead><tr><th>A</th><th>B</th></tr></thead>"
            "<tbody><tr><td>1</td><td>2</td></tr></tbody></table>"
            "<p>Verify: done</p>",
        )

        indented_table = (
            "- Parent bullet\n"
            "  | K | V |\n"
            "  | :- | -: |\n"
            "  | x | y |\n"
            "## Next Heading\n"
        )
        html_ind = ado.markdown_to_html(indented_table)
        self.assertIn("<ul><li>Parent bullet</li></ul><table><thead><tr><th>K</th><th>V</th></tr></thead>", html_ind)
        self.assertIn("<h4>Next Heading</h4>", html_ind)

        # GFM 4.10 splits cells on unescaped pipes before inline code parsing (including escaped/unescaped backticks)
        escaped_ticks_table = "| \\` | \\` |\n| --- | --- |\n| \\`left | right\\` |\n"
        html_esc = ado.markdown_to_html(escaped_ticks_table)
        self.assertEqual(
            html_esc,
            "<table><thead><tr><th>\\`</th><th>\\`</th></tr></thead>"
            "<tbody><tr><td>\\`left</td><td>right\\`</td></tr></tbody></table>",
        )
        split_before_code_table = "| `left | right` |\n| --- | --- |\n| a | b |\n"
        html_sbc = ado.markdown_to_html(split_before_code_table)
        self.assertEqual(
            html_sbc,
            "<table><thead><tr><th>`left</th><th>right`</th></tr></thead>"
            "<tbody><tr><td>a</td><td>b</td></tr></tbody></table>",
        )

        # 2. Pipe-containing bullet terminates table cleanly
        bullet_term = "| A | B |\n| - | - |\n| 1 | 2 |\n- bullet | with pipe\n"
        html_bt = ado.markdown_to_html(bullet_term)
        self.assertIn("</tbody></table><ul><li>bullet | with pipe</li></ul>", html_bt)

        # 3. _split_table_row: GFM 4.10 pipe escaping inside code spans, unmatched backticks, even/odd backslashes
        self.assertEqual(
            ado._split_table_row("| ``a \\| b`` | `c \\| d` | unmatched ` tick | next |"),
            ["``a | b``", "`c | d`", "unmatched ` tick", "next"],
        )
        self.assertEqual(ado._split_table_row(r"| path\\ | next |"), [r"path\\", "next"])
        self.assertEqual(ado._split_table_row(r"| path\\| next |"), [r"path\\", "next"])
        self.assertEqual(ado._split_table_row(r"| path\\\| stayed | next |"), [r"path\\| stayed", "next"])

        # 4. Verification-only doc, empty **Acceptance Criteria:** fallthrough, <intent-contract> stripping, supplement Description
        ver_only_md = "---\ntitle: Verify only\n---\n## Description\nDesc.\n\n## Verification\nVerify: works.\n"
        self.assertEqual(ado._acceptance_criteria(ver_only_md), "Verify: works.")

        empty_ac_fallthrough = (
            "## Tasks & Acceptance\n"
            "**Execution:**\n- [ ] Step\n\n"
            "**Acceptance Criteria:**\n\n"
            "## Requirements\n"
            "- REQ-01: WHEN called, returns 200.\n"
        )
        self.assertIn("REQ-01", ado._acceptance_criteria(empty_ac_fallthrough))

        intent_contract_md = (
            "<intent-contract reason=\"frozen\">\n"
            "## Intent\nCore intent.\n"
            "</intent-contract>\n"
        )
        self.assertEqual(ado._section(intent_contract_md, r"Intent"), "Core intent.")

        base_story = ado._story_from_text("## Intent\nBase.\n", 1, "1", "plan.md", "Base")
        ado._append_supplement(
            base_story,
            "---\ntitle: Follow-up\n---\n## Description\nSupplement description.\n",
            "supp.md",
            "supp.md",
        )
        self.assertIn("Supplement description.", base_story.context)

    def test_v720_main_discover_and_dry_run_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = root / "_bmad-output"
            store.mkdir(parents=True)
            (store / "plan-root-v720.md").write_text(
                "---\ntitle: Root V720 Plan\ntype: feature\nstatus: ready-for-dev\n---\n"
                "<intent-contract>\n## Intent\nShip v7.2.0 root plan.\n</intent-contract>\n"
                "## Requirements\n- **REQ-01:** WHEN run, tool shall succeed.\n"
                "## Verification\n| ID | Expected |\n| - | - |\n| REQ-01 | OK |\n",
                encoding="utf-8",
            )
            (store / "forge-root-idea").mkdir()
            (store / "forge-root-idea" / "forge-root-idea.md").write_text(
                "---\ntitle: Root Forged Idea\n---\n## Decisions\nValidate fast.\n",
                encoding="utf-8",
            )

            buf_disc = io.StringIO()
            with mock.patch.object(ado, "REPO_ROOT", root), redirect_stdout(buf_disc):
                rc_disc = ado.main(
                    ["--project-root", str(root), "--store", str(store), "--discover", "--json"]
                )
            self.assertEqual(rc_disc, 0)
            disc_data = json.loads(buf_disc.getvalue())
            self.assertEqual(disc_data["total"], 2)
            discovered_keys = {
                item["key"]
                for group_items in disc_data["groups"].values()
                for item in group_items
            }
            self.assertEqual(discovered_keys, {"root-v720", "forge-root-idea"})

            fake_client = FakeAdoClient(project="DemoProj", parents={4001: []})
            buf_dry = io.StringIO()
            with (
                mock.patch.object(ado, "REPO_ROOT", root),
                mock.patch.object(ado, "resolve_auth", return_value=("Bearer tok", "Entra")),
                mock.patch.object(ado, "AdoClient", return_value=fake_client),
                mock.patch.object(ado, "detect_ado_from_git", return_value=(None, None)),
                redirect_stdout(buf_dry),
            ):
                rc_dry = ado.main(
                    [
                        "--project-root",
                        str(root),
                        "--store",
                        str(store),
                        "--org-url",
                        "https://dev.azure.com/Org",
                        "--project",
                        "DemoProj",
                        "--parent-id",
                        "4001",
                        "--dry-run",
                    ]
                )
            self.assertEqual(rc_dry, 0, msg=buf_dry.getvalue())
            self.assertIn("[dry-run] CREATE", buf_dry.getvalue())
            self.assertIn("Root V720 Plan", buf_dry.getvalue())
            self.assertIn("Root Forged Idea", buf_dry.getvalue())


class ResultFileTests(unittest.TestCase):
    """v7.3.0 builds record work in `*-result.md`; it is the receipt of a ticket, not a second item."""

    PROOF = "## Verification & AC Proof\n\n| ID | Observed Result |\n| - | - |\n| REQ-01 | 4/4 |\n"

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.store = self.root / "_bmad-output"
        self.initiative = self.store / "initiative-a"
        self.epic = self.initiative / "tickets" / "epic-one" / "tickets"
        self.backlog = self.store / "backlog"
        self.epic.mkdir(parents=True)
        self.backlog.mkdir()
        (self.initiative / "tickets" / "tickets.toml").write_text(
            '[[epic]]\nid = 1\nslug = "epic-one"\n', encoding="utf-8"
        )
        patcher = mock.patch.object(ado, "REPO_ROOT", self.root)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _write(self, path: Path, frontmatter: str, body: str = "") -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"---\n{frontmatter}\n---\n{body}", encoding="utf-8")
        return path

    def _entry(self, **keys: str) -> None:
        lines = "".join(f'{key} = "{value}"\n' for key, value in keys.items())
        (self.epic / "tickets.toml").write_text(f"[[entry]]\nid = 1\n{lines}", encoding="utf-8")

    def _discover(self) -> list:
        return ado.discover_all_items(self.store)

    def _only(self) -> object:
        items = self._discover()
        self.assertEqual(len(items), 1, msg=[item.source for item in items])
        return items[0]

    def _assert_file_selects(self, story, *paths: Path) -> None:
        """`--file` with any of the paired files, or all of them, gives the item discovery gives."""
        args = _make_args()
        expected = (story.key, story.source, story.record_path, ado.build_desired(story, args))
        for selection in [[path] for path in paths] + [list(paths), list(reversed(paths))]:
            items = ado.collect_file_items([str(path) for path in selection], self.store)
            names = [path.name for path in selection]
            self.assertEqual(len(items), 1, msg=names)
            got = items[0]
            self.assertEqual((got.key, got.source, got.record_path, ado.build_desired(got, args)), expected, msg=names)

    def test_epic_story_takes_state_from_result_and_content_from_leaf(self) -> None:
        self._entry(title="Build API")
        leaf = self._write(
            self.epic / "story-build-api.md",
            "id: 1\ntype: story\ntitle: Build API\nstatus: draft",
            "## Description\n\nServe the API.\n\n## Requirements\n\n- REQ-01: shall answer.\n",
        )
        result = self._write(
            self.epic / "story-build-api-result.md",
            "title: Short\nticket: 1\nstatus: built",
            "## Intent\n\nResult prose.\n\n" + self.PROOF,
        )
        story = self._only()
        self.assertEqual(ado.map_state(story.status), "Resolved")
        self.assertEqual(story.title, "Build API")
        self.assertIn("Serve the API.", story.story_statement)
        self.assertIn("REQ-01", story.acceptance_criteria)
        self.assertNotIn("4/4", story.acceptance_criteria)
        self.assertEqual(story.record_path, leaf)
        self.assertTrue(story.source.endswith("story-build-api.md"))
        self._assert_file_selects(story, leaf, result)

        # A result without a status leaves the leaf's own.
        self._write(result, "title: Short\nticket: 1", self.PROOF)
        self.assertEqual(self._only().status, "draft")

    def test_bare_entry_takes_state_from_result_and_content_from_entry(self) -> None:
        self._entry(title="Bare entry", description="Entry description.", verify="Run it.")
        result = self._write(
            self.epic / "story-bare-entry-result.md", "title: Short\nticket: 1\nstatus: built", self.PROOF
        )
        story = self._only()
        self.assertEqual(ado.map_state(story.status), "Resolved")
        self.assertEqual(story.title, "Bare entry")
        self.assertEqual(story.story_statement, "Entry description.")
        self.assertEqual(story.acceptance_criteria, "Verify: Run it.")
        self.assertEqual(story.record_path, result)
        self.assertTrue(story.source.endswith("tickets/tickets.toml"))
        self._assert_file_selects(story, result)

        # A result that holds its own Intent or Requirements supplies them.
        self._write(
            result,
            "title: Short\nticket: 1\nstatus: ready-for-dev",
            "## Intent & Invariants\n\nOwn intent.\n\n## Requirements\n\n- REQ-09: own rule.\n\n" + self.PROOF,
        )
        story = self._only()
        self.assertIn("Own intent.", story.story_statement)
        self.assertIn("REQ-09", story.acceptance_criteria)
        self.assertNotIn("4/4", story.acceptance_criteria)
        self._assert_file_selects(story, result)

    def test_backlog_pair_is_one_item(self) -> None:
        base = self._write(
            self.backlog / "bug-x.md",
            "title: Crash\ntype: bug\nstatus: draft",
            "## Description\n\nIt crashes.\n\n## Acceptance Criteria\n\n- BUG-01: no crash.\n",
        )
        result = self._write(self.backlog / "bug-x-result.md", "ticket: bug-x\nstatus: built", self.PROOF)
        story = self._only()
        self.assertEqual((story.key, story.group, story.record_path), ("bug-x", "backlog-bugs", base))
        self.assertEqual(ado.map_state(story.status), "Resolved")
        self.assertIn("It crashes.", story.story_statement)
        self.assertIn("BUG-01", story.acceptance_criteria)
        self.assertNotIn("4/4", story.acceptance_criteria)
        self._assert_file_selects(story, base, result)

        # With a legacy plan too, the plan stays primary and the result sets the state.
        plan = self._write(self.backlog / "bug-x-plan.md", "title: Crash\nstatus: in-progress", "## Intent\nFix.\n")
        story = self._only()
        self.assertEqual((story.record_path, story.status), (plan, "built"))
        self._assert_file_selects(story, base, plan, result)

    def test_ticket_whose_own_name_ends_in_result_is_its_own_item(self) -> None:
        self._write(self.backlog / "story-show.md", "title: Show\ntype: story")
        self._write(self.backlog / "story-show-result.md", "title: Show result\ntype: story\nstatus: built")
        by_key = {item.key: item for item in self._discover()}
        self.assertEqual(sorted(by_key), ["story-show", "story-show-result"])
        self.assertEqual(by_key["story-show"].status, "")
        items = ado.collect_file_items([str(self.backlog / "story-show-result.md")], self.store)
        self.assertEqual([item.key for item in items], ["story-show-result"])

        # The same holds for an epic leaf.
        (self.epic / "tickets.toml").write_text('[[entry]]\nid = 1\ntitle = "Show result"\n', encoding="utf-8")
        leaf = self._write(self.epic / "story-show-result.md", "id: 1\ntype: story\ntitle: Show result")
        epic_story = ado.collect_stories(self.store, 1)[0]
        self.assertEqual(epic_story.record_path, leaf)

    def test_synced_ticket_gaining_a_result_updates_the_same_item(self) -> None:
        self._entry(title="Build API")
        leaf = self._write(
            self.epic / "story-build-api.md", "id: 1\ntype: story\ntitle: Build API", "## Description\n\nServe.\n"
        )
        client = FakeAdoClient()
        args = _make_args(parent_id=4000)
        with redirect_stdout(io.StringIO()):
            ado.sync(client, self._discover(), args, [4000])
        work_item_id = self._only().ado_work_item_id
        self.assertIsNotNone(work_item_id)

        result = self._write(self.epic / "story-build-api-result.md", "ticket: 1\nstatus: built", self.PROOF)
        story = self._only()
        self.assertEqual((story.ado_work_item_id, story.record_path), (work_item_id, leaf))
        client.calls.clear()
        with redirect_stdout(io.StringIO()):
            ado.sync(client, [story], args, [4000])
        self.assertEqual([(kind, payload[0]) for kind, payload in client.calls], [("update", work_item_id)])
        self.assertEqual(client.items[work_item_id]["fields"]["System.State"], "Resolved")
        self.assertIn(f"ado_work_item_id: {work_item_id}", leaf.read_text(encoding="utf-8"))
        self.assertNotIn("ado_", result.read_text(encoding="utf-8"))

    def test_ids_only_on_the_result_are_written_back_to_the_ticket(self) -> None:
        base = self._write(self.backlog / "bug-x.md", "title: Crash\ntype: bug", "## Description\n\nIt crashes.\n")
        self._write(
            self.backlog / "bug-x-result.md", "ticket: bug-x\nstatus: built\nado_work_item_id: 91", self.PROOF
        )
        story = self._only()
        self.assertEqual((story.ado_work_item_id, story.record_path), (91, base))
        self.assertTrue(story.ado_metadata_from_secondary)

        # Ids on the ticket win over ids on the result.
        self._write(base, "title: Crash\ntype: bug\nado_work_item_id: 7")
        self.assertEqual(self._only().ado_work_item_id, 7)

    def test_standalone_spec_with_and_without_result_is_one_item(self) -> None:
        for directory in (self.store, self.initiative):
            with self.subTest(directory=directory.name):
                spec = self._write(
                    directory / "spec-x.md",
                    "title: Spec X",
                    "## Intent & Invariants\n\nDo X.\n\n## Requirements\n\n- REQ-01: do it.\n",
                )
                self._write(directory / "forge-x" / "forge-x.md", "title: Forged X")
                story = self._only()
                self.assertEqual((story.key, story.group, story.record_path), ("x", "standalone", spec))
                self._assert_file_selects(story, spec)

                result = self._write(directory / "spec-x-result.md", 'ticket: ""\nstatus: built', self.PROOF)
                story = self._only()
                self.assertEqual((story.key, story.record_path, story.status), ("x", spec, "built"))
                self.assertIn("Do X.", story.story_statement)
                self.assertNotIn("4/4", story.acceptance_criteria)
                self._assert_file_selects(story, spec, result)
                for path in (spec, result, directory / "forge-x" / "forge-x.md"):
                    path.unlink()

    def test_bare_bug_entry_is_created_as_a_bug(self) -> None:
        self._entry(title="Crash", type="bug", description="It crashes.")
        for with_result in (False, True):
            with self.subTest(with_result=with_result):
                if with_result:
                    self._write(self.epic / "bug-crash-result.md", "ticket: 1\nstatus: built", self.PROOF)
                client = FakeAdoClient()
                with redirect_stdout(io.StringIO()):
                    ado.sync(client, self._discover(), _make_args(parent_id=4000, no_write_metadata=True), [4000])
                work_item_type, operations = client.calls[0][1]
                paths = [op["path"] for op in operations]
                self.assertEqual(work_item_type, "Bug")
                self.assertIn(f"/fields/{ado.FIELD_REPRO_STEPS}", paths)
                self.assertNotIn(f"/fields/{ado.FIELD_DESCRIPTION}", paths)

    def test_bare_bug_synced_as_user_story_keeps_its_description_field(self) -> None:
        self._entry(title="Crash", type="bug", description="It crashes.")
        self._write(self.epic / "bug-crash-result.md", "ticket: 1\nstatus: built", self.PROOF)
        client = FakeAdoClient()
        client.add_existing_child(
            4000, 6001, {"System.Title": "Story 1.1 \u2014 Crash", "System.Tags": "bmad; story-1.1; bmad-sync-old"}
        )
        with redirect_stdout(io.StringIO()):
            ado.sync(client, self._discover(), _make_args(parent_id=4000), [4000])
        self.assertEqual([(kind, payload[0]) for kind, payload in client.calls], [("update", 6001)])
        paths = [op["path"] for op in client.calls[0][1][1]]
        self.assertIn(f"/fields/{ado.FIELD_DESCRIPTION}", paths)
        self.assertNotIn(f"/fields/{ado.FIELD_REPRO_STEPS}", paths)

    def test_plan_and_spec_of_one_slug_are_one_item(self) -> None:
        plan = self._write(self.initiative / "plan-x.md", "title: Plan X\nstatus: in-progress", "## Intent\nPlan.\n")
        args = _make_args()
        alone = self._only()
        spec = self._write(
            self.initiative / "spec-x.md",
            "title: Spec X\nado_work_item_id: 55",
            "## Intent & Invariants\n\nSpec.\n\n## Requirements\n\n- REQ-01: do it.\n",
        )
        story = self._only()
        self.assertEqual((story.key, story.record_path, story.ado_work_item_id), ("x", plan, 55))
        self.assertEqual(ado.build_desired(story, args), ado.build_desired(alone, args))
        self._assert_file_selects(story, plan, spec)

        spec_result = self._write(self.initiative / "spec-x-result.md", "status: built", self.PROOF)
        story = self._only()
        self.assertEqual((story.record_path, story.status), (plan, "built"))
        self._assert_file_selects(story, plan, spec, spec_result)

        plan_result = self._write(self.initiative / "plan-x-result.md", "status: done", self.PROOF)
        story = self._only()
        self.assertEqual((story.record_path, story.status), (plan, "done"))
        self._assert_file_selects(story, plan, spec, plan_result, spec_result)

    def test_spec_synced_under_its_old_tag_is_reused(self) -> None:
        self._write(self.initiative / "spec-x.md", "title: Spec X", "## Intent\n\nDo X.\n")
        for paired, points_only in ((False, False), (False, True), (True, False), (True, True)):
            with self.subTest(paired=paired, points_only=points_only):
                if paired:
                    self._write(self.initiative / "plan-x.md", "title: Plan X", "## Intent\n\nPlan.\n")
                client = FakeAdoClient()
                client.add_existing_child(
                    4000, 6001, {"System.Title": "Spec X", "System.Tags": "bmad; standalone; bmad-item-spec-x"}
                )
                story = self._only()
                story.points = 3
                args = _make_args(parent_id=4000, points_only=points_only, no_write_metadata=True)
                with redirect_stdout(io.StringIO()):
                    ado.sync(client, [story], args, [4000])
                self.assertEqual([(kind, payload[0]) for kind, payload in client.calls], [("update", 6001)])

    def test_backlog_plan_result_belongs_to_the_plan_item(self) -> None:
        plan = self._write(self.backlog / "bug-x-plan.md", "title: Crash\nstatus: in-progress", "## Intent\nFix.\n")
        result = self._write(self.backlog / "bug-x-plan-result.md", "status: built", self.PROOF)
        story = self._only()
        self.assertEqual((story.key, story.record_path, story.status), ("bug-x", plan, "built"))
        self._assert_file_selects(story, plan, result)

    def test_backlog_names_that_differ_in_case_are_one_item(self) -> None:
        base = self._write(self.backlog / "bug-X.md", "title: Crash\ntype: bug", "## Description\n\nIt crashes.\n")
        result = self._write(self.backlog / "bug-x-result.md", "status: built", self.PROOF)
        story = self._only()
        self.assertEqual((story.record_path, story.status), (base, "built"))
        self._assert_file_selects(story, base, result)

    def test_failed_state_change_after_create_is_retried(self) -> None:
        self._write(self.initiative / "plan-y.md", "title: Y\nstatus: built", "## Intent\nDo Y.\n")
        client = FakeAdoClient()
        args = _make_args(parent_id=4000)
        with mock.patch.object(client, "update_work_item", side_effect=ado.AdoError("state rejected")):
            with self.assertRaises(ado.AdoError), redirect_stdout(io.StringIO()):
                ado.sync(client, self._discover(), args, [4000])
        self.assertEqual(client.items[5000]["fields"]["System.State"], "New")

        with redirect_stdout(io.StringIO()):
            ado.sync(client, self._discover(), args, [4000])
        self.assertEqual(client.items[5000]["fields"]["System.State"], "Resolved")
        out = io.StringIO()
        with redirect_stdout(out):
            ado.sync(client, self._discover(), args, [4000])
        self.assertIn("unchanged #5000", out.getvalue())

    def test_non_markdown_backlog_file_is_a_clear_error(self) -> None:
        notes = self.backlog / "notes.txt"
        notes.write_text("x", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "No Markdown record"):
            ado.collect_file_items([str(notes)], self.store)

    def test_legacy_plan_only_items_and_digests_are_unchanged(self) -> None:
        self._entry(title="Planned")
        self._write(self.epic / "story-planned.md", "id: 1\ntype: story\ntitle: Planned", "## Description\n\nLeaf.\n")
        self._write(
            self.epic / "story-planned-plan.md",
            "title: Planned\nticket: 1\nstatus: built",
            "## Intent\nFrom plan.\n\n## Tasks & Acceptance\n**Acceptance Criteria:**\n- Plan AC.\n\n"
            "## Verification\n- cmd\n",
        )
        self._write(
            self.backlog / "bug-mem.md",
            "title: Memory leak\ntype: bug\nado_work_item_id: 7",
            "## Description\n\nLeaks.\n",
        )
        self._write(self.backlog / "bug-mem-plan.md", "title: Memory leak\nstatus: in-progress", "## Intent\nFix it.\n")
        self._write(self.initiative / "plan-login.md", "title: Login\nstatus: done", "## Intent\nLog in.\n")

        args = _make_args()
        got = [(s.key, s.record_path.name, ado.build_desired(s, args)["hash"]) for s in self._discover()]
        # Digests produced by the sync script before it learned about result files.
        self.assertEqual(
            got,
            [
                ("1.1", "story-planned-plan.md", "3c868a38ec63"),
                ("login", "plan-login.md", "d0c0e348ab52"),
                ("bug-mem", "bug-mem-plan.md", "3385ecd6d0b3"),
            ],
        )


if __name__ == "__main__":
    unittest.main()
