#!/usr/bin/env python3
# /// script
# requires-python = ">=3.12"
# ///
"""Install, update, diagnose, or remove Shared BMad Template in a target project.

Standard-library only so restricted networks/proxies never block installer execution.
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
from pathlib import Path
from typing import Any

sys.dont_write_bytecode = True

STATE_REL_PATH = Path("_bmad") / ".bmad-template-state.json"
PROJECT_OVERRIDES_REL_DIR = Path("_bmad") / "custom" / "project"
POLICIES_REL_DIR = Path("_bmad") / "custom" / "policies"
LOCAL_INSTRUCTIONS_REL_PATH = Path(".github") / "instructions" / "bmad-template.instructions.md"

AGENTS_START_MARKER = "<!-- bmad-template:start -->"
AGENTS_END_MARKER = "<!-- bmad-template:end -->"
BMAD_CONTEXT_START_MARKER = "<!-- bmad:context -->"
BMAD_CONTEXT_END_MARKER = "<!-- /bmad:context -->"

EXCLUDE_START_MARKER = "# >>> bmad-template (managed; do not edit manually)"
EXCLUDE_END_MARKER = "# <<< bmad-template"

KEYED_MERGE_FIELDS = ("code", "id")
SUBCOMMANDS = frozenset({"bootstrap", "install", "update-all", "doctor", "uninstall"})
LOCAL_RULES_TARGETS = ("agents", "copilot", "none")


# --------------------------------------------------------------------------------------
# TOML structural merge (matching BMad v7 config_utils.py) & readable TOML writer
# --------------------------------------------------------------------------------------


def _detect_keyed_merge_field(items: list[Any]) -> str | None:
    if not items or not all(isinstance(item, dict) for item in items):
        return None
    for candidate in KEYED_MERGE_FIELDS:
        if all(candidate in item and isinstance(item[candidate], str) and item[candidate] for item in items):
            return candidate
    return None


def _merge_arrays(base: list[Any], override: list[Any]) -> list[Any]:
    keyed_field = _detect_keyed_merge_field(base + override)
    if keyed_field is None:
        merged = list(base)
        for item in override:
            if item not in merged:
                merged.append(item)
        return merged

    result: list[Any] = []
    index_by_key: dict[str, int] = {}
    for item in base:
        copied = dict(item)
        index_by_key[copied[keyed_field]] = len(result)
        result.append(copied)
    for item in override:
        copied = dict(item)
        key = copied[keyed_field]
        if key in index_by_key:
            result[index_by_key[key]] = copied
        else:
            index_by_key[key] = len(result)
            result.append(copied)
    return result


def structural_merge(base: Any, override: Any) -> Any:
    """Merge TOML structures using BMad v7 rules (tables recurse, keyed arrays merge, lists append deduped)."""
    if isinstance(base, dict) and isinstance(override, dict):
        result = dict(base)
        for key, value in override.items():
            result[key] = structural_merge(result[key], value) if key in result else value
        return result
    if isinstance(base, list) and isinstance(override, list):
        return _merge_arrays(base, override)
    return override


def _toml_string(value: str) -> str:
    replacements = {
        "\\": "\\\\",
        '"': '\\"',
        "\b": "\\b",
        "\t": "\\t",
        "\n": "\\n",
        "\f": "\\f",
        "\r": "\\r",
    }
    escaped = "".join(
        replacements.get(ch, f"\\u{ord(ch):04X}" if (ord(ch) < 0x20 or ord(ch) == 0x7F) else ch)
        for ch in value
    )
    return f'"{escaped}"'


def _toml_key(key: str) -> str:
    if key and key.isascii() and key[0].isalpha() and all(c.isalnum() or c in "-_" for c in key):
        return key
    return _toml_string(key)


def _toml_value(value: Any, *, multiline_lists: bool = True) -> str:
    if isinstance(value, str):
        return _toml_string(value)
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, (datetime.datetime, datetime.date, datetime.time)):
        return value.isoformat()
    if value is None:
        return '""'
    if isinstance(value, list):
        if not value:
            return "[]"
        if multiline_lists and (len(value) > 1 or any(isinstance(v, str) and len(v) > 60 for v in value)):
            inner = ",\n".join(f"  {_toml_value(item, multiline_lists=False)}" for item in value)
            return f"[\n{inner},\n]"
        return "[" + ", ".join(_toml_value(item, multiline_lists=False) for item in value) + "]"
    if isinstance(value, dict):
        inner = ", ".join(f"{_toml_key(str(k))} = {_toml_value(v, multiline_lists=False)}" for k, v in value.items())
        return "{ " + inner + " }"
    return _toml_string(str(value))


def render_toml(data: dict[str, Any], header_lines: list[str] | None = None) -> str:
    lines: list[str] = list(header_lines or [])

    def emit_entries(table: dict[str, Any], prefix: tuple[str, ...]) -> None:
        scalar_keys = [k for k, v in table.items() if not isinstance(v, dict)]
        dict_keys = [k for k, v in table.items() if isinstance(v, dict)]

        if prefix and (scalar_keys or not dict_keys):
            if lines and lines[-1] != "":
                lines.append("")
            lines.append(f"[{'.'.join(_toml_key(part) for part in prefix)}]")
        for key in scalar_keys:
            lines.append(f"{_toml_key(str(key))} = {_toml_value(table[key])}")
        for key in dict_keys:
            emit_entries(table[key], (*prefix, str(key)))

    emit_entries(data, ())
    rendered = "\n".join(lines).rstrip("\n") + "\n"
    # Verify round-trip parse safety before returning
    tomllib.loads(rendered)
    return rendered


# --------------------------------------------------------------------------------------
# Git & path helpers
# --------------------------------------------------------------------------------------


def run_git(target: Path, *args: str) -> subprocess.CompletedProcess[str] | None:
    git = shutil.which("git")
    if git is None:
        return None
    try:
        return subprocess.run(
            [git, "-C", str(target), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def is_git_repo(target: Path) -> bool:
    result = run_git(target, "rev-parse", "--is-inside-work-tree")
    return bool(result and result.returncode == 0 and result.stdout.strip() == "true")


def is_git_tracked(target: Path, rel_path: str) -> bool:
    pathspec = f":(icase){rel_path}" if sys.platform == "win32" else rel_path
    result = run_git(target, "ls-files", "--error-unmatch", pathspec)
    return bool(result and result.returncode == 0)


def resolve_git_exclude_path(target: Path) -> Path | None:
    result = run_git(target, "rev-parse", "--git-path", "info/exclude")
    if not result or result.returncode != 0:
        return None
    raw = result.stdout.strip()
    if not raw:
        return None
    path = Path(raw)
    return path if path.is_absolute() else (target / path).resolve()


def resolve_git_rel_prefix(target: Path) -> str:
    """Return target's POSIX path relative to the git repository toplevel, or '' if at root."""
    result = run_git(target, "rev-parse", "--show-toplevel")
    if not result or result.returncode != 0:
        return ""
    raw = result.stdout.strip()
    if not raw:
        return ""
    try:
        rel = target.resolve().relative_to(Path(raw).resolve()).as_posix()
        return "" if rel == "." else rel.strip("/")
    except ValueError:
        return ""


def get_template_commit(template_root: Path) -> str:
    result = run_git(template_root, "rev-parse", "--short", "HEAD")
    if result and result.returncode == 0:
        return result.stdout.strip()
    return "unknown"


def default_cache_root() -> Path:
    env_override = os.environ.get("BMAD_CACHE_ROOT", "").strip()
    if env_override:
        return Path(env_override)
    local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app_data:
        return Path(local_app_data) / "BmadTemplate"
    return Path.home() / ".bmad-template"


def default_registry_path() -> Path:
    return default_cache_root() / "registry.json"


def default_bin_dir() -> Path:
    env_override = os.environ.get("BMAD_BIN_DIR", "").strip()
    if env_override:
        path = Path(env_override)
        if not path.is_absolute():
            raise ValueError(f"BMAD_BIN_DIR must be an absolute path: {env_override!r}")
        return path
    return Path.home() / ".local" / "bin"


def is_installed_invocation(invoked_script: Path | None, bin_dir: Path | None = None) -> bool:
    if invoked_script is None:
        return True
    installed_path = (bin_dir if bin_dir is not None else default_bin_dir()) / "bmad-sync.cmd"
    try:
        if invoked_script.exists() and installed_path.exists():
            return os.path.samefile(invoked_script, installed_path)
    except OSError:
        pass
    return os.path.normcase(str(invoked_script.resolve())) == os.path.normcase(str(installed_path.resolve()))


# --------------------------------------------------------------------------------------
# State & Registry management
# --------------------------------------------------------------------------------------


def _file_sha256(path: Path) -> str | None:
    if not path.is_file():
        return None
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load_json_file(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def write_json_file(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def register_project(registry_path: Path, target: Path, mode: str) -> None:
    registry = load_json_file(registry_path)
    projects = registry.get("projects")
    if not isinstance(projects, dict):
        projects = {}
    key = str(target.resolve())
    for existing_key in [k for k in projects if k.lower() == key.lower() and k != key]:
        projects.pop(existing_key, None)
    projects[key] = {
        "mode": mode,
        "updated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
    }
    registry["projects"] = projects
    write_json_file(registry_path, registry)


def unregister_project(registry_path: Path, target: Path) -> None:
    registry = load_json_file(registry_path)
    projects = registry.get("projects")
    if not isinstance(projects, dict):
        return
    resolved = str(target.resolve())
    to_remove = [k for k in projects if k.lower() == resolved.lower()]
    if to_remove:
        for key in to_remove:
            projects.pop(key, None)
        write_json_file(registry_path, registry)


# --------------------------------------------------------------------------------------
# Managed file/block helpers
# --------------------------------------------------------------------------------------


def _remove_path(path: Path) -> bool:
    """Safely remove a file, symlink (including directory symlinks), or directory tree."""
    if path.is_symlink() or path.is_file():
        path.unlink()
        return True
    if path.is_dir():
        shutil.rmtree(path)
        return True
    return False


def _prune_empty_dir(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        try:
            next(path.iterdir())
        except StopIteration:
            path.rmdir()
        except OSError:
            pass


def copy_tree_clean(src: Path, dst: Path) -> None:
    """Replace dst directory with a clean copy of src (skipping __pycache__ and *.pyc)."""
    _remove_path(dst)
    shutil.copytree(
        src,
        dst,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo", ".DS_Store"),
    )


def _marked_block_pattern(start_marker: str, end_marker: str) -> re.Pattern[str]:
    """Match a managed block whose start and end markers each occupy their own line."""
    return re.compile(
        rf"^[ \t]*{re.escape(start_marker)}[ \t]*\r?\n(?:.*?\r?\n)?[ \t]*{re.escape(end_marker)}[ \t]*$",
        re.DOTALL | re.MULTILINE,
    )


def has_marked_block(existing: str, start_marker: str, end_marker: str) -> bool:
    return bool(_marked_block_pattern(start_marker, end_marker).search(existing))


def upsert_marked_block(existing: str, start_marker: str, end_marker: str, body: str) -> str:
    block = f"{start_marker}\n{body.strip()}\n{end_marker}"
    pattern = _marked_block_pattern(start_marker, end_marker)
    if pattern.search(existing):
        updated = pattern.sub(lambda _m: block, existing, count=1)
        return updated if updated.endswith("\n") else updated + "\n"

    stripped = existing.rstrip()
    if not stripped:
        return block + "\n"
    return f"{stripped}\n\n{block}\n"


def _read_text_with_meta(path: Path) -> tuple[str, bool, str]:
    """Read a UTF-8 file returning (lf_normalized_text, has_bom, newline_style)."""
    raw = path.read_bytes()
    has_bom = raw.startswith(b"\xef\xbb\xbf")
    if has_bom:
        raw = raw[3:]
    newline = "\r\n" if b"\r\n" in raw else "\n"
    return raw.decode("utf-8").replace("\r\n", "\n"), has_bom, newline


def _write_text_with_meta(path: Path, text: str, *, has_bom: bool = False, newline: str = "\n") -> None:
    normalized = text.replace("\r\n", "\n")
    if newline == "\r\n":
        normalized = normalized.replace("\n", "\r\n")
    payload = (b"\xef\xbb\xbf" if has_bom else b"") + normalized.encode("utf-8")
    path.write_bytes(payload)


def _extract_marked_block(existing: str, start_marker: str, end_marker: str) -> str | None:
    match = _marked_block_pattern(start_marker, end_marker).search(existing.replace("\r\n", "\n"))
    return match.group(0) if match else None


def remove_marked_block(existing: str, start_marker: str, end_marker: str) -> str:
    normalized = existing.replace("\r\n", "\n")
    pattern = _marked_block_pattern(start_marker, end_marker)
    while True:
        match = pattern.search(normalized)
        if not match:
            return normalized
        before = normalized[: match.start()]
        after = normalized[match.end() :]
        if before.strip() and after.strip():
            if after.startswith("\n"):
                after = after[1:]
            if before.endswith("\n\n") and after.startswith("\n"):
                after = after[1:]
            normalized = before + after
        elif before.strip():
            normalized = before.rstrip("\n") + "\n"
        elif after.strip():
            normalized = after.lstrip("\n")
            if not normalized.endswith("\n"):
                normalized += "\n"
        else:
            normalized = ""


def update_git_exclude(target: Path, entries: list[str]) -> bool:
    exclude_path = resolve_git_exclude_path(target)
    if exclude_path is None:
        return False
    exclude_path.parent.mkdir(parents=True, exist_ok=True)
    existing = exclude_path.read_text(encoding="utf-8") if exclude_path.is_file() else ""
    if entries:
        prefix = resolve_git_rel_prefix(target)
        anchored: list[str] = []
        for entry in dict.fromkeys(entries):
            clean = entry.lstrip("/")
            anchored.append(f"/{prefix}/{clean}" if prefix else f"/{clean}")
        body = "\n".join(anchored)
        updated = upsert_marked_block(existing, EXCLUDE_START_MARKER, EXCLUDE_END_MARKER, body)
    else:
        updated = remove_marked_block(existing, EXCLUDE_START_MARKER, EXCLUDE_END_MARKER)
    exclude_path.write_text(updated, encoding="utf-8")
    return True


def _normalize_crlf_bytes(text: str) -> bytes:
    return text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\r\n").encode("utf-8")


def _normalize_win_path_entry(raw: str) -> str:
    trimmed = raw.strip().rstrip("\\")
    if len(trimmed) == 2 and trimmed[0].isalpha() and trimmed[1] == ":":
        return trimmed + "\\"
    return trimmed


def _path_env_contains(path_env: str | None, directory: Path) -> bool:
    if not path_env:
        return False
    target = _normalize_win_path_entry(str(directory)).lower()
    for part in path_env.split(os.pathsep):
        if part and _normalize_win_path_entry(part).lower() == target:
            return True
    return False


def ensure_user_path_entry(directory: Path) -> bool:
    """Append directory to persistent Windows User PATH via PowerShell .NET API (never setx)."""
    if sys.platform != "win32" or os.environ.get("BMAD_SKIP_USER_PATH") == "1":
        return True
    ps_cmd = (
        "$norm = { param($p) $t = $p.TrimEnd('\\'); if ($t -match '^[A-Za-z]:$') { $t + '\\' } else { $t } }; "
        "$entry = & $norm $env:BMAD_NEW_PATH_ENTRY; "
        "$cur = [Environment]::GetEnvironmentVariable('Path', 'User'); "
        "$parts = @(if ($cur) { $cur -split ';' | Where-Object { $_ -ne '' } }); "
        "$exists = $parts | Where-Object { (& $norm $_).Equals($entry, [System.StringComparison]::OrdinalIgnoreCase) }; "
        "if (-not $exists) { [Environment]::SetEnvironmentVariable('Path', (($parts + $entry) -join ';'), 'User') }"
    )
    env = os.environ.copy()
    env["BMAD_NEW_PATH_ENTRY"] = str(directory)
    try:
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_cmd],
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        print(
            f"[bmad-template] Warning: could not update persistent User PATH for '{directory}' ({exc}).",
            file=sys.stderr,
        )
        return False
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
        print(
            f"[bmad-template] Warning: could not update persistent User PATH for '{directory}' ({detail}).",
            file=sys.stderr,
        )
        return False
    return True


def _build_prechange_upgrade_payload(existing_bytes: bytes, canonical_bytes: bytes) -> bytes | None:
    """Build an exact-offset CRLF landing-pad upgrade for a running pre-change wrapper shim."""
    if not os.environ.get("BMAD_RUN_CMD", "").strip():
        return None
    if existing_bytes.startswith(b"@echo off\r\ngoto :bmad_sync_main\r\n"):
        label = b"\r\n:bmad_sync_main\r\n"
        label_idx = existing_bytes.find(label)
        if label_idx != -1:
            return existing_bytes[: label_idx + len(label)] + canonical_bytes
        return existing_bytes
    if b"bmad-setup.cmd" not in existing_bytes:
        return None
    marker = b'call "%BMAD_RUN_CMD%" %*'
    idx = existing_bytes.find(marker)
    if idx == -1:
        return None
    line_end = existing_bytes.find(b"\n", idx)
    if line_end == -1:
        return None
    resume_offset = line_end + 1
    prefix = b"@echo off\r\ngoto :bmad_sync_main\r\n"
    pad_len = resume_offset - len(prefix)
    if pad_len < 6:
        return None
    pad_chunks: list[bytes] = []
    rem = pad_len
    while rem > 86:
        pad_chunks.append(b"rem " + b"-" * 74 + b"\r\n")
        rem -= 80
    pad_chunks.append(b"rem " + b"-" * (rem - 6) + b"\r\n")
    landing = (
        b'set "BMAD_EXIT=%ERRORLEVEL%"\r\n'
        b'del /q "%BMAD_RUN_CMD%" >nul 2>&1\r\n'
        b"exit /b %BMAD_EXIT%\r\n"
    )
    return prefix + b"".join(pad_chunks) + landing + b":bmad_sync_main\r\n" + canonical_bytes


def _install_path_shim_with_status(
    template_root: Path,
    bin_dir: Path | None = None,
    *,
    update_user_path: bool = True,
) -> tuple[Path | None, bool]:
    target_bin = bin_dir if bin_dir is not None else default_bin_dir()
    source_cmd = template_root / "bootstrap" / "bmad-sync.cmd"
    if not source_cmd.is_file():
        print(f"[bmad-template] Warning: bootstrap script not found at {source_cmd}.", file=sys.stderr)
        return None, False
    try:
        target_bin.mkdir(parents=True, exist_ok=True)
        shim_path = target_bin / "bmad-sync.cmd"
        canonical_bytes = _normalize_crlf_bytes(source_cmd.read_text(encoding="utf-8-sig"))
        existing_bytes = shim_path.read_bytes() if shim_path.is_file() else None
        payload = canonical_bytes
        if existing_bytes is not None:
            upgraded = _build_prechange_upgrade_payload(existing_bytes, canonical_bytes)
            if upgraded is not None:
                payload = upgraded
        wrote = existing_bytes != payload
        if wrote:
            fd, tmp_name = tempfile.mkstemp(prefix=".bmad-sync-", suffix=".tmp", dir=target_bin)
            tmp_path = Path(tmp_name)
            fd_owned = True
            try:
                with os.fdopen(fd, "wb") as handle:
                    fd_owned = False
                    handle.write(payload)
                for attempt in range(3):
                    try:
                        os.replace(tmp_path, shim_path)
                        break
                    except PermissionError:
                        if attempt == 2:
                            raise
                        time.sleep(0.05)
            except BaseException:
                if fd_owned:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                tmp_path.unlink(missing_ok=True)
                raise
        path_ok = True
        if (
            update_user_path
            and bin_dir is None
            and sys.platform == "win32"
            and os.environ.get("BMAD_SKIP_USER_PATH") != "1"
        ):
            orig_path = os.environ.get("BMAD_ORIG_PATH")
            check_path = orig_path if orig_path is not None else os.environ.get("PATH")
            if wrote or not _path_env_contains(check_path, target_bin):
                path_ok = ensure_user_path_entry(target_bin)
        return shim_path, path_ok
    except OSError as exc:
        print(f"[bmad-template] Warning: could not write bmad-sync.cmd ({exc}).", file=sys.stderr)
        return None, False


def install_path_shim(template_root: Path, bin_dir: Path | None = None) -> Path | None:
    shim_path, _ = _install_path_shim_with_status(template_root, bin_dir=bin_dir)
    return shim_path


# --------------------------------------------------------------------------------------
# BMad setup.py non-interactive runner
# --------------------------------------------------------------------------------------


def _set_nested_answer(target: dict[str, Any], dotted_key: str, value: str) -> None:
    parts = [p for p in dotted_key.split(".") if p]
    if not parts:
        return
    current = target
    for part in parts[:-1]:
        nxt = current.get(part)
        if not isinstance(nxt, dict):
            nxt = {}
            current[part] = nxt
        current = nxt
    current[parts[-1]] = value


def _extract_questions(listing: Any) -> list[dict[str, Any]]:
    if isinstance(listing, list):
        return [q for q in listing if isinstance(q, dict)]
    if isinstance(listing, dict) and isinstance(listing.get("questions"), list):
        return [q for q in listing["questions"] if isinstance(q, dict)]
    return []


def run_bmad_setup(
    target: Path,
    skills_dir: Path,
    *,
    explicit_project_name: str | None,
    output_folder: str,
) -> Path:
    bmad_skill = skills_dir / "bmad"
    setup_script = bmad_skill / "scripts" / "setup.py"
    if not setup_script.is_file():
        raise FileNotFoundError(f"BMad setup script not found at {setup_script}")

    config_path = target / "_bmad" / "config.toml"
    had_config = config_path.is_file()

    base_cmd = [
        sys.executable,
        str(setup_script),
        "--project-root",
        str(target),
        "--skill",
        str(bmad_skill),
        "--root",
        str(skills_dir),
    ]

    q_proc = subprocess.run(
        [*base_cmd, "--list-config-questions"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if q_proc.returncode != 0:
        raise RuntimeError(
            f"BMad setup.py --list-config-questions failed (exit {q_proc.returncode}):\n"
            f"{q_proc.stderr or q_proc.stdout}"
        )

    listing = json.loads(q_proc.stdout) if q_proc.stdout.strip() else []
    questions = _extract_questions(listing)

    answers_by_module: dict[str, dict[str, Any]] = {}
    for question in questions:
        module = str(question.get("module", "")).strip()
        key = str(question.get("key", "")).strip()
        default_val = str(question.get("default", ""))
        if not module or not key:
            continue
        mod_table = answers_by_module.setdefault(module, {})
        _set_nested_answer(mod_table, key, default_val)

    with tempfile.TemporaryDirectory(prefix="bmad-template-answers-") as tmp_dir:
        cmd = list(base_cmd)
        if answers_by_module:
            answers_file = Path(tmp_dir) / "module-answers.toml"
            answers_file.write_text(render_toml({"modules": answers_by_module}), encoding="utf-8")
            cmd.extend(["--module-answers", str(answers_file)])

        run_proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if run_proc.returncode != 0:
            raise RuntimeError(
                f"BMad setup.py failed (exit {run_proc.returncode}):\n"
                f"{run_proc.stderr or run_proc.stdout}"
            )

    # Delegate creation to setup.py, then apply explicit --project-name or initial manifest output_folder.
    effective_output = output_folder
    if config_path.is_file():
        cfg = tomllib.loads(config_path.read_text(encoding="utf-8-sig"))
        core = cfg.get("core")
        if isinstance(core, dict):
            changed = False
            if explicit_project_name is not None and core.get("project_name") != explicit_project_name:
                core["project_name"] = explicit_project_name
                changed = True
            if not had_config and output_folder and core.get("output_folder") != output_folder:
                core["output_folder"] = output_folder
                changed = True
            if changed:
                config_path.write_text(render_toml(cfg), encoding="utf-8")
            if isinstance(core.get("output_folder"), str) and core["output_folder"].strip():
                effective_output = core["output_folder"].strip()

    resolved_out_str = effective_output.replace("{project-root}", str(target))
    out_path = Path(resolved_out_str)
    return out_path.resolve() if out_path.is_absolute() else (target / out_path).resolve()


def clear_render_cache(target: Path) -> None:
    render_dir = target / "_bmad" / "render"
    if not render_dir.is_dir():
        return
    for child in render_dir.iterdir():
        if child.name == ".gitignore":
            continue
        _remove_path(child)


# --------------------------------------------------------------------------------------
# Core install / update / uninstall / doctor commands
# --------------------------------------------------------------------------------------


def prompt_install_mode(target: Path, default_mode: str) -> str:
    print(f"\nInstalling shared BMad template into: {target}")
    print("Choose git tracking mode for this project:")
    print("  [1] committed  - Track .agents/, _bmad/, _bmad-output/, and AGENTS.md in git (recommended for owned repos)")
    print("  [2] local      - Exclude installed BMad directories in .git/info/exclude (for repos you don't own; prompts where to place shared rules if AGENTS.md is tracked)")
    default_choice = "2" if default_mode == "local" else "1"
    while True:
        try:
            raw = input(f"Select mode [1/2] (default {default_choice}): ").strip().lower()
        except EOFError:
            return default_mode
        if not raw:
            return default_mode
        if raw in ("1", "c", "committed"):
            return "committed"
        if raw in ("2", "l", "local"):
            return "local"
        print("Please enter 1 (committed) or 2 (local).")


def infer_prev_local_rules_target(state: dict[str, Any]) -> str | None:
    """Resolve prior local-mode rules target from state, inferring legacy pre-change installs."""
    saved_target = state.get("local_rules_target")
    if isinstance(saved_target, str) and saved_target in LOCAL_RULES_TARGETS:
        return saved_target
    saved_file = state.get("local_rules_file")
    if isinstance(saved_file, str):
        if saved_file == LOCAL_INSTRUCTIONS_REL_PATH.as_posix():
            return "copilot"
        if saved_file == "AGENTS.md":
            return "agents"
    return None


def _stdin_is_interactive() -> bool:
    stream = sys.stdin
    if stream is None or getattr(stream, "closed", False):
        return False
    try:
        return bool(stream.isatty())
    except (OSError, ValueError):
        return False


def prompt_local_rules_target(target: Path, *, prev_managed_agents: bool = False) -> str:
    """Two-step interactive prompt when local mode encounters a git-tracked AGENTS.md."""

    def _prompt_yes_no(prompt: str, *, default: bool) -> bool:
        while True:
            try:
                raw = input(prompt).strip().lower()
            except EOFError:
                return default
            if not raw:
                return default
            if raw in ("y", "yes"):
                return True
            if raw in ("n", "no"):
                return False
            print("Please enter y (yes) or n (no).")

    print(f"\nTracked AGENTS.md detected in local mode for: {target}")
    print(
        "Injecting the managed shared-rules block into AGENTS.md works across AI coding agents, "
        "but will mark AGENTS.md as modified in `git status` (it cannot be ignored via .git/info/exclude)."
    )
    if _prompt_yes_no("Inject shared rules block into tracked AGENTS.md? [Y/n]: ", default=True):
        return "agents"

    if prev_managed_agents:
        print(
            f"Alternatively, shared rules can be written to an excluded GitHub Copilot instructions file "
            f"({LOCAL_INSTRUCTIONS_REL_PATH.as_posix()}); this will remove the previously managed block from AGENTS.md."
        )
    else:
        print(
            f"Alternatively, shared rules can be written to an excluded GitHub Copilot instructions file "
            f"({LOCAL_INSTRUCTIONS_REL_PATH.as_posix()}) to keep AGENTS.md untouched and `git status` clean."
        )
    if _prompt_yes_no(
        f"Write excluded GitHub Copilot instructions file ({LOCAL_INSTRUCTIONS_REL_PATH.as_posix()}) instead? [y/N]: ",
        default=False,
    ):
        return "copilot"

    return "none"


def collect_template_skills(template_root: Path) -> dict[str, Path]:
    skills: dict[str, Path] = {}
    for folder_name in ("upstream/skills", "custom-skills"):
        base = template_root / folder_name
        if not base.is_dir():
            continue
        for child in sorted(base.iterdir()):
            if child.is_dir() and (child / "SKILL.md").is_file():
                skills[child.name] = child
    return skills


def _collect_retired_skill_names(template_skills: dict[str, Path]) -> set[str]:
    retired: set[str] = set()
    for skill_dir in template_skills.values():
        retired_file = skill_dir / "retired.toml"
        if not retired_file.is_file():
            continue
        try:
            data = tomllib.loads(retired_file.read_text(encoding="utf-8-sig"))
        except (OSError, tomllib.TOMLDecodeError):
            continue
        for name in data.get("removed", []) or []:
            if isinstance(name, str) and name:
                retired.add(name)
        for entry in data.get("renamed", []) or []:
            if isinstance(entry, dict):
                old = entry.get("from")
                if isinstance(old, str) and old:
                    retired.add(old)
    return retired


def _is_bmad_upstream_source(meta: Any) -> bool:
    if not isinstance(meta, dict):
        return False
    source = meta.get("source")
    if not isinstance(source, str):
        return False
    return source == "bmad-code-org/BMAD-METHOD" or source.startswith("bmad-code-org/BMAD-METHOD/")


def cleanup_legacy_skills_lock(
    target: Path,
    template_skills: dict[str, Path],
    prev_skills: set[str],
    *,
    mode: str,
) -> tuple[str, list[str]]:
    """Strip template-managed entries from root skills-lock.json (deleting the file if empty).

    Preserves non-BMad skills and any unmanaged installed skills. In local mode, leaves a
    git-tracked skills-lock.json untouched so git status remains clean.
    Returns (action, affected_skill_names) where action is one of:
    'none', 'skipped_tracked', 'pruned', 'deleted'.
    """
    lock_path = target / "skills-lock.json"
    if not lock_path.is_file() or lock_path.is_symlink():
        return "none", []

    try:
        data = json.loads(lock_path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return "none", []

    if not isinstance(data, dict) or not isinstance(data.get("skills"), dict):
        return "none", []

    skills_map: dict[str, Any] = data["skills"]
    managed_or_retired = set(template_skills.keys()) | set(prev_skills) | _collect_retired_skill_names(template_skills)
    installed_dir = target / ".agents" / "skills"

    to_strip: list[str] = []
    for name, meta in sorted(skills_map.items()):
        if name in managed_or_retired:
            to_strip.append(name)
        elif _is_bmad_upstream_source(meta) and not (installed_dir / name).exists():
            to_strip.append(name)

    if not to_strip:
        return "none", []

    if mode == "local" and is_git_repo(target) and is_git_tracked(target, "skills-lock.json"):
        return "skipped_tracked", to_strip

    for name in to_strip:
        skills_map.pop(name, None)

    if not skills_map:
        lock_path.unlink()
        return "deleted", to_strip

    lock_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return "pruned", to_strip


def _cleanup_local_instructions(target: Path) -> bool:
    """Delete the managed local Copilot instructions file and prune empty parent dirs."""
    local_instr_path = target / LOCAL_INSTRUCTIONS_REL_PATH
    if not (local_instr_path.is_file() or local_instr_path.is_symlink()):
        return False
    local_instr_path.unlink()
    _prune_empty_dir(local_instr_path.parent)
    _prune_empty_dir(local_instr_path.parent.parent)
    return True


def _cleanup_agents_managed_block(target: Path, *, restore_block: str | None = None) -> bool:
    """Remove only the managed bmad-template block from AGENTS.md (or restore an adopted upstream block)."""
    agents_path = target / "AGENTS.md"
    if not agents_path.is_file():
        return False
    existing, has_bom, newline = _read_text_with_meta(agents_path)
    pattern = _marked_block_pattern(AGENTS_START_MARKER, AGENTS_END_MARKER)
    if not pattern.search(existing):
        return False
    if restore_block:
        restored = pattern.sub(lambda _m: restore_block.replace("\r\n", "\n"), existing, count=1)
        _write_text_with_meta(agents_path, restored, has_bom=has_bom, newline=newline)
        return True
    cleaned = remove_marked_block(existing, AGENTS_START_MARKER, AGENTS_END_MARKER)
    if cleaned:
        _write_text_with_meta(agents_path, cleaned, has_bom=has_bom, newline=newline)
    elif not agents_path.is_symlink() and not (is_git_repo(target) and is_git_tracked(target, "AGENTS.md")):
        agents_path.unlink()
    else:
        _write_text_with_meta(agents_path, "", has_bom=has_bom, newline=newline)
    return True


def apply_shared_rules(
    target: Path,
    rules_text: str,
    mode: str,
    *,
    local_rules_target: str | None = None,
    prev_mode: str | None = None,
    prev_local_rules_target: str | None = None,
    prev_local_rules_file: str | None = None,
    prev_adopted_agents_block: str | None = None,
    adopted_block_out: list[str | None] | None = None,
) -> tuple[str | None, bool]:
    """Apply shared rules to AGENTS.md, local Copilot instructions, or skip (none).

    Returns (relative_path_written_or_None, should_exclude_in_git_info).
    """
    if mode not in ("committed", "local"):
        raise ValueError(f"Unsupported mode: {mode!r}")

    agents_path = target / "AGENTS.md"
    local_instr_path = target / LOCAL_INSTRUCTIONS_REL_PATH
    had_local_instructions = (
        prev_local_rules_target == "copilot"
        or prev_local_rules_file == LOCAL_INSTRUCTIONS_REL_PATH.as_posix()
    )
    prev_managed_agents = (
        prev_mode == "committed"
        or prev_local_rules_target == "agents"
        or prev_local_rules_file == "AGENTS.md"
    )

    if mode == "committed":
        if agents_path.is_file():
            existing, has_bom, newline = _read_text_with_meta(agents_path)
        else:
            existing, has_bom, newline = "", False, "\n"
        adopted_block = (
            prev_adopted_agents_block
            if prev_managed_agents
            else _extract_marked_block(existing, AGENTS_START_MARKER, AGENTS_END_MARKER)
        )
        updated = upsert_marked_block(existing, AGENTS_START_MARKER, AGENTS_END_MARKER, rules_text)
        _write_text_with_meta(agents_path, updated, has_bom=has_bom, newline=newline)
        # Clean up any leftover local-only instructions file if switching from local -> committed
        if had_local_instructions:
            _cleanup_local_instructions(target)
        if adopted_block_out is not None:
            adopted_block_out.append(adopted_block)
        return "AGENTS.md", False

    # mode == "local"
    effective_target = local_rules_target if local_rules_target is not None else "agents"
    if effective_target not in LOCAL_RULES_TARGETS:
        raise ValueError(f"Unsupported local_rules_target: {effective_target!r}")

    if effective_target == "copilot":
        if local_instr_path.is_dir():
            raise RuntimeError(
                f"Refusing to overwrite directory at {LOCAL_INSTRUCTIONS_REL_PATH.as_posix()}."
            )
        if (
            not had_local_instructions
            and local_instr_path.exists()
            and is_git_repo(target)
            and is_git_tracked(target, LOCAL_INSTRUCTIONS_REL_PATH.as_posix())
        ):
            raise RuntimeError(
                f"Refusing to overwrite git-tracked {LOCAL_INSTRUCTIONS_REL_PATH.as_posix()} "
                "that is not managed by Shared BMad Template."
            )
        local_instr_path.parent.mkdir(parents=True, exist_ok=True)
        frontmatter = '---\napplyTo: "**"\n---\n\n'
        body = (
            f"{frontmatter}"
            f"{AGENTS_START_MARKER}\n"
            f"{rules_text.strip()}\n"
            f"{AGENTS_END_MARKER}\n"
        )
        local_instr_path.write_text(body, encoding="utf-8")
        if prev_managed_agents:
            _cleanup_agents_managed_block(target, restore_block=prev_adopted_agents_block)
        if adopted_block_out is not None:
            adopted_block_out.append(None)
        return LOCAL_INSTRUCTIONS_REL_PATH.as_posix(), True

    if effective_target == "none":
        if had_local_instructions:
            _cleanup_local_instructions(target)
        if prev_managed_agents:
            _cleanup_agents_managed_block(target, restore_block=prev_adopted_agents_block)
        if adopted_block_out is not None:
            adopted_block_out.append(None)
        return None, False

    # effective_target == "agents"
    if agents_path.is_file():
        existing, has_bom, newline = _read_text_with_meta(agents_path)
    else:
        existing, has_bom, newline = "", False, "\n"
    adopted_block = (
        prev_adopted_agents_block
        if prev_managed_agents
        else _extract_marked_block(existing, AGENTS_START_MARKER, AGENTS_END_MARKER)
    )
    updated = upsert_marked_block(existing, AGENTS_START_MARKER, AGENTS_END_MARKER, rules_text)
    _write_text_with_meta(agents_path, updated, has_bom=has_bom, newline=newline)
    if had_local_instructions:
        _cleanup_local_instructions(target)
    if adopted_block_out is not None:
        adopted_block_out.append(adopted_block)
    tracked_agents = is_git_repo(target) and is_git_tracked(target, "AGENTS.md")
    return "AGENTS.md", not tracked_agents


def cmd_install(
    template_root: Path,
    target: Path,
    *,
    mode_arg: str | None,
    local_rules_arg: str | None = None,
    project_name_arg: str | None,
    non_interactive: bool,
    no_shim: bool,
    registry_path: Path,
) -> int:
    if not no_shim:
        existing_shim = default_bin_dir() / "bmad-sync.cmd"
        if existing_shim.is_file() or os.environ.get("BMAD_RUN_CMD", "").strip():
            install_path_shim(template_root)

    target = target.resolve()
    if not target.exists():
        print(f"[bmad-template] ERROR: Target directory does not exist: {target}", file=sys.stderr)
        return 1
    if not target.is_dir():
        print(f"[bmad-template] ERROR: Target path is not a directory: {target}", file=sys.stderr)
        return 1

    manifest = tomllib.loads((template_root / "manifest.toml").read_text(encoding="utf-8-sig"))
    default_mode = str(manifest.get("defaults", {}).get("default_mode", "committed"))
    output_folder = str(manifest.get("defaults", {}).get("output_folder", "{project-root}/_bmad-output"))

    state_path = target / STATE_REL_PATH
    prev_state = load_json_file(state_path)
    prev_mode = prev_state.get("mode") if isinstance(prev_state.get("mode"), str) else None
    prev_skills = set(prev_state.get("managed_skills", []))
    prev_policies = set(prev_state.get("managed_policies", []))
    prev_tomls = set(prev_state.get("managed_custom_tomls", []))
    prev_local_rules = prev_state.get("local_rules_file")
    prev_local_rules_target = infer_prev_local_rules_target(prev_state)

    if mode_arg:
        mode = mode_arg
    elif prev_mode in ("committed", "local"):
        mode = prev_mode
    elif not non_interactive and _stdin_is_interactive():
        mode = prompt_install_mode(target, default_mode)
    else:
        mode = default_mode

    git_repo = is_git_repo(target)
    tracked_agents = git_repo and is_git_tracked(target, "AGENTS.md")
    local_rules_target: str | None = None
    if mode == "committed":
        if local_rules_arg is not None:
            print(
                f"[bmad-template] Warning: --local-rules {local_rules_arg} is ignored in committed mode "
                "(shared rules are always written to AGENTS.md).",
                file=sys.stderr,
            )
    else:
        if local_rules_arg is not None:
            local_rules_target = local_rules_arg
        elif prev_local_rules_target is not None:
            local_rules_target = prev_local_rules_target
        elif tracked_agents and not non_interactive and _stdin_is_interactive():
            local_rules_target = prompt_local_rules_target(target, prev_managed_agents=(prev_mode == "committed"))
        else:
            local_rules_target = "agents"

    action_word = "Updating" if prev_state else "Installing"
    print(f"[bmad-template] {action_word} BMad in '{target}' (mode: {mode})...")

    # 1. Sync skills to <target>/.agents/skills/
    skills_dir = target / ".agents" / "skills"
    skills_dir.mkdir(parents=True, exist_ok=True)
    template_skills = collect_template_skills(template_root)
    if "bmad" not in template_skills:
        print("[bmad-template] ERROR: Template is missing the required 'bmad' skill.", file=sys.stderr)
        return 1

    for skill_name, skill_src in template_skills.items():
        copy_tree_clean(skill_src, skills_dir / skill_name)

    # Prune skills that were previously template-managed and removed from template
    removed_skills = sorted(prev_skills - set(template_skills.keys()))
    for removed in removed_skills:
        stale_dir = skills_dir / removed
        if _remove_path(stale_dir):
            print(f"[bmad-template] Removed retired template skill: {removed}")

    # 2. Run BMad's own setup.py non-interactively
    user_config_path = target / "_bmad" / "custom" / "config.user.toml"
    prev_auto_user_sha = (
        prev_state.get("auto_user_config_sha256")
        if isinstance(prev_state.get("auto_user_config_sha256"), str)
        else None
    )
    had_user_config = user_config_path.is_file()
    user_config_was_unmodified_auto = (
        had_user_config and prev_auto_user_sha is not None and _file_sha256(user_config_path) == prev_auto_user_sha
    )
    effective_output_dir = run_bmad_setup(
        target,
        skills_dir,
        explicit_project_name=project_name_arg,
        output_folder=output_folder,
    )
    clear_render_cache(target)
    auto_user_config_sha256: str | None = None
    if user_config_path.is_file() and (not had_user_config or user_config_was_unmodified_auto):
        auto_user_config_sha256 = _file_sha256(user_config_path)

    # 3. Sync shared policy files into _bmad/custom/policies/
    policies_src = template_root / "customization" / "policies"
    policies_dst = target / POLICIES_REL_DIR
    policies_dst.mkdir(parents=True, exist_ok=True)
    managed_policies: list[str] = []
    if policies_src.is_dir():
        for policy_file in sorted(policies_src.iterdir()):
            if policy_file.is_file():
                shutil.copy2(policy_file, policies_dst / policy_file.name)
                managed_policies.append(policy_file.name)

    for removed_policy in sorted(prev_policies - set(managed_policies)):
        stale_policy = policies_dst / removed_policy
        if stale_policy.is_file() or stale_policy.is_symlink():
            stale_policy.unlink()

    # 4. Sync & merge inherited customization .toml files into _bmad/custom/
    custom_src = template_root / "customization" / "custom"
    custom_dst = target / "_bmad" / "custom"
    project_override_dir = target / PROJECT_OVERRIDES_REL_DIR
    custom_dst.mkdir(parents=True, exist_ok=True)
    managed_tomls: list[str] = []
    migrated_overrides: list[str] = []

    if custom_src.is_dir():
        for toml_src in sorted(custom_src.glob("*.toml")):
            name = toml_src.name
            if name == "config.toml" or name.endswith(".user.toml"):
                continue
            inherited_data = tomllib.loads(toml_src.read_text(encoding="utf-8-sig"))
            dst_file = custom_dst / name
            proj_override_file = project_override_dir / name

            # Adoption safety: if dst_file existed before template management and differs, preserve it as project override
            if dst_file.is_file() and name not in prev_tomls and not proj_override_file.is_file():
                try:
                    existing_data = tomllib.loads(dst_file.read_text(encoding="utf-8-sig"))
                except tomllib.TOMLDecodeError as exc:
                    print(
                        f"[bmad-template] ERROR: Existing customization '{dst_file}' has invalid TOML ({exc}). "
                        f"Refusing to overwrite it; fix or move it to '{proj_override_file}' and re-run.",
                        file=sys.stderr,
                    )
                    return 1
                if existing_data != inherited_data:
                    project_override_dir.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(dst_file, proj_override_file)
                    migrated_overrides.append(name)

            if proj_override_file.is_file():
                project_data = tomllib.loads(proj_override_file.read_text(encoding="utf-8-sig"))
                merged_data = structural_merge(inherited_data, project_data)
                header = [
                    "# Managed by Shared BMad Template (merged inherited defaults + _bmad/custom/project/" + name + ").",
                    "# Edit project-specific overrides in _bmad/custom/project/" + name + " and re-run bmad-sync.",
                ]
            else:
                merged_data = inherited_data
                header = [
                    "# Managed by Shared BMad Template.",
                    "# Put project-specific overrides in _bmad/custom/project/" + name + " and re-run bmad-sync.",
                ]

            dst_file.write_text(render_toml(merged_data, header_lines=header), encoding="utf-8")
            managed_tomls.append(name)

    # Also apply project-only overrides placed in _bmad/custom/project/<skill>.toml without an inherited default
    if project_override_dir.is_dir():
        for proj_only in sorted(project_override_dir.glob("*.toml")):
            name = proj_only.name
            if name == "config.toml" or name.endswith(".user.toml") or name in managed_tomls:
                continue
            project_data = tomllib.loads(proj_only.read_text(encoding="utf-8-sig"))
            header = [
                "# Managed by Shared BMad Template (from _bmad/custom/project/" + name + ").",
                "# Edit project-specific overrides in _bmad/custom/project/" + name + " and re-run bmad-sync.",
            ]
            (custom_dst / name).write_text(render_toml(project_data, header_lines=header), encoding="utf-8")
            managed_tomls.append(name)

    for removed_toml in sorted(prev_tomls - set(managed_tomls)):
        stale_toml = custom_dst / removed_toml
        proj_override = project_override_dir / removed_toml
        if proj_override.is_file():
            shutil.copy2(proj_override, stale_toml)
        elif stale_toml.is_file() or stale_toml.is_symlink():
            stale_toml.unlink()

    # 5. Ensure configured output folder exists
    effective_output_dir.mkdir(parents=True, exist_ok=True)

    # 6. Apply shared rules (AGENTS.md, local Copilot instructions, or skipped)
    rules_src = template_root / "customization" / "agents-rules.md"
    rules_text = rules_src.read_text(encoding="utf-8") if rules_src.is_file() else ""
    prev_adopted_agents_block = (
        prev_state.get("adopted_agents_block")
        if isinstance(prev_state.get("adopted_agents_block"), str) and prev_state.get("adopted_agents_block")
        else None
    )
    adopted_block_out: list[str | None] = []
    try:
        rules_rel_path, exclude_rules_file = apply_shared_rules(
            target,
            rules_text,
            mode=mode,
            local_rules_target=local_rules_target,
            prev_mode=prev_mode,
            prev_local_rules_target=prev_local_rules_target,
            prev_local_rules_file=prev_local_rules if isinstance(prev_local_rules, str) else None,
            prev_adopted_agents_block=prev_adopted_agents_block,
            adopted_block_out=adopted_block_out,
        )
    except (RuntimeError, OSError) as exc:
        print(f"[bmad-template] ERROR: {exc}", file=sys.stderr)
        return 1
    adopted_agents_block = adopted_block_out[0] if adopted_block_out else None

    # 6b. Clean legacy npx skills-lock.json entries for template-managed skills
    lock_action, lock_stripped = cleanup_legacy_skills_lock(
        target,
        template_skills,
        prev_skills,
        mode=mode,
    )

    # 7. Update .git/info/exclude (always ignores .claude; in local mode hides installed paths)
    exclude_entries = [".claude"]
    if mode == "local":
        out_exclude = "_bmad-output/"
        try:
            rel_out = effective_output_dir.relative_to(target).as_posix().strip("/")
            if rel_out and rel_out != ".":
                out_exclude = f"{rel_out}/"
        except ValueError:
            pass
        exclude_entries.extend(
            [
                ".agents/",
                "_bmad/",
                out_exclude,
            ]
        )
        if exclude_rules_file and rules_rel_path:
            exclude_entries.append(rules_rel_path)

    if git_repo:
        update_git_exclude(target, exclude_entries)

    # 8. Save project state (no machine-specific paths so it is safe to commit in committed mode)
    new_state: dict[str, Any] = {
        "schema_version": 1,
        "mode": mode,
        "template_commit": get_template_commit(template_root),
        "managed_skills": sorted(template_skills.keys()),
        "managed_policies": sorted(managed_policies),
        "managed_custom_tomls": sorted(managed_tomls),
        "local_rules_target": local_rules_target if mode == "local" else None,
        "local_rules_file": rules_rel_path if mode == "local" else None,
        "auto_user_config_sha256": auto_user_config_sha256,
    }
    if adopted_agents_block is not None:
        new_state["adopted_agents_block"] = adopted_agents_block
    write_json_file(state_path, new_state)

    # 9. Record in per-dev registry and install/refresh bmad-sync.cmd
    register_project(registry_path, target, mode=mode)
    shim_path = None if no_shim else install_path_shim(template_root)

    # Summary
    rules_label = rules_rel_path if rules_rel_path is not None else "none (skipped)"
    print(f"[bmad-template] Done! Installed {len(template_skills)} skills, {len(managed_policies)} policies, {len(managed_tomls)} skill overrides.")
    if mode == "local":
        print(f"[bmad-template] Mode: {mode} | Local rules: {local_rules_target} ({rules_label})")
    else:
        print(f"[bmad-template] Mode: {mode} | Rules: {rules_label}")
    if migrated_overrides:
        print(
            "[bmad-template] Preserved existing project customizations under _bmad/custom/project/: "
            + ", ".join(migrated_overrides)
        )
    if lock_action == "deleted":
        print(f"[bmad-template] Removed obsolete skills-lock.json ({len(lock_stripped)} legacy template entries).")
    elif lock_action == "pruned":
        print(
            f"[bmad-template] Pruned {len(lock_stripped)} template-managed entries from skills-lock.json "
            "(kept non-template skills)."
        )
    elif lock_action == "skipped_tracked":
        print(
            f"[bmad-template] Note: skills-lock.json is git-tracked in local mode and was left untouched "
            f"({len(lock_stripped)} legacy template entries)."
        )
    if git_repo:
        if mode == "local":
            if local_rules_target == "agents" and tracked_agents:
                print(
                    "[bmad-template] Installed BMad paths (plus .claude) were added to .git/info/exclude; "
                    "tracked AGENTS.md was updated in place (not excluded)."
                )
            else:
                print("[bmad-template] All installed BMad paths (plus .claude) were added to .git/info/exclude.")
        else:
            print("[bmad-template] Added .claude to .git/info/exclude; BMad files are ready to commit.")
    else:
        print("[bmad-template] Note: target folder is not a git repository; skipped .git/info/exclude.")
    if shim_path:
        print(f"[bmad-template] Command installed: bmad-sync ({shim_path})")
    return 0


def cmd_bootstrap(template_root: Path, *, no_shim: bool) -> int:
    if no_shim:
        shim_path, path_ok = None, True
    else:
        shim_path, path_ok = _install_path_shim_with_status(template_root)
        if shim_path is None:
            return 1

    if shim_path is not None and not path_ok:
        print(
            f"[bmad-template] Partially bootstrapped: template cache ready at {template_root} "
            f"(commit {get_template_commit(template_root)}) and command written to {shim_path}, "
            "but persistent User PATH could not be updated automatically.",
            file=sys.stderr,
        )
        print(
            f"[bmad-template] Add '{shim_path.parent}' to your User PATH manually (then open a new terminal), "
            f"or invoke '{shim_path}' directly.",
            file=sys.stderr,
        )
        return 1

    print(
        f"[bmad-template] Bootstrap complete! Template cache ready at: {template_root} "
        f"(commit {get_template_commit(template_root)})"
    )
    if shim_path is not None:
        print(f"[bmad-template] Command installed: bmad-sync ({shim_path})")
        print("[bmad-template] Next steps:")
        print("  1. Open a new terminal so your updated PATH takes effect.")
        print("  2. cd into your project folder (e.g. cd C:\\Source\\MyProject).")
        print("  3. Run: bmad-sync")
    else:
        print("[bmad-template] Skipped installing bmad-sync onto PATH (--no-shim).")
        print("[bmad-template] Next steps:")
        print("  1. cd into your project folder (e.g. cd C:\\Source\\MyProject).")
        print("  2. Run bmad-sync.cmd with a target directory or 'install' (e.g. bmad-sync.cmd install).")
    return 0


def cmd_update_all(
    template_root: Path,
    *,
    no_shim: bool,
    registry_path: Path,
) -> int:
    if not no_shim:
        install_path_shim(template_root)

    registry = load_json_file(registry_path)
    projects = registry.get("projects")
    if not isinstance(projects, dict) or not projects:
        print(f"[bmad-template] No registered projects found in {registry_path}.")
        return 0

    failures = 0
    for raw_path, info in list(projects.items()):
        proj_path = Path(raw_path)
        if not proj_path.is_dir():
            print(f"[bmad-template] Skipping missing project directory: {proj_path}")
            continue
        saved_mode = info.get("mode") if isinstance(info, dict) else None
        try:
            rc = cmd_install(
                template_root,
                proj_path,
                mode_arg=saved_mode if saved_mode in ("committed", "local") else None,
                local_rules_arg=None,
                project_name_arg=None,
                non_interactive=True,
                no_shim=True,
                registry_path=registry_path,
            )
        except Exception as exc:
            print(f"[bmad-template] ERROR updating '{proj_path}': {exc}", file=sys.stderr)
            rc = 1
        if rc != 0:
            failures += 1
    return 1 if failures else 0


def cmd_uninstall(
    target: Path,
    *,
    registry_path: Path,
    template_root: Path | None = None,
    no_shim: bool = False,
) -> int:
    if not no_shim and template_root is not None:
        install_path_shim(template_root)

    target = target.resolve()
    state_path = target / STATE_REL_PATH
    state = load_json_file(state_path)
    if not state:
        print(f"[bmad-template] No Shared BMad Template installation state found in {target}.", file=sys.stderr)
        return 1

    print(f"[bmad-template] Removing template-managed files from '{target}' (keeping _bmad-output and project overrides)...")

    # Remove managed skills
    skills_dir = target / ".agents" / "skills"
    for skill_name in state.get("managed_skills", []):
        _remove_path(skills_dir / skill_name)
    _prune_empty_dir(skills_dir)
    _prune_empty_dir(target / ".agents")

    # Remove managed policies
    policies_dir = target / POLICIES_REL_DIR
    for policy_name in state.get("managed_policies", []):
        policy_file = policies_dir / policy_name
        if policy_file.is_file() or policy_file.is_symlink():
            policy_file.unlink()
    _prune_empty_dir(policies_dir)

    # Remove or restore managed custom tomls
    custom_dir = target / "_bmad" / "custom"
    project_dir = target / PROJECT_OVERRIDES_REL_DIR
    for toml_name in state.get("managed_custom_tomls", []):
        dst = custom_dir / toml_name
        proj = project_dir / toml_name
        if proj.is_file():
            shutil.copy2(proj, dst)
        elif dst.is_file() or dst.is_symlink():
            dst.unlink()

    # Remove setup.py-generated runtime artifacts under _bmad/ (keeping custom/config.toml, *.user.toml, project/)
    bmad_dir = target / "_bmad"
    if bmad_dir.is_dir():
        for runtime_child in ("scripts", "render"):
            _remove_path(bmad_dir / runtime_child)
        bmad_cfg = bmad_dir / "config.toml"
        if bmad_cfg.is_file() or bmad_cfg.is_symlink():
            bmad_cfg.unlink()
        auto_user_sha = state.get("auto_user_config_sha256")
        user_cfg = custom_dir / "config.user.toml"
        if isinstance(auto_user_sha, str) and user_cfg.is_file() and _file_sha256(user_cfg) == auto_user_sha:
            user_cfg.unlink()
        remaining_user_tomls = list(custom_dir.glob("*.user.toml")) if custom_dir.is_dir() else []
        custom_gitignore = custom_dir / ".gitignore"
        if not remaining_user_tomls and (custom_gitignore.is_file() or custom_gitignore.is_symlink()):
            custom_gitignore.unlink()
        for child in list(bmad_dir.iterdir()):
            if child.name == "custom" or child == state_path:
                continue
            if child.is_dir() and not child.is_symlink() and (child / "scripts").is_dir():
                _remove_path(child)

    # Remove managed rules block / local instructions file (scoped to what this install actually managed)
    prev_mode = state.get("mode") if isinstance(state.get("mode"), str) else None
    prev_local_rules_target = infer_prev_local_rules_target(state)
    if (
        prev_local_rules_target == "copilot"
        or state.get("local_rules_file") == LOCAL_INSTRUCTIONS_REL_PATH.as_posix()
    ):
        _cleanup_local_instructions(target)

    if prev_mode == "committed" or prev_local_rules_target == "agents":
        adopted_agents_block = (
            state.get("adopted_agents_block")
            if isinstance(state.get("adopted_agents_block"), str) and state.get("adopted_agents_block")
            else None
        )
        _cleanup_agents_managed_block(target, restore_block=adopted_agents_block)

    # Clean .git/info/exclude managed block
    if is_git_repo(target):
        update_git_exclude(target, [])

    state_path.unlink(missing_ok=True)
    _prune_empty_dir(custom_dir)
    _prune_empty_dir(bmad_dir)
    unregister_project(registry_path, target)
    print("[bmad-template] Uninstall complete. _bmad-output/, _bmad/custom/config.toml, and *.user.toml were untouched.")
    return 0


def _evaluate_setup_status(report: dict[str, Any]) -> list[str]:
    issues: list[str] = []
    if report.get("bmad_exists") is False:
        issues.append("_bmad directory missing")
    if report.get("shared_scripts") not in (None, "current"):
        issues.append(f"shared_scripts={report.get('shared_scripts')}")
    for prob in report.get("problems") or []:
        msg = prob.get("message") if isinstance(prob, dict) else str(prob)
        issues.append(f"problem: {msg}")
    for unmet in report.get("unmet_requirements") or []:
        if isinstance(unmet, dict):
            issues.append(f"unmet requirement: {unmet.get('skill')} requires {unmet.get('requires')}")
        else:
            issues.append(f"unmet requirement: {unmet}")
    for q in report.get("pending_questions") or []:
        if isinstance(q, dict):
            issues.append(f"pending question: {q.get('module')}.{q.get('key')}")
        else:
            issues.append(f"pending question: {q}")
    for rec in report.get("missing_module_records") or []:
        issues.append(f"missing module record: {rec}")
    for mod in report.get("modules") or []:
        if isinstance(mod, dict) and mod.get("scripts") not in (None, "current"):
            issues.append(f"module {mod.get('module')} scripts={mod.get('scripts')}")
    return issues


def cmd_doctor(
    template_root: Path,
    target: Path | None,
    registry_path: Path,
    *,
    no_shim: bool = False,
) -> int:
    if not no_shim:
        install_path_shim(template_root)

    ok = True
    print("=== Shared BMad Template Doctor ===")
    print(f"Python        : {sys.version.split()[0]} ({sys.executable})")

    for tool in ("uv", "git"):
        found = shutil.which(tool)
        if found:
            try:
                ver = subprocess.run(
                    [found, "--version"],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    check=False,
                )
            except OSError as exc:
                print(f"{tool:<13} : ERROR ({exc}) ({found})")
                ok = False
                continue
            if ver.returncode == 0:
                print(f"{tool:<13} : OK - {(ver.stdout or '').strip()} ({found})")
            else:
                detail = (ver.stderr or ver.stdout or f"exit {ver.returncode}").strip()
                print(f"{tool:<13} : ERROR - {detail} ({found})")
                ok = False
        else:
            print(f"{tool:<13} : MISSING on PATH")
            ok = False

    shim = default_bin_dir() / "bmad-sync.cmd"
    orig_path = os.environ.get("BMAD_ORIG_PATH")
    which_shim = shutil.which("bmad-sync", path=orig_path if orig_path is not None else None)
    if which_shim:
        print(f"bmad-sync     : OK - {which_shim} (on PATH)")
    elif shim.is_file():
        print(f"bmad-sync     : INSTALLED at {shim} (not on current PATH; open a new terminal or add {shim.parent} to PATH)")
    else:
        print("bmad-sync     : not installed yet")
    print(f"Template repo : {template_root} (commit {get_template_commit(template_root)})")
    print(f"Registry      : {registry_path}")

    if target is not None:
        target = target.resolve()
        print(f"\n--- Target project: {target} ---")
        state = load_json_file(target / STATE_REL_PATH)
        if not state:
            print("Install state : NOT installed via Shared BMad Template")
        else:
            rules_info = ""
            if state.get("mode") == "local":
                local_target = infer_prev_local_rules_target(state)
                if local_target:
                    rules_info = f", local_rules={local_target}"
            print(
                f"Install state : mode={state.get('mode')}{rules_info}, "
                f"skills={len(state.get('managed_skills', []))}, "
                f"overrides={len(state.get('managed_custom_tomls', []))}, "
                f"template_commit={state.get('template_commit')}"
            )
        setup_script = target / ".agents" / "skills" / "bmad" / "scripts" / "setup.py"
        if setup_script.is_file():
            proc = subprocess.run(
                [
                    sys.executable,
                    str(setup_script),
                    "--project-root",
                    str(target),
                    "--skill",
                    str(target / ".agents" / "skills" / "bmad"),
                    "--root",
                    str(target / ".agents" / "skills"),
                    "--status",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            if proc.returncode != 0:
                print(f"BMad status   : ERROR (exit {proc.returncode})")
                if proc.stderr or proc.stdout:
                    print((proc.stderr or proc.stdout).strip())
                ok = False
            else:
                try:
                    report = json.loads(proc.stdout)
                except json.JSONDecodeError:
                    print("BMad status   : ERROR (invalid JSON from setup.py --status)")
                    ok = False
                else:
                    issues = _evaluate_setup_status(report) if isinstance(report, dict) else ["unexpected status payload"]
                    if not issues:
                        print("BMad status   : OK")
                    else:
                        print(f"BMad status   : ERROR ({'; '.join(issues)})")
                        ok = False
        else:
            print("BMad status   : bmad skill not installed in target")
            ok = False
    else:
        print("\nNote          : No BMad installation in current directory; ran global toolchain check.")

    return 0 if ok else 1


# --------------------------------------------------------------------------------------
# CLI parsing
# --------------------------------------------------------------------------------------


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="bmad-sync",
        description="Install or update Shared BMad Template (BMad v7 + custom skills + shared policies).",
    )
    parser.add_argument("--template-root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--caller-cwd", type=Path, default=Path.cwd())
    parser.add_argument("--invoked-script", type=Path, default=None, help=argparse.SUPPRESS)
    parser.add_argument("--registry", type=Path, default=None)
    parser.add_argument("--mode", choices=("committed", "local"), default=None)
    parser.add_argument(
        "--local-rules",
        choices=LOCAL_RULES_TARGETS,
        default=None,
        help="Shared rules target in local mode: agents (AGENTS.md), copilot (.github/instructions/bmad-template.instructions.md), or none (skip).",
    )
    parser.add_argument("--project-name", default=None)
    parser.add_argument("--non-interactive", action="store_true")
    parser.add_argument("--no-shim", action="store_true")
    parser.add_argument("--offline", action="store_true", help="Accepted for bootstrapper pass-through.")
    parser.add_argument("positionals", nargs="*", help="[bootstrap|install|update-all|doctor|uninstall] [target-dir]")
    return parser.parse_args(argv)


def _rescue_prechange_wrapper_shim(raw_argv: list[str]) -> None:
    """Upgrade an in-flight pre-change wrapper shim before CLI parsing so --help, exit-2, and --no-shim paths rescue it."""
    if not os.environ.get("BMAD_RUN_CMD", "").strip():
        return
    no_shim = any(arg.lower() == "--no-shim" for arg in raw_argv)
    if no_shim:
        shim_path = default_bin_dir() / "bmad-sync.cmd"
        try:
            existing_bytes = shim_path.read_bytes() if shim_path.is_file() else b""
        except OSError:
            return
        if b"bmad-setup.cmd" not in existing_bytes or b'call "%BMAD_RUN_CMD%" %*' not in existing_bytes:
            return
    tpl_root = Path(__file__).resolve().parents[1]
    for idx, arg in enumerate(raw_argv):
        if arg == "--template-root" and idx + 1 < len(raw_argv):
            tpl_root = Path(raw_argv[idx + 1]).resolve()
            break
        if arg.startswith("--template-root="):
            tpl_root = Path(arg.split("=", 1)[1]).resolve()
            break
    upgraded_path, _ = _install_path_shim_with_status(tpl_root, update_user_path=not no_shim)
    if no_shim and upgraded_path is not None:
        print(
            f"[bmad-template] Note: upgraded retired bmad-setup.cmd wrapper at '{upgraded_path}' in place "
            "(without modifying User PATH under --no-shim) so future bmad-sync runs continue working.",
            file=sys.stderr,
        )


def _collect_project_flags(args: argparse.Namespace) -> list[str]:
    flags: list[str] = []
    if args.mode is not None:
        flags.append(f"--mode {args.mode}")
    if args.local_rules is not None:
        flags.append(f"--local-rules {args.local_rules}")
    if args.project_name is not None:
        flags.append("--project-name")
    if args.non_interactive:
        flags.append("--non-interactive")
    return flags


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    try:
        default_bin_dir()
    except ValueError as exc:
        print(f"[bmad-template] ERROR: {exc}", file=sys.stderr)
        return 2
    _rescue_prechange_wrapper_shim(raw_argv)
    args = parse_args(raw_argv)
    template_root = args.template_root.resolve()
    caller_cwd = args.caller_cwd.resolve()
    registry_path = args.registry.resolve() if args.registry else default_registry_path()
    installed_invocation = is_installed_invocation(args.invoked_script)

    positionals = list(args.positionals)
    if positionals and positionals[0].lower() in SUBCOMMANDS:
        command = positionals.pop(0).lower()
    elif installed_invocation:
        command = "install"
    elif positionals:
        command = "install"
    else:
        used_project_flags = _collect_project_flags(args)
        if used_project_flags:
            print(
                f"[bmad-template] ERROR: Project option(s) ({', '.join(used_project_flags)}) cannot be used "
                "on a downloaded bootstrap-only run without a target directory or 'install' subcommand.\n"
                "[bmad-template] Run 'bmad-sync' from PATH inside your project folder, or pass a target "
                "directory / 'install' (e.g. 'bmad-sync.cmd install' or 'bmad-sync.cmd C:\\Path\\To\\Project').",
                file=sys.stderr,
            )
            return 2
        command = "bootstrap"

    if command == "bootstrap":
        if positionals:
            print(
                f"[bmad-template] ERROR: 'bootstrap' does not accept a target directory ({' '.join(positionals)}). "
                "Run 'bmad-sync' inside your project folder or pass 'install <target-dir>'.",
                file=sys.stderr,
            )
            return 2
        bad_flags = _collect_project_flags(args)
        if bad_flags:
            print(
                f"[bmad-template] ERROR: 'bootstrap' does not accept project option(s) ({', '.join(bad_flags)}). "
                "Run 'bmad-sync' inside your project folder or pass 'install' with a target directory.",
                file=sys.stderr,
            )
            return 2
        return cmd_bootstrap(template_root, no_shim=args.no_shim)

    if command == "update-all" and positionals:
        print(
            f"[bmad-template] ERROR: 'update-all' does not accept a target directory ({' '.join(positionals)}).",
            file=sys.stderr,
        )
        return 2

    if len(positionals) > 1:
        print(f"[bmad-template] ERROR: Unexpected extra arguments: {' '.join(positionals[1:])}", file=sys.stderr)
        return 2

    def resolve_target(raw: str | None) -> Path:
        if not raw:
            return caller_cwd
        p = Path(raw)
        return p.resolve() if p.is_absolute() else (caller_cwd / p).resolve()

    if command != "install" and args.local_rules is not None:
        print(
            f"[bmad-template] Warning: --local-rules {args.local_rules} is ignored for '{command}'.",
            file=sys.stderr,
        )

    if command == "update-all":
        return cmd_update_all(template_root, no_shim=args.no_shim, registry_path=registry_path)

    if command == "doctor":
        if positionals:
            target: Path | None = resolve_target(positionals[0])
        elif (caller_cwd / "_bmad").exists() or (caller_cwd / ".agents" / "skills" / "bmad").exists():
            target = caller_cwd
        else:
            target = None
        return cmd_doctor(template_root, target, registry_path=registry_path, no_shim=args.no_shim)

    if command == "uninstall":
        target = resolve_target(positionals[0]) if positionals else caller_cwd
        return cmd_uninstall(target, registry_path=registry_path, template_root=template_root, no_shim=args.no_shim)

    target = resolve_target(positionals[0]) if positionals else caller_cwd
    return cmd_install(
        template_root,
        target,
        mode_arg=args.mode,
        local_rules_arg=args.local_rules,
        project_name_arg=args.project_name,
        non_interactive=args.non_interactive,
        no_shim=args.no_shim,
        registry_path=registry_path,
    )


if __name__ == "__main__":
    if sys.platform == "win32":
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    raise SystemExit(main())
