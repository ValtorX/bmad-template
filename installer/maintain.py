#!/usr/bin/env python3
# /// script
# requires-python = ">=3.12"
# ///
"""Maintainer CLI for Shared BMad Template (validate payload & refresh pinned upstream BMad skills)."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

sys.dont_write_bytecode = True

REPO_ROOT = Path(__file__).resolve().parents[1]


def _check_dogfood_sync(repo_root: Path, seen_skills: dict[str, str], errors: list[str]) -> None:
    state_path = repo_root / "_bmad" / ".bmad-template-state.json"
    if not state_path.is_file():
        return

    # 1. Policies in _bmad/custom/policies/ must match customization/policies/
    policies_src = repo_root / "customization" / "policies"
    policies_dst = repo_root / "_bmad" / "custom" / "policies"
    if policies_src.is_dir():
        for src in sorted(policies_src.iterdir()):
            if not src.is_file():
                continue
            dst = policies_dst / src.name
            if not dst.is_file() or dst.read_bytes() != src.read_bytes():
                errors.append(
                    f"Dogfood drift: _bmad/custom/policies/{src.name} differs from customization/policies/{src.name} "
                    "(re-run self-sync)"
                )

    # 2. Skills in .agents/skills/ must match canonical SKILL.md
    dogfood_skills = repo_root / ".agents" / "skills"
    for skill_name, bucket in sorted(seen_skills.items()):
        src_md = repo_root / bucket / skill_name / "SKILL.md"
        dst_md = dogfood_skills / skill_name / "SKILL.md"
        if not dst_md.is_file() or dst_md.read_bytes() != src_md.read_bytes():
            errors.append(
                f"Dogfood drift: .agents/skills/{skill_name}/SKILL.md differs from {bucket}/{skill_name}/SKILL.md "
                "(re-run self-sync)"
            )

    # 3. Inherited custom TOMLs must match _bmad/custom/<name>.toml when no project override exists
    custom_src = repo_root / "customization" / "custom"
    custom_dst = repo_root / "_bmad" / "custom"
    proj_dir = custom_dst / "project"
    if custom_src.is_dir():
        for src in sorted(custom_src.glob("*.toml")):
            if src.name == "config.toml" or src.name.endswith(".user.toml"):
                continue
            dst = custom_dst / src.name
            if not dst.is_file():
                errors.append(f"Dogfood drift: missing _bmad/custom/{src.name} (re-run self-sync)")
                continue
            if not (proj_dir / src.name).is_file():
                try:
                    if tomllib.loads(src.read_text(encoding="utf-8-sig")) != tomllib.loads(
                        dst.read_text(encoding="utf-8-sig")
                    ):
                        errors.append(
                            f"Dogfood drift: _bmad/custom/{src.name} differs from customization/custom/{src.name} "
                            "(re-run self-sync)"
                        )
                except tomllib.TOMLDecodeError as exc:
                    errors.append(f"Dogfood drift: invalid TOML in _bmad/custom/{src.name}: {exc}")

    # 4. Managed rules block (AGENTS.md or local Copilot instructions) must match customization/agents-rules.md
    rules_src = repo_root / "customization" / "agents-rules.md"
    rules_rel: str | None = "AGENTS.md"
    try:
        state_data = json.loads(state_path.read_text(encoding="utf-8"))
        if isinstance(state_data, dict):
            state_mode = state_data.get("mode")
            local_target = state_data.get("local_rules_target")
            local_file = state_data.get("local_rules_file")
            if state_mode == "committed":
                rules_rel = "AGENTS.md"
            elif state_mode == "local":
                if local_target is not None:
                    if local_target == "none":
                        rules_rel = None
                    elif local_target == "copilot":
                        rules_rel = ".github/instructions/bmad-template.instructions.md"
                    elif local_target == "agents":
                        rules_rel = "AGENTS.md"
                    else:
                        errors.append(
                            f"Dogfood drift: invalid local_rules_target {local_target!r} "
                            "in _bmad/.bmad-template-state.json (re-run self-sync)"
                        )
                        rules_rel = None
                elif isinstance(local_file, str) and local_file:
                    rules_rel = local_file
            elif isinstance(local_file, str) and local_file:
                rules_rel = local_file
    except (OSError, json.JSONDecodeError):
        pass
    if rules_rel is not None and rules_src.is_file():
        rules_target = repo_root / rules_rel
        if not rules_target.is_file():
            errors.append(f"Dogfood drift: missing {rules_rel} (re-run self-sync)")
        else:
            expected_block = (
                "<!-- bmad-template:start -->\n"
                + rules_src.read_text(encoding="utf-8-sig").strip()
                + "\n<!-- bmad-template:end -->"
            )
            target_text = rules_target.read_text(encoding="utf-8-sig").replace("\r\n", "\n")
            if expected_block not in target_text:
                already_reported = rules_rel == "AGENTS.md" and any(
                    "AGENTS.md managed block differs" in e for e in errors
                )
                if not already_reported:
                    errors.append(
                        f"Dogfood drift: {rules_rel} managed block differs from customization/agents-rules.md "
                        "(re-run self-sync)"
                    )


def _check_committed_agents_block(repo_root: Path, errors: list[str]) -> None:
    """Validate committed AGENTS.md managed block whenever present (even on clean CI checkouts)."""
    rules_src = repo_root / "customization" / "agents-rules.md"
    agents_path = repo_root / "AGENTS.md"
    if not rules_src.is_file() or not agents_path.is_file():
        return
    target_text = agents_path.read_text(encoding="utf-8-sig").replace("\r\n", "\n")
    if "<!-- bmad-template:start -->" not in target_text and "<!-- bmad-template:end -->" not in target_text:
        return
    expected_block = (
        "<!-- bmad-template:start -->\n"
        + rules_src.read_text(encoding="utf-8-sig").strip()
        + "\n<!-- bmad-template:end -->"
    )
    if expected_block not in target_text:
        errors.append(
            "AGENTS.md managed block differs from customization/agents-rules.md (re-run self-sync)"
        )


def cmd_check(repo_root: Path | None = None) -> int:
    root = (repo_root or REPO_ROOT).resolve()
    errors: list[str] = []

    manifest_path = root / "manifest.toml"
    if not manifest_path.is_file():
        errors.append("Missing manifest.toml")
        manifest = {}
    else:
        try:
            manifest = tomllib.loads(manifest_path.read_text(encoding="utf-8-sig"))
        except tomllib.TOMLDecodeError as exc:
            errors.append(f"Invalid manifest.toml: {exc}")
            manifest = {}

    # Fail if retired bootstrap/bmad-setup.cmd is still present
    retired_cmd_path = root / "bootstrap" / "bmad-setup.cmd"
    if retired_cmd_path.exists():
        errors.append("Retired bootstrap/bmad-setup.cmd must be removed (replaced by bootstrap/bmad-sync.cmd)")

    # Check bootstrap/bmad-sync.cmd pins, reserved Git vars, and stale bmad-setup.cmd refs
    cmd_path = root / "bootstrap" / "bmad-sync.cmd"
    if not cmd_path.is_file():
        errors.append("Missing bootstrap/bmad-sync.cmd")
    else:
        cmd_text = cmd_path.read_text(encoding="utf-8-sig")
        banned_git_var = re.search(
            r'(?im)^\s*set\s+"?(GIT_DIR|GIT_WORK_TREE|GIT_INDEX_FILE|GIT_OBJECT_DIRECTORY|GIT_ALTERNATE_OBJECT_DIRECTORIES|GIT_COMMON_DIR)=',
            cmd_text,
        )
        if banned_git_var:
            errors.append(
                f"bootstrap/bmad-sync.cmd must not set Git-reserved environment variable {banned_git_var.group(1)}"
            )
        if "bmad-setup.cmd" in cmd_text.lower():
            errors.append("bootstrap/bmad-sync.cmd contains stale reference to bmad-setup.cmd")
        cmd_unwrapped = re.sub(r"\^\r*\n", "", cmd_text)
        sfx_invocations = re.findall(
            r'(?im)^\s*@?(?:call\s+)?("[^"\r\n]*(?:PORTABLE_GIT_SFX|\.7z\.exe)[^"\r\n]*"|\S*(?:PORTABLE_GIT_SFX|\.7z\.exe)\S*)([^\r\n]*)$',
            cmd_unwrapped,
        )
        allowed_sfx_args_re = re.compile(
            r'^(?:-y\s+(?:"-o%PORTABLE_GIT_DIR%"|-o"%PORTABLE_GIT_DIR%")|(?:"-o%PORTABLE_GIT_DIR%"|-o"%PORTABLE_GIT_DIR%")\s+-y)$',
            re.IGNORECASE,
        )
        if not sfx_invocations:
            errors.append(
                "bootstrap/bmad-sync.cmd is missing a PortableGit SFX extraction invocation"
            )
        else:
            for _exe, raw_args in sfx_invocations:
                args_str = raw_args.strip()
                if not allowed_sfx_args_re.match(args_str):
                    errors.append(
                        "bootstrap/bmad-sync.cmd PortableGit SFX invocation must use only supported 7zS.sfx "
                        'literal switches (-y and "-o%PORTABLE_GIT_DIR%"), avoiding unsupported 7zSD switches '
                        f"(-gm*, /gm*, -InstallPath) or variable-expanded switch lists (got: {args_str!r})"
                    )
        if manifest:
            tc = manifest.get("toolchain", {}) if isinstance(manifest.get("toolchain"), dict) else {}
            repo_cfg = manifest.get("repo", {}) if isinstance(manifest.get("repo"), dict) else {}
            raw_git_ver = str(tc.get("portable_git_version", "")).strip()
            checks = {
                "BMAD_UV_VERSION": str(tc.get("uv_version", "")).strip(),
                "BMAD_UV_SHA256": str(tc.get("uv_sha256", "")).strip(),
                "BMAD_PYTHON_VERSION": str(tc.get("python_version", "")).strip(),
                "BMAD_GIT_TAG": f"v{raw_git_ver}" if raw_git_ver else "",
                "BMAD_GIT_FILE_VER": str(tc.get("portable_git_file_version", "")).strip(),
                "BMAD_GIT_SHA256": str(tc.get("portable_git_sha256", "")).strip(),
                "BMAD_REPO_URL": str(repo_cfg.get("default_url", "")).strip(),
            }
            for var, expected in checks.items():
                if not expected:
                    errors.append(f"manifest.toml is missing required value for {var}")
                elif f'{var}={expected}"' not in cmd_text:
                    errors.append(f"bootstrap/bmad-sync.cmd {var} does not match manifest.toml ({expected})")

            upstream_cfg = manifest.get("upstream", {})
            upstream_sources = upstream_cfg.get("sources") if isinstance(upstream_cfg, dict) else None
            if not isinstance(upstream_sources, list) or not upstream_sources or not all(
                isinstance(s, str) and s.strip() for s in upstream_sources
            ):
                errors.append("manifest.toml [upstream].sources must be a non-empty list of module source strings")

    # Check customization/agents-rules.md
    rules_path = root / "customization" / "agents-rules.md"
    if not rules_path.is_file() or not rules_path.read_text(encoding="utf-8-sig").strip():
        errors.append("Missing or empty customization/agents-rules.md")
    elif "bmad-setup.cmd" in rules_path.read_text(encoding="utf-8-sig").lower():
        errors.append("customization/agents-rules.md contains stale reference to bmad-setup.cmd")

    release_wf = root / ".github" / "workflows" / "release.yml"
    if release_wf.is_file() and "bmad-setup.cmd" in release_wf.read_text(encoding="utf-8-sig").lower():
        errors.append(".github/workflows/release.yml contains stale reference to bmad-setup.cmd")

    # Check required license files exist (exact casing) and are non-empty UTF-8
    for rel_lic in ("LICENSE", "upstream/LICENSE"):
        lic_path = root / rel_lic
        try:
            cur = root
            exact_case = True
            for part in Path(rel_lic).parts:
                if not cur.is_dir() or part not in os.listdir(cur):
                    exact_case = False
                    break
                cur = cur / part
            if not exact_case or not lic_path.is_file():
                errors.append(f"Missing {rel_lic}")
                continue
            lic_text = lic_path.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError) as exc:
            errors.append(f"Unreadable {rel_lic}: {exc}")
            continue
        if not lic_text.strip():
            errors.append(f"Empty {rel_lic}")

    # Check skills
    seen_skills: dict[str, str] = {}
    for bucket in ("upstream/skills", "custom-skills"):
        base = root / bucket
        if not base.is_dir():
            errors.append(f"Missing directory: {bucket}")
            continue
        for child in sorted(base.iterdir()):
            if not child.is_dir():
                continue
            if not (child / "SKILL.md").is_file():
                errors.append(f"{bucket}/{child.name} is missing SKILL.md")
            if child.name in seen_skills:
                errors.append(f"Duplicate skill name '{child.name}' in {seen_skills[child.name]} and {bucket}")
            seen_skills[child.name] = bucket

    if "bmad" not in seen_skills:
        errors.append("Required upstream skill 'bmad' is missing.")

    # Check customization TOMLs and file: policy references
    policies_dir = root / "customization" / "policies"
    custom_dir = root / "customization" / "custom"
    if custom_dir.is_dir():
        for toml_file in sorted(custom_dir.glob("*.toml")):
            if toml_file.name == "config.toml" or toml_file.name.endswith(".user.toml"):
                errors.append(f"Project/user config must not live in customization/custom/: {toml_file.name}")
                continue
            if seen_skills and toml_file.name != "rules.toml" and toml_file.stem not in seen_skills:
                errors.append(
                    f"customization/custom/{toml_file.name} does not match any skill in upstream/skills or custom-skills"
                )
            try:
                data = tomllib.loads(toml_file.read_text(encoding="utf-8-sig"))
            except tomllib.TOMLDecodeError as exc:
                errors.append(f"Invalid TOML in customization/custom/{toml_file.name}: {exc}")
                continue

            # Verify any file:_bmad/custom/policies/... refs exist
            def walk_values(obj: object) -> None:
                if isinstance(obj, dict):
                    for v in obj.values():
                        walk_values(v)
                elif isinstance(obj, list):
                    for item in obj:
                        walk_values(item)
                elif isinstance(obj, str) and obj.startswith("file:"):
                    ref = obj.removeprefix("file:")
                    m = re.match(r"^_bmad/custom/policies/(.+)$", ref)
                    if m:
                        if not (policies_dir / m.group(1)).is_file():
                            errors.append(
                                f"customization/custom/{toml_file.name} references missing policy file: {ref}"
                            )

            walk_values(data)

    _check_committed_agents_block(root, errors)
    _check_dogfood_sync(root, seen_skills, errors)

    if errors:
        print("Shared BMad Template check FAILED:", file=sys.stderr)
        for err in errors:
            print(f"  - {err}", file=sys.stderr)
        return 1

    override_count = len(list(custom_dir.glob("*.toml"))) if custom_dir.is_dir() else 0
    policy_count = len(list(policies_dir.glob("*.md"))) if policies_dir.is_dir() else 0
    print(
        f"Shared BMad Template check PASSED: {len(seen_skills)} skills, "
        f"{override_count} overrides, "
        f"{policy_count} policies."
    )
    return 0


def cmd_update_upstream(repo_root: Path | None = None) -> int:
    root = (repo_root or REPO_ROOT).resolve()
    npx = shutil.which("npx")
    if npx is None:
        print("ERROR: npx (Node.js) is required on the maintainer's machine to refresh upstream BMad skills.", file=sys.stderr)
        return 1

    manifest_path = root / "manifest.toml"
    lock_path = root / "upstream" / "skills-lock.json"

    module_sources: list[str] = []
    if manifest_path.is_file():
        manifest = tomllib.loads(manifest_path.read_text(encoding="utf-8-sig"))
        upstream_cfg = manifest.get("upstream", {})
        if isinstance(upstream_cfg, dict) and isinstance(upstream_cfg.get("sources"), list):
            module_sources = [s.strip() for s in upstream_cfg["sources"] if isinstance(s, str) and s.strip()]

    by_source: dict[str, list[str]] = {}
    if not module_sources:
        if not lock_path.is_file():
            print(f"ERROR: Neither manifest.toml [upstream].sources nor {lock_path} found.", file=sys.stderr)
            return 1
        lock = json.loads(lock_path.read_text(encoding="utf-8"))
        skills_map = lock.get("skills", {})
        if not isinstance(skills_map, dict) or not skills_map:
            print("ERROR: No skills listed in upstream/skills-lock.json.", file=sys.stderr)
            return 1
        for name, meta in skills_map.items():
            source = meta.get("source", "bmad-code-org/BMAD-METHOD")
            by_source.setdefault(source, []).append(name)

    with tempfile.TemporaryDirectory(prefix="bmad-template-upstream-") as tmp:
        stage = Path(tmp)
        if module_sources:
            for source in module_sources:
                cmd = [npx, "--yes", "skills", "add", source, "--skill", "*", "--yes"]
                print(f"Running: {' '.join(cmd)}")
                proc = subprocess.run(cmd, cwd=stage, check=False)
                if proc.returncode != 0:
                    print(f"ERROR: npx skills failed for {source} (exit {proc.returncode}).", file=sys.stderr)
                    return proc.returncode
        else:
            for source, names in by_source.items():
                cmd = [npx, "--yes", "skills", "add", source, "--yes"]
                for name in names:
                    cmd.extend(["--skill", name])
                print(f"Running: {' '.join(cmd)}")
                proc = subprocess.run(cmd, cwd=stage, check=False)
                if proc.returncode != 0:
                    print(f"ERROR: npx skills failed for {source} (exit {proc.returncode}).", file=sys.stderr)
                    return proc.returncode

        staged_skills = stage / ".agents" / "skills"
        if not staged_skills.is_dir():
            print("ERROR: Expected .agents/skills in staging directory after npx skills.", file=sys.stderr)
            return 1

        dest = root / "upstream" / "skills"
        staging_copy = dest.parent / f".skills-new-{os.getpid()}"
        backup = dest.parent / f".skills-old-{os.getpid()}"
        if staging_copy.exists():
            shutil.rmtree(staging_copy)
        if backup.exists():
            shutil.rmtree(backup)

        shutil.copytree(
            staged_skills,
            staging_copy,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )
        try:
            if dest.exists():
                dest.rename(backup)
            staging_copy.rename(dest)
        except Exception:
            if not dest.exists() and backup.exists():
                backup.rename(dest)
            if staging_copy.exists():
                shutil.rmtree(staging_copy, ignore_errors=True)
            raise
        else:
            if backup.exists():
                shutil.rmtree(backup, ignore_errors=True)

        staged_lock = stage / "skills-lock.json"
        if staged_lock.is_file():
            shutil.copy2(staged_lock, lock_path)

    print(
        "Upstream BMad skills refreshed. Next steps:\n"
        "  1. Re-sync dogfood installation: "
        "uv run --no-project --python 3.12 installer/install.py --template-root . --mode local --local-rules agents --non-interactive --no-shim .\n"
        "  2. Validate payload: "
        "uv run --no-project --python 3.12 installer/maintain.py check\n"
        "  3. Review `git diff`."
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Maintainer utilities for Shared BMad Template.")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("check", help="Validate manifest, skills, overrides, policies, and bootstrap pins.")
    sub.add_parser("update-upstream", help="Refresh upstream/skills/ using npx skills (maintainer only).")
    args = parser.parse_args(argv)

    if args.command == "check":
        return cmd_check()
    if args.command == "update-upstream":
        return cmd_update_upstream()
    return 2


if __name__ == "__main__":
    if sys.platform == "win32":
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    raise SystemExit(main())
