from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import tomllib
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

TEMPLATE_ROOT = Path(__file__).resolve().parents[2]
INSTALL_SCRIPT = TEMPLATE_ROOT / "installer" / "install.py"
MAINTAIN_SCRIPT = TEMPLATE_ROOT / "installer" / "maintain.py"
BOOTSTRAP_CMD = TEMPLATE_ROOT / "bootstrap" / "bmad-sync.cmd"
ADO_SYNC_SCRIPT = TEMPLATE_ROOT / "custom-skills" / "azure-devops-sync" / "scripts" / "sync_stories_to_ado.py"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


install_mod = _load_module("bmad_template_install", INSTALL_SCRIPT)
maintain_mod = _load_module("bmad_template_maintain", MAINTAIN_SCRIPT)


def run_git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )


def init_git_repo(path: Path) -> None:
    run_git(path, "init", "-b", "main")
    run_git(path, "config", "user.email", "test@example.com")
    run_git(path, "config", "user.name", "Test User")


def run_installer(
    *args: str,
    cwd: Path | None = None,
    template_root: Path | None = None,
    stdin: int | None = subprocess.DEVNULL,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    tpl = template_root or TEMPLATE_ROOT
    return subprocess.run(
        [sys.executable, str(INSTALL_SCRIPT), "--template-root", str(tpl), *args],
        cwd=str(cwd) if cwd else None,
        stdin=stdin,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


def _copy_minimal_template(dst: Path, *, include_extra_skill: bool = True) -> None:
    """Create a fast mutable copy of the template for pruning, update-all, and maintain.py tests."""
    dst.mkdir(parents=True, exist_ok=True)
    shutil.copy2(TEMPLATE_ROOT / "manifest.toml", dst / "manifest.toml")
    shutil.copy2(TEMPLATE_ROOT / "LICENSE", dst / "LICENSE")
    shutil.copytree(TEMPLATE_ROOT / "bootstrap", dst / "bootstrap")
    shutil.copytree(TEMPLATE_ROOT / "customization", dst / "customization")
    (dst / "upstream").mkdir(parents=True, exist_ok=True)
    shutil.copy2(TEMPLATE_ROOT / "upstream" / "LICENSE", dst / "upstream" / "LICENSE")
    for core_skill in ("bmad", "bmod-core-tools"):
        shutil.copytree(
            TEMPLATE_ROOT / "upstream" / "skills" / core_skill,
            dst / "upstream" / "skills" / core_skill,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )
    if include_extra_skill:
        shutil.copytree(
            TEMPLATE_ROOT / "custom-skills" / "bmad-goal",
            dst / "custom-skills" / "bmad-goal",
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )
    # Keep only customization TOMLs matching the skills present in this minimal copy
    present_skills = {"bmad", "bmod-core-tools"} | ({"bmad-goal"} if include_extra_skill else set())
    for f in (dst / "customization" / "custom").glob("*.toml"):
        if f.stem not in present_skills:
            f.unlink()


RETIRED_V730_SKILLS = ("bmad-ingest", "bmad-qa-generate-e2e-tests")


def _render_skill(proj: Path, skill_name: str, *assignments: str) -> str:
    """The workflow `skill_name` prints in `proj`, as the agent running it reads it."""
    uv_bin = shutil.which("uv")
    assert uv_bin, "uv is required to run PEP 723 BMad scripts"
    cmd = [
        uv_bin,
        "run",
        "--no-project",
        "--python",
        "3.12",
        "--with",
        "jinja2>=3.1",
        "python",
        str(proj / "_bmad" / "scripts" / "render_skill.py"),
        "--project-root",
        str(proj),
        "--skill",
        str(proj / ".agents" / "skills" / skill_name),
    ]
    for assignment in assignments:
        cmd += ["--set", assignment]

    def run(argv: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", check=False)

    proc = run([cmd[0], cmd[1], "--offline", *cmd[2:]])
    if proc.returncode != 0:
        proc = run(cmd)
    assert proc.returncode == 0, f"{skill_name}: {proc.stdout}{proc.stderr}"
    return proc.stdout


def _inherited_facts(skill_name: str, table: str) -> list[str]:
    data = tomllib.loads((TEMPLATE_ROOT / "customization" / "custom" / f"{skill_name}.toml").read_text(encoding="utf-8"))
    return data[table]["persistent_facts"]


class InstallerTests(unittest.TestCase):
    def assert_facts_rendered(self, rendered: str, facts: list[str]) -> None:
        for fact in facts:
            self.assertIn(f"- {fact}", rendered)

    def assert_team_rules_rendered(self, proj: Path) -> None:
        policies = ["file:_bmad/custom/policies/subagent-models.md", "file:_bmad/custom/policies/no-deferred-work.md"]

        # Amelia carries every team rule whether or not a human is in the chat.
        dev_facts = _inherited_facts("bmad-agent-dev", "agent")
        dev_rules = policies + [
            "No approval stop:",
            "Result record:",
            "Frozen 'Never' boundary:",
            "Managed AGENTS.md block:",
        ]
        self.assertEqual(len(dev_facts), len(dev_rules))
        for fact, rule in zip(dev_facts, dev_rules, strict=True):
            self.assertTrue(fact.startswith(rule), msg=fact)
        for assignments in ((), ("workflow.interactive=false",)):
            self.assert_facts_rendered(_render_skill(proj, "bmad-agent-dev", *assignments), dev_facts)

        review_facts = _inherited_facts("bmad-code-review", "workflow")
        rendered = _render_skill(proj, "bmad-code-review")
        self.assert_facts_rendered(rendered, review_facts)
        for phrase in (
            *policies,
            "without showing the patch menu",
            "mark <the folder of {plan_file}> <ticket> done",
            "dated block under `## Code Review`",
            "Frozen 'Never' boundary:",
        ):
            self.assertIn(phrase, rendered)
        override = (TEMPLATE_ROOT / "customization" / "custom" / "bmad-code-review.toml").read_text(encoding="utf-8")
        self.assertNotRegex(override, r"step[ -]0\d|lenses_ran|review_loop_iteration")

        # An explicit Build keeps the facts it had under v7.2.1.
        build_rules = {
            "bmad-build": policies
            + ["Checkpoint 1 (step 02):", "Plan record:", "Frozen 'Never' boundary:", "Managed AGENTS.md block:"],
            "bmad-build-auto": policies + ["Plan record:", "Frozen 'Never' boundary:", "Managed AGENTS.md block:"],
        }
        for skill_name, rules in build_rules.items():
            facts = _inherited_facts(skill_name, "workflow")
            self.assertEqual(len(facts), len(rules), msg=skill_name)
            for fact, rule in zip(facts, rules, strict=True):
                self.assertTrue(fact.startswith(rule), msg=fact)
            self.assert_facts_rendered(_render_skill(proj, skill_name), facts)

        # bmad-goal builds through Amelia: she accepts every level it can pass, with commits off.
        goal = proj / ".agents" / "skills" / "bmad-goal"
        required = tomllib.loads((goal / "bmod.toml").read_text(encoding="utf-8"))["bmod"]["required_skills"]
        self.assertEqual({r["skill"]: r["version"] for r in required}.get("bmad-agent-dev"), "7.3.0")
        for doc in ("SKILL.md", "bmod.toml", "customize.toml", "help/help.md"):
            self.assertNotIn("bmad-build", (goal / doc).read_text(encoding="utf-8"), msg=doc)
        self.assertIn("--set workflow.commit=none", (goal / "SKILL.md").read_text(encoding="utf-8"))
        for level in ("none", "low", "medium", "high"):
            _render_skill(proj, "bmad-agent-dev", "workflow.commit=none", f"workflow.review={level}")

        rendered = _render_skill(proj, "bmad-agent-po")
        self.assert_facts_rendered(rendered, _inherited_facts("bmad-agent-po", "agent"))
        self.assertIn("`*-result.md`, `*-plan.md`", rendered)
        self.assertIn("A ticket is started once it has a result or plan file", rendered)
        checks = list((proj / "_bmad" / "render" / "bmad-agent-po").rglob("validate-checks.md"))
        self.assertTrue(checks)
        closure = checks[0].read_text(encoding="utf-8")
        self.assertIn("named in the epic's result files and plans", closure)
        self.assertIn("`## Code Review` block in its result or plan file", closure)

    def test_maintain_check_passes(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(MAINTAIN_SCRIPT), "check"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
        self.assertIn("PASSED", proc.stdout)
        root_license = (TEMPLATE_ROOT / "LICENSE").read_text(encoding="utf-8")
        self.assertIn("MIT License", root_license)
        self.assertIn("Copyright (c) 2026 Patrick Nadeau", root_license)
        upstream_license = (TEMPLATE_ROOT / "upstream" / "LICENSE").read_text(encoding="utf-8")
        self.assertIn("MIT License", upstream_license)
        self.assertIn("BMad Code, LLC", upstream_license)
        self.assertIn("TRADEMARK NOTICE:", upstream_license)
        self.assertFalse((TEMPLATE_ROOT / "upstream" / "skills" / "bmad-founder-agent-advisor").exists())
        self.assertFalse((TEMPLATE_ROOT / "upstream" / "skills" / "bmod-founder").exists())
        upstream_skill_dirs = [p for p in (TEMPLATE_ROOT / "upstream" / "skills").iterdir() if p.is_dir()]
        self.assertEqual(len(upstream_skill_dirs), 29)
        for mod_rel in (
            "bmod-core-tools/bmod.toml",
            "bmod-method/bmod.toml",
            "bmod-toolsmith/bmod.toml",
            "bmad-creative-agent-director/bmod.toml",
        ):
            mod_cfg = tomllib.loads((TEMPLATE_ROOT / "upstream" / "skills" / mod_rel).read_text(encoding="utf-8"))
            self.assertEqual(mod_cfg["bmod"]["version"], "7.3.0", msg=mod_rel)

    def test_maintain_check_catches_errors(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bmad-test-maintain-") as tmp:
            tpl = Path(tmp) / "tpl"
            _copy_minimal_template(tpl)
            # Clean minimal template passes
            buf = io.StringIO()
            with redirect_stdout(buf), redirect_stderr(buf):
                self.assertEqual(maintain_mod.cmd_check(tpl), 0, msg=buf.getvalue())

            # 1. Version pin drift
            cmd_path = tpl / "bootstrap" / "bmad-sync.cmd"
            orig_cmd = cmd_path.read_text(encoding="utf-8")
            cmd_path.write_text(orig_cmd.replace('BMAD_UV_VERSION=0.12.7"', 'BMAD_UV_VERSION=9.9.9"'), encoding="utf-8")
            err = io.StringIO()
            with redirect_stderr(err):
                self.assertEqual(maintain_mod.cmd_check(tpl), 1)
            self.assertIn("BMAD_UV_VERSION", err.getvalue())
            cmd_path.write_text(orig_cmd, encoding="utf-8")

            # 1b. Retired bootstrap/bmad-setup.cmd is rejected
            retired_cmd = tpl / "bootstrap" / "bmad-setup.cmd"
            retired_cmd.write_text("@echo off\r\n", encoding="utf-8")
            err = io.StringIO()
            with redirect_stderr(err):
                self.assertEqual(maintain_mod.cmd_check(tpl), 1)
            self.assertIn("bmad-setup.cmd", err.getvalue())
            retired_cmd.unlink()

            # 1c. Banned Git-reserved variable and unsupported PortableGit -gm2 switch in bootstrap/bmad-sync.cmd, and stale bmad-setup.cmd in agents-rules.md
            cmd_path.write_text(orig_cmd + '\r\nset "GIT_DIR=C:\\bad"\r\n', encoding="utf-8")
            err = io.StringIO()
            with redirect_stderr(err):
                self.assertEqual(maintain_mod.cmd_check(tpl), 1)
            self.assertIn("GIT_DIR", err.getvalue())
            cmd_path.write_text(orig_cmd, encoding="utf-8")

            for bad_variant in (
                orig_cmd.replace('"-o%PORTABLE_GIT_DIR%"', '-gm2 -o"%PORTABLE_GIT_DIR%"'),
                orig_cmd.replace('"-o%PORTABLE_GIT_DIR%"', '"-gm2" "-o%PORTABLE_GIT_DIR%"'),
                orig_cmd.replace('"%PORTABLE_GIT_SFX%" -y "-o%PORTABLE_GIT_DIR%"', '"%PORTABLE_GIT_SFX%" -y ^\n  -gm2 "-o%PORTABLE_GIT_DIR%"'),
                orig_cmd.replace('"-o%PORTABLE_GIT_DIR%"', '-gm0 "-o%PORTABLE_GIT_DIR%"'),
                orig_cmd.replace('"-o%PORTABLE_GIT_DIR%"', '-InstallPath="%PORTABLE_GIT_DIR%"'),
                orig_cmd.replace('"%PORTABLE_GIT_SFX%" -y "-o%PORTABLE_GIT_DIR%"', 'set "SFX_FLAGS=-y -gm2"\n"%PORTABLE_GIT_SFX%" %SFX_FLAGS% "-o%PORTABLE_GIT_DIR%"'),
            ):
                cmd_path.write_text(bad_variant, encoding="utf-8")
                err = io.StringIO()
                with redirect_stderr(err):
                    self.assertEqual(maintain_mod.cmd_check(tpl), 1, msg=bad_variant)
                self.assertIn("7zS.sfx", err.getvalue())
            # Comment lines (@rem / rem / ::) and diagnostic echo text mentioning PORTABLE_GIT_SFX + -gm2 must not trigger false failures
            cmd_path.write_text(
                orig_cmd
                + "\n@rem Never pass -gm2 to PORTABLE_GIT_SFX\n"
                + "rem PORTABLE_GIT_SFX -gm2\n"
                + ":: PORTABLE_GIT_SFX -gm2\n"
                + "echo Do not pass %PORTABLE_GIT_SFX% the -gm2 switch\n",
                encoding="utf-8",
            )
            ok_buf = io.StringIO()
            with redirect_stdout(ok_buf), redirect_stderr(ok_buf):
                self.assertEqual(maintain_mod.cmd_check(tpl), 0, msg=ok_buf.getvalue())
            cmd_path.write_text(orig_cmd, encoding="utf-8")

            rules_path = tpl / "customization" / "agents-rules.md"
            orig_rules = rules_path.read_text(encoding="utf-8")
            rules_path.write_text(orig_rules + "\nRun bmad-setup.cmd\n", encoding="utf-8")
            err = io.StringIO()
            with redirect_stderr(err):
                self.assertEqual(maintain_mod.cmd_check(tpl), 1)
            self.assertIn("bmad-setup.cmd", err.getvalue())
            rules_path.write_text(orig_rules, encoding="utf-8")

            # 1d. Missing, empty, whitespace-only, and unreadable LICENSE / upstream/LICENSE are rejected
            for rel_lic in ("LICENSE", "upstream/LICENSE"):
                lic_path = tpl / rel_lic
                orig_lic = lic_path.read_bytes()

                lic_path.unlink()
                err = io.StringIO()
                with redirect_stderr(err):
                    self.assertEqual(maintain_mod.cmd_check(tpl), 1)
                self.assertIn(f"Missing {rel_lic}", err.getvalue())

                for empty_payload in (b"", b"   \n\t\r\n", b"\xef\xbb\xbf  \n"):
                    lic_path.write_bytes(empty_payload)
                    err = io.StringIO()
                    with redirect_stderr(err):
                        self.assertEqual(maintain_mod.cmd_check(tpl), 1)
                    self.assertIn(f"Empty {rel_lic}", err.getvalue())

                lic_path.write_bytes(b"BMad\x99\xff\xfe")
                err = io.StringIO()
                with redirect_stderr(err):
                    self.assertEqual(maintain_mod.cmd_check(tpl), 1)
                self.assertIn(f"Unreadable {rel_lic}", err.getvalue())

                lic_path.write_bytes(orig_lic)
            buf_lic_ok = io.StringIO()
            with redirect_stdout(buf_lic_ok), redirect_stderr(buf_lic_ok):
                self.assertEqual(maintain_mod.cmd_check(tpl), 0, msg=buf_lic_ok.getvalue())

            # 2. Missing required manifest key (previously skipped by `if expected`)
            manifest_path = tpl / "manifest.toml"
            orig_manifest = manifest_path.read_text(encoding="utf-8")
            manifest_path.write_text(
                "\n".join(l for l in orig_manifest.splitlines() if "uv_sha256" not in l) + "\n",
                encoding="utf-8",
            )
            err = io.StringIO()
            with redirect_stderr(err):
                self.assertEqual(maintain_mod.cmd_check(tpl), 1)
            self.assertIn("BMAD_UV_SHA256", err.getvalue())
            manifest_path.write_text(orig_manifest, encoding="utf-8")

            # 2b. Missing [upstream].sources
            manifest_path.write_text(
                orig_manifest.split("[upstream]")[0],
                encoding="utf-8",
            )
            err = io.StringIO()
            with redirect_stderr(err):
                self.assertEqual(maintain_mod.cmd_check(tpl), 1)
            self.assertIn("[upstream].sources", err.getvalue())
            manifest_path.write_text(orig_manifest, encoding="utf-8")

            # 3. Forbidden config.toml & orphan skill override & missing policy ref
            (tpl / "customization" / "custom" / "config.toml").write_text("[core]\n", encoding="utf-8")
            (tpl / "customization" / "custom" / "nonexistent-skill.toml").write_text(
                '[workflow]\npersistent_facts = ["file:_bmad/custom/policies/does-not-exist.md"]\n',
                encoding="utf-8",
            )
            err = io.StringIO()
            with redirect_stderr(err):
                self.assertEqual(maintain_mod.cmd_check(tpl), 1)
            out = err.getvalue()
            self.assertIn("config.toml", out)
            self.assertIn("nonexistent-skill.toml", out)
            self.assertIn("does-not-exist.md", out)

    def test_committed_mode_install_resync_and_doctor(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bmad-test-committed-") as tmp:
            tmp_path = Path(tmp)
            proj = tmp_path / "SampleApp"
            proj.mkdir()
            init_git_repo(proj)
            registry = tmp_path / "registry.json"

            # Existing AGENTS.md with bmad:context block must be preserved outside our markers
            (proj / "AGENTS.md").write_text(
                "# SampleApp\n\n<!-- bmad:context -->\nexisting context\n<!-- /bmad:context -->\n",
                encoding="utf-8",
            )
            # Pre-existing project-only skill must never be deleted
            custom_skill = proj / ".agents" / "skills" / "my-local-skill"
            custom_skill.mkdir(parents=True)
            (custom_skill / "SKILL.md").write_text("---\nname: my-local-skill\n---\n", encoding="utf-8")

            # Pre-existing project config.toml & *.user.toml must not be overwritten
            (proj / "_bmad" / "custom").mkdir(parents=True)
            (proj / "_bmad" / "custom" / "config.toml").write_text(
                '[core]\nactive_initiative = "initiative-sample"\n',
                encoding="utf-8",
            )
            (proj / "_bmad" / "custom" / "bmad-build.user.toml").write_text(
                '[workflow]\npersistent_facts = ["my personal note"]\n',
                encoding="utf-8",
            )

            res = run_installer(
                str(proj),
                "--mode",
                "committed",
                "--project-name",
                "CustomNamedApp",
                "--non-interactive",
                "--no-shim",
                "--registry",
                str(registry),
            )
            self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)

            # No .claude directory created, and /.claude is root-anchored in exclude
            self.assertFalse((proj / ".claude").exists())
            exclude_text = (proj / ".git" / "info" / "exclude").read_text(encoding="utf-8")
            self.assertIn("/.claude", exclude_text)
            self.assertNotIn("/.agents/", exclude_text)

            # Skills installed + project skill preserved + founder module excluded
            self.assertTrue((proj / ".agents" / "skills" / "bmad" / "SKILL.md").is_file())
            self.assertTrue((proj / ".agents" / "skills" / "bmad-goal" / "SKILL.md").is_file())
            self.assertTrue((proj / ".agents" / "skills" / "azure-devops-sync" / "scripts" / "sync_stories_to_ado.py").is_file())
            self.assertTrue((custom_skill / "SKILL.md").is_file())
            self.assertFalse((proj / ".agents" / "skills" / "bmad-founder-agent-advisor").exists())
            self.assertFalse((proj / ".agents" / "skills" / "bmod-founder").exists())

            # BMad setup.py ran, v7.3.0 scripts installed, and explicit --project-name took effect
            bmad_cfg = tomllib.loads((proj / "_bmad" / "config.toml").read_text(encoding="utf-8"))
            self.assertEqual(bmad_cfg["core"]["project_name"], "CustomNamedApp")
            self.assertTrue((proj / "_bmad" / "scripts" / "resolve_customization.py").is_file())
            self.assertTrue((proj / "_bmad" / "scripts" / "detect_env.py").is_file())
            self.assertTrue((proj / "_bmad" / "method" / "scripts" / "tickets.py").is_file())
            self.assertTrue((proj / "_bmad" / "method" / "scripts" / "stage_review.py").is_file())
            self.assertTrue((proj / "_bmad" / "method" / "scripts" / "frontmatter.py").is_file())

            # Smoke-run v7.3.0 scripts
            detect_proc = subprocess.run(
                [sys.executable, str(proj / "_bmad" / "scripts" / "detect_env.py"), "--help"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(detect_proc.returncode, 0, msg=detect_proc.stdout + detect_proc.stderr)
            trace_proc = subprocess.run(
                [sys.executable, str(proj / "_bmad" / "method" / "scripts" / "tickets.py"), "trace", "--help"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(trace_proc.returncode, 0, msg=trace_proc.stdout + trace_proc.stderr)
            stage_proc = subprocess.run(
                [sys.executable, str(proj / "_bmad" / "method" / "scripts" / "stage_review.py"), "--help"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(stage_proc.returncode, 0, msg=stage_proc.stdout + stage_proc.stderr)
            uv_bin = shutil.which("uv")
            self.assertIsNotNone(uv_bin, msg="uv is required to run PEP 723 BMad scripts")

            # Project _bmad/custom/config.toml & *.user.toml untouched
            custom_cfg = tomllib.loads((proj / "_bmad" / "custom" / "config.toml").read_text(encoding="utf-8"))
            self.assertEqual(custom_cfg["core"]["active_initiative"], "initiative-sample")
            user_cfg = tomllib.loads((proj / "_bmad" / "custom" / "bmad-build.user.toml").read_text(encoding="utf-8"))
            self.assertEqual(user_cfg["workflow"]["persistent_facts"], ["my personal note"])

            # Policies and overrides present (including new bmad-goal.toml & bmad-forge-idea.toml)
            self.assertTrue((proj / "_bmad" / "custom" / "policies" / "subagent-models.md").is_file())
            self.assertTrue((proj / "_bmad" / "custom" / "bmad-build.toml").is_file())
            self.assertTrue((proj / "_bmad" / "custom" / "bmad-goal.toml").is_file())
            self.assertTrue((proj / "_bmad" / "custom" / "bmad-forge-idea.toml").is_file())

            resolve_proc = subprocess.run(
                [
                    sys.executable,
                    str(proj / "_bmad" / "scripts" / "resolve_customization.py"),
                    "--project-root",
                    str(proj),
                    "--skill",
                    str(proj / ".agents" / "skills" / "bmad-build"),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(resolve_proc.returncode, 0, msg=resolve_proc.stderr)
            resolved_json = json.loads(resolve_proc.stdout)
            facts = resolved_json["workflow"]["persistent_facts"]
            self.assertIn("file:_bmad/custom/policies/subagent-models.md", facts)
            self.assertIn("file:_bmad/custom/policies/no-deferred-work.md", facts)

            # All inherited skill overrides pass resolve_customization.py --check cleanly on v7.3.0
            inherited_overrides = sorted(
                p.stem
                for p in (TEMPLATE_ROOT / "customization" / "custom").glob("*.toml")
                if p.name not in ("config.toml", "rules.toml") and not p.name.endswith(".user.toml")
            )
            self.assertEqual(len(inherited_overrides), 23)
            render_targets: list[str] = []
            for skill_name in inherited_overrides:
                skill_dir = proj / ".agents" / "skills" / skill_name
                chk = subprocess.run(
                    [
                        sys.executable,
                        str(proj / "_bmad" / "scripts" / "resolve_customization.py"),
                        "--project-root",
                        str(proj),
                        "--skill",
                        str(skill_dir),
                        "--check",
                    ],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    check=False,
                )
                self.assertEqual(chk.returncode, 0, msg=f"{skill_name}: {chk.stdout}{chk.stderr}")
                skill_md = (skill_dir / "SKILL.md").read_text(encoding="utf-8")
                if "render_skill.py" in skill_md:
                    render_targets.append(str(skill_dir))

            # Every render_skill.py-backed overridden skill renders cleanly and populates _bmad/render/
            self.assertGreater(len(render_targets), 0)
            batch_render = (
                "import sys\n"
                "from pathlib import Path\n"
                "sys.path.insert(0, sys.argv[1])\n"
                "import render_skill\n"
                "assert render_skill.RENDERER_VERSION >= 2\n"
                "root = Path(sys.argv[2])\n"
                "for s in sys.argv[3:]:\n"
                "    out = render_skill.render(root, Path(s))\n"
                "    assert out.is_file() and out.read_text(encoding='utf-8').strip(), s\n"
            )
            render_cmd_base = [
                uv_bin,
                "run",
                "--no-project",
                "--python",
                "3.12",
                "--with",
                "jinja2>=3.1",
                "python",
                "-c",
                batch_render,
                str(proj / "_bmad" / "scripts"),
                str(proj),
                *render_targets,
            ]
            render_proc = subprocess.run(
                [render_cmd_base[0], render_cmd_base[1], "--offline", *render_cmd_base[2:]],
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            if render_proc.returncode != 0:
                render_proc = subprocess.run(
                    render_cmd_base,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    check=False,
                )
            self.assertEqual(render_proc.returncode, 0, msg=render_proc.stdout + render_proc.stderr)
            render_dir = proj / "_bmad" / "render"
            self.assertTrue(
                any(p.name != ".gitignore" for p in render_dir.iterdir()),
                msg="Expected render_skill.py to populate _bmad/render/",
            )
            self.assert_team_rules_rendered(proj)

            # AGENTS.md has both bmad:context untouched and bmad-template managed block appended outside it
            agents_first = (proj / "AGENTS.md").read_text(encoding="utf-8")
            self.assertIn("<!-- bmad:context -->\nexisting context\n<!-- /bmad:context -->", agents_first)
            self.assertLess(agents_first.index("<!-- /bmad:context -->"), agents_first.index("<!-- bmad-template:start -->"))

            # Re-sync MUST be byte-identical (literal <!-- bmad-template:end --> in prose must not corrupt block!)
            # and MUST clear stale render cache entries while keeping .gitignore
            res2 = run_installer(
                str(proj),
                "--non-interactive",
                "--no-shim",
                "--registry",
                str(registry),
            )
            self.assertEqual(res2.returncode, 0, msg=res2.stdout + res2.stderr)
            self.assertEqual((proj / "AGENTS.md").read_text(encoding="utf-8"), agents_first)
            self.assertTrue((render_dir / ".gitignore").is_file())
            self.assertEqual(
                [p.name for p in render_dir.iterdir() if p.name != ".gitignore"],
                [],
                msg="Expected re-sync to clear stale _bmad/render/ entries",
            )

            # Doctor passes on healthy project
            doc = run_installer("doctor", str(proj), "--no-shim", "--registry", str(registry))
            self.assertEqual(doc.returncode, 0, msg=doc.stdout + doc.stderr)
            self.assertIn("BMad status   : OK", doc.stdout)

            # Doctor detects degraded BMad runtime (missing shared script) even though setup.py --status exits 0
            (proj / "_bmad" / "scripts" / "resolve_config.py").unlink()
            doc_bad = run_installer("doctor", str(proj), "--no-shim", "--registry", str(registry))
            self.assertEqual(doc_bad.returncode, 1, msg=doc_bad.stdout + doc_bad.stderr)
            self.assertIn("BMad status   : ERROR", doc_bad.stdout)
            self.assertIn("shared_scripts=stale", doc_bad.stdout)

            # Doctor outside any project runs global toolchain check and exits 0
            empty_dir = tmp_path / "NotAProject"
            empty_dir.mkdir()
            doc_global = run_installer("doctor", "--caller-cwd", str(empty_dir), "--no-shim", "--registry", str(registry))
            self.assertEqual(doc_global.returncode, 0, msg=doc_global.stdout + doc_global.stderr)
            self.assertIn("global toolchain check", doc_global.stdout)

    def test_local_mode_untracked_agents_has_clean_git_status_and_clean_uninstall(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bmad-test-local-untracked-") as tmp:
            tmp_path = Path(tmp)
            proj = tmp_path / "UnownedRepo"
            proj.mkdir()
            init_git_repo(proj)
            (proj / "README.md").write_text("# Unowned\n", encoding="utf-8")
            run_git(proj, "add", "README.md")
            run_git(proj, "commit", "-m", "initial")
            registry = tmp_path / "registry.json"

            res = run_installer(
                str(proj),
                "--mode",
                "local",
                "--non-interactive",
                "--no-shim",
                "--registry",
                str(registry),
            )
            self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
            self.assertTrue((proj / "AGENTS.md").is_file())
            self.assertFalse((proj / ".github" / "instructions" / "bmad-template.instructions.md").exists())

            status = run_git(proj, "status", "--porcelain").stdout.strip()
            self.assertEqual(status, "", msg=f"Expected clean git status in local mode, got:\n{status}")

            # Nested AGENTS.md in a subdirectory MUST NOT be ignored by root-anchored /AGENTS.md
            nested = proj / "packages" / "sub"
            nested.mkdir(parents=True)
            (nested / "AGENTS.md").write_text("# Subpackage rules\n", encoding="utf-8")
            nested_status = run_git(proj, "status", "--porcelain").stdout.strip()
            self.assertIn("packages/", nested_status)
            shutil.rmtree(proj / "packages")

            # Verify v7.3.0 scripts installed & founder excluded in local mode, and render cache clears on re-sync
            self.assertTrue((proj / "_bmad" / "scripts" / "detect_env.py").is_file())
            self.assertTrue((proj / "_bmad" / "method" / "scripts" / "stage_review.py").is_file())
            self.assertTrue((proj / "_bmad" / "method" / "scripts" / "frontmatter.py").is_file())
            self.assertFalse((proj / ".agents" / "skills" / "bmad-founder-agent-advisor").exists())
            local_render_dir = proj / "_bmad" / "render"
            local_render_dir.mkdir(parents=True, exist_ok=True)
            (local_render_dir / "stale-local-cache.md").write_text("stale\n", encoding="utf-8")

            # Re-run without --mode remembers local mode, clears stale render cache, and stays clean
            res2 = run_installer(str(proj), "--non-interactive", "--no-shim", "--registry", str(registry))
            self.assertEqual(res2.returncode, 0, msg=res2.stdout + res2.stderr)
            self.assertEqual(run_git(proj, "status", "--porcelain").stdout.strip(), "")
            self.assertTrue((local_render_dir / ".gitignore").is_file())
            self.assertEqual(
                [p.name for p in local_render_dir.iterdir() if p.name != ".gitignore"],
                [],
                msg="Expected local-mode re-sync to clear stale _bmad/render/ entries",
            )

            # Uninstall in local mode cleans _bmad runtime artifacts & AGENTS.md, keeping git status spotless
            un = run_installer("uninstall", str(proj), "--no-shim", "--registry", str(registry))
            self.assertEqual(un.returncode, 0, msg=un.stdout + un.stderr)
            self.assertFalse((proj / "AGENTS.md").exists())
            self.assertFalse((proj / "_bmad" / "scripts").exists())
            self.assertFalse((proj / "_bmad" / "config.toml").exists())
            self.assertNotIn("# >>> bmad-template", (proj / ".git" / "info" / "exclude").read_text(encoding="utf-8"))
            self.assertEqual(run_git(proj, "status", "--porcelain").stdout.strip(), "")

    def test_local_mode_tracked_agents_mode_switch_and_uninstall(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bmad-test-local-tracked-") as tmp:
            tmp_path = Path(tmp)
            proj = tmp_path / "TrackedAgentsRepo"
            proj.mkdir()
            init_git_repo(proj)
            original_agents = "# Upstream Team Rules\n\n<!-- bmad:context -->\nteam context\n<!-- /bmad:context -->\n"
            (proj / "AGENTS.md").write_text(original_agents, encoding="utf-8")
            run_git(proj, "add", "AGENTS.md")
            run_git(proj, "commit", "-m", "initial")
            registry = tmp_path / "registry.json"
            local_instr = proj / ".github" / "instructions" / "bmad-template.instructions.md"

            # Non-interactive fresh install with tracked AGENTS.md defaults to "agents"
            res = run_installer(
                str(proj),
                "--mode",
                "local",
                "--non-interactive",
                "--no-shim",
                "--registry",
                str(registry),
            )
            self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
            agents_text = (proj / "AGENTS.md").read_text(encoding="utf-8")
            self.assertIn("<!-- bmad-template:start -->", agents_text)
            self.assertIn("<!-- bmad:context -->\nteam context\n<!-- /bmad:context -->", agents_text)
            self.assertFalse(local_instr.exists())
            exclude_text = (proj / ".git" / "info" / "exclude").read_text(encoding="utf-8")
            self.assertNotIn("/AGENTS.md", exclude_text)
            self.assertNotIn("bmad-template.instructions.md", exclude_text)
            state = json.loads((proj / "_bmad" / ".bmad-template-state.json").read_text(encoding="utf-8"))
            self.assertEqual(state["mode"], "local")
            self.assertEqual(state["local_rules_target"], "agents")
            self.assertEqual(state["local_rules_file"], "AGENTS.md")

            # Doctor reports local_rules=agents
            doc = run_installer("doctor", str(proj), "--no-shim", "--registry", str(registry))
            self.assertEqual(doc.returncode, 0, msg=doc.stdout + doc.stderr)
            self.assertIn("local_rules=agents", doc.stdout)

            # Switch local agents -> local copilot: strips managed block from AGENTS.md, writes & excludes Copilot file
            sw_cop = run_installer(
                str(proj),
                "--mode",
                "local",
                "--local-rules",
                "copilot",
                "--non-interactive",
                "--no-shim",
                "--registry",
                str(registry),
            )
            self.assertEqual(sw_cop.returncode, 0, msg=sw_cop.stdout + sw_cop.stderr)
            self.assertEqual((proj / "AGENTS.md").read_text(encoding="utf-8"), original_agents)
            self.assertTrue(local_instr.is_file())
            self.assertIn('applyTo: "**"', local_instr.read_text(encoding="utf-8"))
            self.assertEqual(run_git(proj, "status", "--porcelain").stdout.strip(), "")
            state_cop = json.loads((proj / "_bmad" / ".bmad-template-state.json").read_text(encoding="utf-8"))
            self.assertEqual(state_cop["local_rules_target"], "copilot")
            self.assertEqual(state_cop["local_rules_file"], ".github/instructions/bmad-template.instructions.md")

            # Uninstall in local copilot mode removes local_instr, prunes empty .github dirs, leaves AGENTS.md untouched & git clean
            un = run_installer("uninstall", str(proj), "--no-shim", "--registry", str(registry))
            self.assertEqual(un.returncode, 0, msg=un.stdout + un.stderr)
            self.assertFalse(local_instr.exists())
            self.assertFalse((proj / ".github").exists())
            self.assertEqual((proj / "AGENTS.md").read_text(encoding="utf-8"), original_agents)
            self.assertEqual(run_git(proj, "status", "--porcelain").stdout.strip(), "")

            # Re-install local copilot, then switch mode local -> committed
            self.assertEqual(
                run_installer(
                    str(proj),
                    "--mode",
                    "local",
                    "--local-rules",
                    "copilot",
                    "--non-interactive",
                    "--no-shim",
                    "--registry",
                    str(registry),
                ).returncode,
                0,
            )
            self.assertTrue(local_instr.is_file())
            sw = run_installer(str(proj), "--mode", "committed", "--non-interactive", "--no-shim", "--registry", str(registry))
            self.assertEqual(sw.returncode, 0, msg=sw.stdout + sw.stderr)
            self.assertFalse(local_instr.exists())
            self.assertFalse((proj / ".github").exists())
            self.assertIn("<!-- bmad-template:start -->", (proj / "AGENTS.md").read_text(encoding="utf-8"))
            exclude_text = (proj / ".git" / "info" / "exclude").read_text(encoding="utf-8")
            self.assertIn("/.claude", exclude_text)
            self.assertNotIn("/_bmad/", exclude_text)
            self.assertNotIn("bmad-template.instructions.md", exclude_text)
            state = json.loads((proj / "_bmad" / ".bmad-template-state.json").read_text(encoding="utf-8"))
            self.assertEqual(state["mode"], "committed")
            self.assertIsNone(state["local_rules_target"])
            self.assertIsNone(state["local_rules_file"])

            # Switch committed -> local none: strips managed block from tracked AGENTS.md
            sw_none = run_installer(
                str(proj),
                "--mode",
                "local",
                "--local-rules",
                "none",
                "--non-interactive",
                "--no-shim",
                "--registry",
                str(registry),
            )
            self.assertEqual(sw_none.returncode, 0, msg=sw_none.stdout + sw_none.stderr)
            self.assertEqual((proj / "AGENTS.md").read_text(encoding="utf-8"), original_agents)
            self.assertFalse(local_instr.exists())
            self.assertEqual(run_git(proj, "status", "--porcelain").stdout.strip(), "")
            state_none = json.loads((proj / "_bmad" / ".bmad-template-state.json").read_text(encoding="utf-8"))
            self.assertEqual(state_none["local_rules_target"], "none")
            self.assertIsNone(state_none["local_rules_file"])

    def test_project_override_migration_merge_bom_malformed_and_uninstall(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bmad-test-merge-") as tmp:
            tmp_path = Path(tmp)
            proj = tmp_path / "CustomProject"
            proj.mkdir()
            init_git_repo(proj)
            registry = tmp_path / "registry.json"

            # Pre-existing custom override WITH UTF-8 BOM and a project-specific fact
            custom_dir = proj / "_bmad" / "custom"
            custom_dir.mkdir(parents=True)
            (custom_dir / "bmad-build.toml").write_bytes(
                b"\xef\xbb\xbf"
                b'[workflow]\npersistent_facts = [\n  "file:_bmad/custom/policies/subagent-models.md",\n  "Project-specific rule: always run smoke tests.",\n]\n'
            )
            # Project-only override layered onto bmad-agent-dev.toml
            (custom_dir / "project").mkdir(parents=True)
            (custom_dir / "project" / "bmad-agent-dev.toml").write_text(
                '[agent]\ncommunication_style = "Use strict typing"\n',
                encoding="utf-8",
            )
            (proj / "_bmad-output").mkdir()
            (proj / "_bmad-output" / "keep-me.md").write_text("important spec\n", encoding="utf-8")

            res = run_installer(
                str(proj),
                "--mode",
                "committed",
                "--non-interactive",
                "--no-shim",
                "--registry",
                str(registry),
            )
            self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)

            # Existing custom file was migrated to _bmad/custom/project/bmad-build.toml and merged without duplicates
            migrated = custom_dir / "project" / "bmad-build.toml"
            self.assertTrue(migrated.is_file())
            merged = tomllib.loads((custom_dir / "bmad-build.toml").read_text(encoding="utf-8"))
            facts = merged["workflow"]["persistent_facts"]
            self.assertIn("Project-specific rule: always run smoke tests.", facts)
            self.assertIn("file:_bmad/custom/policies/no-deferred-work.md", facts)
            self.assertEqual(facts.count("file:_bmad/custom/policies/subagent-models.md"), 1)

            # Project-only override was applied to _bmad/custom/bmad-agent-dev.toml
            dev_override = tomllib.loads((custom_dir / "bmad-agent-dev.toml").read_text(encoding="utf-8"))
            self.assertEqual(dev_override["agent"]["communication_style"], "Use strict typing")

            # Merged overrides pass v7.3.0 resolve_customization.py --check cleanly
            for merged_skill in ("bmad-build", "bmad-agent-dev"):
                merged_chk = subprocess.run(
                    [
                        sys.executable,
                        str(proj / "_bmad" / "scripts" / "resolve_customization.py"),
                        "--project-root",
                        str(proj),
                        "--skill",
                        str(proj / ".agents" / "skills" / merged_skill),
                        "--check",
                    ],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    check=False,
                )
                self.assertEqual(
                    merged_chk.returncode,
                    0,
                    msg=f"{merged_skill}: {merged_chk.stdout}{merged_chk.stderr}",
                )

            # uninstall restores project override, removes managed-only AGENTS.md, cleans exclude & state & registry
            un = run_installer("uninstall", str(proj), "--no-shim", "--registry", str(registry))
            self.assertEqual(un.returncode, 0, msg=un.stdout + un.stderr)
            self.assertTrue((proj / "_bmad-output" / "keep-me.md").is_file())
            self.assertFalse((proj / ".agents" / "skills" / "bmad").exists())
            self.assertFalse((proj / "AGENTS.md").exists(), msg="Managed-only AGENTS.md should be removed on uninstall")
            self.assertNotIn("# >>> bmad-template", (proj / ".git" / "info" / "exclude").read_text(encoding="utf-8"))
            self.assertFalse((proj / "_bmad" / ".bmad-template-state.json").exists())
            reg_data = json.loads(registry.read_text(encoding="utf-8"))
            self.assertEqual(reg_data.get("projects", {}), {})
            restored = tomllib.loads((custom_dir / "bmad-build.toml").read_text(encoding="utf-8-sig"))
            self.assertIn("Project-specific rule: always run smoke tests.", restored["workflow"]["persistent_facts"])

            # Malformed existing customization must NOT be silently overwritten on adoption
            bad_proj = tmp_path / "BrokenTomlProject"
            bad_proj.mkdir()
            (bad_proj / "_bmad" / "custom").mkdir(parents=True)
            bad_toml_content = "[workflow\nbroken = true\n"
            (bad_proj / "_bmad" / "custom" / "bmad-build.toml").write_text(bad_toml_content, encoding="utf-8")
            bad_res = run_installer(
                str(bad_proj),
                "--mode",
                "committed",
                "--non-interactive",
                "--no-shim",
                "--registry",
                str(registry),
            )
            self.assertEqual(bad_res.returncode, 1)
            self.assertIn("invalid TOML", bad_res.stderr)
            self.assertEqual((bad_proj / "_bmad" / "custom" / "bmad-build.toml").read_text(encoding="utf-8"), bad_toml_content)

    def test_pruning_retired_skills_policies_and_tomls(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bmad-test-prune-") as tmp:
            tmp_path = Path(tmp)
            tpl = tmp_path / "tpl"
            _copy_minimal_template(tpl, include_extra_skill=True)
            proj = tmp_path / "App"
            proj.mkdir()
            registry = tmp_path / "registry.json"

            # Add an unmanaged project skill and a project override for bmad-goal.toml
            unmanaged = proj / ".agents" / "skills" / "unmanaged-local"
            unmanaged.mkdir(parents=True)
            (unmanaged / "SKILL.md").write_text("---\nname: unmanaged-local\n---\n", encoding="utf-8")
            (proj / "_bmad" / "custom" / "project").mkdir(parents=True)
            (proj / "_bmad" / "custom" / "project" / "bmad-goal.toml").write_text(
                '[workflow]\npersistent_facts = ["Keep this project rule"]\n',
                encoding="utf-8",
            )

            r1 = run_installer(
                str(proj), "--mode", "committed", "--non-interactive", "--no-shim", "--registry", str(registry), template_root=tpl
            )
            self.assertEqual(r1.returncode, 0, msg=r1.stdout + r1.stderr)
            self.assertTrue((proj / ".agents" / "skills" / "bmad-goal").is_dir())
            self.assertTrue((proj / "_bmad" / "custom" / "policies" / "no-deferred-work.md").is_file())

            # Retire bmad-goal skill, no-deferred-work.md policy, and bmad-goal.toml from template
            shutil.rmtree(tpl / "custom-skills" / "bmad-goal")
            (tpl / "customization" / "policies" / "no-deferred-work.md").unlink()
            (tpl / "customization" / "custom" / "bmad-goal.toml").unlink()

            r2 = run_installer(
                str(proj), "--non-interactive", "--no-shim", "--registry", str(registry), template_root=tpl
            )
            self.assertEqual(r2.returncode, 0, msg=r2.stdout + r2.stderr)
            self.assertFalse((proj / ".agents" / "skills" / "bmad-goal").exists())
            self.assertFalse((proj / "_bmad" / "custom" / "policies" / "no-deferred-work.md").exists())
            self.assertTrue((unmanaged / "SKILL.md").is_file())
            # Project override for retired inherited TOML is still preserved in _bmad/custom/bmad-goal.toml
            restored = tomllib.loads((proj / "_bmad" / "custom" / "bmad-goal.toml").read_text(encoding="utf-8"))
            self.assertEqual(restored["workflow"]["persistent_facts"], ["Keep this project rule"])

    def test_v730_upgrade_removes_retired_skills_and_keeps_project_files(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bmad-test-upgrade-") as tmp:
            tmp_path = Path(tmp)
            old_tpl = tmp_path / "tpl-v721"
            _copy_minimal_template(old_tpl, include_extra_skill=False)
            for name in RETIRED_V730_SKILLS:
                skill = old_tpl / "upstream" / "skills" / name
                skill.mkdir(parents=True)
                (skill / "SKILL.md").write_text(f"---\nname: {name}\n---\n", encoding="utf-8")
                (old_tpl / "customization" / "custom" / f"{name}.toml").write_text(
                    '[workflow]\npersistent_facts = ["file:_bmad/custom/policies/subagent-models.md"]\n',
                    encoding="utf-8",
                )

            for mode in ("committed", "local"):
                with self.subTest(mode=mode):
                    proj = tmp_path / f"App-{mode}"
                    proj.mkdir()
                    init_git_repo(proj)
                    registry = tmp_path / f"registry-{mode}.json"
                    project_files = {
                        ".agents/skills/unmanaged-local/SKILL.md": "---\nname: unmanaged-local\n---\n",
                        "_bmad/custom/config.toml": '[core]\nactive_initiative = "initiative-sample"\n',
                        "_bmad/custom/project/bmad-build.toml": '[workflow]\npersistent_facts = ["Project rule"]\n',
                        "_bmad/custom/bmad-build.user.toml": '[workflow]\npersistent_facts = ["Personal note"]\n',
                        "_bmad/custom/bmad-ingest.user.toml": '[workflow]\npersistent_facts = ["Personal ingest"]\n',
                        "_bmad-output/backlog/story-keep.md": "---\ntype: story\n---\nKeep.\n",
                        "_bmad-output/backlog/story-keep-plan.md": "---\nticket: story-keep\n---\nKeep.\n",
                    }
                    for rel, text in project_files.items():
                        (proj / rel).parent.mkdir(parents=True, exist_ok=True)
                        (proj / rel).write_bytes(text.encode("utf-8"))

                    base_args = ("--non-interactive", "--no-shim", "--registry", str(registry))
                    first = run_installer(str(proj), "--mode", mode, *base_args, template_root=old_tpl)
                    self.assertEqual(first.returncode, 0, msg=first.stdout + first.stderr)
                    for name in RETIRED_V730_SKILLS:
                        self.assertTrue((proj / ".agents" / "skills" / name / "SKILL.md").is_file())
                        self.assertTrue((proj / "_bmad" / "custom" / f"{name}.toml").is_file())

                    second = run_installer(str(proj), *base_args)
                    self.assertEqual(second.returncode, 0, msg=second.stdout + second.stderr)
                    for name in RETIRED_V730_SKILLS:
                        self.assertFalse((proj / ".agents" / "skills" / name).exists(), msg=name)
                        self.assertFalse((proj / "_bmad" / "custom" / f"{name}.toml").exists(), msg=name)
                    self.assertTrue((proj / ".agents" / "skills" / "bmad-distill" / "SKILL.md").is_file())
                    self.assertTrue((proj / "_bmad" / "custom" / "bmad-distill.toml").is_file())
                    for rel, text in project_files.items():
                        self.assertEqual((proj / rel).read_bytes(), text.encode("utf-8"), msg=rel)

    def test_update_all_preserves_modes_propagates_changes_skips_missing_and_isolates_errors(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bmad-test-update-all-") as tmp:
            tmp_path = Path(tmp)
            tpl = tmp_path / "tpl"
            _copy_minimal_template(tpl, include_extra_skill=False)
            registry = tmp_path / "registry.json"

            p_committed = tmp_path / "CommittedProj"
            p_local = tmp_path / "LocalProj"
            p_broken = tmp_path / "BrokenProj"
            p_missing = tmp_path / "DeletedProj"
            for p in (p_committed, p_local, p_broken):
                p.mkdir()
                init_git_repo(p)
                (p / "README.md").write_text("# App\n", encoding="utf-8")
                run_git(p, "add", "README.md")
                run_git(p, "commit", "-m", "init")

            self.assertEqual(
                run_installer(str(p_committed), "--mode", "committed", "--non-interactive", "--no-shim", "--registry", str(registry), template_root=tpl).returncode,
                0,
            )
            self.assertEqual(
                run_installer(str(p_local), "--mode", "local", "--non-interactive", "--no-shim", "--registry", str(registry), template_root=tpl).returncode,
                0,
            )
            self.assertEqual(
                run_installer(str(p_broken), "--mode", "committed", "--non-interactive", "--no-shim", "--registry", str(registry), template_root=tpl).returncode,
                0,
            )
            # Register a missing directory and corrupt p_broken's project override TOML
            install_mod.register_project(registry, p_missing, mode="committed")
            (p_broken / "_bmad" / "custom" / "project").mkdir(parents=True, exist_ok=True)
            (p_broken / "_bmad" / "custom" / "project" / "bmad.toml").write_text("[broken\n", encoding="utf-8")

            # Mutate template policy and run update-all
            policy_src = tpl / "customization" / "policies" / "subagent-models.md"
            policy_src.write_text(policy_src.read_text(encoding="utf-8") + "\n<!-- updated-marker -->\n", encoding="utf-8")

            upd = run_installer("update-all", "--no-shim", "--registry", str(registry), template_root=tpl)
            # Returns 1 because p_broken failed, yet BOTH p_committed and p_local were updated cleanly
            self.assertEqual(upd.returncode, 1, msg=upd.stdout + upd.stderr)
            self.assertIn("Skipping missing project directory", upd.stdout)
            self.assertIn("updated-marker", (p_committed / "_bmad" / "custom" / "policies" / "subagent-models.md").read_text(encoding="utf-8"))
            self.assertIn("updated-marker", (p_local / "_bmad" / "custom" / "policies" / "subagent-models.md").read_text(encoding="utf-8"))
            # Local repo stayed clean and preserved local mode
            self.assertEqual(run_git(p_local, "status", "--porcelain").stdout.strip(), "")
            local_state = json.loads((p_local / "_bmad" / ".bmad-template-state.json").read_text(encoding="utf-8"))
            self.assertEqual(local_state["mode"], "local")

    def test_structural_merge_render_toml_shim_and_registry_dedup(self) -> None:
        base = {
            "workflow": {
                "checks": {"set": ["a", "b"], "enabled": True},
                "menu": [
                    {"code": "RS", "label": "Run Step"},
                    {"code": "ST", "label": "Status"},
                ],
                "items": [{"id": "x1", "val": 1}],
            }
        }
        override = {
            "workflow": {
                "checks": {"custom": ["c"], "set": ["b", "d"]},
                "menu": [
                    {"code": "ST", "label": "Custom Status"},
                    {"code": "NW", "label": "New Item"},
                ],
                "items": [{"id": "x1", "val": 2}, {"id": "x2", "val": 3}],
            }
        }
        merged = install_mod.structural_merge(base, override)
        self.assertEqual(merged["workflow"]["checks"]["enabled"], True)
        self.assertEqual(merged["workflow"]["checks"]["set"], ["a", "b", "d"])
        self.assertEqual(merged["workflow"]["checks"]["custom"], ["c"])
        self.assertEqual(
            merged["workflow"]["menu"],
            [
                {"code": "RS", "label": "Run Step"},
                {"code": "ST", "label": "Custom Status"},
                {"code": "NW", "label": "New Item"},
            ],
        )
        self.assertEqual(merged["workflow"]["items"], [{"id": "x1", "val": 2}, {"id": "x2", "val": 3}])
        rendered = install_mod.render_toml(merged)
        self.assertEqual(tomllib.loads(rendered), merged)

        # install_path_shim writes clean CRLF (no \r\r\n) copy of unified bmad-sync.cmd
        with tempfile.TemporaryDirectory(prefix="bmad-test-shim-") as tmp:
            bin_dir = Path(tmp) / "bin"
            shim = install_mod.install_path_shim(TEMPLATE_ROOT, bin_dir=bin_dir)
            assert shim is not None
            raw = shim.read_bytes()
            self.assertNotIn(b"\r\r\n", raw)
            self.assertIn(b"\r\n", raw)
            self.assertIn(b"--invoked-script", raw)
            self.assertIn(b"EnableDelayedExpansion", raw)
            self.assertIn(b"exit /b !ERRORLEVEL!", raw)
            self.assertNotIn(b"bmad-setup.cmd", raw)
            self.assertEqual([p.name for p in bin_dir.iterdir()], ["bmad-sync.cmd"])

            # Registry deduplicates differently-cased Windows paths
            reg = Path(tmp) / "registry.json"
            p1 = Path(tmp) / "MyApp"
            p1.mkdir()
            install_mod.register_project(reg, p1, "committed")
            data = json.loads(reg.read_text(encoding="utf-8"))
            # Simulate a differently-cased key already in registry
            orig_key = next(iter(data["projects"]))
            data["projects"][orig_key.lower()] = data["projects"].pop(orig_key)
            reg.write_text(json.dumps(data), encoding="utf-8")
            install_mod.register_project(reg, p1, "local")
            data2 = json.loads(reg.read_text(encoding="utf-8"))
            self.assertEqual(len(data2["projects"]), 1)

    def test_run_bmad_setup_handles_pending_module_questions_and_custom_output_folder(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bmad-test-questions-") as tmp:
            tmp_path = Path(tmp)
            tpl = tmp_path / "tpl"
            _copy_minimal_template(tpl, include_extra_skill=False)
            # Configure custom output folder in manifest.toml
            mpath = tpl / "manifest.toml"
            mpath.write_text(
                mpath.read_text(encoding="utf-8").replace(
                    'output_folder = "{project-root}/_bmad-output"',
                    'output_folder = "{project-root}/custom-bmad-out"',
                ),
                encoding="utf-8",
            )
            # Add a mock module skill declaring a dotted config question in bmod.toml
            mod_skill = tpl / "custom-skills" / "bmod-sample"
            mod_skill.mkdir(parents=True)
            (mod_skill / "SKILL.md").write_text("---\nname: bmod-sample\ndescription: sample\n---\n", encoding="utf-8")
            (mod_skill / "bmod.toml").write_text(
                '[bmod]\n'
                'code = "sample"\n'
                'version = "1.0.0"\n'
                'update_source = "github:example/repo/skills"\n'
                'skills = ["bmod-sample"]\n\n'
                '[[bmod.config_questions]]\n'
                'key = "nested.greeting"\n'
                'prompt = "Greeting?"\n'
                'default = "hello-{directory_name}"\n'
                'scope = "team"\n',
                encoding="utf-8",
            )

            proj = tmp_path / "DemoProj"
            proj.mkdir()
            registry = tmp_path / "registry.json"
            res = run_installer(
                str(proj),
                "--mode",
                "committed",
                "--non-interactive",
                "--no-shim",
                "--registry",
                str(registry),
                template_root=tpl,
            )
            self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
            cfg = tomllib.loads((proj / "_bmad" / "config.toml").read_text(encoding="utf-8"))
            self.assertEqual(cfg["core"]["output_folder"], "{project-root}/custom-bmad-out")
            self.assertEqual(cfg["modules"]["sample"]["nested"]["greeting"], "hello-DemoProj")
            self.assertTrue((proj / "custom-bmad-out").is_dir())

    @unittest.skipUnless(sys.platform == "win32", "Windows-only .cmd bootstrapper test")
    def test_bootstrap_cmd_end_to_end_local_repo_clone_pull_and_offline(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bmad-test-cmd-") as tmp:
            tmp_path = Path(tmp)
            proj = tmp_path / "CmdTarget"
            proj.mkdir()
            init_git_repo(proj)
            registry = tmp_path / "registry.json"

            # 1. BMAD_LOCAL_REPO with trailing backslash must not corrupt argv
            env = os.environ.copy()
            env["BMAD_LOCAL_REPO"] = str(TEMPLATE_ROOT) + "\\"
            env["BMAD_BIN_DIR"] = str(tmp_path / "isolated-bin")
            env["BMAD_SKIP_USER_PATH"] = "1"
            proc = subprocess.run(
                [
                    "cmd.exe",
                    "/c",
                    str(BOOTSTRAP_CMD),
                    str(proj),
                    "--mode",
                    "local",
                    "--non-interactive",
                    "--no-shim",
                    "--registry",
                    str(registry),
                ],
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
            self.assertTrue((proj / "_bmad" / "config.toml").is_file())
            self.assertEqual(run_git(proj, "status", "--porcelain").stdout.strip(), "")

            # 1b. bmad-sync.cmd forwards --local-rules copilot and --local-rules none verbatim
            proj_rules = tmp_path / "CmdRulesTarget"
            proj_rules.mkdir()
            init_git_repo(proj_rules)
            orig_agents = "# Upstream Repo Rules\n"
            (proj_rules / "AGENTS.md").write_text(orig_agents, encoding="utf-8")
            run_git(proj_rules, "add", "AGENTS.md")
            run_git(proj_rules, "commit", "-m", "track agents")
            proc_cop = subprocess.run(
                [
                    "cmd.exe",
                    "/c",
                    str(BOOTSTRAP_CMD),
                    str(proj_rules),
                    "--mode",
                    "local",
                    "--local-rules",
                    "copilot",
                    "--non-interactive",
                    "--no-shim",
                    "--registry",
                    str(registry),
                ],
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(proc_cop.returncode, 0, msg=proc_cop.stdout + proc_cop.stderr)
            self.assertEqual((proj_rules / "AGENTS.md").read_text(encoding="utf-8"), orig_agents)
            self.assertTrue((proj_rules / ".github" / "instructions" / "bmad-template.instructions.md").is_file())
            self.assertEqual(run_git(proj_rules, "status", "--porcelain").stdout.strip(), "")

            proc_none = subprocess.run(
                [
                    "cmd.exe",
                    "/c",
                    str(BOOTSTRAP_CMD),
                    str(proj_rules),
                    "--mode",
                    "local",
                    "--local-rules",
                    "none",
                    "--non-interactive",
                    "--no-shim",
                    "--registry",
                    str(registry),
                ],
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(proc_none.returncode, 0, msg=proc_none.stdout + proc_none.stderr)
            self.assertEqual((proj_rules / "AGENTS.md").read_text(encoding="utf-8"), orig_agents)
            self.assertFalse((proj_rules / ".github" / "instructions" / "bmad-template.instructions.md").exists())
            self.assertFalse((proj_rules / ".github").exists())
            self.assertEqual(run_git(proj_rules, "status", "--porcelain").stdout.strip(), "")

            proc_agents = subprocess.run(
                [
                    "cmd.exe",
                    "/c",
                    str(BOOTSTRAP_CMD),
                    str(proj_rules),
                    "--mode",
                    "local",
                    "--local-rules",
                    "agents",
                    "--non-interactive",
                    "--no-shim",
                    "--registry",
                    str(registry),
                ],
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(proc_agents.returncode, 0, msg=proc_agents.stdout + proc_agents.stderr)
            self.assertIn("<!-- bmad-template:start -->", (proj_rules / "AGENTS.md").read_text(encoding="utf-8"))
            self.assertNotIn("/AGENTS.md", (proj_rules / ".git" / "info" / "exclude").read_text(encoding="utf-8"))

            # 2. Real git clone, fast-forward pull, and --offline using a local git remote
            remote_repo = tmp_path / "remote-tpl"
            _copy_minimal_template(remote_repo, include_extra_skill=False)
            shutil.copytree(TEMPLATE_ROOT / "installer", remote_repo / "installer", ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "tests"))
            init_git_repo(remote_repo)
            run_git(remote_repo, "add", "-A")
            run_git(remote_repo, "commit", "-m", "initial template")

            cache_root = tmp_path / "cache"
            proj2 = tmp_path / "CloneTarget"
            proj2.mkdir()
            env2 = os.environ.copy()
            env2.pop("BMAD_LOCAL_REPO", None)
            env2["BMAD_REPO_URL"] = str(remote_repo)
            env2["BMAD_REPO_BRANCH"] = "main"
            env2["BMAD_CACHE_ROOT"] = str(cache_root) + "\\"
            env2["BMAD_BIN_DIR"] = str(tmp_path / "isolated-bin-2")
            env2["BMAD_SKIP_USER_PATH"] = "1"

            # Initial clone
            p_clone = subprocess.run(
                ["cmd.exe", "/c", str(BOOTSTRAP_CMD), str(proj2), "--mode", "committed", "--non-interactive", "--no-shim", "--registry", str(registry)],
                env=env2,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(p_clone.returncode, 0, msg=p_clone.stdout + p_clone.stderr)
            self.assertTrue((cache_root / "repo" / ".git").exists())

            # Commit update to remote and fast-forward pull
            pol = remote_repo / "customization" / "policies" / "subagent-models.md"
            pol.write_text(pol.read_text(encoding="utf-8") + "\n<!-- remote-v2 -->\n", encoding="utf-8")
            run_git(remote_repo, "add", "-A")
            run_git(remote_repo, "commit", "-m", "update policy")

            p_pull = subprocess.run(
                ["cmd.exe", "/c", str(BOOTSTRAP_CMD), str(proj2), "--non-interactive", "--no-shim", "--registry", str(registry)],
                env=env2,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(p_pull.returncode, 0, msg=p_pull.stdout + p_pull.stderr)
            self.assertIn("remote-v2", (proj2 / "_bmad" / "custom" / "policies" / "subagent-models.md").read_text(encoding="utf-8"))

            # --offline succeeds even when remote is unreachable/deleted
            env2["BMAD_REPO_URL"] = str(tmp_path / "does-not-exist-remote")
            p_off = subprocess.run(
                ["cmd.exe", "/c", str(BOOTSTRAP_CMD), str(proj2), "--offline", "--non-interactive", "--no-shim", "--registry", str(registry)],
                env=env2,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(p_off.returncode, 0, msg=p_off.stdout + p_off.stderr)
            self.assertIn("Offline mode", p_off.stdout)

    def test_ado_sync_url_parsing_and_discover(self) -> None:
        mod = _load_module("sync_stories_to_ado", ADO_SYNC_SCRIPT)
        self.assertEqual(
            mod.parse_ado_remote_url("https://dev.azure.com/ExampleOrg/MyProject/_git/MyRepo"),
            ("https://dev.azure.com/ExampleOrg", "MyProject"),
        )
        self.assertEqual(
            mod.parse_ado_remote_url("https://dev.azure.com/ExampleOrg/_git/SingleRepoProj"),
            ("https://dev.azure.com/ExampleOrg", "SingleRepoProj"),
        )
        self.assertEqual(
            mod.parse_ado_remote_url("https://user@dev.azure.com/ExampleOrg/Team%20One/_git/Repo"),
            ("https://dev.azure.com/ExampleOrg", "Team One"),
        )
        self.assertEqual(
            mod.parse_ado_remote_url("https://ExampleOrg.visualstudio.com/LegacyProj/_git/Repo"),
            ("https://dev.azure.com/ExampleOrg", "LegacyProj"),
        )
        self.assertEqual(
            mod.parse_ado_remote_url("https://ExampleOrg.visualstudio.com/_git/ShortProj"),
            ("https://dev.azure.com/ExampleOrg", "ShortProj"),
        )
        self.assertEqual(
            mod.parse_ado_remote_url("git@ssh.dev.azure.com:v3/ExampleOrg/SshProj/Repo"),
            ("https://dev.azure.com/ExampleOrg", "SshProj"),
        )

        # Verify --discover --json works on an empty store with zero network calls
        with tempfile.TemporaryDirectory(prefix="ado-discover-") as tmp:
            proj = Path(tmp)
            (proj / "_bmad-output").mkdir()
            proc = subprocess.run(
                [sys.executable, str(ADO_SYNC_SCRIPT), "--project-root", str(proj), "--discover", "--json"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
            payload = json.loads(proc.stdout)
            self.assertEqual(payload["total"], 0)

    def test_legacy_skills_lock_cleanup_modes_and_preservation(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bmad-test-lock-") as tmp:
            tmp_path = Path(tmp)
            tpl = tmp_path / "tpl"
            _copy_minimal_template(tpl, include_extra_skill=True)
            # Add a retired.toml inside the minimal template's bmad skill to exercise retired-name stripping
            (tpl / "upstream" / "skills" / "bmad" / "retired.toml").write_text(
                'renamed = [{ from = "bmad-help", to = "bmad" }]\nremoved = ["bmad-ux"]\n',
                encoding="utf-8",
            )
            registry = tmp_path / "registry.json"

            # 1. Local mode + untracked skills-lock.json with only BMad/retired/dangling entries -> deleted cleanly
            proj1 = tmp_path / "LocalUntrackedLock"
            proj1.mkdir()
            init_git_repo(proj1)
            (proj1 / "skills-lock.json").write_text(
                json.dumps(
                    {
                        "version": 2,
                        "skills": {
                            "bmad": {"source": "bmad-code-org/BMAD-METHOD"},
                            "bmad-ux": {"source": "bmad-code-org/BMAD-METHOD"},
                            "bmad-help": {"source": "bmad-code-org/BMAD-METHOD"},
                            "bmod-founder": {"source": "bmad-code-org/BMAD-METHOD"},
                        },
                    },
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
            r1 = run_installer(
                str(proj1),
                "--template-root",
                str(tpl),
                "--mode",
                "local",
                "--non-interactive",
                "--no-shim",
                "--registry",
                str(registry),
            )
            self.assertEqual(r1.returncode, 0, msg=r1.stdout + r1.stderr)
            self.assertFalse((proj1 / "skills-lock.json").exists())
            self.assertIn("Removed obsolete skills-lock.json", r1.stdout)
            self.assertEqual(run_git(proj1, "status", "--porcelain").stdout.strip(), "")

            # 2. Mixed skills-lock.json: preserves non-BMad skills AND installed unmanaged BMad skills
            proj2 = tmp_path / "MixedLock"
            proj2.mkdir()
            init_git_repo(proj2)
            unmanaged = proj2 / ".agents" / "skills" / "bmad-founder-agent-advisor"
            unmanaged.mkdir(parents=True)
            (unmanaged / "SKILL.md").write_text("---\nname: bmad-founder-agent-advisor\n---\n", encoding="utf-8")
            (proj2 / "skills-lock.json").write_text(
                json.dumps(
                    {
                        "version": 2,
                        "skills": {
                            "bmad": {"source": "bmad-code-org/BMAD-METHOD"},
                            "bmad-ux": {"source": "bmad-code-org/BMAD-METHOD"},
                            "bmad-founder-agent-advisor": {"source": "bmad-code-org/BMAD-METHOD/skills/founder"},
                            "playwright-skill": {"source": "example/playwright-skill"},
                        },
                    },
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
            r2 = run_installer(
                str(proj2),
                "--template-root",
                str(tpl),
                "--mode",
                "committed",
                "--non-interactive",
                "--no-shim",
                "--registry",
                str(registry),
            )
            self.assertEqual(r2.returncode, 0, msg=r2.stdout + r2.stderr)
            self.assertTrue((proj2 / "skills-lock.json").is_file())
            remaining = json.loads((proj2 / "skills-lock.json").read_text(encoding="utf-8"))
            self.assertEqual(sorted(remaining["skills"].keys()), ["bmad-founder-agent-advisor", "playwright-skill"])
            self.assertIn("Pruned 2 template-managed entries", r2.stdout)

            # 3. Local mode + git-tracked skills-lock.json -> untouched (zero git diff), prints notice
            proj3 = tmp_path / "LocalTrackedLock"
            proj3.mkdir()
            init_git_repo(proj3)
            tracked_content = (
                json.dumps({"version": 2, "skills": {"bmad": {"source": "bmad-code-org/BMAD-METHOD"}}}, indent=2)
                + "\n"
            )
            (proj3 / "skills-lock.json").write_text(tracked_content, encoding="utf-8")
            run_git(proj3, "add", "skills-lock.json")
            run_git(proj3, "commit", "-m", "track skills-lock")
            r3 = run_installer(
                str(proj3),
                "--template-root",
                str(tpl),
                "--mode",
                "local",
                "--non-interactive",
                "--no-shim",
                "--registry",
                str(registry),
            )
            self.assertEqual(r3.returncode, 0, msg=r3.stdout + r3.stderr)
            self.assertEqual((proj3 / "skills-lock.json").read_text(encoding="utf-8"), tracked_content)
            self.assertIn("git-tracked in local mode", r3.stdout)
            self.assertEqual(run_git(proj3, "status", "--porcelain").stdout.strip(), "")

            # 4. Switching that same repo to committed mode cleans up the tracked skills-lock.json
            r4 = run_installer(
                str(proj3),
                "--template-root",
                str(tpl),
                "--mode",
                "committed",
                "--non-interactive",
                "--no-shim",
                "--registry",
                str(registry),
            )
            self.assertEqual(r4.returncode, 0, msg=r4.stdout + r4.stderr)
            self.assertFalse((proj3 / "skills-lock.json").exists())

    def test_prompt_local_rules_target_interactive_flows_and_eof(self) -> None:
        dummy = Path("C:/example/repo")

        # 1. Empty input (Enter) -> agents; prompt mentions [Y/n] and git status
        out = io.StringIO()
        with patch("builtins.input", side_effect=[""]) as mock_in, redirect_stdout(out):
            self.assertEqual(install_mod.prompt_local_rules_target(dummy), "agents")
        self.assertIn("git status", out.getvalue())
        self.assertIn("[Y/n]", mock_in.call_args_list[0].args[0])

        # 2. Explicit y / invalid then yes -> agents with re-prompt hint
        out = io.StringIO()
        with patch("builtins.input", side_effect=["maybe", "yes"]), redirect_stdout(out):
            self.assertEqual(install_mod.prompt_local_rules_target(dummy), "agents")
        self.assertIn("Please enter y (yes) or n (no).", out.getvalue())

        # 3. EOFError at prompt 1 -> agents
        with patch("builtins.input", side_effect=EOFError()), redirect_stdout(io.StringIO()):
            self.assertEqual(install_mod.prompt_local_rules_target(dummy), "agents")

        # 4. n -> invalid -> y -> copilot; prompt 2 mentions [y/N]
        out = io.StringIO()
        with patch("builtins.input", side_effect=["n", "wat", "y"]) as mock_in, redirect_stdout(out):
            self.assertEqual(install_mod.prompt_local_rules_target(dummy), "copilot")
        self.assertIn("Please enter y (yes) or n (no).", out.getvalue())
        self.assertIn("bmad-template.instructions.md", out.getvalue())
        self.assertIn("[y/N]", mock_in.call_args_list[1].args[0])

        # 4b. prev_managed_agents=True wording notes removing the managed block from AGENTS.md
        out_sw = io.StringIO()
        with patch("builtins.input", side_effect=["n", "y"]), redirect_stdout(out_sw):
            self.assertEqual(install_mod.prompt_local_rules_target(dummy, prev_managed_agents=True), "copilot")
        self.assertIn("remove the previously managed block from AGENTS.md", out_sw.getvalue())
        self.assertNotIn("keep AGENTS.md untouched", out_sw.getvalue())

        # 5. n -> Enter / n -> n / n -> EOFError -> none
        for second in ("", "n", EOFError()):
            answers = ["n", second]
            with patch("builtins.input", side_effect=answers), redirect_stdout(io.StringIO()):
                self.assertEqual(install_mod.prompt_local_rules_target(dummy), "none")

        # 6. _stdin_is_interactive handles None and closed streams safely without crashing
        with patch.object(sys, "stdin", None):
            self.assertFalse(install_mod._stdin_is_interactive())
        closed_buf = io.StringIO()
        closed_buf.close()
        with patch.object(sys, "stdin", closed_buf):
            self.assertFalse(install_mod._stdin_is_interactive())

        # End-to-end interactive cmd_install flows with mocked TTY
        with tempfile.TemporaryDirectory(prefix="bmad-test-tty-") as tmp:
            tmp_path = Path(tmp)
            tpl = tmp_path / "tpl"
            _copy_minimal_template(tpl, include_extra_skill=False)
            registry = tmp_path / "registry.json"
            original_agents = "# Upstream Rules\nKeep intact.\n"

            class _FakeTTY:
                def isatty(self) -> bool:
                    return True

            def _make_tracked_repo(name: str) -> Path:
                p = tmp_path / name
                p.mkdir()
                init_git_repo(p)
                (p / "AGENTS.md").write_text(original_agents, encoding="utf-8")
                run_git(p, "add", "AGENTS.md")
                run_git(p, "commit", "-m", "initial")
                return p

            # TTY: tracked AGENTS.md + Enter -> agents (not excluded)
            p_agents = _make_tracked_repo("TtyAgents")
            with (
                patch.object(sys, "stdin", _FakeTTY()),
                patch("builtins.input", side_effect=[""]),
                redirect_stdout(io.StringIO()),
            ):
                rc = install_mod.cmd_install(
                    tpl, p_agents, mode_arg="local", project_name_arg=None, non_interactive=False, no_shim=True, registry_path=registry
                )
            self.assertEqual(rc, 0)
            self.assertIn("<!-- bmad-template:start -->", (p_agents / "AGENTS.md").read_text(encoding="utf-8"))
            self.assertFalse((p_agents / ".github" / "instructions" / "bmad-template.instructions.md").exists())
            self.assertNotIn("/AGENTS.md", (p_agents / ".git" / "info" / "exclude").read_text(encoding="utf-8"))
            st_a = json.loads((p_agents / "_bmad" / ".bmad-template-state.json").read_text(encoding="utf-8"))
            self.assertEqual(st_a["local_rules_target"], "agents")
            self.assertEqual(st_a["local_rules_file"], "AGENTS.md")

            # TTY: tracked AGENTS.md + n then y -> copilot (AGENTS.md untouched)
            p_cop = _make_tracked_repo("TtyCopilot")
            with (
                patch.object(sys, "stdin", _FakeTTY()),
                patch("builtins.input", side_effect=["n", "y"]),
                redirect_stdout(io.StringIO()),
            ):
                rc = install_mod.cmd_install(
                    tpl, p_cop, mode_arg="local", project_name_arg=None, non_interactive=False, no_shim=True, registry_path=registry
                )
            self.assertEqual(rc, 0)
            self.assertEqual((p_cop / "AGENTS.md").read_text(encoding="utf-8"), original_agents)
            self.assertTrue((p_cop / ".github" / "instructions" / "bmad-template.instructions.md").is_file())
            self.assertEqual(run_git(p_cop, "status", "--porcelain").stdout.strip(), "")
            st_c = json.loads((p_cop / "_bmad" / ".bmad-template-state.json").read_text(encoding="utf-8"))
            self.assertEqual(st_c["local_rules_target"], "copilot")
            self.assertEqual(st_c["local_rules_file"], ".github/instructions/bmad-template.instructions.md")

            # Re-sync on TTY with saved "copilot" MUST NOT prompt again
            with (
                patch.object(sys, "stdin", _FakeTTY()),
                patch("builtins.input", side_effect=AssertionError("should not prompt on re-sync")),
                redirect_stdout(io.StringIO()),
            ):
                rc = install_mod.cmd_install(
                    tpl, p_cop, mode_arg=None, project_name_arg=None, non_interactive=False, no_shim=True, registry_path=registry
                )
            self.assertEqual(rc, 0)
            self.assertEqual((p_cop / "AGENTS.md").read_text(encoding="utf-8"), original_agents)

            # TTY: tracked AGENTS.md + n then Enter -> none (AGENTS.md untouched, no Copilot file)
            p_none = _make_tracked_repo("TtyNone")
            with (
                patch.object(sys, "stdin", _FakeTTY()),
                patch("builtins.input", side_effect=["n", ""]),
                redirect_stdout(io.StringIO()),
            ):
                rc = install_mod.cmd_install(
                    tpl, p_none, mode_arg="local", project_name_arg=None, non_interactive=False, no_shim=True, registry_path=registry
                )
            self.assertEqual(rc, 0)
            self.assertEqual((p_none / "AGENTS.md").read_text(encoding="utf-8"), original_agents)
            self.assertFalse((p_none / ".github" / "instructions" / "bmad-template.instructions.md").exists())
            self.assertEqual(run_git(p_none, "status", "--porcelain").stdout.strip(), "")
            st_n = json.loads((p_none / "_bmad" / ".bmad-template-state.json").read_text(encoding="utf-8"))
            self.assertEqual(st_n["local_rules_target"], "none")
            self.assertIsNone(st_n["local_rules_file"])

            # TTY: absent/untracked AGENTS.md MUST NOT prompt
            p_untracked = tmp_path / "TtyUntracked"
            p_untracked.mkdir()
            init_git_repo(p_untracked)
            (p_untracked / "README.md").write_text("# Hi\n", encoding="utf-8")
            run_git(p_untracked, "add", "README.md")
            run_git(p_untracked, "commit", "-m", "init")
            with (
                patch.object(sys, "stdin", _FakeTTY()),
                patch("builtins.input", side_effect=AssertionError("should not prompt for untracked AGENTS.md")),
                redirect_stdout(io.StringIO()),
            ):
                rc = install_mod.cmd_install(
                    tpl, p_untracked, mode_arg="local", project_name_arg=None, non_interactive=False, no_shim=True, registry_path=registry
                )
            self.assertEqual(rc, 0)
            self.assertTrue((p_untracked / "AGENTS.md").is_file())
            self.assertIn("/AGENTS.md", (p_untracked / ".git" / "info" / "exclude").read_text(encoding="utf-8"))
            self.assertEqual(run_git(p_untracked, "status", "--porcelain").stdout.strip(), "")

            # TTY: explicit --local-rules MUST NOT prompt even for tracked AGENTS.md
            p_explicit = _make_tracked_repo("TtyExplicit")
            with (
                patch.object(sys, "stdin", _FakeTTY()),
                patch("builtins.input", side_effect=AssertionError("should not prompt when --local-rules passed")),
                redirect_stdout(io.StringIO()),
            ):
                rc = install_mod.cmd_install(
                    tpl,
                    p_explicit,
                    mode_arg="local",
                    local_rules_arg="none",
                    project_name_arg=None,
                    non_interactive=False,
                    no_shim=True,
                    registry_path=registry,
                )
            self.assertEqual(rc, 0)
            self.assertEqual((p_explicit / "AGENTS.md").read_text(encoding="utf-8"), original_agents)

            # TTY: non_interactive=True MUST suppress prompt_local_rules_target and default to "agents"
            p_nonint_tty = _make_tracked_repo("TtyNonInteractive")
            with (
                patch.object(sys, "stdin", _FakeTTY()),
                patch("builtins.input", side_effect=AssertionError("should not prompt when non_interactive=True")),
                redirect_stdout(io.StringIO()),
            ):
                rc = install_mod.cmd_install(
                    tpl,
                    p_nonint_tty,
                    mode_arg="local",
                    project_name_arg=None,
                    non_interactive=True,
                    no_shim=True,
                    registry_path=registry,
                )
            self.assertEqual(rc, 0)
            self.assertIn("<!-- bmad-template:start -->", (p_nonint_tty / "AGENTS.md").read_text(encoding="utf-8"))
            st_ni = json.loads((p_nonint_tty / "_bmad" / ".bmad-template-state.json").read_text(encoding="utf-8"))
            self.assertEqual(st_ni["local_rules_target"], "agents")

            # TTY: combined mode_arg=None flow (select "2" local -> "n" -> "y" copilot)
            p_combined = _make_tracked_repo("TtyCombinedModeAndRules")
            with (
                patch.object(sys, "stdin", _FakeTTY()),
                patch("builtins.input", side_effect=["2", "n", "y"]),
                redirect_stdout(io.StringIO()),
            ):
                rc = install_mod.cmd_install(
                    tpl,
                    p_combined,
                    mode_arg=None,
                    project_name_arg=None,
                    non_interactive=False,
                    no_shim=True,
                    registry_path=registry,
                )
            self.assertEqual(rc, 0)
            self.assertEqual((p_combined / "AGENTS.md").read_text(encoding="utf-8"), original_agents)
            self.assertTrue((p_combined / ".github" / "instructions" / "bmad-template.instructions.md").is_file())

    def test_local_rules_flags_validation_committed_warning_switching_and_scoped_cleanup(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bmad-test-rules-matrix-") as tmp:
            tmp_path = Path(tmp)
            tpl = tmp_path / "tpl"
            _copy_minimal_template(tpl, include_extra_skill=False)
            registry = tmp_path / "registry.json"

            # 1. Invalid --local-rules value -> argparse exit 2, no files modified
            p_bad = tmp_path / "InvalidFlag"
            p_bad.mkdir()
            bad = run_installer(
                str(p_bad), "--mode", "local", "--local-rules", "invalid", "--non-interactive", "--no-shim", "--registry", str(registry), template_root=tpl
            )
            self.assertEqual(bad.returncode, 2)
            self.assertIn("--local-rules", bad.stderr)
            self.assertEqual(list(p_bad.iterdir()), [])

            # 2. --local-rules in committed mode (both fresh install and update) -> stderr warning, ignored, writes AGENTS.md, exit 0
            p_com = tmp_path / "CommittedWarn"
            p_com.mkdir()
            init_git_repo(p_com)
            warn = run_installer(
                str(p_com), "--mode", "committed", "--local-rules", "copilot", "--non-interactive", "--no-shim", "--registry", str(registry), template_root=tpl
            )
            self.assertEqual(warn.returncode, 0, msg=warn.stdout + warn.stderr)
            self.assertIn("Warning: --local-rules copilot is ignored in committed mode", warn.stderr)
            self.assertIn("<!-- bmad-template:start -->", (p_com / "AGENTS.md").read_text(encoding="utf-8"))
            self.assertFalse((p_com / ".github" / "instructions" / "bmad-template.instructions.md").exists())
            st_com = json.loads((p_com / "_bmad" / ".bmad-template-state.json").read_text(encoding="utf-8"))
            self.assertIsNone(st_com["local_rules_target"])
            self.assertIsNone(st_com["local_rules_file"])

            # Updating an already-installed committed project with --local-rules (without --mode) also warns and ignores
            warn_upd = run_installer(
                str(p_com), "--local-rules", "none", "--non-interactive", "--no-shim", "--registry", str(registry), template_root=tpl
            )
            self.assertEqual(warn_upd.returncode, 0, msg=warn_upd.stdout + warn_upd.stderr)
            self.assertIn("Warning: --local-rules none is ignored in committed mode", warn_upd.stderr)
            self.assertIn("<!-- bmad-template:start -->", (p_com / "AGENTS.md").read_text(encoding="utf-8"))

            # Doctor omits local_rules in committed mode, and warns when --local-rules is passed to non-install subcommands
            doc_com = run_installer("doctor", str(p_com), "--local-rules", "copilot", "--no-shim", "--registry", str(registry), template_root=tpl)
            self.assertEqual(doc_com.returncode, 0, msg=doc_com.stdout + doc_com.stderr)
            self.assertNotIn("local_rules=", doc_com.stdout)
            self.assertIn("Warning: --local-rules copilot is ignored for 'doctor'", doc_com.stderr)

            # 3. Non-TTY fresh tracked AGENTS.md WITHOUT --non-interactive defaults to "agents" without hanging
            p_nontty = tmp_path / "NonTtyTracked"
            p_nontty.mkdir()
            init_git_repo(p_nontty)
            (p_nontty / "AGENTS.md").write_text("# Tracked\n", encoding="utf-8")
            run_git(p_nontty, "add", "AGENTS.md")
            run_git(p_nontty, "commit", "-m", "init")
            nontty = run_installer(str(p_nontty), "--mode", "local", "--no-shim", "--registry", str(registry), template_root=tpl)
            self.assertEqual(nontty.returncode, 0, msg=nontty.stdout + nontty.stderr)
            self.assertIn("<!-- bmad-template:start -->", (p_nontty / "AGENTS.md").read_text(encoding="utf-8"))
            self.assertNotIn("/AGENTS.md", (p_nontty / ".git" / "info" / "exclude").read_text(encoding="utf-8"))

            # 4. Untracked/absent AGENTS.md: explicit copilot / none honored, target switches clean up & preserve unrelated .github files
            p_sw = tmp_path / "SwitchUntracked"
            p_sw.mkdir()
            init_git_repo(p_sw)
            (p_sw / ".github" / "workflows").mkdir(parents=True)
            ci_file = p_sw / ".github" / "workflows" / "ci.yml"
            ci_file.write_text("name: CI\n", encoding="utf-8")
            run_git(p_sw, "add", ".github/workflows/ci.yml")
            run_git(p_sw, "commit", "-m", "init")
            local_instr = p_sw / ".github" / "instructions" / "bmad-template.instructions.md"

            # Start with absent AGENTS.md + --local-rules copilot
            r_cop = run_installer(
                str(p_sw), "--mode", "local", "--local-rules", "copilot", "--non-interactive", "--no-shim", "--registry", str(registry), template_root=tpl
            )
            self.assertEqual(r_cop.returncode, 0, msg=r_cop.stdout + r_cop.stderr)
            self.assertFalse((p_sw / "AGENTS.md").exists())
            self.assertTrue(local_instr.is_file())
            self.assertEqual(run_git(p_sw, "status", "--porcelain").stdout.strip(), "")

            # Switch copilot -> agents: deletes Copilot file, prunes empty .github/instructions, preserves .github/workflows/ci.yml
            r_ag = run_installer(
                str(p_sw), "--mode", "local", "--local-rules", "agents", "--non-interactive", "--no-shim", "--registry", str(registry), template_root=tpl
            )
            self.assertEqual(r_ag.returncode, 0, msg=r_ag.stdout + r_ag.stderr)
            self.assertFalse(local_instr.exists())
            self.assertFalse((p_sw / ".github" / "instructions").exists())
            self.assertTrue(ci_file.is_file())
            self.assertTrue((p_sw / "AGENTS.md").is_file())
            ex_ag = (p_sw / ".git" / "info" / "exclude").read_text(encoding="utf-8")
            self.assertIn("/AGENTS.md", ex_ag)
            self.assertNotIn("bmad-template.instructions.md", ex_ag)
            self.assertEqual(run_git(p_sw, "status", "--porcelain").stdout.strip(), "")

            # Switch agents -> none: deletes empty untracked AGENTS.md & drops /AGENTS.md from exclude
            r_no = run_installer(
                str(p_sw), "--mode", "local", "--local-rules", "none", "--non-interactive", "--no-shim", "--registry", str(registry), template_root=tpl
            )
            self.assertEqual(r_no.returncode, 0, msg=r_no.stdout + r_no.stderr)
            self.assertFalse((p_sw / "AGENTS.md").exists())
            self.assertFalse(local_instr.exists())
            ex_no = (p_sw / ".git" / "info" / "exclude").read_text(encoding="utf-8")
            self.assertNotIn("/AGENTS.md", ex_no)
            self.assertNotIn("bmad-template.instructions.md", ex_no)
            self.assertEqual(run_git(p_sw, "status", "--porcelain").stdout.strip(), "")

            # 5. Scoped AGENTS.md cleanup: fresh local copilot/none install + uninstall MUST NOT strip an upstream repo's own managed block
            for chosen in ("copilot", "none"):
                p_up = tmp_path / f"UpstreamOwnedBlock_{chosen}"
                p_up.mkdir()
                init_git_repo(p_up)
                upstream_agents = (
                    "# Upstream Repo\n\n"
                    "<!-- bmad-template:start -->\nUpstream committed rules\n<!-- bmad-template:end -->\n"
                )
                (p_up / "AGENTS.md").write_text(upstream_agents, encoding="utf-8")
                run_git(p_up, "add", "AGENTS.md")
                run_git(p_up, "commit", "-m", "upstream committed bmad-template block")

                r_in = run_installer(
                    str(p_up), "--mode", "local", "--local-rules", chosen, "--non-interactive", "--no-shim", "--registry", str(registry), template_root=tpl
                )
                self.assertEqual(r_in.returncode, 0, msg=r_in.stdout + r_in.stderr)
                self.assertEqual((p_up / "AGENTS.md").read_text(encoding="utf-8"), upstream_agents)
                self.assertEqual(run_git(p_up, "status", "--porcelain").stdout.strip(), "")

                r_un = run_installer("uninstall", str(p_up), "--no-shim", "--registry", str(registry), template_root=tpl)
                self.assertEqual(r_un.returncode, 0, msg=r_un.stdout + r_un.stderr)
                self.assertEqual((p_up / "AGENTS.md").read_text(encoding="utf-8"), upstream_agents)
                self.assertEqual(run_git(p_up, "status", "--porcelain").stdout.strip(), "")

            # 6. Direct apply_shared_rules cleanup when only legacy prev_local_rules_file="AGENTS.md" is passed
            p_direct = tmp_path / "DirectLegacyAgentsFile"
            p_direct.mkdir()
            (p_direct / "AGENTS.md").write_text(
                "# Keep\n\n<!-- bmad-template:start -->\nold rules\n<!-- bmad-template:end -->\n",
                encoding="utf-8",
            )
            rel, excl = install_mod.apply_shared_rules(
                p_direct,
                "new rules",
                mode="local",
                local_rules_target="none",
                prev_mode="local",
                prev_local_rules_target=None,
                prev_local_rules_file="AGENTS.md",
            )
            self.assertIsNone(rel)
            self.assertFalse(excl)
            self.assertEqual((p_direct / "AGENTS.md").read_text(encoding="utf-8"), "# Keep\n")

            # 6b. apply_shared_rules fails fast with ValueError on invalid mode or local_rules_target
            with self.assertRaises(ValueError):
                install_mod.apply_shared_rules(p_direct, "rules", mode="invalid")
            with self.assertRaises(ValueError):
                install_mod.apply_shared_rules(p_direct, "rules", mode="local", local_rules_target="bogus")

            # 7. Tracked LF-only AGENTS.md with BOM and extra blank lines restores byte-for-byte on cleanup/uninstall
            p_lf = tmp_path / "TrackedLfBom"
            p_lf.mkdir()
            init_git_repo(p_lf)
            run_git(p_lf, "config", "core.autocrlf", "false")
            lf_bom_bytes = b"\xef\xbb\xbf# LF Header\n\n\n\nSection 2\n"
            (p_lf / "AGENTS.md").write_bytes(lf_bom_bytes)
            run_git(p_lf, "add", "AGENTS.md")
            run_git(p_lf, "commit", "-m", "track LF BOM agents")

            self.assertEqual(
                run_installer(str(p_lf), "--mode", "local", "--local-rules", "agents", "--non-interactive", "--no-shim", "--registry", str(registry), template_root=tpl).returncode,
                0,
            )
            injected_bytes = (p_lf / "AGENTS.md").read_bytes()
            self.assertTrue(injected_bytes.startswith(b"\xef\xbb\xbf"))
            self.assertNotIn(b"\r\n", injected_bytes)

            # Uninstall from local+agents on tracked non-empty AGENTS.md restores exact LF+BOM bytes & clean git status
            un_lf = run_installer("uninstall", str(p_lf), "--no-shim", "--registry", str(registry), template_root=tpl)
            self.assertEqual(un_lf.returncode, 0, msg=un_lf.stdout + un_lf.stderr)
            self.assertEqual((p_lf / "AGENTS.md").read_bytes(), lf_bom_bytes)
            self.assertEqual(run_git(p_lf, "status", "--porcelain").stdout.strip(), "")

            # 8. Tracked managed-only AGENTS.md stays on disk as "" (never unlinked) on target switch / uninstall
            p_monly = tmp_path / "TrackedManagedOnly"
            p_monly.mkdir()
            init_git_repo(p_monly)
            (p_monly / "AGENTS.md").write_text("", encoding="utf-8")
            run_git(p_monly, "add", "AGENTS.md")
            run_git(p_monly, "commit", "-m", "track empty agents")
            self.assertEqual(
                run_installer(str(p_monly), "--mode", "local", "--local-rules", "agents", "--non-interactive", "--no-shim", "--registry", str(registry), template_root=tpl).returncode,
                0,
            )
            self.assertEqual(
                run_installer(str(p_monly), "--mode", "local", "--local-rules", "none", "--non-interactive", "--no-shim", "--registry", str(registry), template_root=tpl).returncode,
                0,
            )
            self.assertTrue((p_monly / "AGENTS.md").is_file())
            self.assertEqual((p_monly / "AGENTS.md").read_text(encoding="utf-8"), "")

            # 9. Pre-existing untracked AGENTS.md with user content & fresh --local-rules none on absent AGENTS.md
            p_pre_un = tmp_path / "PreexistingUntrackedAgents"
            p_pre_un.mkdir()
            init_git_repo(p_pre_un)
            (p_pre_un / "AGENTS.md").write_text("# Local User Notes\n", encoding="utf-8")
            self.assertEqual(
                run_installer(str(p_pre_un), "--mode", "local", "--non-interactive", "--no-shim", "--registry", str(registry), template_root=tpl).returncode,
                0,
            )
            self.assertIn("/AGENTS.md", (p_pre_un / ".git" / "info" / "exclude").read_text(encoding="utf-8"))
            self.assertEqual(
                run_installer(str(p_pre_un), "--mode", "local", "--local-rules", "none", "--non-interactive", "--no-shim", "--registry", str(registry), template_root=tpl).returncode,
                0,
            )
            self.assertEqual((p_pre_un / "AGENTS.md").read_text(encoding="utf-8"), "# Local User Notes\n")
            self.assertNotIn("/AGENTS.md", (p_pre_un / ".git" / "info" / "exclude").read_text(encoding="utf-8"))

            p_absent_none = tmp_path / "AbsentAgentsNone"
            p_absent_none.mkdir()
            init_git_repo(p_absent_none)
            self.assertEqual(
                run_installer(str(p_absent_none), "--mode", "local", "--local-rules", "none", "--non-interactive", "--no-shim", "--registry", str(registry), template_root=tpl).returncode,
                0,
            )
            self.assertFalse((p_absent_none / "AGENTS.md").exists())
            self.assertFalse((p_absent_none / ".github" / "instructions" / "bmad-template.instructions.md").exists())

            # 10. Windows case-insensitive tracked agents.md detection
            if sys.platform == "win32":
                p_case = tmp_path / "LowercaseTrackedAgents"
                p_case.mkdir()
                init_git_repo(p_case)
                (p_case / "agents.md").write_text("# lowercase tracked\n", encoding="utf-8")
                run_git(p_case, "add", "agents.md")
                run_git(p_case, "commit", "-m", "track lowercase agents.md")
                self.assertTrue(install_mod.is_git_tracked(p_case, "AGENTS.md"))

            # 11. Symlinked AGENTS.md cleanup symmetry (when OS permits symlink creation)
            p_sym = tmp_path / "SymlinkAgents"
            p_sym.mkdir()
            sym_target = tmp_path / "real_agents.md"
            sym_target.write_text("# Real Target\n", encoding="utf-8")
            try:
                (p_sym / "AGENTS.md").symlink_to(sym_target)
            except OSError:
                pass
            else:
                install_mod.apply_shared_rules(p_sym, "sym rules", mode="local", local_rules_target="agents")
                self.assertIn("<!-- bmad-template:start -->", sym_target.read_text(encoding="utf-8"))
                install_mod.apply_shared_rules(
                    p_sym, "sym rules", mode="local", local_rules_target="none", prev_mode="local", prev_local_rules_target="agents"
                )
                self.assertTrue((p_sym / "AGENTS.md").is_symlink())
                self.assertEqual(sym_target.read_text(encoding="utf-8"), "# Real Target\n")

    def test_local_rules_legacy_state_inference_and_update_all(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bmad-test-legacy-rules-") as tmp:
            tmp_path = Path(tmp)
            tpl = tmp_path / "tpl"
            _copy_minimal_template(tpl, include_extra_skill=False)
            registry = tmp_path / "registry.json"
            original_agents = "# Tracked Upstream Rules\n"

            def _make_tracked(name: str) -> Path:
                p = tmp_path / name
                p.mkdir()
                init_git_repo(p)
                (p / "AGENTS.md").write_text(original_agents, encoding="utf-8")
                run_git(p, "add", "AGENTS.md")
                run_git(p, "commit", "-m", "init")
                return p

            p_legacy = _make_tracked("LegacyCopilot")
            p_agents = _make_tracked("SavedAgents")
            p_none = _make_tracked("SavedNone")

            # Install each repo
            self.assertEqual(
                run_installer(
                    str(p_legacy), "--mode", "local", "--local-rules", "copilot", "--non-interactive", "--no-shim", "--registry", str(registry), template_root=tpl
                ).returncode,
                0,
            )
            # Simulate pre-change state file (no local_rules_target key, only local_rules_file)
            legacy_state_path = p_legacy / "_bmad" / ".bmad-template-state.json"
            legacy_state = json.loads(legacy_state_path.read_text(encoding="utf-8"))
            legacy_state.pop("local_rules_target", None)
            self.assertEqual(legacy_state["local_rules_file"], ".github/instructions/bmad-template.instructions.md")
            legacy_state_path.write_text(json.dumps(legacy_state, indent=2) + "\n", encoding="utf-8")

            self.assertEqual(
                run_installer(
                    str(p_agents), "--mode", "local", "--local-rules", "agents", "--non-interactive", "--no-shim", "--registry", str(registry), template_root=tpl
                ).returncode,
                0,
            )
            self.assertEqual(
                run_installer(
                    str(p_none), "--mode", "local", "--local-rules", "none", "--non-interactive", "--no-shim", "--registry", str(registry), template_root=tpl
                ).returncode,
                0,
            )

            # Mutate customization/agents-rules.md and run update-all
            rules_file = tpl / "customization" / "agents-rules.md"
            rules_file.write_text(rules_file.read_text(encoding="utf-8") + "\n- Updated shared rule marker.\n", encoding="utf-8")

            upd = run_installer("update-all", "--no-shim", "--registry", str(registry), template_root=tpl)
            self.assertEqual(upd.returncode, 0, msg=upd.stdout + upd.stderr)

            # Legacy repo inferred copilot: AGENTS.md untouched, Copilot file updated, state migrated
            self.assertEqual((p_legacy / "AGENTS.md").read_text(encoding="utf-8"), original_agents)
            self.assertIn(
                "Updated shared rule marker.",
                (p_legacy / ".github" / "instructions" / "bmad-template.instructions.md").read_text(encoding="utf-8"),
            )
            self.assertEqual(run_git(p_legacy, "status", "--porcelain").stdout.strip(), "")
            st_leg = json.loads(legacy_state_path.read_text(encoding="utf-8"))
            self.assertEqual(st_leg["local_rules_target"], "copilot")

            # Saved agents repo got updated managed block in AGENTS.md
            self.assertIn("Updated shared rule marker.", (p_agents / "AGENTS.md").read_text(encoding="utf-8"))
            self.assertFalse((p_agents / ".github" / "instructions" / "bmad-template.instructions.md").exists())

            # Saved none repo stayed untouched with no Copilot file
            self.assertEqual((p_none / "AGENTS.md").read_text(encoding="utf-8"), original_agents)
            self.assertFalse((p_none / ".github" / "instructions" / "bmad-template.instructions.md").exists())
            self.assertEqual(run_git(p_none, "status", "--porcelain").stdout.strip(), "")

            # Explicit --local-rules agents overrides legacy/saved copilot
            ov = run_installer(
                str(p_legacy), "--local-rules", "agents", "--non-interactive", "--no-shim", "--registry", str(registry), template_root=tpl
            )
            self.assertEqual(ov.returncode, 0, msg=ov.stdout + ov.stderr)
            self.assertIn("Updated shared rule marker.", (p_legacy / "AGENTS.md").read_text(encoding="utf-8"))
            self.assertFalse((p_legacy / ".github" / "instructions" / "bmad-template.instructions.md").exists())
            self.assertFalse((p_legacy / ".github").exists())
            self.assertEqual(json.loads(legacy_state_path.read_text(encoding="utf-8"))["local_rules_target"], "agents")

            # Doctor reports local_rules=copilot / local_rules=none / legacy inferred copilot
            doc_none = run_installer("doctor", str(p_none), "--no-shim", "--registry", str(registry), template_root=tpl)
            self.assertEqual(doc_none.returncode, 0, msg=doc_none.stdout + doc_none.stderr)
            self.assertIn("local_rules=none", doc_none.stdout)

            # Legacy pre-change local install with local_rules_file="AGENTS.md" (no local_rules_target): doctor + uninstall
            p_leg_agents = tmp_path / "LegacyUntrackedAgents"
            p_leg_agents.mkdir()
            init_git_repo(p_leg_agents)
            (p_leg_agents / "README.md").write_text("# App\n", encoding="utf-8")
            run_git(p_leg_agents, "add", "README.md")
            run_git(p_leg_agents, "commit", "-m", "init")
            self.assertEqual(
                run_installer(str(p_leg_agents), "--mode", "local", "--non-interactive", "--no-shim", "--registry", str(registry), template_root=tpl).returncode,
                0,
            )
            leg_ag_state_path = p_leg_agents / "_bmad" / ".bmad-template-state.json"
            leg_ag_state = json.loads(leg_ag_state_path.read_text(encoding="utf-8"))
            leg_ag_state.pop("local_rules_target", None)
            self.assertEqual(leg_ag_state["local_rules_file"], "AGENTS.md")
            leg_ag_state_path.write_text(json.dumps(leg_ag_state, indent=2) + "\n", encoding="utf-8")

            doc_leg_ag = run_installer("doctor", str(p_leg_agents), "--no-shim", "--registry", str(registry), template_root=tpl)
            self.assertEqual(doc_leg_ag.returncode, 0, msg=doc_leg_ag.stdout + doc_leg_ag.stderr)
            self.assertIn("local_rules=agents", doc_leg_ag.stdout)

            un_leg_ag = run_installer("uninstall", str(p_leg_agents), "--no-shim", "--registry", str(registry), template_root=tpl)
            self.assertEqual(un_leg_ag.returncode, 0, msg=un_leg_ag.stdout + un_leg_ag.stderr)
            self.assertFalse((p_leg_agents / "AGENTS.md").exists())
            self.assertEqual(run_git(p_leg_agents, "status", "--porcelain").stdout.strip(), "")

    def test_maintain_check_dogfood_local_rules_targets(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bmad-test-maintain-dogfood-") as tmp:
            tmp_path = Path(tmp)
            tpl = tmp_path / "tpl"
            _copy_minimal_template(tpl, include_extra_skill=True)
            init_git_repo(tpl)
            (tpl / "AGENTS.md").write_text("# Template Repo Instructions\n", encoding="utf-8")
            run_git(tpl, "add", "AGENTS.md")
            run_git(tpl, "commit", "-m", "track agents")
            registry = tmp_path / "registry.json"

            # 1. local + agents: passes when synced, fails when AGENTS.md block drifts
            r_ag = run_installer(
                str(tpl), "--mode", "local", "--local-rules", "agents", "--non-interactive", "--no-shim", "--registry", str(registry), template_root=tpl
            )
            self.assertEqual(r_ag.returncode, 0, msg=r_ag.stdout + r_ag.stderr)
            buf = io.StringIO()
            with redirect_stdout(buf), redirect_stderr(buf):
                self.assertEqual(maintain_mod.cmd_check(tpl), 0, msg=buf.getvalue())

            orig_synced_agents = (tpl / "AGENTS.md").read_text(encoding="utf-8")
            (tpl / "AGENTS.md").write_text("# Drifted\n", encoding="utf-8")
            err = io.StringIO()
            with redirect_stderr(err):
                self.assertEqual(maintain_mod.cmd_check(tpl), 1)
            self.assertIn("AGENTS.md managed block differs", err.getvalue())
            (tpl / "AGENTS.md").write_text(orig_synced_agents, encoding="utf-8")

            # 2. local + copilot: passes when synced, fails when Copilot file missing/drifted
            r_cop = run_installer(
                str(tpl), "--mode", "local", "--local-rules", "copilot", "--non-interactive", "--no-shim", "--registry", str(registry), template_root=tpl
            )
            self.assertEqual(r_cop.returncode, 0, msg=r_cop.stdout + r_cop.stderr)
            buf = io.StringIO()
            with redirect_stdout(buf), redirect_stderr(buf):
                self.assertEqual(maintain_mod.cmd_check(tpl), 0, msg=buf.getvalue())

            cop_path = tpl / ".github" / "instructions" / "bmad-template.instructions.md"
            cop_backup = cop_path.read_text(encoding="utf-8")
            # Content drift in Copilot file fails check
            cop_path.write_text("---\napplyTo: \"**\"\n---\n\n<!-- bmad-template:start -->\nstale\n<!-- bmad-template:end -->\n", encoding="utf-8")
            err = io.StringIO()
            with redirect_stderr(err):
                self.assertEqual(maintain_mod.cmd_check(tpl), 1)
            self.assertIn("bmad-template.instructions.md managed block differs", err.getvalue())
            cop_path.unlink()
            err = io.StringIO()
            with redirect_stderr(err):
                self.assertEqual(maintain_mod.cmd_check(tpl), 1)
            self.assertIn("missing .github/instructions/bmad-template.instructions.md", err.getvalue())
            cop_path.write_text(cop_backup, encoding="utf-8")

            # Legacy pre-change local state (no local_rules_target key) validates Copilot file (both pass and drift fail)
            state_path = tpl / "_bmad" / ".bmad-template-state.json"
            st = json.loads(state_path.read_text(encoding="utf-8"))
            st.pop("local_rules_target", None)
            state_path.write_text(json.dumps(st, indent=2) + "\n", encoding="utf-8")
            buf = io.StringIO()
            with redirect_stdout(buf), redirect_stderr(buf):
                self.assertEqual(maintain_mod.cmd_check(tpl), 0, msg=buf.getvalue())
            cop_path.write_text("drifted legacy copilot\n", encoding="utf-8")
            err = io.StringIO()
            with redirect_stderr(err):
                self.assertEqual(maintain_mod.cmd_check(tpl), 1)
            self.assertIn("bmad-template.instructions.md managed block differs", err.getvalue())
            cop_path.write_text(cop_backup, encoding="utf-8")

            # Invalid local_rules_target in state fails check cleanly
            st_bad = dict(st, local_rules_target="bogus")
            state_path.write_text(json.dumps(st_bad, indent=2) + "\n", encoding="utf-8")
            err = io.StringIO()
            with redirect_stderr(err):
                self.assertEqual(maintain_mod.cmd_check(tpl), 1)
            self.assertIn("invalid local_rules_target", err.getvalue())
            state_path.write_text(json.dumps(st, indent=2) + "\n", encoding="utf-8")

            # 3. local + none: passes with no false drift even with neither managed block in AGENTS.md nor Copilot file
            r_none = run_installer(
                str(tpl), "--mode", "local", "--local-rules", "none", "--non-interactive", "--no-shim", "--registry", str(registry), template_root=tpl
            )
            self.assertEqual(r_none.returncode, 0, msg=r_none.stdout + r_none.stderr)
            self.assertNotIn("<!-- bmad-template:start -->", (tpl / "AGENTS.md").read_text(encoding="utf-8"))
            self.assertFalse(cop_path.exists())
            buf = io.StringIO()
            with redirect_stdout(buf), redirect_stderr(buf):
                self.assertEqual(maintain_mod.cmd_check(tpl), 0, msg=buf.getvalue())

            # 4. Clean checkout (no _bmad/.bmad-template-state.json): catches drifted committed AGENTS.md managed block
            tpl_ci = tmp_path / "tpl_ci"
            _copy_minimal_template(tpl_ci, include_extra_skill=True)
            (tpl_ci / "AGENTS.md").write_text(
                "# Repo\n\n<!-- bmad-template:start -->\nstale committed block\n<!-- bmad-template:end -->\n",
                encoding="utf-8",
            )
            err = io.StringIO()
            with redirect_stderr(err):
                self.assertEqual(maintain_mod.cmd_check(tpl_ci), 1)
            self.assertIn("AGENTS.md managed block differs", err.getvalue())

    def test_downloaded_vs_installed_routing_and_bootstrap_cli(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bmad-test-routing-") as tmp:
            tmp_path = Path(tmp)
            tpl = tmp_path / "tpl"
            _copy_minimal_template(tpl, include_extra_skill=False)
            registry = tmp_path / "registry.json"
            bin_dir = tmp_path / "bin"
            dl_dir = tmp_path / "downloads"
            dl_dir.mkdir()
            dl_script = dl_dir / "bmad-sync.cmd"
            dl_script.write_text("@echo off\r\n", encoding="utf-8")
            installed_script = bin_dir / "bmad-sync.cmd"

            # 1. --help uses prog="bmad-sync" and hides --invoked-script
            hlp = run_installer("--help", template_root=tpl)
            self.assertEqual(hlp.returncode, 0, msg=hlp.stdout + hlp.stderr)
            self.assertIn("usage: bmad-sync", hlp.stdout)
            self.assertNotIn("bmad-setup", hlp.stdout)
            self.assertNotIn("--invoked-script", hlp.stdout)

            # 2. is_installed_invocation unit checks
            self.assertTrue(install_mod.is_installed_invocation(None, bin_dir=bin_dir))
            self.assertFalse(install_mod.is_installed_invocation(dl_script, bin_dir=bin_dir))
            self.assertTrue(install_mod.is_installed_invocation(installed_script, bin_dir=bin_dir))
            if sys.platform == "win32":
                self.assertTrue(
                    install_mod.is_installed_invocation(Path(str(installed_script).upper()), bin_dir=bin_dir)
                )

            env = os.environ.copy()
            env["BMAD_BIN_DIR"] = str(bin_dir)
            env["BMAD_SKIP_USER_PATH"] = "1"

            # 3. Downloaded first run (no args): bootstrap-only, CWD untouched, writes CRLF bmad-sync.cmd, prints next steps
            empty_cwd = tmp_path / "EmptyCwd"
            empty_cwd.mkdir()
            r_dl = run_installer(
                "--caller-cwd",
                str(empty_cwd),
                "--invoked-script",
                str(dl_script),
                "--registry",
                str(registry),
                template_root=tpl,
                env=env,
            )
            self.assertEqual(r_dl.returncode, 0, msg=r_dl.stdout + r_dl.stderr)
            self.assertEqual(list(empty_cwd.iterdir()), [])
            self.assertTrue(installed_script.is_file())
            raw_installed = installed_script.read_bytes()
            self.assertIn(b"\r\n", raw_installed)
            self.assertNotIn(b"\r\r\n", raw_installed)
            self.assertIn("Open a new terminal", r_dl.stdout)
            self.assertIn("cd", r_dl.stdout)
            self.assertIn("bmad-sync", r_dl.stdout)

            # 4. Downloaded run with --no-shim: bootstrap-only, CWD untouched, does not write bmad-sync.cmd
            bin_noshim = tmp_path / "bin-noshim"
            env_noshim = dict(env, BMAD_BIN_DIR=str(bin_noshim))
            r_ns = run_installer(
                "--caller-cwd",
                str(empty_cwd),
                "--invoked-script",
                str(dl_script),
                "--no-shim",
                "--registry",
                str(registry),
                template_root=tpl,
                env=env_noshim,
            )
            self.assertEqual(r_ns.returncode, 0, msg=r_ns.stdout + r_ns.stderr)
            self.assertEqual(list(empty_cwd.iterdir()), [])
            self.assertFalse((bin_noshim / "bmad-sync.cmd").exists())

            # 5. Downloaded run with --offline alone or explicit bootstrap: CWD untouched, installs bmad-sync.cmd
            for extra in (["--offline"], ["bootstrap"]):
                bin_b = tmp_path / f"bin-{'-'.join(extra).strip('-')}"
                env_b = dict(env, BMAD_BIN_DIR=str(bin_b))
                r_b = run_installer(
                    *extra,
                    "--caller-cwd",
                    str(empty_cwd),
                    "--invoked-script",
                    str(dl_script),
                    "--registry",
                    str(registry),
                    template_root=tpl,
                    env=env_b,
                )
                self.assertEqual(r_b.returncode, 0, msg=r_b.stdout + r_b.stderr)
                self.assertEqual(list(empty_cwd.iterdir()), [])
                self.assertTrue((bin_b / "bmad-sync.cmd").is_file())

            # 6. Downloaded run with project-only flags alone: exit 2, CWD untouched, does NOT write bmad-sync.cmd
            for bad_args in (
                ["--mode", "local"],
                ["--local-rules", "copilot"],
                ["--project-name", "Demo"],
                ["--non-interactive"],
            ):
                bin_rej = tmp_path / f"bin-rej-{bad_args[0].lstrip('-')}"
                env_rej = dict(env, BMAD_BIN_DIR=str(bin_rej))
                r_rej = run_installer(
                    *bad_args,
                    "--caller-cwd",
                    str(empty_cwd),
                    "--invoked-script",
                    str(dl_script),
                    "--registry",
                    str(registry),
                    template_root=tpl,
                    env=env_rej,
                )
                self.assertEqual(r_rej.returncode, 2, msg=r_rej.stdout + r_rej.stderr)
                self.assertIn("bmad-sync", r_rej.stderr)
                self.assertIn("install", r_rej.stderr)
                self.assertEqual(list(empty_cwd.iterdir()), [])
                self.assertFalse((bin_rej / "bmad-sync.cmd").exists())

            # 7. Downloaded run with explicit `install` or target dir installs into project AND writes bmad-sync.cmd
            proj_dl_install = tmp_path / "DlExplicitInstall"
            proj_dl_install.mkdir()
            bin_dl_in = tmp_path / "bin-dl-install"
            r_dl_in = run_installer(
                "install",
                "--mode",
                "committed",
                "--non-interactive",
                "--caller-cwd",
                str(proj_dl_install),
                "--invoked-script",
                str(dl_script),
                "--registry",
                str(registry),
                template_root=tpl,
                env=dict(env, BMAD_BIN_DIR=str(bin_dl_in)),
            )
            self.assertEqual(r_dl_in.returncode, 0, msg=r_dl_in.stdout + r_dl_in.stderr)
            self.assertTrue((proj_dl_install / "_bmad" / "config.toml").is_file())
            self.assertTrue((bin_dl_in / "bmad-sync.cmd").is_file())

            proj_dl_target = tmp_path / "DlExplicitTarget"
            proj_dl_target.mkdir()
            bin_dl_tgt = tmp_path / "bin-dl-target"
            r_dl_tgt = run_installer(
                str(proj_dl_target),
                "--mode",
                "committed",
                "--non-interactive",
                "--caller-cwd",
                str(empty_cwd),
                "--invoked-script",
                str(dl_script),
                "--registry",
                str(registry),
                template_root=tpl,
                env=dict(env, BMAD_BIN_DIR=str(bin_dl_tgt)),
            )
            self.assertEqual(r_dl_tgt.returncode, 0, msg=r_dl_tgt.stdout + r_dl_tgt.stderr)
            self.assertTrue((proj_dl_target / "_bmad" / "config.toml").is_file())
            self.assertEqual(list(empty_cwd.iterdir()), [])
            self.assertTrue((bin_dl_tgt / "bmad-sync.cmd").is_file())

            # 8. Installed run (no args) installs into caller_cwd; `bootstrap` rejects target dir & project flags with exit 2
            proj_inst = tmp_path / "InstalledCwdProj"
            proj_inst.mkdir()
            r_inst = run_installer(
                "--non-interactive",
                "--caller-cwd",
                str(proj_inst),
                "--invoked-script",
                str(installed_script),
                "--registry",
                str(registry),
                template_root=tpl,
                env=env,
            )
            self.assertEqual(r_inst.returncode, 0, msg=r_inst.stdout + r_inst.stderr)
            self.assertTrue((proj_inst / "_bmad" / "config.toml").is_file())

            for bad_boot in (
                ["bootstrap", str(proj_inst)],
                ["bootstrap", "--mode", "local"],
                ["bootstrap", "--local-rules", "copilot"],
                ["bootstrap", "--project-name", "Nope"],
                ["bootstrap", "--non-interactive"],
            ):
                bin_bb = tmp_path / f"bin-badboot-{len(bad_boot)}-{bad_boot[1].lstrip('-').replace(':', '').replace(os.sep, '_')}"
                r_bb = run_installer(
                    *bad_boot,
                    "--caller-cwd",
                    str(empty_cwd),
                    "--invoked-script",
                    str(installed_script),
                    "--registry",
                    str(registry),
                    template_root=tpl,
                    env=dict(env, BMAD_BIN_DIR=str(bin_bb)),
                )
                self.assertEqual(r_bb.returncode, 2, msg=r_bb.stdout + r_bb.stderr)
                self.assertIn("bootstrap", r_bb.stderr)
                self.assertEqual(list(empty_cwd.iterdir()), [])
                self.assertFalse((bin_bb / "bmad-sync.cmd").exists())

            # 9. `update-all <dir>` exits 2 without updating registered projects
            r_ua_bad = run_installer(
                "update-all",
                str(proj_inst),
                "--no-shim",
                "--registry",
                str(registry),
                template_root=tpl,
                env=env,
            )
            self.assertEqual(r_ua_bad.returncode, 2, msg=r_ua_bad.stdout + r_ua_bad.stderr)
            self.assertIn("update-all", r_ua_bad.stderr)

    def test_self_update_across_commands_and_prechange_landing_pad_unit(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bmad-test-selfupdate-") as tmp:
            tmp_path = Path(tmp)
            tpl = tmp_path / "tpl"
            _copy_minimal_template(tpl, include_extra_skill=False)
            empty_reg = tmp_path / "empty-registry.json"
            empty_cwd = tmp_path / "EmptyCwd"
            empty_cwd.mkdir()

            # Ensure LF-only source produces clean CRLF output with zero leftover temp files
            src_cmd = tpl / "bootstrap" / "bmad-sync.cmd"
            src_text = src_cmd.read_text(encoding="utf-8").replace("\r\n", "\n") + "\nrem unit-v2-marker\n"
            src_cmd.write_bytes(src_text.encode("utf-8"))
            expected_crlf = src_text.replace("\n", "\r\n").encode("utf-8")

            # Every subcommand (including install & update-all with 0 projects) refreshes older bmad-sync.cmd when not --no-shim
            proj_inst_no = tmp_path / "InstallProjNoShim"
            proj_inst_yes = tmp_path / "InstallProjWithShim"
            proj_un_no = tmp_path / "UninstallProjNoShim"
            proj_un_yes = tmp_path / "UninstallProjWithShim"
            proj_inst_no.mkdir()
            proj_inst_yes.mkdir()
            for p_un in (proj_un_no, proj_un_yes):
                p_un.mkdir()
                self.assertEqual(
                    run_installer(
                        str(p_un), "--mode", "committed", "--non-interactive", "--no-shim", "--registry", str(empty_reg), template_root=tpl
                    ).returncode,
                    0,
                )
            empty_reg2 = tmp_path / "zero-projects-registry.json"

            for label, cmd_args_no, cmd_args_yes in (
                (
                    "install",
                    ["install", str(proj_inst_no), "--mode", "committed", "--non-interactive", "--registry", str(empty_reg2)],
                    ["install", str(proj_inst_yes), "--mode", "committed", "--non-interactive", "--registry", str(empty_reg2)],
                ),
                ("update-all-zero", ["update-all", "--registry", str(empty_reg2)], ["update-all", "--registry", str(empty_reg2)]),
                (
                    "doctor",
                    ["doctor", "--caller-cwd", str(empty_cwd), "--registry", str(empty_reg2)],
                    ["doctor", "--caller-cwd", str(empty_cwd), "--registry", str(empty_reg2)],
                ),
                (
                    "bootstrap",
                    ["bootstrap", "--caller-cwd", str(empty_cwd), "--registry", str(empty_reg2)],
                    ["bootstrap", "--caller-cwd", str(empty_cwd), "--registry", str(empty_reg2)],
                ),
                (
                    "uninstall",
                    ["uninstall", str(proj_un_no), "--registry", str(empty_reg)],
                    ["uninstall", str(proj_un_yes), "--registry", str(empty_reg)],
                ),
            ):
                bdir = tmp_path / f"bin-{label}"
                bdir.mkdir()
                shim = bdir / "bmad-sync.cmd"
                shim.write_bytes(b"@echo off\r\nrem old-version\r\n")
                env = dict(os.environ, BMAD_BIN_DIR=str(bdir), BMAD_SKIP_USER_PATH="1")

                # With --no-shim, old file stays untouched
                r_no = run_installer(*cmd_args_no, "--no-shim", template_root=tpl, env=env)
                self.assertEqual(r_no.returncode, 0, msg=r_no.stdout + r_no.stderr)
                self.assertEqual(shim.read_bytes(), b"@echo off\r\nrem old-version\r\n")

                # Without --no-shim, refreshes to canonical CRLF
                r_yes = run_installer(*cmd_args_yes, template_root=tpl, env=env)
                self.assertEqual(r_yes.returncode, 0, msg=r_yes.stdout + r_yes.stderr)
                self.assertEqual(shim.read_bytes(), expected_crlf)
                self.assertNotIn(b"\r\r\n", shim.read_bytes())
                self.assertEqual([p.name for p in bdir.iterdir()], ["bmad-sync.cmd"])

            # Failing install does NOT create a brand-new shim when none existed, but refreshes an existing shim
            missing_target = tmp_path / "DoesNotExistTarget"
            bdir_fresh_fail = tmp_path / "bin-fresh-fail"
            r_ff = run_installer(
                str(missing_target),
                "--registry",
                str(empty_reg2),
                template_root=tpl,
                env=dict(os.environ, BMAD_BIN_DIR=str(bdir_fresh_fail), BMAD_SKIP_USER_PATH="1"),
            )
            self.assertEqual(r_ff.returncode, 1)
            self.assertFalse((bdir_fresh_fail / "bmad-sync.cmd").exists())

            bdir_exist_fail = tmp_path / "bin-exist-fail"
            bdir_exist_fail.mkdir()
            (bdir_exist_fail / "bmad-sync.cmd").write_bytes(b"@echo off\r\nrem stale-copy\r\n")
            r_ef = run_installer(
                str(missing_target),
                "--registry",
                str(empty_reg2),
                template_root=tpl,
                env=dict(os.environ, BMAD_BIN_DIR=str(bdir_exist_fail), BMAD_SKIP_USER_PATH="1"),
            )
            self.assertEqual(r_ef.returncode, 1)
            self.assertEqual((bdir_exist_fail / "bmad-sync.cmd").read_bytes(), expected_crlf)

            # UTF-8 BOM in source bootstrap/bmad-sync.cmd is stripped cleanly
            bdir_bom = tmp_path / "bin-bom"
            src_cmd.write_bytes(b"\xef\xbb\xbf" + src_text.encode("utf-8"))
            bom_shim = install_mod.install_path_shim(tpl, bin_dir=bdir_bom)
            assert bom_shim is not None
            self.assertFalse(bom_shim.read_bytes().startswith(b"\xef\xbb\xbf"))
            self.assertEqual(bom_shim.read_bytes(), expected_crlf)
            src_cmd.write_bytes(src_text.encode("utf-8"))

            # cmd_bootstrap fails with exit 1 (no "Bootstrap complete!") when source cmd is missing or BMAD_BIN_DIR is a file
            tpl_missing_cmd = tmp_path / "tpl-no-cmd"
            _copy_minimal_template(tpl_missing_cmd, include_extra_skill=False)
            (tpl_missing_cmd / "bootstrap" / "bmad-sync.cmd").unlink()
            r_bmiss = run_installer(
                "bootstrap",
                template_root=tpl_missing_cmd,
                env=dict(os.environ, BMAD_BIN_DIR=str(tmp_path / "bin-miss"), BMAD_SKIP_USER_PATH="1"),
            )
            self.assertEqual(r_bmiss.returncode, 1)
            self.assertNotIn("Bootstrap complete!", r_bmiss.stdout)

            bin_as_file = tmp_path / "bin-is-a-file"
            bin_as_file.write_text("not a dir", encoding="utf-8")
            r_bfile = run_installer(
                "bootstrap",
                template_root=tpl,
                env=dict(os.environ, BMAD_BIN_DIR=str(bin_as_file), BMAD_SKIP_USER_PATH="1"),
            )
            self.assertEqual(r_bfile.returncode, 1)
            self.assertNotIn("Bootstrap complete!", r_bfile.stdout)

            # os.replace PermissionError retry: persistent error cleans up temp file; transient error succeeds
            bdir_retry = tmp_path / "bin-retry"
            bdir_retry.mkdir()
            with patch.object(install_mod.os, "replace", side_effect=PermissionError("locked")), patch.object(
                install_mod.time, "sleep"
            ), redirect_stderr(io.StringIO()):
                self.assertIsNone(install_mod.install_path_shim(tpl, bin_dir=bdir_retry))
            self.assertEqual(list(bdir_retry.iterdir()), [])

            real_replace = os.replace
            attempts = {"n": 0}

            def _flaky_replace(src_p, dst_p):
                attempts["n"] += 1
                if attempts["n"] == 1:
                    raise PermissionError("transient lock")
                return real_replace(src_p, dst_p)

            with patch.object(install_mod.os, "replace", side_effect=_flaky_replace), patch.object(
                install_mod.time, "sleep"
            ):
                retried = install_mod.install_path_shim(tpl, bin_dir=bdir_retry)
                self.assertEqual(retried, bdir_retry / "bmad-sync.cmd")
            self.assertEqual(attempts["n"], 2)
            self.assertEqual([p.name for p in bdir_retry.iterdir()], ["bmad-sync.cmd"])

            # Unit test exact-offset pre-change landing pad builder, body refresh, & idempotence
            old_wrapper = (
                "@echo off\r\n"
                "setlocal\r\n"
                r'set "BMAD_SRC_CMD=C:\Users\Dev\AppData\Local\BmadTemplate\repo\bootstrap\bmad-setup.cmd"' + "\r\n"
                'set "BMAD_RUN_CMD=%TEMP%\\bmad-template-setup-%RANDOM%-%RANDOM%.cmd"\r\n'
                'copy /y "%BMAD_SRC_CMD%" "%BMAD_RUN_CMD%" >nul || exit /b 1\r\n'
                'call "%BMAD_RUN_CMD%" %*\r\n'
                'set "BMAD_EXIT=%ERRORLEVEL%"\r\n'
                'del /q "%BMAD_RUN_CMD%" >nul 2>&1\r\n'
                "exit /b %BMAD_EXIT%\r\n"
            ).encode("utf-8")
            resume_offset = old_wrapper.index(b'set "BMAD_EXIT=%ERRORLEVEL%"')

            bdir_up = tmp_path / "bin-prechange"
            bdir_up.mkdir()
            shim_up = bdir_up / "bmad-sync.cmd"
            shim_up.write_bytes(old_wrapper)

            with patch.dict(os.environ, {"BMAD_RUN_CMD": str(tmp_path / "run.cmd")}):
                out1 = install_mod.install_path_shim(tpl, bin_dir=bdir_up)
                self.assertEqual(out1, shim_up)
                upgraded = shim_up.read_bytes()
                self.assertNotIn(b"bmad-setup.cmd", upgraded)
                self.assertNotIn(b"\r\r\n", upgraded)
                self.assertTrue(upgraded[resume_offset:].startswith(b'set "BMAD_EXIT=%ERRORLEVEL%"\r\n'))
                self.assertIn(b":bmad_sync_main\r\n" + expected_crlf, upgraded)
                # Calling again while BMAD_RUN_CMD is still set keeps landing pad intact
                install_mod.install_path_shim(tpl, bin_dir=bdir_up)
                self.assertEqual(shim_up.read_bytes(), upgraded)
                # Refreshing with newer canonical body keeps landing-pad header byte-identical and updates body
                updated_body = expected_crlf + b"rem body-refreshed-v3\r\n"
                refreshed = install_mod._build_prechange_upgrade_payload(upgraded, updated_body)
                assert refreshed is not None
                label_end = upgraded.index(b"\r\n:bmad_sync_main\r\n") + len(b"\r\n:bmad_sync_main\r\n")
                self.assertEqual(refreshed[:label_end], upgraded[:label_end])
                self.assertEqual(refreshed[label_end:], updated_body)

            # Next run without BMAD_RUN_CMD settles cleanly to unpadded canonical script
            env_clean = {k: v for k, v in os.environ.items() if k != "BMAD_RUN_CMD"}
            with patch.dict(os.environ, env_clean, clear=True):
                install_mod.install_path_shim(tpl, bin_dir=bdir_up)
                self.assertEqual(shim_up.read_bytes(), expected_crlf)

    @unittest.skipUnless(sys.platform == "win32", "Windows-only .cmd bootstrapper test")
    def test_bmad_sync_cmd_downloaded_installed_self_update_and_cache_recovery(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bmad-test-sync-e2e-") as tmp:
            tmp_path = Path(tmp)
            remote_repo = tmp_path / "remote-tpl"
            _copy_minimal_template(remote_repo, include_extra_skill=False)
            shutil.copytree(
                TEMPLATE_ROOT / "installer",
                remote_repo / "installer",
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "tests"),
            )
            init_git_repo(remote_repo)
            run_git(remote_repo, "add", "-A")
            run_git(remote_repo, "commit", "-m", "v1 template")

            # Prepare downloaded copy outside BMAD_BIN_DIR
            dl_dir = tmp_path / "downloads"
            dl_dir.mkdir()
            dl_cmd = dl_dir / "bmad-sync.cmd"
            dl_cmd.write_bytes(
                BOOTSTRAP_CMD.read_text(encoding="utf-8").replace("\r\n", "\n").replace("\n", "\r\n").encode("utf-8")
            )

            cache_root = tmp_path / "cache"
            bin_dir = tmp_path / "bin"
            empty_cwd = tmp_path / "EmptyStartDir"
            empty_cwd.mkdir()
            registry = tmp_path / "registry.json"

            base_env = os.environ.copy()
            base_env.pop("BMAD_LOCAL_REPO", None)
            base_env.pop("BMAD_RUN_CMD", None)
            base_env["BMAD_REPO_URL"] = str(remote_repo)
            base_env["BMAD_REPO_BRANCH"] = "main"
            base_env["BMAD_CACHE_ROOT"] = str(cache_root)
            base_env["BMAD_BIN_DIR"] = str(bin_dir)
            base_env["BMAD_SKIP_USER_PATH"] = "1"

            # 0. Downloaded --help on a missing cache exits 0 without cloning or writing bmad-sync.cmd
            bin_help = tmp_path / "bin-help"
            cache_help = tmp_path / "cache-help"
            p_help = subprocess.run(
                ["cmd.exe", "/c", str(dl_cmd), "--help"],
                cwd=str(empty_cwd),
                env=dict(base_env, BMAD_BIN_DIR=str(bin_help), BMAD_CACHE_ROOT=str(cache_help)),
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(p_help.returncode, 0, msg=p_help.stdout + p_help.stderr)
            self.assertIn("usage: bmad-sync", p_help.stdout)
            self.assertNotIn("bmad-setup", p_help.stdout.lower())
            self.assertFalse((cache_help / "repo").exists())
            self.assertFalse((bin_help / "bmad-sync.cmd").exists())
            self.assertEqual(list(empty_cwd.iterdir()), [])

            # 1. Downloaded first run (no args): bootstraps, installs CRLF bmad-sync.cmd, leaves CWD untouched
            p_first = subprocess.run(
                ["cmd.exe", "/c", str(dl_cmd)],
                cwd=str(empty_cwd),
                env=base_env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(p_first.returncode, 0, msg=p_first.stdout + p_first.stderr)
            self.assertEqual(list(empty_cwd.iterdir()), [])
            self.assertTrue((cache_root / "repo" / ".git").exists())
            installed_cmd = bin_dir / "bmad-sync.cmd"
            self.assertTrue(installed_cmd.is_file())
            self.assertIn(b"\r\n", installed_cmd.read_bytes())
            self.assertNotIn(b"\r\r\n", installed_cmd.read_bytes())
            self.assertIn("Open a new terminal", p_first.stdout)
            self.assertIn("cd", p_first.stdout)
            self.assertIn("bmad-sync", p_first.stdout)

            # 2. Downloaded first run with --no-shim: CWD untouched, does NOT write bmad-sync.cmd
            bin_noshim = tmp_path / "bin-noshim"
            p_ns = subprocess.run(
                ["cmd.exe", "/c", str(dl_cmd), "--no-shim"],
                cwd=str(empty_cwd),
                env=dict(base_env, BMAD_BIN_DIR=str(bin_noshim)),
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(p_ns.returncode, 0, msg=p_ns.stdout + p_ns.stderr)
            self.assertEqual(list(empty_cwd.iterdir()), [])
            self.assertFalse((bin_noshim / "bmad-sync.cmd").exists())

            # 3. Downloaded run with project-only flag (--mode local): exit 2, CWD untouched, no bmad-sync.cmd
            bin_rej = tmp_path / "bin-rej"
            p_rej = subprocess.run(
                ["cmd.exe", "/c", str(dl_cmd), "--mode", "local"],
                cwd=str(empty_cwd),
                env=dict(base_env, BMAD_BIN_DIR=str(bin_rej)),
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(p_rej.returncode, 2, msg=p_rej.stdout + p_rej.stderr)
            self.assertIn("bmad-sync", p_rej.stderr)
            self.assertEqual(list(empty_cwd.iterdir()), [])
            self.assertFalse((bin_rej / "bmad-sync.cmd").exists())

            # 3b. Downloaded `install` and explicit target dir with parens & `!` under cmd.exe /V:ON and `(x86)` in PATH
            proj_dl_in = tmp_path / "DlCmdInstall"
            proj_dl_in.mkdir()
            p_dl_in = subprocess.run(
                ["cmd.exe", "/V:ON", "/c", str(dl_cmd), "install", "--mode", "committed", "--non-interactive", "--registry", str(registry)],
                cwd=str(proj_dl_in),
                env=dict(base_env, PATH=f"C:\\Program Files (x86)\\Dummy;{base_env['PATH']}"),
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(p_dl_in.returncode, 0, msg=p_dl_in.stdout + p_dl_in.stderr)
            self.assertTrue((proj_dl_in / "_bmad" / "config.toml").is_file())

            proj_special = tmp_path / "App(1)!Test"
            proj_special.mkdir()
            p_special = subprocess.run(
                [
                    "cmd.exe",
                    "/V:ON",
                    "/c",
                    str(dl_cmd),
                    str(proj_special),
                    "--mode",
                    "committed",
                    "--project-name",
                    "App(1)!Test",
                    "--non-interactive",
                    "--registry",
                    str(registry),
                ],
                cwd=str(empty_cwd),
                env=dict(base_env, PATH=f"C:\\Program Files (x86)\\Dummy;{base_env['PATH']}"),
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(p_special.returncode, 0, msg=p_special.stdout + p_special.stderr)
            self.assertNotIn("was unexpected", p_special.stderr.lower())
            special_cfg = tomllib.loads((proj_special / "_bmad" / "config.toml").read_text(encoding="utf-8"))
            self.assertEqual(special_cfg["core"]["project_name"], "App(1)!Test")
            self.assertEqual(list(empty_cwd.iterdir()), [])

            # 4. Installed run via PATH inside a project directory installs into CWD
            proj = tmp_path / "MyProject"
            proj.mkdir()
            init_git_repo(proj)
            path_env = dict(base_env, PATH=f"{bin_dir};{base_env['PATH']}")
            p_inst = subprocess.run(
                ["cmd.exe", "/c", "bmad-sync", "--mode", "local", "--non-interactive", "--registry", str(registry)],
                cwd=str(proj),
                env=path_env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(p_inst.returncode, 0, msg=p_inst.stdout + p_inst.stderr)
            self.assertTrue((proj / "_bmad" / "config.toml").is_file())
            self.assertEqual(run_git(proj, "status", "--porcelain").stdout.strip(), "")

            # 5. Self-update from older installed bmad-sync.cmd during update-all (0 projects) and non-zero exit uninstall
            remote_cmd = remote_repo / "bootstrap" / "bmad-sync.cmd"
            remote_cmd.write_text(
                remote_cmd.read_text(encoding="utf-8") + "\nrem e2e-self-update-v2\n",
                encoding="utf-8",
            )
            run_git(remote_repo, "add", "-A")
            run_git(remote_repo, "commit", "-m", "v2 self update")

            empty_reg = tmp_path / "empty-reg.json"
            p_upd0 = subprocess.run(
                ["cmd.exe", "/c", "bmad-sync", "update-all", "--registry", str(empty_reg)],
                cwd=str(empty_cwd),
                env=path_env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(p_upd0.returncode, 0, msg=p_upd0.stdout + p_upd0.stderr)
            self.assertNotIn("not recognized", p_upd0.stderr.lower())
            self.assertNotIn("syntax", p_upd0.stderr.lower())
            self.assertNotIn("was unexpected", p_upd0.stderr.lower())
            updated_bytes = installed_cmd.read_bytes()
            self.assertIn(b"rem e2e-self-update-v2", updated_bytes)
            self.assertNotIn(b"\r\r\n", updated_bytes)

            # Commit v3 and verify non-zero exit code is preserved cleanly during self-update
            remote_cmd.write_text(
                remote_cmd.read_text(encoding="utf-8") + "\nrem e2e-self-update-v3\n",
                encoding="utf-8",
            )
            run_git(remote_repo, "add", "-A")
            run_git(remote_repo, "commit", "-m", "v3 self update")

            p_un_fail = subprocess.run(
                ["cmd.exe", "/c", "bmad-sync", "uninstall", str(empty_cwd), "--registry", str(empty_reg)],
                cwd=str(empty_cwd),
                env=path_env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(p_un_fail.returncode, 1, msg=p_un_fail.stdout + p_un_fail.stderr)
            self.assertIn(b"rem e2e-self-update-v3", installed_cmd.read_bytes())
            self.assertNotIn("not recognized", p_un_fail.stderr.lower())

            # 6. Deleted cache recovery: delete repo cache and run installed bmad-sync doctor
            def _handle_readonly(func, p, _exc):
                os.chmod(p, stat.S_IWRITE)
                func(p)

            shutil.rmtree(cache_root / "repo", onexc=_handle_readonly)
            self.assertFalse((cache_root / "repo").exists())
            p_rec = subprocess.run(
                ["cmd.exe", "/c", "bmad-sync", "doctor", "--registry", str(empty_reg)],
                cwd=str(empty_cwd),
                env=path_env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(p_rec.returncode, 0, msg=p_rec.stdout + p_rec.stderr)
            self.assertTrue((cache_root / "repo" / ".git").exists())

    @unittest.skipUnless(sys.platform == "win32", "Windows-only .cmd live-upgrade test")
    def test_bmad_sync_cmd_live_upgrade_from_prechange_wrapper_shim(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bmad-test-live-upgrade-") as tmp:
            tmp_path = Path(tmp)
            remote_repo = tmp_path / "remote-tpl"
            _copy_minimal_template(remote_repo, include_extra_skill=False)
            shutil.copytree(
                TEMPLATE_ROOT / "installer",
                remote_repo / "installer",
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "tests"),
            )
            # Commit 1: simulate pre-change repo with bootstrap/bmad-setup.cmd (no bmad-sync.cmd yet)
            (remote_repo / "bootstrap" / "bmad-sync.cmd").unlink()
            prechange_setup = (
                "@echo off\r\n"
                "setlocal EnableExtensions\r\n"
                'set "CALLER_CWD=%CD%"\r\n'
                'set "REPO_DIR=%BMAD_CACHE_ROOT%\\repo"\r\n'
                'git -C "%REPO_DIR%" pull --ff-only origin main\r\n'
                "if errorlevel 1 exit /b 1\r\n"
                'uv run --no-project --python 3.12 "%REPO_DIR%\\installer\\install.py" '
                '--template-root "%REPO_DIR%" --caller-cwd "%CALLER_CWD%" %*\r\n'
                "exit /b %ERRORLEVEL%\r\n"
            )
            (remote_repo / "bootstrap" / "bmad-setup.cmd").write_bytes(prechange_setup.encode("utf-8"))
            init_git_repo(remote_repo)
            run_git(remote_repo, "add", "-A")
            run_git(remote_repo, "commit", "-m", "pre-change commit with bmad-setup.cmd")
            commit1 = run_git(remote_repo, "rev-parse", "HEAD").stdout.strip()

            # Commit 2: replace bmad-setup.cmd with new unified bootstrap/bmad-sync.cmd
            (remote_repo / "bootstrap" / "bmad-setup.cmd").unlink()
            shutil.copy2(BOOTSTRAP_CMD, remote_repo / "bootstrap" / "bmad-sync.cmd")
            run_git(remote_repo, "add", "-A")
            run_git(remote_repo, "commit", "-m", "unify into bmad-sync.cmd")

            def _make_prechange_env(name: str) -> tuple[Path, Path, Path, dict[str, str]]:
                cache_root = tmp_path / f"cache-{name}"
                bin_dir = tmp_path / f"bin-{name}"
                temp_dir = tmp_path / f"temp-{name}"
                bin_dir.mkdir()
                temp_dir.mkdir()
                # Clone remote and rewind cache to Commit 1
                run_git(tmp_path, "clone", "--branch", "main", str(remote_repo), str(cache_root / "repo"))
                run_git(cache_root / "repo", "reset", "--hard", commit1)
                self.assertTrue((cache_root / "repo" / "bootstrap" / "bmad-setup.cmd").is_file())
                # Write exact pre-change wrapper shim
                old_shim = bin_dir / "bmad-sync.cmd"
                bootstrap_setup = cache_root / "repo" / "bootstrap" / "bmad-setup.cmd"
                shim_content = (
                    "@echo off\r\n"
                    "setlocal\r\n"
                    f'set "BMAD_SRC_CMD={bootstrap_setup}"\r\n'
                    'set "BMAD_RUN_CMD=%TEMP%\\bmad-template-setup-%RANDOM%-%RANDOM%.cmd"\r\n'
                    'copy /y "%BMAD_SRC_CMD%" "%BMAD_RUN_CMD%" >nul || exit /b 1\r\n'
                    'call "%BMAD_RUN_CMD%" %*\r\n'
                    'set "BMAD_EXIT=%ERRORLEVEL%"\r\n'
                    'del /q "%BMAD_RUN_CMD%" >nul 2>&1\r\n'
                    "exit /b %BMAD_EXIT%\r\n"
                )
                old_shim.write_bytes(shim_content.encode("utf-8"))
                env = os.environ.copy()
                env.pop("BMAD_LOCAL_REPO", None)
                env.pop("BMAD_RUN_CMD", None)
                env["BMAD_REPO_URL"] = str(remote_repo)
                env["BMAD_REPO_BRANCH"] = "main"
                env["BMAD_CACHE_ROOT"] = str(cache_root)
                env["BMAD_BIN_DIR"] = str(bin_dir)
                env["BMAD_SKIP_USER_PATH"] = "1"
                env["TEMP"] = str(temp_dir)
                env["TMP"] = str(temp_dir)
                return old_shim, temp_dir, cache_root, env

            empty_cwd = tmp_path / "EmptyCwd"
            empty_cwd.mkdir()
            empty_reg = tmp_path / "empty-reg.json"

            # Case A: Run 1 succeeds (exit 0) -> live upgrade via landing pad, then Run 2 settles to canonical script
            shim_a, temp_a, _cache_a, env_a = _make_prechange_env("ok")
            r1 = subprocess.run(
                ["cmd.exe", "/c", str(shim_a), "update-all", "--registry", str(empty_reg)],
                cwd=str(empty_cwd),
                env=env_a,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(r1.returncode, 0, msg=r1.stdout + r1.stderr)
            self.assertNotIn("not recognized", r1.stderr.lower())
            self.assertEqual(list(temp_a.glob("bmad-template-setup-*.cmd")), [])
            upgraded_bytes = shim_a.read_bytes()
            self.assertNotIn(b"bmad-setup.cmd", upgraded_bytes)
            self.assertNotIn(b"\r\r\n", upgraded_bytes)
            self.assertTrue(upgraded_bytes.startswith(b"@echo off\r\ngoto :bmad_sync_main\r\n"))

            # Run 2 settles cleanly to canonical unpadded CRLF bootstrap/bmad-sync.cmd
            r2 = subprocess.run(
                ["cmd.exe", "/c", str(shim_a), "bootstrap", "--registry", str(empty_reg)],
                cwd=str(empty_cwd),
                env=env_a,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(r2.returncode, 0, msg=r2.stdout + r2.stderr)
            self.assertNotIn("not recognized", r2.stderr.lower())
            self.assertNotIn("syntax", r2.stderr.lower())
            self.assertNotIn("was unexpected", r2.stderr.lower())
            canonical_crlf = (
                BOOTSTRAP_CMD.read_text(encoding="utf-8").replace("\r\n", "\n").replace("\n", "\r\n").encode("utf-8")
            )
            self.assertEqual(shim_a.read_bytes(), canonical_crlf)

            # Case B: Run 1 returns non-zero exit code (uninstall on non-installed dir -> exit 1) -> exact exit code preserved
            shim_b, temp_b, _cache_b, env_b = _make_prechange_env("nonzero")
            r_err = subprocess.run(
                ["cmd.exe", "/c", str(shim_b), "uninstall", str(empty_cwd), "--registry", str(empty_reg)],
                cwd=str(empty_cwd),
                env=env_b,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(r_err.returncode, 1, msg=r_err.stdout + r_err.stderr)
            self.assertNotIn("not recognized", r_err.stderr.lower())
            self.assertEqual(list(temp_b.glob("bmad-template-setup-*.cmd")), [])
            self.assertNotIn(b"bmad-setup.cmd", shim_b.read_bytes())

            # Case C: Failing install (nonexistent target -> exit 1) still upgrades running pre-change wrapper shim
            shim_c, temp_c, _cache_c, env_c = _make_prechange_env("fail-install")
            r_fail_in = subprocess.run(
                ["cmd.exe", "/c", str(shim_c), str(tmp_path / "does-not-exist-dir"), "--registry", str(empty_reg)],
                cwd=str(empty_cwd),
                env=env_c,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(r_fail_in.returncode, 1, msg=r_fail_in.stdout + r_fail_in.stderr)
            self.assertIn("does not exist", r_fail_in.stderr)
            self.assertNotIn("not recognized", r_fail_in.stderr.lower())
            self.assertEqual(list(temp_c.glob("bmad-template-setup-*.cmd")), [])
            self.assertNotIn(b"bmad-setup.cmd", shim_c.read_bytes())
            self.assertTrue(shim_c.read_bytes().startswith(b"@echo off\r\ngoto :bmad_sync_main\r\n"))

            # Case D: Extra positional arguments (-> exit 2) still upgrades running pre-change wrapper shim
            shim_d, temp_d, _cache_d, env_d = _make_prechange_env("extra-args")
            r_extra = subprocess.run(
                ["cmd.exe", "/c", str(shim_d), str(empty_cwd), "unexpected-extra-arg", "--registry", str(empty_reg)],
                cwd=str(empty_cwd),
                env=env_d,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(r_extra.returncode, 2, msg=r_extra.stdout + r_extra.stderr)
            self.assertIn("Unexpected extra arguments", r_extra.stderr)
            self.assertNotIn("not recognized", r_extra.stderr.lower())
            self.assertEqual(list(temp_d.glob("bmad-template-setup-*.cmd")), [])
            self.assertNotIn(b"bmad-setup.cmd", shim_d.read_bytes())
            self.assertTrue(shim_d.read_bytes().startswith(b"@echo off\r\ngoto :bmad_sync_main\r\n"))

            # Case E: --help (exit 0), unknown flag (exit 2), and invalid bootstrap invocations (exit 2) all rescue wrapper shim
            for case_label, extra_argv, expected_rc in (
                ("help", ["--help"], 0),
                ("unknown-flag", ["--no-such-flag"], 2),
                ("boot-flag", ["bootstrap", "--mode", "local"], 2),
                ("boot-dir", ["bootstrap", str(empty_cwd)], 2),
            ):
                shim_e, temp_e, _cache_e, env_e = _make_prechange_env(case_label)
                r_e = subprocess.run(
                    ["cmd.exe", "/c", str(shim_e), *extra_argv],
                    cwd=str(empty_cwd),
                    env=env_e,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    check=False,
                )
                self.assertEqual(r_e.returncode, expected_rc, msg=f"{case_label}: {r_e.stdout}{r_e.stderr}")
                self.assertNotIn("not recognized", r_e.stderr.lower())
                self.assertEqual(list(temp_e.glob("bmad-template-setup-*.cmd")), [])
                self.assertNotIn(b"bmad-setup.cmd", shim_e.read_bytes())
                self.assertTrue(shim_e.read_bytes().startswith(b"@echo off\r\ngoto :bmad_sync_main\r\n"))

            # Case F: Pre-change wrapper shim invoked with --no-shim still upgrades the retired bmad-setup.cmd wrapper in place
            shim_f, temp_f, _cache_f, env_f = _make_prechange_env("noshim-legacy")
            r_f = subprocess.run(
                ["cmd.exe", "/c", str(shim_f), "update-all", "--no-shim", "--registry", str(empty_reg)],
                cwd=str(empty_cwd),
                env=env_f,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(r_f.returncode, 0, msg=r_f.stdout + r_f.stderr)
            self.assertIn("upgraded retired bmad-setup.cmd wrapper", r_f.stderr)
            self.assertNotIn("not recognized", r_f.stderr.lower())
            self.assertEqual(list(temp_f.glob("bmad-template-setup-*.cmd")), [])
            self.assertNotIn(b"bmad-setup.cmd", shim_f.read_bytes())
            self.assertTrue(shim_f.read_bytes().startswith(b"@echo off\r\ngoto :bmad_sync_main\r\n"))

    @unittest.skipUnless(sys.platform == "win32", "Windows-only .cmd failure-handling test")
    def test_bmad_sync_cmd_failure_handling(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bmad-test-failures-") as tmp:
            tmp_path = Path(tmp)
            dl_cmd = tmp_path / "bmad-sync.cmd"
            dl_cmd.write_bytes(
                BOOTSTRAP_CMD.read_text(encoding="utf-8").replace("\r\n", "\n").replace("\n", "\r\n").encode("utf-8")
            )
            empty_cwd = tmp_path / "EmptyCwd"
            empty_cwd.mkdir()

            # 1. uv SHA-256 mismatch: leaves CWD untouched, cleans temp zip, writes no bmad-sync.cmd
            dummy_zip = tmp_path / "dummy-uv.zip"
            dummy_zip.write_bytes(b"not a valid uv zip payload")
            bin_sha = tmp_path / "bin-sha"
            cache_sha = tmp_path / "cache-sha"
            sysroot = os.environ.get("SystemRoot", r"C:\Windows")
            minimal_path = (
                f"{sysroot}\\System32;{sysroot};{sysroot}\\System32\\WindowsPowerShell\\v1.0"
            )
            env_sha = os.environ.copy()
            for env_key in (
                "BMAD_LOCAL_REPO",
                "BMAD_RUN_CMD",
                "BMAD_UV_VERSION",
                "BMAD_GIT_URL",
                "BMAD_GIT_SHA256",
                "BMAD_OFFLINE",
            ):
                env_sha.pop(env_key, None)
            env_sha.update(
                {
                    "PATH": minimal_path,
                    "BMAD_CACHE_ROOT": str(cache_sha),
                    "BMAD_BIN_DIR": str(bin_sha),
                    "BMAD_SKIP_USER_PATH": "1",
                    "BMAD_UV_URL": dummy_zip.as_uri(),
                    "BMAD_UV_SHA256": "0" * 64,
                }
            )
            p_sha = subprocess.run(
                ["cmd.exe", "/c", str(dl_cmd)],
                cwd=str(empty_cwd),
                env=env_sha,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertNotEqual(p_sha.returncode, 0, msg=p_sha.stdout + p_sha.stderr)
            combined_sha = p_sha.stdout + p_sha.stderr
            self.assertIn("SHA-256 mismatch", combined_sha)
            self.assertNotIn("bmad-setup", combined_sha.lower())
            self.assertEqual(list(empty_cwd.iterdir()), [])
            self.assertFalse((bin_sha / "bmad-sync.cmd").exists())
            self.assertEqual(list(cache_sha.glob("uv-*.zip")), [])

            # 2. Git clone failure: exits non-zero, references bmad-sync (never bmad-setup), no bmad-sync.cmd
            bin_clone = tmp_path / "bin-clone"
            cache_clone = tmp_path / "cache-clone"
            env_clone = os.environ.copy()
            env_clone.pop("BMAD_LOCAL_REPO", None)
            env_clone["BMAD_REPO_URL"] = str(tmp_path / "nonexistent-remote-repo")
            env_clone["BMAD_CACHE_ROOT"] = str(cache_clone)
            env_clone["BMAD_BIN_DIR"] = str(bin_clone)
            env_clone["BMAD_SKIP_USER_PATH"] = "1"
            p_clone = subprocess.run(
                ["cmd.exe", "/c", str(dl_cmd)],
                cwd=str(empty_cwd),
                env=env_clone,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertNotEqual(p_clone.returncode, 0, msg=p_clone.stdout + p_clone.stderr)
            combined_clone = p_clone.stdout + p_clone.stderr
            self.assertIn("bmad-sync", combined_clone)
            self.assertNotIn("bmad-setup", combined_clone.lower())
            self.assertEqual(list(empty_cwd.iterdir()), [])
            self.assertFalse((bin_clone / "bmad-sync.cmd").exists())

            # 3. Rewritten/divergent upstream history + moved tag resets cache cleanly; missing branch fails cleanly (never bmad-setup)
            remote_div = tmp_path / "remote-div"
            remote_div.mkdir()
            init_git_repo(remote_div)
            (remote_div / "file.txt").write_text("v1\n", encoding="utf-8")
            run_git(remote_div, "add", "file.txt")
            run_git(remote_div, "commit", "-m", "v1")
            run_git(remote_div, "tag", "v0.1.0")

            cache_div = tmp_path / "cache-div"
            run_git(tmp_path, "clone", "--branch", "main", str(remote_div), str(cache_div / "repo"))
            # Advance remote, force-move v0.1.0, and create a divergent local commit in cache
            (remote_div / "file.txt").write_text("remote-v2\n", encoding="utf-8")
            run_git(remote_div, "add", "file.txt")
            run_git(remote_div, "commit", "-m", "remote-v2")
            run_git(remote_div, "tag", "-f", "v0.1.0", "HEAD")
            run_git(cache_div / "repo", "config", "user.email", "test@example.com")
            run_git(cache_div / "repo", "config", "user.name", "Test User")
            (cache_div / "repo" / "file.txt").write_text("local-diverge\n", encoding="utf-8")
            run_git(cache_div / "repo", "add", "file.txt")
            run_git(cache_div / "repo", "commit", "-m", "local-diverge")

            bin_div = tmp_path / "bin-div"
            env_div = dict(env_clone, BMAD_REPO_URL=str(remote_div), BMAD_CACHE_ROOT=str(cache_div), BMAD_BIN_DIR=str(bin_div))
            p_div = subprocess.run(
                ["cmd.exe", "/c", str(dl_cmd)],
                cwd=str(empty_cwd),
                env=env_div,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            # Cache resets cleanly to remote-v2 and moved v0.1.0, then fails only because dummy remote lacks installer/install.py
            self.assertEqual((cache_div / "repo" / "file.txt").read_text(encoding="utf-8"), "remote-v2\n")
            self.assertEqual(
                run_git(cache_div / "repo", "rev-parse", "v0.1.0").stdout.strip(),
                run_git(remote_div, "rev-parse", "HEAD").stdout.strip(),
            )
            self.assertNotEqual(p_div.returncode, 0, msg=p_div.stdout + p_div.stderr)
            combined_div = p_div.stdout + p_div.stderr
            self.assertIn("Installer script not found", combined_div)
            self.assertIn("bmad-sync", combined_div)
            self.assertNotIn("bmad-setup", combined_div.lower())
            self.assertEqual(list(empty_cwd.iterdir()), [])
            self.assertFalse((bin_div / "bmad-sync.cmd").exists())

            # Missing remote branch produces actionable checkout failure message (never bmad-setup)
            p_bad_br = subprocess.run(
                ["cmd.exe", "/c", str(dl_cmd)],
                cwd=str(empty_cwd),
                env=dict(env_div, BMAD_REPO_BRANCH="nonexistent-branch"),
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertNotEqual(p_bad_br.returncode, 0, msg=p_bad_br.stdout + p_bad_br.stderr)
            combined_bad_br = p_bad_br.stdout + p_bad_br.stderr
            self.assertIn("Failed to update cached repo to branch", combined_bad_br)
            self.assertIn("bmad-sync", combined_bad_br)
            self.assertNotIn("bmad-setup", combined_bad_br.lower())

            # 4. Python provisioning failure (assert distinct offline vs online branches)
            bin_py = tmp_path / "bin-py"
            env_py = os.environ.copy()
            env_py["BMAD_LOCAL_REPO"] = str(TEMPLATE_ROOT)
            env_py["BMAD_CACHE_ROOT"] = str(tmp_path / "cache-py")
            env_py["BMAD_BIN_DIR"] = str(bin_py)
            env_py["BMAD_SKIP_USER_PATH"] = "1"
            env_py["BMAD_PYTHON_VERSION"] = "3.99"
            env_py["UV_PYTHON_DOWNLOADS"] = "never"

            p_py_off = subprocess.run(
                ["cmd.exe", "/c", str(dl_cmd), "--offline"],
                cwd=str(empty_cwd),
                env=env_py,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertNotEqual(p_py_off.returncode, 0, msg=p_py_off.stdout + p_py_off.stderr)
            combined_py_off = p_py_off.stdout + p_py_off.stderr
            self.assertIn("not available locally and --offline was specified", combined_py_off)
            self.assertNotIn("Provisioning Python 3.99", combined_py_off)
            self.assertIn("bmad-sync", combined_py_off)
            self.assertNotIn("bmad-setup", combined_py_off.lower())
            self.assertEqual(list(empty_cwd.iterdir()), [])
            self.assertFalse((bin_py / "bmad-sync.cmd").exists())

            p_py_on = subprocess.run(
                ["cmd.exe", "/c", str(dl_cmd)],
                cwd=str(empty_cwd),
                env=env_py,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertNotEqual(p_py_on.returncode, 0, msg=p_py_on.stdout + p_py_on.stderr)
            combined_py_on = p_py_on.stdout + p_py_on.stderr
            self.assertIn("Failed to provision Python 3.99", combined_py_on)
            self.assertIn("bmad-sync", combined_py_on)
            self.assertNotIn("bmad-setup", combined_py_on.lower())
            self.assertEqual(list(empty_cwd.iterdir()), [])
            self.assertFalse((bin_py / "bmad-sync.cmd").exists())

            # 5. uv curl.exe download failure (missing file:// URL)
            bin_curl = tmp_path / "bin-curl"
            cache_curl = tmp_path / "cache-curl"
            env_curl = dict(
                env_sha,
                BMAD_CACHE_ROOT=str(cache_curl),
                BMAD_BIN_DIR=str(bin_curl),
                BMAD_UV_URL=(tmp_path / "missing-uv.zip").as_uri(),
            )
            p_curl = subprocess.run(
                ["cmd.exe", "/c", str(dl_cmd)],
                cwd=str(empty_cwd),
                env=env_curl,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertNotEqual(p_curl.returncode, 0, msg=p_curl.stdout + p_curl.stderr)
            combined_curl = p_curl.stdout + p_curl.stderr
            self.assertIn("Failed to download uv", combined_curl)
            self.assertIn("bmad-sync", combined_curl)
            self.assertNotIn("bmad-setup", combined_curl.lower())
            self.assertFalse((bin_curl / "bmad-sync.cmd").exists())

            # 6. PortableGit SHA-256 mismatch (uv present in bin dir, git absent from minimal PATH)
            uv_found = shutil.which("uv")
            if uv_found:
                bin_gitsha = tmp_path / "bin-gitsha"
                bin_gitsha.mkdir()
                shutil.copy2(uv_found, bin_gitsha / "uv.exe")
                dummy_git = tmp_path / "dummy-git.7z.exe"
                dummy_git.write_bytes(b"not a valid portablegit payload")
                cache_gitsha = tmp_path / "cache-gitsha"
                env_gitsha = dict(
                    env_sha,
                    BMAD_CACHE_ROOT=str(cache_gitsha),
                    BMAD_BIN_DIR=str(bin_gitsha),
                    BMAD_GIT_URL=dummy_git.as_uri(),
                    BMAD_GIT_SHA256="f" * 64,
                )
                env_gitsha.pop("BMAD_UV_URL", None)
                env_gitsha.pop("BMAD_UV_SHA256", None)
                p_gitsha = subprocess.run(
                    ["cmd.exe", "/c", str(dl_cmd)],
                    cwd=str(empty_cwd),
                    env=env_gitsha,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    check=False,
                )
                self.assertNotEqual(p_gitsha.returncode, 0, msg=p_gitsha.stdout + p_gitsha.stderr)
                combined_gitsha = p_gitsha.stdout + p_gitsha.stderr
                self.assertIn("SHA-256", combined_gitsha)
                self.assertIn("bmad-sync", combined_gitsha)
                self.assertNotIn("bmad-setup", combined_gitsha.lower())
                self.assertEqual(list(cache_gitsha.glob("PortableGit-*.7z.exe")), [])
                self.assertEqual(list(cache_gitsha.glob("PortableGit-stage-*")), [])
                self.assertEqual(list(cache_gitsha.rglob("*.7z.exe")), [])
                self.assertFalse((bin_gitsha / "bmad-sync.cmd").exists())

            # 7. --offline with missing repo cache
            cache_offmiss = tmp_path / "cache-offmiss"
            p_offmiss = subprocess.run(
                ["cmd.exe", "/c", str(dl_cmd), "--offline"],
                cwd=str(empty_cwd),
                env=dict(env_clone, BMAD_CACHE_ROOT=str(cache_offmiss), BMAD_BIN_DIR=str(tmp_path / "bin-offmiss")),
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertNotEqual(p_offmiss.returncode, 0, msg=p_offmiss.stdout + p_offmiss.stderr)
            self.assertIn("Template cache not found", p_offmiss.stdout + p_offmiss.stderr)
            self.assertIn("bmad-sync", p_offmiss.stdout + p_offmiss.stderr)

            # 8. Corrupt non-git %REPO_DIR%
            cache_corrupt = tmp_path / "cache-corrupt"
            (cache_corrupt / "repo").mkdir(parents=True)
            (cache_corrupt / "repo" / "stray.txt").write_text("leftover", encoding="utf-8")
            p_corrupt = subprocess.run(
                ["cmd.exe", "/c", str(dl_cmd)],
                cwd=str(empty_cwd),
                env=dict(env_clone, BMAD_CACHE_ROOT=str(cache_corrupt), BMAD_BIN_DIR=str(tmp_path / "bin-corrupt")),
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertNotEqual(p_corrupt.returncode, 0, msg=p_corrupt.stdout + p_corrupt.stderr)
            self.assertIn("without a valid Git repository", p_corrupt.stdout + p_corrupt.stderr)
            self.assertIn("bmad-sync", p_corrupt.stdout + p_corrupt.stderr)

            # 9. Missing installer/install.py in cache & failure when invoked from an *installed* bmad-sync.cmd
            cache_noinst = tmp_path / "cache-noinst"
            (cache_noinst / "repo" / ".git").mkdir(parents=True)
            bin_inst_fail = tmp_path / "bin-inst-fail"
            bin_inst_fail.mkdir()
            installed_fail_cmd = bin_inst_fail / "bmad-sync.cmd"
            shutil.copy2(dl_cmd, installed_fail_cmd)
            p_noinst = subprocess.run(
                ["cmd.exe", "/c", str(installed_fail_cmd), "--offline"],
                cwd=str(empty_cwd),
                env=dict(env_clone, BMAD_CACHE_ROOT=str(cache_noinst), BMAD_BIN_DIR=str(bin_inst_fail)),
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertNotEqual(p_noinst.returncode, 0, msg=p_noinst.stdout + p_noinst.stderr)
            combined_noinst = p_noinst.stdout + p_noinst.stderr
            self.assertIn("Installer script not found", combined_noinst)
            self.assertIn("bmad-sync", combined_noinst)
            self.assertNotIn("bmad-setup", combined_noinst.lower())

    def test_doctor_path_detection_user_path_helper_and_release_packaging(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bmad-test-doc-pkg-") as tmp:
            tmp_path = Path(tmp)
            tpl = tmp_path / "tpl"
            _copy_minimal_template(tpl, include_extra_skill=False)
            empty_cwd = tmp_path / "EmptyCwd"
            empty_cwd.mkdir()
            reg = tmp_path / "reg.json"

            # 1. cmd_doctor accurately reports not installed / INSTALLED (not on PATH) / OK (on PATH) using BMAD_ORIG_PATH
            bdir = tmp_path / "bin-doc"
            bdir.mkdir()
            if sys.platform == "win32":
                base_path = os.environ.get("PATH", "")
                # Filter out any existing directory containing bmad-sync so BMAD_ORIG_PATH is clean
                clean_parts = [
                    p for p in base_path.split(os.pathsep) if p and not (Path(p) / "bmad-sync.cmd").is_file()
                ]
                clean_path = os.pathsep.join(clean_parts)

                env_doc = dict(
                    os.environ,
                    BMAD_BIN_DIR=str(bdir),
                    BMAD_SKIP_USER_PATH="1",
                    BMAD_ORIG_PATH=clean_path,
                    PATH=f"{bdir}{os.pathsep}{clean_path}",
                )
                r_not = run_installer(
                    "doctor", "--no-shim", "--caller-cwd", str(empty_cwd), "--registry", str(reg), template_root=tpl, env=env_doc
                )
                self.assertEqual(r_not.returncode, 0, msg=r_not.stdout + r_not.stderr)
                self.assertIn("bmad-sync     : not installed yet", r_not.stdout)

                # Without --no-shim, installs bmad-sync.cmd, yet BMAD_ORIG_PATH does NOT contain bdir -> reports INSTALLED (not on PATH)
                r_inst = run_installer(
                    "doctor", "--caller-cwd", str(empty_cwd), "--registry", str(reg), template_root=tpl, env=env_doc
                )
                self.assertEqual(r_inst.returncode, 0, msg=r_inst.stdout + r_inst.stderr)
                self.assertIn(f"INSTALLED at {bdir / 'bmad-sync.cmd'}", r_inst.stdout)

                # With bdir present in BMAD_ORIG_PATH -> reports OK (on PATH)
                env_on_path = dict(env_doc, BMAD_ORIG_PATH=f"{bdir}{os.pathsep}{clean_path}")
                r_on = run_installer(
                    "doctor", "--no-shim", "--caller-cwd", str(empty_cwd), "--registry", str(reg), template_root=tpl, env=env_on_path
                )
                self.assertEqual(r_on.returncode, 0, msg=r_on.stdout + r_on.stderr)
                self.assertIn("bmad-sync     : OK -", r_on.stdout)
                self.assertIn("(on PATH)", r_on.stdout)
            else:
                real_which = shutil.which

                def _mock_which(name: str, path: str | None = None) -> str | None:
                    if name == "bmad-sync":
                        return str(bdir / "bmad-sync.cmd") if (path and str(bdir) in path.split(os.pathsep)) else None
                    return real_which(name, path=path)

                with patch.object(install_mod.shutil, "which", side_effect=_mock_which):
                    with patch.dict(os.environ, {"BMAD_BIN_DIR": str(bdir), "BMAD_ORIG_PATH": "/usr/bin"}):
                        out1 = io.StringIO()
                        with redirect_stdout(out1):
                            install_mod.cmd_doctor(tpl, None, reg, no_shim=True)
                        self.assertIn("bmad-sync     : not installed yet", out1.getvalue())

                        out2 = io.StringIO()
                        with redirect_stdout(out2):
                            install_mod.cmd_doctor(tpl, None, reg, no_shim=False)
                        self.assertIn(f"INSTALLED at {bdir / 'bmad-sync.cmd'}", out2.getvalue())

                    with patch.dict(os.environ, {"BMAD_BIN_DIR": str(bdir), "BMAD_ORIG_PATH": f"{bdir}{os.pathsep}/usr/bin"}):
                        out3 = io.StringIO()
                        with redirect_stdout(out3):
                            install_mod.cmd_doctor(tpl, None, reg, no_shim=True)
                        self.assertIn("bmad-sync     : OK -", out3.getvalue())
                        self.assertIn("(on PATH)", out3.getvalue())

            # 2. ensure_user_path_entry unit tests (PowerShell .NET API, drive-root C:\ handling, warning on failure, skip guard)
            with patch.object(install_mod.sys, "platform", "win32"):
                env_no_skip = {k: v for k, v in os.environ.items() if k != "BMAD_SKIP_USER_PATH"}
                with patch.dict(os.environ, env_no_skip, clear=True), patch.object(
                    install_mod.subprocess,
                    "run",
                    return_value=subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr=""),
                ) as mock_run:
                    self.assertTrue(install_mod.ensure_user_path_entry(Path("C:\\")))
                    self.assertEqual(mock_run.call_count, 1)
                    ps_args = mock_run.call_args.args[0]
                    self.assertIn("^[A-Za-z]:$", ps_args[-1])
                    self.assertIn("SetEnvironmentVariable('Path'", ps_args[-1])
                    self.assertEqual(mock_run.call_args.kwargs["env"]["BMAD_NEW_PATH_ENTRY"], "C:\\")

                # Non-zero PowerShell exit prints warning to stderr and returns False
                err_buf = io.StringIO()
                with patch.dict(os.environ, env_no_skip, clear=True), patch.object(
                    install_mod.subprocess,
                    "run",
                    return_value=subprocess.CompletedProcess(args=[], returncode=1, stdout="", stderr="registry denied"),
                ), redirect_stderr(err_buf):
                    self.assertFalse(install_mod.ensure_user_path_entry(bdir))
                self.assertIn("could not update persistent User PATH", err_buf.getvalue())

                # BMAD_SKIP_USER_PATH=1 skips PowerShell completely
                with patch.dict(os.environ, {"BMAD_SKIP_USER_PATH": "1"}), patch.object(
                    install_mod.subprocess, "run"
                ) as mock_skip:
                    self.assertTrue(install_mod.ensure_user_path_entry(bdir))
                    mock_skip.assert_not_called()

                # --no-shim and rejected downloaded runs never invoke ensure_user_path_entry
                dl_script = tmp_path / "dl" / "bmad-sync.cmd"
                dl_script.parent.mkdir()
                dl_script.write_text("@echo off\r\n", encoding="utf-8")
                with patch.dict(os.environ, dict(env_no_skip, BMAD_BIN_DIR=str(tmp_path / "bin-no-ps")), clear=True), patch.object(
                    install_mod, "ensure_user_path_entry"
                ) as mock_ensure, redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                    self.assertEqual(
                        install_mod.main(
                            ["--template-root", str(tpl), "--caller-cwd", str(empty_cwd), "--invoked-script", str(dl_script), "--no-shim"]
                        ),
                        0,
                    )
                    self.assertEqual(
                        install_mod.main(
                            ["--template-root", str(tpl), "--caller-cwd", str(empty_cwd), "--invoked-script", str(dl_script), "--mode", "local"]
                        ),
                        2,
                    )
                    mock_ensure.assert_not_called()

            # 3. Execute .github/workflows/release.yml embedded Python packaging snippet in a temp copy of the repo
            wf_text = (TEMPLATE_ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
            start_tok = "$script = @'\n"
            end_tok = "\n          '@"
            s_idx = wf_text.index(start_tok) + len(start_tok)
            e_idx = wf_text.index(end_tok, s_idx)
            import textwrap
            pkg_script = textwrap.dedent(wf_text[s_idx:e_idx])

            stage_repo = tmp_path / "release-stage"
            _copy_minimal_template(stage_repo, include_extra_skill=False)
            pkg_env = dict(os.environ, TAG="v9.9.9", REPO="ExampleOrg/bmad-template")
            pkg_proc = subprocess.run(
                [sys.executable, "-c", pkg_script],
                cwd=str(stage_repo),
                env=pkg_env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(pkg_proc.returncode, 0, msg=pkg_proc.stdout + pkg_proc.stderr)
            out_cmd = stage_repo / "dist" / "bmad-sync.cmd"
            out_sha = stage_repo / "dist" / "bmad-sync.cmd.sha256"
            out_notes = stage_repo / "dist" / "release-notes.md"
            self.assertTrue(out_cmd.is_file())
            self.assertTrue(out_sha.is_file())
            self.assertTrue(out_notes.is_file())
            cmd_bytes = out_cmd.read_bytes()
            self.assertIn(b"\r\n", cmd_bytes)
            self.assertNotIn(b"\r\r\n", cmd_bytes)
            self.assertEqual(cmd_bytes.count(b"\n"), cmd_bytes.count(b"\r\n"))
            import hashlib
            expected_sha = hashlib.sha256(cmd_bytes).hexdigest()
            self.assertEqual(out_sha.read_text(encoding="utf-8"), f"{expected_sha}  bmad-sync.cmd\n")
            notes_text = out_notes.read_text(encoding="utf-8")
            self.assertNotIn("bmad-setup", notes_text.lower())
            self.assertIn("https://github.com/ExampleOrg/bmad-template/releases/download/v9.9.9/bmad-sync.cmd", notes_text)
            self.assertNotIn("/releases/latest/download/bmad-sync.cmd", notes_text)
            self.assertIn("if ($LASTEXITCODE -eq 0)", notes_text)
            self.assertIn("Open a new terminal", notes_text)
            self.assertIn(f"{expected_sha}  bmad-sync.cmd", notes_text)

    def test_coderabbit_rules_cleanup_adoption_and_bootstrap_edge_cases(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bmad-test-cr-") as tmp:
            tmp_path = Path(tmp)
            tpl = tmp_path / "tpl"
            _copy_minimal_template(tpl, include_extra_skill=False)
            registry = tmp_path / "registry.json"

            # CR#6 (Python): relative BMAD_BIN_DIR rejected cleanly with exit 2
            with patch.dict(os.environ, {"BMAD_BIN_DIR": "relative\\bin"}):
                with self.assertRaises(ValueError):
                    install_mod.default_bin_dir()
            r_rel = run_installer(
                "bootstrap",
                "--no-shim",
                template_root=tpl,
                env=dict(os.environ, BMAD_BIN_DIR="relative/bin", BMAD_SKIP_USER_PATH="1"),
            )
            self.assertEqual(r_rel.returncode, 2, msg=r_rel.stdout + r_rel.stderr)
            self.assertIn("BMAD_BIN_DIR must be an absolute path", r_rel.stderr)

            # CR#7: remove_marked_block preserves tight spacing & extra project blank lines
            block = "<!-- bmad-template:start -->\nshared\n<!-- bmad-template:end -->"
            self.assertEqual(
                install_mod.remove_marked_block(f"A\n{block}\nB\n", install_mod.AGENTS_START_MARKER, install_mod.AGENTS_END_MARKER),
                "A\nB\n",
            )
            self.assertEqual(
                install_mod.remove_marked_block(
                    f"A\n\n\n{block}\n\n\nB\n", install_mod.AGENTS_START_MARKER, install_mod.AGENTS_END_MARKER
                ),
                "A\n\n\n\nB\n",
            )
            self.assertEqual(
                install_mod.remove_marked_block(
                    f"A\n\n{block}\n\nB\n", install_mod.AGENTS_START_MARKER, install_mod.AGENTS_END_MARKER
                ),
                "A\n\nB\n",
            )

            # CR#8: cmd_bootstrap returns 1 with manual guidance when ensure_user_path_entry returns False, and 0 with BMAD_SKIP_USER_PATH=1
            bdir_fail = tmp_path / "bin-path-fail"
            env_no_skip = {k: v for k, v in os.environ.items() if k != "BMAD_SKIP_USER_PATH"}
            env_no_skip["BMAD_BIN_DIR"] = str(bdir_fail)
            env_no_skip["BMAD_ORIG_PATH"] = ""
            err_buf = io.StringIO()
            out_buf = io.StringIO()
            with patch.object(install_mod.sys, "platform", "win32"), patch.dict(
                os.environ, env_no_skip, clear=True
            ), patch.object(install_mod, "ensure_user_path_entry", return_value=False), redirect_stdout(
                out_buf
            ), redirect_stderr(
                err_buf
            ):
                rc_fail = install_mod.cmd_bootstrap(tpl, no_shim=False)
            self.assertEqual(rc_fail, 1)
            self.assertNotIn("Bootstrap complete!", out_buf.getvalue())
            self.assertIn(str(bdir_fail / "bmad-sync.cmd"), err_buf.getvalue())
            self.assertIn(str(bdir_fail), err_buf.getvalue())

            bdir_skip = tmp_path / "bin-path-skip"
            out_skip = io.StringIO()
            with patch.object(install_mod.sys, "platform", "win32"), patch.dict(
                os.environ, dict(env_no_skip, BMAD_BIN_DIR=str(bdir_skip), BMAD_SKIP_USER_PATH="1"), clear=True
            ), redirect_stdout(out_skip):
                rc_skip = install_mod.cmd_bootstrap(tpl, no_shim=False)
            self.assertEqual(rc_skip, 0)
            self.assertIn("Bootstrap complete!", out_skip.getvalue())

            # CR#9: tracked pre-existing .github/instructions/bmad-template.instructions.md is refused without touching it or AGENTS.md
            p_tracked_cop = tmp_path / "TrackedCopilotConflict"
            p_tracked_cop.mkdir()
            init_git_repo(p_tracked_cop)
            orig_agents = "# Team Rules\n"
            orig_cop = "# Existing repo-owned copilot instructions\n"
            (p_tracked_cop / "AGENTS.md").write_text(orig_agents, encoding="utf-8")
            cop_file = p_tracked_cop / ".github" / "instructions" / "bmad-template.instructions.md"
            cop_file.parent.mkdir(parents=True)
            cop_file.write_text(orig_cop, encoding="utf-8")
            run_git(p_tracked_cop, "add", "AGENTS.md", ".github/instructions/bmad-template.instructions.md")
            run_git(p_tracked_cop, "commit", "-m", "track agents and copilot file")

            r_conflict = run_installer(
                str(p_tracked_cop),
                "--mode",
                "local",
                "--local-rules",
                "copilot",
                "--non-interactive",
                "--no-shim",
                "--registry",
                str(registry),
                template_root=tpl,
            )
            self.assertEqual(r_conflict.returncode, 1, msg=r_conflict.stdout + r_conflict.stderr)
            self.assertIn("Refusing to overwrite git-tracked", r_conflict.stderr)
            self.assertEqual(cop_file.read_text(encoding="utf-8"), orig_cop)
            self.assertEqual((p_tracked_cop / "AGENTS.md").read_text(encoding="utf-8"), orig_agents)
            self.assertFalse((p_tracked_cop / "_bmad" / ".bmad-template-state.json").exists())

            # CR#10: directory at .github/instructions/bmad-template.instructions.md during agents -> copilot switch leaves AGENTS.md & state intact
            p_dir_conflict = tmp_path / "DirCopilotConflict"
            p_dir_conflict.mkdir()
            init_git_repo(p_dir_conflict)
            (p_dir_conflict / "AGENTS.md").write_text("# App Rules\n", encoding="utf-8")
            run_git(p_dir_conflict, "add", "AGENTS.md")
            run_git(p_dir_conflict, "commit", "-m", "track agents")
            self.assertEqual(
                run_installer(
                    str(p_dir_conflict),
                    "--mode",
                    "local",
                    "--local-rules",
                    "agents",
                    "--non-interactive",
                    "--no-shim",
                    "--registry",
                    str(registry),
                    template_root=tpl,
                ).returncode,
                0,
            )
            agents_before = (p_dir_conflict / "AGENTS.md").read_text(encoding="utf-8")
            state_before = (p_dir_conflict / "_bmad" / ".bmad-template-state.json").read_text(encoding="utf-8")
            (p_dir_conflict / ".github" / "instructions" / "bmad-template.instructions.md").mkdir(parents=True)

            r_dir_fail = run_installer(
                str(p_dir_conflict),
                "--mode",
                "local",
                "--local-rules",
                "copilot",
                "--non-interactive",
                "--no-shim",
                "--registry",
                str(registry),
                template_root=tpl,
            )
            self.assertEqual(r_dir_fail.returncode, 1, msg=r_dir_fail.stdout + r_dir_fail.stderr)
            self.assertIn("Refusing to overwrite directory", r_dir_fail.stderr)
            self.assertEqual((p_dir_conflict / "AGENTS.md").read_text(encoding="utf-8"), agents_before)
            self.assertEqual((p_dir_conflict / "_bmad" / ".bmad-template-state.json").read_text(encoding="utf-8"), state_before)

            # CR#11: fresh local+agents adopting a pre-existing upstream block restores that exact block on switch to none, copilot, and uninstall
            upstream_block = "<!-- bmad-template:start -->\nUpstream org rules v1\n<!-- bmad-template:end -->"
            orig_upstream_agents = f"# Upstream Repo\n\n{upstream_block}\n\n# Footer\n"

            for action in ("none", "copilot", "uninstall"):
                p_adopt = tmp_path / f"AdoptRestore_{action}"
                p_adopt.mkdir()
                init_git_repo(p_adopt)
                (p_adopt / "AGENTS.md").write_text(orig_upstream_agents, encoding="utf-8")
                run_git(p_adopt, "add", "AGENTS.md")
                run_git(p_adopt, "commit", "-m", "track upstream block")

                # First install + re-sync adopt and preserve adopted_agents_block
                for _ in range(2):
                    r_ad = run_installer(
                        str(p_adopt),
                        "--mode",
                        "local",
                        "--local-rules",
                        "agents",
                        "--non-interactive",
                        "--no-shim",
                        "--registry",
                        str(registry),
                        template_root=tpl,
                    )
                    self.assertEqual(r_ad.returncode, 0, msg=r_ad.stdout + r_ad.stderr)
                st_ad = json.loads((p_adopt / "_bmad" / ".bmad-template-state.json").read_text(encoding="utf-8"))
                self.assertEqual(st_ad.get("adopted_agents_block"), upstream_block)
                self.assertNotIn("Upstream org rules v1", (p_adopt / "AGENTS.md").read_text(encoding="utf-8"))

                if action == "uninstall":
                    r_act = run_installer("uninstall", str(p_adopt), "--no-shim", "--registry", str(registry), template_root=tpl)
                    self.assertEqual(r_act.returncode, 0, msg=r_act.stdout + r_act.stderr)
                else:
                    r_act = run_installer(
                        str(p_adopt),
                        "--mode",
                        "local",
                        "--local-rules",
                        action,
                        "--non-interactive",
                        "--no-shim",
                        "--registry",
                        str(registry),
                        template_root=tpl,
                    )
                    self.assertEqual(r_act.returncode, 0, msg=r_act.stdout + r_act.stderr)
                    st_after = json.loads((p_adopt / "_bmad" / ".bmad-template-state.json").read_text(encoding="utf-8"))
                    self.assertNotIn("adopted_agents_block", st_after)

                self.assertEqual((p_adopt / "AGENTS.md").read_text(encoding="utf-8"), orig_upstream_agents)
                self.assertEqual(run_git(p_adopt, "status", "--porcelain").stdout.strip(), "")

    @unittest.skipUnless(sys.platform == "win32", "Windows-only .cmd security and arg edge-case test")
    def test_bmad_sync_cmd_cwd_hijack_double_dash_and_relative_bin_dir(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bmad-test-cmd-cr-") as tmp:
            tmp_path = Path(tmp)
            dl_cmd = tmp_path / "bmad-sync.cmd"
            shutil.copy2(BOOTSTRAP_CMD, dl_cmd)
            bin_dir = tmp_path / "bin"
            reg = tmp_path / "reg.json"

            # CR#2: fake uv.exe and git.exe in CWD are ignored even when CWD is prepended to PATH
            remote_repo = tmp_path / "remote-hijack"
            _copy_minimal_template(remote_repo, include_extra_skill=False)
            shutil.copytree(
                TEMPLATE_ROOT / "installer",
                remote_repo / "installer",
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "tests"),
            )
            init_git_repo(remote_repo)
            run_git(remote_repo, "add", "-A")
            run_git(remote_repo, "commit", "-m", "v1")

            hijack_cwd = tmp_path / "HijackCwd"
            hijack_cwd.mkdir()
            (hijack_cwd / "uv.exe").write_bytes(b"not-a-real-uv-exe")
            (hijack_cwd / "git.exe").write_bytes(b"not-a-real-git-exe")

            env_hijack = os.environ.copy()
            env_hijack.pop("BMAD_LOCAL_REPO", None)
            env_hijack["BMAD_REPO_URL"] = str(remote_repo)
            env_hijack["BMAD_REPO_BRANCH"] = "main"
            env_hijack["BMAD_CACHE_ROOT"] = str(tmp_path / "cache")
            env_hijack["BMAD_BIN_DIR"] = str(bin_dir)
            env_hijack["BMAD_SKIP_USER_PATH"] = "1"
            env_hijack["PATH"] = f"{hijack_cwd};{env_hijack['PATH']}"

            p_hijack = subprocess.run(
                ["cmd.exe", "/c", str(dl_cmd), "bootstrap", "--no-shim", "--registry", str(reg)],
                cwd=str(hijack_cwd),
                env=env_hijack,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(p_hijack.returncode, 0, msg=p_hijack.stdout + p_hijack.stderr)
            self.assertIn("Bootstrap complete!", p_hijack.stdout)
            self.assertTrue((tmp_path / "cache" / "repo" / ".git").exists())

            # CR#5: `bmad-sync.cmd -- --help` stops flag parsing at `--` and passes `--help` to Python as a target path
            empty_cwd = tmp_path / "EmptyCwd"
            empty_cwd.mkdir()
            env_local = os.environ.copy()
            env_local["BMAD_LOCAL_REPO"] = str(TEMPLATE_ROOT)
            env_local["BMAD_CACHE_ROOT"] = str(tmp_path / "cache")
            env_local["BMAD_BIN_DIR"] = str(bin_dir)
            env_local["BMAD_SKIP_USER_PATH"] = "1"
            p_dd = subprocess.run(
                ["cmd.exe", "/c", str(dl_cmd), "--no-shim", "--", "--help"],
                cwd=str(empty_cwd),
                env=env_local,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(p_dd.returncode, 1, msg=p_dd.stdout + p_dd.stderr)
            self.assertIn("Target directory does not exist", p_dd.stderr)
            self.assertIn("--help", p_dd.stderr)
            self.assertNotIn("usage: bmad-sync", p_dd.stdout)

            # CR#6 (.cmd): relative BMAD_BIN_DIR (and drive-relative C:rel) exit 2 without writing anything
            for bad_bin in ("relative\\bin", "C:drive-relative", ".\\bin"):
                p_rel = subprocess.run(
                    ["cmd.exe", "/c", str(dl_cmd)],
                    cwd=str(empty_cwd),
                    env=dict(env_local, BMAD_BIN_DIR=bad_bin),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    check=False,
                )
                self.assertEqual(p_rel.returncode, 2, msg=f"{bad_bin}: {p_rel.stdout}{p_rel.stderr}")
                self.assertIn("BMAD_BIN_DIR must be an absolute path", p_rel.stderr)
                self.assertEqual(list(empty_cwd.iterdir()), [])

    @unittest.skipUnless(sys.platform == "win32", "Windows-only PortableGit bootstrapper test")
    def test_bmad_sync_cmd_portablegit_extraction_recovery_spaces_and_idempotency(self) -> None:
        sysroot = os.environ.get("SystemRoot", r"C:\Windows")
        csc_exe = Path(sysroot) / "Microsoft.NET" / "Framework64" / "v4.0.30319" / "csc.exe"
        if not csc_exe.is_file():
            csc_exe = Path(sysroot) / "Microsoft.NET" / "Framework" / "v4.0.30319" / "csc.exe"
        real_git = shutil.which("git.exe") or shutil.which("git")
        real_uv = shutil.which("uv.exe") or shutil.which("uv")
        if not csc_exe.is_file() or not real_git or not real_uv:
            self.skipTest("Requires Windows .NET csc.exe, git, and uv on host")

        quote_arg_cs = r"""
    static string QuoteArg(string a)
    {
        if (a.Length == 0) return "\"\"";
        bool needQuote = false;
        foreach (char c in a)
        {
            if (c == ' ' || c == '\t' || c == '"' || c == '\n' || c == '\v')
            {
                needQuote = true;
                break;
            }
        }
        if (!needQuote) return a;
        var sb = new StringBuilder();
        sb.Append('"');
        int bs = 0;
        foreach (char c in a)
        {
            if (c == '\\') { bs++; }
            else if (c == '"')
            {
                sb.Append('\\', bs * 2 + 1);
                sb.Append('"');
                bs = 0;
            }
            else
            {
                if (bs > 0) { sb.Append('\\', bs); bs = 0; }
                sb.Append(c);
            }
        }
        if (bs > 0) sb.Append('\\', bs * 2);
        sb.Append('"');
        return sb.ToString();
    }
"""
        git_shim_cs = (
            "using System;\n"
            "using System.Diagnostics;\n"
            "using System.Text;\n"
            "class Program {\n"
            + quote_arg_cs
            + r"""
    static int Main(string[] args)
    {
        string realGit = Environment.GetEnvironmentVariable("BMAD_TEST_REAL_GIT");
        if (string.IsNullOrEmpty(realGit))
        {
            Console.Error.WriteLine("BMAD_TEST_REAL_GIT not set");
            return 99;
        }
        var parts = new string[args.Length];
        for (int i = 0; i < args.Length; i++) parts[i] = QuoteArg(args[i]);
        var psi = new ProcessStartInfo(realGit, string.Join(" ", parts));
        psi.UseShellExecute = false;
        using (var p = Process.Start(psi))
        {
            p.WaitForExit();
            return p.ExitCode;
        }
    }
}
"""
        )
        fake_sfx_cs = r"""using System;
using System.IO;
using System.Reflection;

class Program
{
    static int Main(string[] args)
    {
        string exeDir = Path.GetDirectoryName(Assembly.GetExecutingAssembly().Location);
        string outDir = null;
        foreach (string arg in args)
        {
            if (string.Equals(arg, "-y", StringComparison.OrdinalIgnoreCase))
            {
                continue;
            }
            if (arg.Length > 2 && arg.StartsWith("-o", StringComparison.OrdinalIgnoreCase))
            {
                outDir = arg.Substring(2);
                continue;
            }
            // Faithful 7zS.sfx behavior: stop parsing switches at first unknown token (e.g. -gm2)
            break;
        }
        if (string.IsNullOrEmpty(outDir))
        {
            outDir = Path.Combine(exeDir, "PortableGit");
        }
        string logPath = Environment.GetEnvironmentVariable("BMAD_TEST_SFX_LOG");
        if (!string.IsNullOrEmpty(logPath))
        {
            File.AppendAllText(logPath, outDir + " || " + Environment.CommandLine + Environment.NewLine);
        }
        if (Environment.GetEnvironmentVariable("BMAD_TEST_SFX_FAIL") == "1")
        {
            Directory.CreateDirectory(outDir);
            File.WriteAllText(Path.Combine(outDir, "partial.tmp"), "partial");
            Console.Error.WriteLine("Simulated PortableGit SFX extraction failure");
            return 2;
        }
        if (Environment.GetEnvironmentVariable("BMAD_TEST_SFX_NEG_FAIL") == "1")
        {
            string negCmdDir = Path.Combine(outDir, "cmd");
            Directory.CreateDirectory(negCmdDir);
            File.WriteAllText(Path.Combine(negCmdDir, "git.exe"), "corrupt-partial");
            Console.Error.WriteLine("Simulated PortableGit SFX negative crash exit");
            return -1;
        }
        if (Environment.GetEnvironmentVariable("BMAD_TEST_SFX_EMPTY") == "1")
        {
            Directory.CreateDirectory(outDir);
            File.WriteAllText(Path.Combine(outDir, "partial.tmp"), "missing git");
            return 0;
        }
        string shimSrc = Environment.GetEnvironmentVariable("BMAD_TEST_GIT_SHIM");
        if (string.IsNullOrEmpty(shimSrc) || !File.Exists(shimSrc))
        {
            Console.Error.WriteLine("BMAD_TEST_GIT_SHIM missing");
            return 98;
        }
        string cmdDir = Path.Combine(outDir, "cmd");
        Directory.CreateDirectory(cmdDir);
        File.Copy(shimSrc, Path.Combine(cmdDir, "git.exe"), true);
        return 0;
    }
}
"""
        ps_shim_cs = (
            "using System;\n"
            "using System.Diagnostics;\n"
            "using System.IO;\n"
            "using System.Text;\n"
            "class Program {\n"
            + quote_arg_cs
            + r"""
    static int Main(string[] args)
    {
        string joined = string.Join(" ", args);
        if (joined.IndexOf("SetEnvironmentVariable", StringComparison.OrdinalIgnoreCase) >= 0)
        {
            string entry = joined.IndexOf("BMAD_NEW_PATH_ENTRY", StringComparison.OrdinalIgnoreCase) >= 0
                ? Environment.GetEnvironmentVariable("BMAD_NEW_PATH_ENTRY")
                : Environment.GetEnvironmentVariable("NEW_PATH_ENTRY");
            string logPath = Environment.GetEnvironmentVariable("BMAD_TEST_USER_PATH_LOG");
            string replaceLogPath = Environment.GetEnvironmentVariable("BMAD_TEST_USER_PATH_REPLACE_LOG");
            string oldEntry = Environment.GetEnvironmentVariable("OLD_PATH_ENTRY");
            if (entry == null)
            {
                Console.Error.WriteLine("ps-shim: missing PATH entry environment variable");
                return 97;
            }
            if (!string.IsNullOrEmpty(logPath))
            {
                File.AppendAllText(logPath, entry + Environment.NewLine);
            }
            if (!string.IsNullOrEmpty(replaceLogPath) && !string.IsNullOrEmpty(oldEntry))
            {
                File.AppendAllText(replaceLogPath, oldEntry + " => " + entry + Environment.NewLine);
            }
            return 0;
        }
        string realPs = Environment.GetEnvironmentVariable("BMAD_TEST_REAL_POWERSHELL");
        if (string.IsNullOrEmpty(realPs))
        {
            string sr = Environment.GetEnvironmentVariable("SystemRoot") ?? @"C:\Windows";
            realPs = Path.Combine(sr, @"System32\WindowsPowerShell\v1.0\powershell.exe");
        }
        var parts = new string[args.Length];
        for (int i = 0; i < args.Length; i++) parts[i] = QuoteArg(args[i]);
        var psi = new ProcessStartInfo(realPs, string.Join(" ", parts));
        psi.UseShellExecute = false;
        using (var p = Process.Start(psi))
        {
            p.WaitForExit();
            return p.ExitCode;
        }
    }
}
"""
        )

        def _compile_cs(src_path: Path, out_exe: Path, code: str) -> None:
            src_path.write_text(code, encoding="utf-8")
            res = subprocess.run(
                [str(csc_exe), "/nologo", "/optimize+", f"/out:{out_exe}", str(src_path)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(res.returncode, 0, msg=f"csc failed for {src_path.name}:\n{res.stdout}\n{res.stderr}")

        with tempfile.TemporaryDirectory(prefix="bmad-test-pgit-") as tmp:
            tmp_path = Path(tmp)
            stubs_dir = tmp_path / "stubs"
            stubs_dir.mkdir()
            ps_shim_dir = tmp_path / "ps-shim"
            ps_shim_dir.mkdir()

            git_shim_exe = stubs_dir / "git-shim.exe"
            fake_sfx_exe = stubs_dir / "fake-portablegit.7z.exe"
            ps_shim_exe = ps_shim_dir / "powershell.exe"
            _compile_cs(stubs_dir / "git-shim.cs", git_shim_exe, git_shim_cs)
            _compile_cs(stubs_dir / "fake-portablegit.cs", fake_sfx_exe, fake_sfx_cs)
            _compile_cs(stubs_dir / "ps-shim.cs", ps_shim_exe, ps_shim_cs)
            fake_sfx_sha256 = hashlib.sha256(fake_sfx_exe.read_bytes()).hexdigest()

            # Defect reproduction check: prove stub reproduces 7zS.sfx stopping switch parsing at -gm2
            gm2_probe_dir = tmp_path / "gm2-probe-target"
            gm2_probe_dir.mkdir()
            probe_env = os.environ.copy()
            for k in ("BMAD_TEST_SFX_FAIL", "BMAD_TEST_SFX_NEG_FAIL", "BMAD_TEST_SFX_EMPTY", "BMAD_TEST_SFX_LOG"):
                probe_env.pop(k, None)
            probe_env["BMAD_TEST_GIT_SHIM"] = str(git_shim_exe)
            p_gm2 = subprocess.run(
                [str(fake_sfx_exe), "-y", "-gm2", f"-o{gm2_probe_dir}"],
                env=probe_env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(p_gm2.returncode, 0, msg=p_gm2.stdout + p_gm2.stderr)
            self.assertFalse((gm2_probe_dir / "cmd" / "git.exe").exists())
            self.assertTrue((stubs_dir / "PortableGit" / "cmd" / "git.exe").is_file())
            shutil.rmtree(stubs_dir / "PortableGit")

            # Prepare local template remote repo and downloaded bmad-sync.cmd (in a directory with spaces)
            dl_dir = tmp_path / "dl dir with spaces"
            dl_dir.mkdir()
            dl_cmd = dl_dir / "bmad-sync.cmd"
            dl_cmd.write_bytes(
                BOOTSTRAP_CMD.read_text(encoding="utf-8").replace("\r\n", "\n").replace("\n", "\r\n").encode("utf-8")
            )
            remote_repo = tmp_path / "remote-template"
            _copy_minimal_template(remote_repo, include_extra_skill=False)
            shutil.copytree(
                TEMPLATE_ROOT / "installer",
                remote_repo / "installer",
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "tests"),
            )
            init_git_repo(remote_repo)
            run_git(remote_repo, "add", "-A")
            run_git(remote_repo, "commit", "-m", "v1")

            empty_cwd = tmp_path / "EmptyCwd"
            empty_cwd.mkdir()
            real_ps = Path(sysroot) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
            minimal_path = f"{ps_shim_dir};{sysroot}\\System32;{sysroot};{sysroot}\\System32\\WindowsPowerShell\\v1.0"
            py_dir = Path(sys.executable).parent
            if not (py_dir / "git.exe").exists():
                minimal_path = f"{minimal_path};{py_dir}"

            def _make_env(
                cache_dir: Path,
                bin_dir: Path,
                sfx_log: Path,
                user_path_log: Path,
                **overrides: str | None,
            ) -> dict[str, str]:
                bin_dir.mkdir(parents=True, exist_ok=True)
                if not (bin_dir / "uv.exe").is_file():
                    shutil.copy2(real_uv, bin_dir / "uv.exe")
                env = os.environ.copy()
                for k in (
                    "BMAD_LOCAL_REPO",
                    "BMAD_RUN_CMD",
                    "BMAD_UV_VERSION",
                    "BMAD_UV_URL",
                    "BMAD_UV_SHA256",
                    "BMAD_PYTHON_VERSION",
                    "BMAD_GIT_TAG",
                    "BMAD_GIT_FILE_VER",
                    "BMAD_GIT_URL",
                    "BMAD_GIT_SHA256",
                    "BMAD_PORTABLE_GIT_DIR",
                    "BMAD_OFFLINE",
                    "BMAD_SKIP_USER_PATH",
                    "BMAD_TEST_SFX_FAIL",
                    "BMAD_TEST_SFX_NEG_FAIL",
                    "BMAD_TEST_SFX_EMPTY",
                    "BMAD_TEST_USER_PATH_REPLACE_LOG",
                    "OLD_PATH_ENTRY",
                    "NEW_PATH_ENTRY",
                    "BMAD_NEW_PATH_ENTRY",
                    "UV_PYTHON",
                    "UV_PYTHON_PREFERENCE",
                ):
                    env.pop(k, None)
                env.update(
                    {
                        "PATH": minimal_path,
                        "BMAD_CACHE_ROOT": str(cache_dir),
                        "BMAD_BIN_DIR": str(bin_dir),
                        "BMAD_PORTABLE_GIT_DIR": str(cache_dir / "git"),
                        "BMAD_REPO_URL": str(remote_repo),
                        "BMAD_REPO_BRANCH": "main",
                        "BMAD_GIT_URL": fake_sfx_exe.as_uri(),
                        "BMAD_GIT_SHA256": fake_sfx_sha256,
                        "BMAD_TEST_REAL_GIT": real_git,
                        "BMAD_TEST_GIT_SHIM": str(git_shim_exe),
                        "BMAD_TEST_REAL_POWERSHELL": str(real_ps),
                        "BMAD_TEST_SFX_LOG": str(sfx_log),
                        "BMAD_TEST_USER_PATH_LOG": str(user_path_log),
                        "UV_PYTHON_DOWNLOADS": "never",
                    }
                )
                for k, v in overrides.items():
                    if v is None:
                        env.pop(k, None)
                    else:
                        env[k] = v
                return env

            def _read_lines(path: Path) -> list[str]:
                if not path.is_file():
                    return []
                return [line.strip() for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]

            def _run_cmd_script(
                script: Path,
                *script_args: str,
                env: dict[str, str],
                cwd: Path = empty_cwd,
            ) -> subprocess.CompletedProcess[str]:
                # Wrap the full command with /s /c "..." so cmd.exe strips only the outer quotes even when
                # both script and argument paths contain spaces (e.g. TEMP under C:\Users\Jane Doe).
                inner = subprocess.list2cmdline([str(script), *script_args])
                return subprocess.run(
                    f'cmd.exe /s /c "{inner}"',
                    cwd=str(cwd),
                    env=env,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    check=False,
                )

            # Case 1: Default downloaded first run (no subcommand, shims enabled) with Git absent from minimal PATH
            cache1 = tmp_path / "cache-fresh"
            bin1 = tmp_path / "bin-fresh"
            sfx_log1 = tmp_path / "sfx1.log"
            upath_log1 = tmp_path / "upath1.log"
            reg1_dir = tmp_path / "reg dir with spaces"
            reg1_dir.mkdir()
            reg1 = reg1_dir / "reg1.json"
            p1 = _run_cmd_script(
                dl_cmd,
                "--registry",
                str(reg1),
                env=_make_env(cache1, bin1, sfx_log1, upath_log1),
            )
            self.assertEqual(p1.returncode, 0, msg=p1.stdout + p1.stderr)
            self.assertIn("Bootstrap complete!", p1.stdout)
            self.assertIn("PortableGit installed and added to your user PATH.", p1.stdout)
            self.assertTrue((cache1 / "git" / "cmd" / "git.exe").is_file())
            self.assertTrue((cache1 / "repo" / ".git").exists())
            self.assertTrue((bin1 / "bmad-sync.cmd").is_file())
            self.assertEqual(list(empty_cwd.iterdir()), [])
            self.assertEqual(list(cache1.rglob("*.7z.exe")), [])
            self.assertEqual(list(cache1.glob("PortableGit-stage-*")), [])
            self.assertFalse((cache1 / "PortableGit").exists())
            sfx_entries1 = _read_lines(sfx_log1)
            self.assertEqual(len(sfx_entries1), 1)
            self.assertIn(" -y ", sfx_entries1[0])
            self.assertIn(f'"-o{cache1 / "git"}"', sfx_entries1[0])
            self.assertNotIn("-gm2", sfx_entries1[0].lower())
            self.assertIn(str(cache1 / "git" / "cmd"), _read_lines(upath_log1))

            # Case 2: Recovery from failed managed cache (stale <cache>\git + orphaned <cache>\PortableGit)
            # Also exercises BMAD_GIT_URL override without BMAD_GIT_SHA256 warning branch
            cache2 = tmp_path / "cache-recover"
            (cache2 / "git").mkdir(parents=True)
            (cache2 / "git" / ".bmad-portablegit").write_text("managed-by-bmad-sync\n", encoding="utf-8")
            (cache2 / "git" / "stale.tmp").write_text("stale partial", encoding="utf-8")
            (cache2 / "PortableGit" / "cmd").mkdir(parents=True)
            (cache2 / "PortableGit" / "cmd" / "git.exe").write_bytes(b"orphaned v1.0.0 git")
            (cache2 / "PortableGit" / "orphan.txt").write_text("leftover", encoding="utf-8")
            bin2 = tmp_path / "bin-recover"
            sfx_log2 = tmp_path / "sfx2.log"
            upath_log2 = tmp_path / "upath2.log"
            reg2 = tmp_path / "reg2.json"
            p2 = _run_cmd_script(
                dl_cmd,
                "bootstrap",
                "--no-shim",
                "--registry",
                str(reg2),
                env=_make_env(cache2, bin2, sfx_log2, upath_log2, BMAD_GIT_SHA256=None),
            )
            self.assertEqual(p2.returncode, 0, msg=p2.stdout + p2.stderr)
            self.assertIn("skipping SHA-256 check", p2.stdout)
            self.assertTrue((cache2 / "git" / "cmd" / "git.exe").is_file())
            self.assertFalse((cache2 / "git" / "stale.tmp").exists())
            self.assertFalse((cache2 / "PortableGit").exists())
            self.assertTrue((cache2 / "repo" / ".git").exists())
            self.assertEqual(list(cache2.rglob("*.7z.exe")), [])
            self.assertEqual(list(cache2.glob("PortableGit-stage-*")), [])
            sfx_entries2 = _read_lines(sfx_log2)
            self.assertEqual(len(sfx_entries2), 1)
            self.assertIn(f'"-o{cache2 / "git"}"', sfx_entries2[0])
            self.assertEqual(_read_lines(upath_log2), [])

            # Case 3: Fresh-terminal idempotent re-run reuses <cache>\git\cmd\git.exe without downloading
            # 3a: Fallback reuse when <cache>\git\cmd is not yet on PATH
            sfx_log3 = tmp_path / "sfx3.log"
            upath_log3 = tmp_path / "upath3.log"
            unreachable_sfx = (tmp_path / "must-not-be-downloaded.7z.exe").as_uri()
            p3 = _run_cmd_script(
                dl_cmd,
                "bootstrap",
                "--registry",
                str(reg2),
                env=_make_env(
                    cache2,
                    bin2,
                    sfx_log3,
                    upath_log3,
                    BMAD_GIT_URL=unreachable_sfx,
                    BMAD_GIT_SHA256="1" * 64,
                ),
            )
            self.assertEqual(p3.returncode, 0, msg=p3.stdout + p3.stderr)
            self.assertEqual(_read_lines(sfx_log3), [])
            self.assertIn(str(cache2 / "git" / "cmd"), _read_lines(upath_log3))

            # 3b: Actual fresh-terminal case where <cache>\git\cmd is already on PATH (lines 191-192)
            sfx_log3_onpath = tmp_path / "sfx3-onpath.log"
            upath_log3_onpath = tmp_path / "upath3-onpath.log"
            p3_onpath = _run_cmd_script(
                dl_cmd,
                "bootstrap",
                "--registry",
                str(reg2),
                env=_make_env(
                    cache2,
                    bin2,
                    sfx_log3_onpath,
                    upath_log3_onpath,
                    PATH=f"{cache2 / 'git' / 'cmd'};{minimal_path}",
                    BMAD_GIT_URL=unreachable_sfx,
                    BMAD_GIT_SHA256="1" * 64,
                ),
            )
            self.assertEqual(p3_onpath.returncode, 0, msg=p3_onpath.stdout + p3_onpath.stderr)
            self.assertEqual(_read_lines(sfx_log3_onpath), [])
            self.assertNotIn(str(cache2 / "git" / "cmd"), _read_lines(upath_log3_onpath))

            # 3c/3d: Re-run with BMAD_SKIP_USER_PATH=1 and with --no-shim skips User PATH updates
            upath_log3_skip = tmp_path / "upath3-skip.log"
            p3_skip = _run_cmd_script(
                dl_cmd,
                "bootstrap",
                "--registry",
                str(reg2),
                env=_make_env(
                    cache2,
                    bin2,
                    sfx_log3,
                    upath_log3_skip,
                    BMAD_GIT_URL=unreachable_sfx,
                    BMAD_SKIP_USER_PATH="1",
                ),
            )
            self.assertEqual(p3_skip.returncode, 0, msg=p3_skip.stdout + p3_skip.stderr)
            self.assertEqual(_read_lines(sfx_log3), [])
            self.assertEqual(_read_lines(upath_log3_skip), [])

            upath_log3_noshim = tmp_path / "upath3-noshim.log"
            p3_noshim = _run_cmd_script(
                dl_cmd,
                "bootstrap",
                "--no-shim",
                "--registry",
                str(reg2),
                env=_make_env(
                    cache2,
                    bin2,
                    sfx_log3,
                    upath_log3_noshim,
                    BMAD_GIT_URL=unreachable_sfx,
                ),
            )
            self.assertEqual(p3_noshim.returncode, 0, msg=p3_noshim.stdout + p3_noshim.stderr)
            self.assertEqual(_read_lines(sfx_log3), [])
            self.assertEqual(_read_lines(upath_log3_noshim), [])

            # Case 4: Custom BMAD_CACHE_ROOT with spaces and parentheses + User PATH helper invocation
            cache4 = tmp_path / "Cache Root (Spaces Test)"
            bin4 = tmp_path / "bin-spaces"
            sfx_log4 = tmp_path / "sfx4.log"
            upath_log4 = tmp_path / "upath4.log"
            reg4 = tmp_path / "reg4.json"
            p4 = _run_cmd_script(
                dl_cmd,
                "bootstrap",
                "--registry",
                str(reg4),
                env=_make_env(cache4, bin4, sfx_log4, upath_log4),
            )
            self.assertEqual(p4.returncode, 0, msg=p4.stdout + p4.stderr)
            self.assertIn("PortableGit installed and added to your user PATH.", p4.stdout)
            self.assertTrue((cache4 / "git" / "cmd" / "git.exe").is_file())
            self.assertTrue((cache4 / "repo" / ".git").exists())
            self.assertEqual(list(cache4.rglob("*.7z.exe")), [])
            self.assertEqual(list(cache4.glob("PortableGit-stage-*")), [])
            self.assertFalse((cache4 / "PortableGit").exists())
            sfx_entries4 = _read_lines(sfx_log4)
            self.assertEqual(len(sfx_entries4), 1)
            self.assertIn(f'"-o{cache4 / "git"}"', sfx_entries4[0])
            self.assertIn(str(cache4 / "git" / "cmd"), _read_lines(upath_log4))

            # Fresh-terminal re-run on the spaces+parens cache exercises :repo_update with parens in BMAD_GIT_EXE and REPO_DIR
            sfx_log4_rerun = tmp_path / "sfx4-rerun.log"
            upath_log4_rerun = tmp_path / "upath4-rerun.log"
            p4_rerun = _run_cmd_script(
                dl_cmd,
                "bootstrap",
                "--no-shim",
                "--registry",
                str(reg4),
                env=_make_env(
                    cache4,
                    bin4,
                    sfx_log4_rerun,
                    upath_log4_rerun,
                    BMAD_GIT_URL=unreachable_sfx,
                    BMAD_GIT_SHA256="1" * 64,
                ),
            )
            self.assertEqual(p4_rerun.returncode, 0, msg=p4_rerun.stdout + p4_rerun.stderr)
            self.assertIn("Bootstrap complete!", p4_rerun.stdout)
            # Proves CUR_ORIGIN matched BMAD_REPO_URL instead of silently falling through to remote set-url
            self.assertNotIn("Updating cached template origin URL", p4_rerun.stdout)
            self.assertNotIn("was unexpected at this time", p4_rerun.stderr)
            self.assertIn("Reset branch 'main'", p4_rerun.stderr)
            self.assertEqual(_read_lines(sfx_log4_rerun), [])
            self.assertEqual(_read_lines(upath_log4_rerun), [])

            # Divergent/rewritten commit + force-moved tag on spaces+parens cache resets cleanly to origin/main
            run_git(remote_repo, "tag", "v0.1.0")
            run_git(cache4 / "repo", "fetch", "--tags", "origin")
            (remote_repo / "advance.txt").write_text("remote-v2\n", encoding="utf-8")
            run_git(remote_repo, "add", "advance.txt")
            run_git(remote_repo, "commit", "-m", "remote-v2")
            run_git(remote_repo, "tag", "-f", "v0.1.0", "HEAD")
            run_git(cache4 / "repo", "config", "user.email", "test@example.com")
            run_git(cache4 / "repo", "config", "user.name", "Test User")
            (cache4 / "repo" / "advance.txt").write_text("local-diverge\n", encoding="utf-8")
            run_git(cache4 / "repo", "add", "advance.txt")
            run_git(cache4 / "repo", "commit", "-m", "local-diverge")
            p4_div = _run_cmd_script(
                dl_cmd,
                "bootstrap",
                "--no-shim",
                "--registry",
                str(reg4),
                env=_make_env(
                    cache4,
                    bin4,
                    sfx_log4_rerun,
                    upath_log4_rerun,
                    BMAD_GIT_URL=unreachable_sfx,
                    BMAD_GIT_SHA256="1" * 64,
                ),
            )
            self.assertEqual(p4_div.returncode, 0, msg=p4_div.stdout + p4_div.stderr)
            self.assertIn("Bootstrap complete!", p4_div.stdout)
            self.assertEqual((cache4 / "repo" / "advance.txt").read_text(encoding="utf-8"), "remote-v2\n")
            self.assertEqual(
                run_git(cache4 / "repo", "rev-parse", "v0.1.0").stdout.strip(),
                run_git(remote_repo, "rev-parse", "HEAD").stdout.strip(),
            )
            self.assertNotIn("Updating cached template origin URL", p4_div.stdout)

            # Case 5a: --offline with missing Git exits 1 before downloading
            cache5a = tmp_path / "cache-offline"
            bin5a = tmp_path / "bin-offline"
            sfx_log5a = tmp_path / "sfx5a.log"
            upath_log5a = tmp_path / "upath5a.log"
            p5a = _run_cmd_script(
                dl_cmd,
                "bootstrap",
                "--offline",
                "--no-shim",
                env=_make_env(cache5a, bin5a, sfx_log5a, upath_log5a),
            )
            self.assertEqual(p5a.returncode, 1, msg=p5a.stdout + p5a.stderr)
            self.assertIn("--offline was specified", p5a.stdout + p5a.stderr)
            self.assertIn("bmad-sync", p5a.stdout + p5a.stderr)
            self.assertEqual(_read_lines(sfx_log5a), [])
            self.assertEqual(_read_lines(upath_log5a), [])
            self.assertFalse((cache5a / "git").exists())
            self.assertFalse((bin5a / "bmad-sync.cmd").exists())
            self.assertEqual(list(cache5a.glob("PortableGit-stage-*")), [])
            self.assertEqual(list(empty_cwd.iterdir()), [])

            # Case 5b: SHA-256 mismatch cleans stage dir + .7z.exe and leaves pre-existing dirs untouched
            cache5b = tmp_path / "cache-sha-preserve"
            (cache5b / "PortableGit").mkdir(parents=True)
            (cache5b / "PortableGit" / "keep.txt").write_text("keep-orphan", encoding="utf-8")
            (cache5b / "git").mkdir(parents=True)
            (cache5b / "git" / ".bmad-portablegit").write_text("managed-by-bmad-sync\n", encoding="utf-8")
            (cache5b / "git" / "keep.txt").write_text("keep-git", encoding="utf-8")
            bin5b = tmp_path / "bin-sha-preserve"
            sfx_log5b = tmp_path / "sfx5b.log"
            upath_log5b = tmp_path / "upath5b.log"
            p5b = _run_cmd_script(
                dl_cmd,
                "bootstrap",
                "--no-shim",
                env=_make_env(cache5b, bin5b, sfx_log5b, upath_log5b, BMAD_GIT_SHA256="a" * 64),
            )
            self.assertEqual(p5b.returncode, 1, msg=p5b.stdout + p5b.stderr)
            self.assertIn("SHA-256", p5b.stdout + p5b.stderr)
            self.assertIn("bmad-sync", p5b.stdout + p5b.stderr)
            self.assertEqual(_read_lines(sfx_log5b), [])
            self.assertEqual(_read_lines(upath_log5b), [])
            self.assertEqual(list(cache5b.glob("PortableGit-stage-*")), [])
            self.assertEqual(list(cache5b.rglob("*.7z.exe")), [])
            self.assertTrue((cache5b / "PortableGit" / "keep.txt").is_file())
            self.assertTrue((cache5b / "git" / "keep.txt").is_file())
            self.assertFalse((bin5b / "bmad-sync.cmd").exists())
            self.assertEqual(list(empty_cwd.iterdir()), [])

            # Case 5c: Download failure cleans stage dir and leaves pre-existing dirs untouched
            cache5c = tmp_path / "cache-dl-fail"
            (cache5c / "PortableGit").mkdir(parents=True)
            (cache5c / "PortableGit" / "keep.txt").write_text("keep-orphan", encoding="utf-8")
            bin5c = tmp_path / "bin-dl-fail"
            sfx_log5c = tmp_path / "sfx5c.log"
            upath_log5c = tmp_path / "upath5c.log"
            p5c = _run_cmd_script(
                dl_cmd,
                "bootstrap",
                "--no-shim",
                env=_make_env(cache5c, bin5c, sfx_log5c, upath_log5c, BMAD_GIT_URL=unreachable_sfx),
            )
            self.assertEqual(p5c.returncode, 1, msg=p5c.stdout + p5c.stderr)
            self.assertIn("Failed to download PortableGit", p5c.stdout + p5c.stderr)
            self.assertEqual(_read_lines(sfx_log5c), [])
            self.assertEqual(_read_lines(upath_log5c), [])
            self.assertEqual(list(cache5c.glob("PortableGit-stage-*")), [])
            self.assertTrue((cache5c / "PortableGit" / "keep.txt").is_file())
            self.assertFalse((bin5c / "bmad-sync.cmd").exists())
            self.assertEqual(list(empty_cwd.iterdir()), [])

            # Case 5d: SFX positive non-zero exit cleans both stage dir and partial <cache>\git
            cache5d = tmp_path / "cache-sfx-fail"
            bin5d = tmp_path / "bin-sfx-fail"
            sfx_log5d = tmp_path / "sfx5d.log"
            upath_log5d = tmp_path / "upath5d.log"
            p5d = _run_cmd_script(
                dl_cmd,
                "bootstrap",
                "--no-shim",
                env=_make_env(cache5d, bin5d, sfx_log5d, upath_log5d, BMAD_TEST_SFX_FAIL="1"),
            )
            self.assertEqual(p5d.returncode, 1, msg=p5d.stdout + p5d.stderr)
            self.assertIn("Failed to extract PortableGit", p5d.stdout + p5d.stderr)
            self.assertIn("bmad-sync", p5d.stdout + p5d.stderr)
            self.assertEqual(len(_read_lines(sfx_log5d)), 1)
            self.assertEqual(_read_lines(upath_log5d), [])
            self.assertEqual(list(cache5d.glob("PortableGit-stage-*")), [])
            self.assertFalse((cache5d / "git").exists())
            self.assertFalse((bin5d / "bmad-sync.cmd").exists())
            self.assertEqual(list(empty_cwd.iterdir()), [])

            # Case 5e: SFX negative exit code (-1, e.g. NTSTATUS crash after writing cmd\git.exe) still fails and cleans up
            cache5e_neg = tmp_path / "cache-sfx-neg-fail"
            bin5e_neg = tmp_path / "bin-sfx-neg-fail"
            sfx_log5e_neg = tmp_path / "sfx5e-neg.log"
            upath_log5e_neg = tmp_path / "upath5e-neg.log"
            p5e_neg = _run_cmd_script(
                dl_cmd,
                "bootstrap",
                "--no-shim",
                env=_make_env(cache5e_neg, bin5e_neg, sfx_log5e_neg, upath_log5e_neg, BMAD_TEST_SFX_NEG_FAIL="1"),
            )
            self.assertEqual(p5e_neg.returncode, 1, msg=p5e_neg.stdout + p5e_neg.stderr)
            self.assertIn("Failed to extract PortableGit", p5e_neg.stdout + p5e_neg.stderr)
            self.assertEqual(len(_read_lines(sfx_log5e_neg)), 1)
            self.assertEqual(_read_lines(upath_log5e_neg), [])
            self.assertEqual(list(cache5e_neg.glob("PortableGit-stage-*")), [])
            self.assertFalse((cache5e_neg / "git").exists())
            self.assertFalse((bin5e_neg / "bmad-sync.cmd").exists())
            self.assertEqual(list(empty_cwd.iterdir()), [])

            # Case 5f: SFX exit 0 without producing cmd\git.exe cleans both stage dir and partial <cache>\git
            cache5e = tmp_path / "cache-sfx-empty"
            bin5e = tmp_path / "bin-sfx-empty"
            sfx_log5e = tmp_path / "sfx5e.log"
            upath_log5e = tmp_path / "upath5e.log"
            p5e = _run_cmd_script(
                dl_cmd,
                "bootstrap",
                "--no-shim",
                env=_make_env(cache5e, bin5e, sfx_log5e, upath_log5e, BMAD_TEST_SFX_EMPTY="1"),
            )
            self.assertEqual(p5e.returncode, 1, msg=p5e.stdout + p5e.stderr)
            self.assertIn("git.exe was not found", p5e.stdout + p5e.stderr)
            self.assertIn("bmad-sync", p5e.stdout + p5e.stderr)
            self.assertEqual(len(_read_lines(sfx_log5e)), 1)
            self.assertEqual(_read_lines(upath_log5e), [])
            self.assertEqual(list(cache5e.glob("PortableGit-stage-*")), [])
            self.assertFalse((cache5e / "git").exists())
            self.assertFalse((bin5e / "bmad-sync.cmd").exists())
            self.assertEqual(list(empty_cwd.iterdir()), [])

            # Case 6: Default PortableGit install location resolves to %USERPROFILE%\.local\PortableGit
            fake_home6 = tmp_path / "home-default-pgit"
            fake_home6.mkdir()
            cache6 = tmp_path / "cache-default-pgit"
            bin6 = fake_home6 / ".local" / "bin"
            sfx_log6 = tmp_path / "sfx6.log"
            upath_log6 = tmp_path / "upath6.log"
            reg6 = tmp_path / "reg6.json"
            expected_pgit6 = fake_home6 / ".local" / "PortableGit"
            p6 = _run_cmd_script(
                dl_cmd,
                "bootstrap",
                "--registry",
                str(reg6),
                env=_make_env(
                    cache6,
                    bin6,
                    sfx_log6,
                    upath_log6,
                    USERPROFILE=str(fake_home6),
                    BMAD_PORTABLE_GIT_DIR=None,
                ),
            )
            self.assertEqual(p6.returncode, 0, msg=p6.stdout + p6.stderr)
            self.assertIn("PortableGit installed and added to your user PATH.", p6.stdout)
            self.assertTrue((expected_pgit6 / "cmd" / "git.exe").is_file())
            self.assertFalse((cache6 / "git").exists())
            self.assertIn(str(expected_pgit6 / "cmd"), _read_lines(upath_log6))

            # Case 7: Automatic legacy migration from <cache>\git to new PortableGit dir (even with legacy on PATH)
            cache7 = tmp_path / "cache-legacy-migrate"
            (cache7 / "git" / "cmd").mkdir(parents=True)
            shutil.copy2(git_shim_exe, cache7 / "git" / "cmd" / "git.exe")
            (cache7 / "git" / "migrated-marker.txt").write_text("from-legacy", encoding="utf-8")
            pgit7 = tmp_path / "Local (PortableGit) Target"
            bin7 = tmp_path / "bin-legacy-migrate"
            sfx_log7 = tmp_path / "sfx7.log"
            upath_log7 = tmp_path / "upath7.log"
            replace_log7 = tmp_path / "replace7.log"
            reg7 = tmp_path / "reg7.json"
            p7 = _run_cmd_script(
                dl_cmd,
                "bootstrap",
                "--registry",
                str(reg7),
                env=_make_env(
                    cache7,
                    bin7,
                    sfx_log7,
                    upath_log7,
                    PATH=f"{cache7 / 'git' / 'cmd'};{minimal_path}",
                    BMAD_PORTABLE_GIT_DIR=str(pgit7),
                    BMAD_GIT_URL=unreachable_sfx,
                    BMAD_GIT_SHA256="1" * 64,
                    BMAD_TEST_USER_PATH_REPLACE_LOG=str(replace_log7),
                ),
            )
            self.assertEqual(p7.returncode, 0, msg=p7.stdout + p7.stderr)
            self.assertIn("Moving PortableGit", p7.stdout)
            self.assertIn("user PATH updated.", p7.stdout)
            self.assertTrue((pgit7 / "cmd" / "git.exe").is_file())
            self.assertTrue((pgit7 / "migrated-marker.txt").is_file())
            self.assertFalse((cache7 / "git").exists())
            self.assertTrue((cache7 / "repo" / ".git").exists())
            self.assertEqual(_read_lines(sfx_log7), [])
            self.assertIn(str(pgit7 / "cmd"), _read_lines(upath_log7))
            self.assertIn(f"{cache7 / 'git' / 'cmd'} => {pgit7 / 'cmd'}", _read_lines(replace_log7))

            # Case 8: Locked file inside legacy <cache>\git warns cleanly and falls back to existing PortableGit
            cache8 = tmp_path / "cache-legacy-locked"
            (cache8 / "git" / "cmd").mkdir(parents=True)
            shutil.copy2(git_shim_exe, cache8 / "git" / "cmd" / "git.exe")
            locked_file8 = cache8 / "git" / "locked.tmp"
            pgit8 = tmp_path / "pgit-locked-target"
            bin8 = tmp_path / "bin-legacy-locked"
            sfx_log8 = tmp_path / "sfx8.log"
            upath_log8 = tmp_path / "upath8.log"
            reg8 = tmp_path / "reg8.json"
            with open(locked_file8, "wb") as _lock_handle:
                _lock_handle.write(b"in-use")
                _lock_handle.flush()
                p8 = _run_cmd_script(
                    dl_cmd,
                    "bootstrap",
                    "--registry",
                    str(reg8),
                    env=_make_env(
                        cache8,
                        bin8,
                        sfx_log8,
                        upath_log8,
                        PATH=f"{cache8 / 'git' / 'cmd'};{minimal_path}",
                        BMAD_PORTABLE_GIT_DIR=str(pgit8),
                        BMAD_GIT_URL=unreachable_sfx,
                        BMAD_GIT_SHA256="1" * 64,
                    ),
                )
            self.assertEqual(p8.returncode, 0, msg=p8.stdout + p8.stderr)
            self.assertIn("Warning: could not move", p8.stdout)
            self.assertTrue((cache8 / "git" / "cmd" / "git.exe").is_file())
            self.assertFalse(pgit8.exists())
            self.assertTrue((cache8 / "repo" / ".git").exists())
            self.assertEqual(_read_lines(sfx_log8), [])

            # Case 9: Relative BMAD_PORTABLE_GIT_DIR is rejected with exit code 2
            cache9 = tmp_path / "cache-rel-pgit"
            bin9 = tmp_path / "bin-rel-pgit"
            sfx_log9 = tmp_path / "sfx9.log"
            upath_log9 = tmp_path / "upath9.log"
            p9 = _run_cmd_script(
                dl_cmd,
                "bootstrap",
                "--no-shim",
                env=_make_env(cache9, bin9, sfx_log9, upath_log9, BMAD_PORTABLE_GIT_DIR=r"relative\PortableGit"),
            )
            self.assertEqual(p9.returncode, 2, msg=p9.stdout + p9.stderr)
            self.assertIn("BMAD_PORTABLE_GIT_DIR must be an absolute path", p9.stdout + p9.stderr)

            # Case 10: Canonical path equivalence (<cache>\git\. matches <cache>\git) skips destructive legacy cleanup
            cache10 = tmp_path / "cache-canonical-same"
            (cache10 / "git" / "cmd").mkdir(parents=True)
            shutil.copy2(git_shim_exe, cache10 / "git" / "cmd" / "git.exe")
            bin10 = tmp_path / "bin-canonical-same"
            sfx_log10 = tmp_path / "sfx10.log"
            upath_log10 = tmp_path / "upath10.log"
            reg10 = tmp_path / "reg10.json"
            p10 = _run_cmd_script(
                dl_cmd,
                "bootstrap",
                "--no-shim",
                "--registry",
                str(reg10),
                env=_make_env(
                    cache10,
                    bin10,
                    sfx_log10,
                    upath_log10,
                    BMAD_PORTABLE_GIT_DIR=f"{cache10}\\git\\.",
                    BMAD_GIT_URL=unreachable_sfx,
                    BMAD_GIT_SHA256="1" * 64,
                ),
            )
            self.assertEqual(p10.returncode, 0, msg=p10.stdout + p10.stderr)
            self.assertTrue((cache10 / "git" / "cmd" / "git.exe").is_file())
            self.assertTrue((cache10 / "repo" / ".git").exists())
            self.assertEqual(_read_lines(sfx_log10), [])

            # Case 11a: Occupied unowned BMAD_PORTABLE_GIT_DIR is rejected before migration (files preserved)
            cache11 = tmp_path / "cache-occupied-migrate"
            (cache11 / "git" / "cmd").mkdir(parents=True)
            shutil.copy2(git_shim_exe, cache11 / "git" / "cmd" / "git.exe")
            occupied11 = tmp_path / "User Tools (Occupied)"
            occupied11.mkdir()
            (occupied11 / "user-file.txt").write_text("do-not-delete", encoding="utf-8")
            bin11 = tmp_path / "bin-occupied-migrate"
            sfx_log11 = tmp_path / "sfx11.log"
            upath_log11 = tmp_path / "upath11.log"
            p11a = _run_cmd_script(
                dl_cmd,
                "bootstrap",
                "--no-shim",
                env=_make_env(
                    cache11,
                    bin11,
                    sfx_log11,
                    upath_log11,
                    PATH=f"{cache11 / 'git' / 'cmd'};{minimal_path}",
                    BMAD_PORTABLE_GIT_DIR=str(occupied11),
                    BMAD_GIT_URL=unreachable_sfx,
                ),
            )
            self.assertEqual(p11a.returncode, 1, msg=p11a.stdout + p11a.stderr)
            self.assertIn("not managed by bmad-sync", p11a.stdout + p11a.stderr)
            self.assertEqual((occupied11 / "user-file.txt").read_text(encoding="utf-8"), "do-not-delete")
            self.assertTrue((cache11 / "git" / "cmd" / "git.exe").is_file())

            # Case 11b: Occupied unowned BMAD_PORTABLE_GIT_DIR is rejected before fresh install (no download, files preserved)
            cache11b = tmp_path / "cache-occupied-fresh"
            bin11b = tmp_path / "bin-occupied-fresh"
            sfx_log11b = tmp_path / "sfx11b.log"
            upath_log11b = tmp_path / "upath11b.log"
            p11b = _run_cmd_script(
                dl_cmd,
                "bootstrap",
                "--no-shim",
                env=_make_env(
                    cache11b,
                    bin11b,
                    sfx_log11b,
                    upath_log11b,
                    BMAD_PORTABLE_GIT_DIR=str(occupied11),
                ),
            )
            self.assertEqual(p11b.returncode, 1, msg=p11b.stdout + p11b.stderr)
            self.assertIn("not managed by bmad-sync", p11b.stdout + p11b.stderr)
            self.assertEqual((occupied11 / "user-file.txt").read_text(encoding="utf-8"), "do-not-delete")
            self.assertEqual(_read_lines(sfx_log11b), [])

            # Case 11c: Owned partial BMAD_PORTABLE_GIT_DIR (.bmad-portablegit marker) is safely recovered
            cache11c = tmp_path / "cache-owned-recover"
            owned11c = tmp_path / "pgit-owned-partial"
            owned11c.mkdir()
            (owned11c / ".bmad-portablegit").write_text("managed-by-bmad-sync\n", encoding="utf-8")
            (owned11c / "partial.tmp").write_text("interrupted", encoding="utf-8")
            bin11c = tmp_path / "bin-owned-recover"
            sfx_log11c = tmp_path / "sfx11c.log"
            upath_log11c = tmp_path / "upath11c.log"
            reg11c = tmp_path / "reg11c.json"
            p11c = _run_cmd_script(
                dl_cmd,
                "bootstrap",
                "--no-shim",
                "--registry",
                str(reg11c),
                env=_make_env(
                    cache11c,
                    bin11c,
                    sfx_log11c,
                    upath_log11c,
                    BMAD_PORTABLE_GIT_DIR=str(owned11c),
                ),
            )
            self.assertEqual(p11c.returncode, 0, msg=p11c.stdout + p11c.stderr)
            self.assertTrue((owned11c / "cmd" / "git.exe").is_file())
            self.assertTrue((owned11c / ".bmad-portablegit").is_file())
            self.assertFalse((owned11c / "partial.tmp").exists())

            # Case 11d: Unowned files inside %BMAD_CACHE_ROOT%\git are also rejected when BMAD_PORTABLE_GIT_DIR equals it
            cache11d = tmp_path / "cache-occupied-same-legacy"
            (cache11d / "git").mkdir(parents=True)
            (cache11d / "git" / "user-file.txt").write_text("keep-same-legacy", encoding="utf-8")
            bin11d = tmp_path / "bin-occupied-same-legacy"
            sfx_log11d = tmp_path / "sfx11d.log"
            upath_log11d = tmp_path / "upath11d.log"
            p11d = _run_cmd_script(
                dl_cmd,
                "bootstrap",
                "--no-shim",
                env=_make_env(
                    cache11d,
                    bin11d,
                    sfx_log11d,
                    upath_log11d,
                    BMAD_PORTABLE_GIT_DIR=str(cache11d / "git"),
                ),
            )
            self.assertEqual(p11d.returncode, 1, msg=p11d.stdout + p11d.stderr)
            self.assertIn("not managed by bmad-sync", p11d.stdout + p11d.stderr)
            self.assertEqual((cache11d / "git" / "user-file.txt").read_text(encoding="utf-8"), "keep-same-legacy")
            self.assertEqual(_read_lines(sfx_log11d), [])

            # Case 12: Cross-volume :move_dir_safe preserves complete destination when locked source removal fails
            cmd_text = BOOTSTRAP_CMD.read_text(encoding="utf-8")
            m_move = re.search(
                r":move_dir_safe.*?powershell\.exe -NoProfile -ExecutionPolicy Bypass -Command \^\r?\n(.*?)\r?\nif errorlevel 1",
                cmd_text,
                re.S,
            )
            self.assertIsNotNone(m_move, msg="Could not locate :move_dir_safe PowerShell command in bmad-sync.cmd")
            ps_lines = []
            for raw_line in m_move.group(1).splitlines():
                stripped = raw_line.strip().rstrip("^").strip()
                if stripped.startswith('"') and stripped.endswith('"'):
                    stripped = stripped[1:-1].replace('\\"', '"')
                ps_lines.append(stripped)
            ps_script_cross = "\n".join(ps_lines).replace(
                "if ($srcRoot.Equals($dstRoot, [System.StringComparison]::OrdinalIgnoreCase))",
                "if ($false)",
            )
            self.assertIn("if ($false)", ps_script_cross)
            src12 = tmp_path / "cross-src-git"
            (src12 / "cmd").mkdir(parents=True)
            shutil.copy2(git_shim_exe, src12 / "cmd" / "git.exe")
            locked12 = src12 / "locked.tmp"
            dst12 = tmp_path / "cross-dst-git"
            env12 = os.environ.copy()
            env12["BMAD_MOVE_SRC"] = str(src12)
            env12["BMAD_MOVE_DST"] = str(dst12)
            with open(locked12, "wb") as _lock12:
                _lock12.write(b"locked-in-use")
                _lock12.flush()
                p12 = subprocess.run(
                    [str(real_ps), "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_script_cross],
                    env=env12,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    check=False,
                )
            self.assertEqual(p12.returncode, 0, msg=p12.stdout + p12.stderr)
            self.assertIn("Warning: PortableGit copied to", p12.stdout)
            self.assertTrue((dst12 / "cmd" / "git.exe").is_file())
            self.assertTrue((dst12 / ".bmad-portablegit").is_file())


if __name__ == "__main__":
    unittest.main()
