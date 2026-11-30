from __future__ import annotations

import importlib.util
import io
import json
import os
import shutil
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
BOOTSTRAP_CMD = TEMPLATE_ROOT / "bootstrap" / "bmad-setup.cmd"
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
) -> subprocess.CompletedProcess[str]:
    tpl = template_root or TEMPLATE_ROOT
    return subprocess.run(
        [sys.executable, str(INSTALL_SCRIPT), "--template-root", str(tpl), *args],
        cwd=str(cwd) if cwd else None,
        stdin=stdin,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


def _copy_minimal_template(dst: Path, *, include_extra_skill: bool = True) -> None:
    """Create a fast mutable copy of the template for pruning, update-all, and maintain.py tests."""
    dst.mkdir(parents=True, exist_ok=True)
    shutil.copy2(TEMPLATE_ROOT / "manifest.toml", dst / "manifest.toml")
    shutil.copytree(TEMPLATE_ROOT / "bootstrap", dst / "bootstrap")
    shutil.copytree(TEMPLATE_ROOT / "customization", dst / "customization")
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


class InstallerTests(unittest.TestCase):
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

    def test_maintain_check_catches_errors(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bmad-test-maintain-") as tmp:
            tpl = Path(tmp) / "tpl"
            _copy_minimal_template(tpl)
            # Clean minimal template passes
            buf = io.StringIO()
            with redirect_stdout(buf), redirect_stderr(buf):
                self.assertEqual(maintain_mod.cmd_check(tpl), 0, msg=buf.getvalue())

            # 1. Version pin drift
            cmd_path = tpl / "bootstrap" / "bmad-setup.cmd"
            orig_cmd = cmd_path.read_text(encoding="utf-8")
            cmd_path.write_text(orig_cmd.replace('BMAD_UV_VERSION=0.12.7"', 'BMAD_UV_VERSION=9.9.9"'), encoding="utf-8")
            err = io.StringIO()
            with redirect_stderr(err):
                self.assertEqual(maintain_mod.cmd_check(tpl), 1)
            self.assertIn("BMAD_UV_VERSION", err.getvalue())
            cmd_path.write_text(orig_cmd, encoding="utf-8")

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

            # Skills installed + project skill preserved
            self.assertTrue((proj / ".agents" / "skills" / "bmad" / "SKILL.md").is_file())
            self.assertTrue((proj / ".agents" / "skills" / "bmad-goal" / "SKILL.md").is_file())
            self.assertTrue((proj / ".agents" / "skills" / "azure-devops-sync" / "scripts" / "sync_stories_to_ado.py").is_file())
            self.assertTrue((custom_skill / "SKILL.md").is_file())

            # BMad setup.py ran and explicit --project-name took effect
            bmad_cfg = tomllib.loads((proj / "_bmad" / "config.toml").read_text(encoding="utf-8"))
            self.assertEqual(bmad_cfg["core"]["project_name"], "CustomNamedApp")
            self.assertTrue((proj / "_bmad" / "scripts" / "resolve_customization.py").is_file())
            self.assertTrue((proj / "_bmad" / "method" / "scripts" / "tickets.py").is_file())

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

            # AGENTS.md has both bmad:context untouched and bmad-template managed block appended outside it
            agents_first = (proj / "AGENTS.md").read_text(encoding="utf-8")
            self.assertIn("<!-- bmad:context -->\nexisting context\n<!-- /bmad:context -->", agents_first)
            self.assertLess(agents_first.index("<!-- /bmad:context -->"), agents_first.index("<!-- bmad-template:start -->"))

            # Re-sync MUST be byte-identical (literal <!-- bmad-template:end --> in prose must not corrupt block!)
            res2 = run_installer(
                str(proj),
                "--non-interactive",
                "--no-shim",
                "--registry",
                str(registry),
            )
            self.assertEqual(res2.returncode, 0, msg=res2.stdout + res2.stderr)
            self.assertEqual((proj / "AGENTS.md").read_text(encoding="utf-8"), agents_first)

            # Doctor passes on healthy project
            doc = run_installer("doctor", str(proj), "--registry", str(registry))
            self.assertEqual(doc.returncode, 0, msg=doc.stdout + doc.stderr)
            self.assertIn("BMad status   : OK", doc.stdout)

            # Doctor detects degraded BMad runtime (missing shared script) even though setup.py --status exits 0
            (proj / "_bmad" / "scripts" / "resolve_config.py").unlink()
            doc_bad = run_installer("doctor", str(proj), "--registry", str(registry))
            self.assertEqual(doc_bad.returncode, 1, msg=doc_bad.stdout + doc_bad.stderr)
            self.assertIn("BMad status   : ERROR", doc_bad.stdout)
            self.assertIn("shared_scripts=stale", doc_bad.stdout)

            # Doctor outside any project runs global toolchain check and exits 0
            empty_dir = tmp_path / "NotAProject"
            empty_dir.mkdir()
            doc_global = run_installer("doctor", "--caller-cwd", str(empty_dir), "--registry", str(registry))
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

            # Re-run without --mode remembers local mode and stays clean
            res2 = run_installer(str(proj), "--non-interactive", "--no-shim", "--registry", str(registry))
            self.assertEqual(res2.returncode, 0, msg=res2.stdout + res2.stderr)
            self.assertEqual(run_git(proj, "status", "--porcelain").stdout.strip(), "")

            # Uninstall in local mode cleans _bmad runtime artifacts & AGENTS.md, keeping git status spotless
            un = run_installer("uninstall", str(proj), "--registry", str(registry))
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
            doc = run_installer("doctor", str(proj), "--registry", str(registry))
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
            un = run_installer("uninstall", str(proj), "--registry", str(registry))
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
            # Project-only override for a skill without an inherited default
            (custom_dir / "project").mkdir(parents=True)
            (custom_dir / "project" / "bmad-agent-dev.toml").write_text(
                '[agent]\nnotes = "Use strict typing"\n',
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
            self.assertEqual(dev_override["agent"]["notes"], "Use strict typing")

            # uninstall restores project override, removes managed-only AGENTS.md, cleans exclude & state & registry
            un = run_installer("uninstall", str(proj), "--registry", str(registry))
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

        # Shim writes clean CRLF (no \r\r\n) and stages bootstrapper into %TEMP%
        with tempfile.TemporaryDirectory(prefix="bmad-test-shim-") as tmp:
            bin_dir = Path(tmp) / "bin"
            shim = install_mod.install_path_shim(TEMPLATE_ROOT, bin_dir=bin_dir)
            assert shim is not None
            raw = shim.read_bytes()
            self.assertNotIn(b"\r\r\n", raw)
            self.assertIn(b"\r\n", raw)
            self.assertIn(b"%TEMP%\\bmad-template-setup-", raw)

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

            # 1b. bmad-setup.cmd forwards --local-rules copilot and --local-rules none verbatim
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
            doc_com = run_installer("doctor", str(p_com), "--local-rules", "copilot", "--registry", str(registry), template_root=tpl)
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

                r_un = run_installer("uninstall", str(p_up), "--registry", str(registry), template_root=tpl)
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
            un_lf = run_installer("uninstall", str(p_lf), "--registry", str(registry), template_root=tpl)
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
            doc_none = run_installer("doctor", str(p_none), "--registry", str(registry), template_root=tpl)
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

            doc_leg_ag = run_installer("doctor", str(p_leg_agents), "--registry", str(registry), template_root=tpl)
            self.assertEqual(doc_leg_ag.returncode, 0, msg=doc_leg_ag.stdout + doc_leg_ag.stderr)
            self.assertIn("local_rules=agents", doc_leg_ag.stdout)

            un_leg_ag = run_installer("uninstall", str(p_leg_agents), "--registry", str(registry), template_root=tpl)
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


if __name__ == "__main__":
    unittest.main()
