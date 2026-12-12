# Shared BMad Template

Shared / inherited BMad v7 distribution, custom skills, shared policies, and zero-admin Windows bootstrapper.

## Quick Start (for developers)

All you need is `bmad-sync.cmd` — no Node.js, no Python, no Git pre-install, and **no admin rights** required.

1. Bootstrap once from anywhere (downloads `bmad-sync.cmd` to `%TEMP%` so nothing extra is left in your folder and avoids browser SmartScreen prompts):

   **Command Prompt (`cmd`):**

   ```cmd
   curl.exe -fsSLo "%TEMP%\bmad-sync.cmd" https://github.com/ValtorX/bmad-template/releases/latest/download/bmad-sync.cmd && "%TEMP%\bmad-sync.cmd"
   ```

   **PowerShell:**

   ```powershell
   curl.exe -fsSLo "$env:TEMP\bmad-sync.cmd" https://github.com/ValtorX/bmad-template/releases/latest/download/bmad-sync.cmd; if ($LASTEXITCODE -eq 0) { & "$env:TEMP\bmad-sync.cmd" }
   ```

   Or download [`bmad-sync.cmd`](https://github.com/ValtorX/bmad-template/releases/latest/download/bmad-sync.cmd) from the [latest release](https://github.com/ValtorX/bmad-template/releases/latest) (or inspect [`bootstrap/bmad-sync.cmd`](bootstrap/bmad-sync.cmd)) and run it.

2. On a downloaded first run with no arguments, `bmad-sync.cmd` leaves your current directory untouched and automatically:
   - Installs pinned `uv` to `%USERPROFILE%\.local\bin` (added to your user `PATH`).
   - Installs PortableGit to `%USERPROFILE%\.local\PortableGit` (added to your user `PATH`; automatically migrates any older `%LOCALAPPDATA%\BmadTemplate\git` install and updates your user `PATH`) if `git` is not already installed.
   - Clones this shared template repository into `%LOCALAPPDATA%\BmadTemplate\repo`.
   - Provisions Python 3.12 via `uv` and installs a self-updating `bmad-sync.cmd` into `%USERPROFILE%\.local\bin` on your user `PATH`.

   *(You can also install directly into a target project during the downloaded run by passing a target folder or `install`, e.g. `bmad-sync.cmd C:\Source\MyProject --mode local`.)*

3. Open a new terminal, `cd` into your project folder, and run `bmad-sync` to install all pinned BMad v7 + shared custom skills into `.agents/skills/`, run BMad's `setup.py`, apply inherited policies/customizations, and choose the git tracking mode for that project (remembered on future updates):
   - **`committed` (default)** — for projects you own. `.agents/skills/`, `_bmad/`, `_bmad-output/`, and the managed rules block in `AGENTS.md` are ready to commit. `.claude` is locally ignored in `.git/info/exclude` so Claude Code users can optionally create a `.claude` → `.agents` junction without duplicating skill files in Git.
   - **`local`** — for projects you don't own or want to keep out of git. Installed BMad directories (`.agents/`, `_bmad/`, `_bmad-output/`, and `.claude`) are excluded via `.git/info/exclude`. If `AGENTS.md` is absent or untracked, it is written and excluded so `git status` stays clean. If the repo already tracks `AGENTS.md`, interactive installs ask whether to inject the managed shared-rules block into `AGENTS.md` (`[Y/n]`, default — works across AI agents, leaving `AGENTS.md` modified in `git status`), or else write an excluded `.github/instructions/bmad-template.instructions.md` for GitHub Copilot (`[y/N]`), or skip shared rules altogether. Non-interactive/non-TTY fresh installs default to `agents`; pass `--local-rules agents|copilot|none` to choose or switch targets explicitly (remembered on future syncs).

### Using `bmad-sync` on projects

Once `bmad-sync` is on your `PATH` (in a new terminal), it automatically refreshes the template cache and self-updates when newer template releases land:

- `bmad-sync` — install or update the current project.
- `bmad-sync C:\Source\MyProject` — install or update a specific project.
- `bmad-sync bootstrap` — refresh toolchain, cache, and `bmad-sync` without modifying the current directory.
- `bmad-sync update-all` — update every project you've installed into.
- `bmad-sync doctor` — verify `uv`, `git`, Python, cache, and project BMad status.
- `bmad-sync uninstall` — remove template-managed files (keeps `_bmad-output/`).

You can also pass `--mode committed` or `--mode local` explicitly, `--local-rules agents|copilot|none` (in `local` mode; defaults to `agents` when non-interactive), `--non-interactive` for scripts, or `--offline` to skip `git pull` on the cache.

## Project-specific customizations

- **Skill overrides:** Never edit `_bmad/custom/<skill>.toml` directly for inherited skills (re-running `bmad-sync` regenerates them). Instead, place project-specific overrides in `_bmad/custom/project/<skill>.toml` and re-run `bmad-sync` — it merges inherited defaults + project overrides using BMad v7's structural merge rules.
- **Personal overrides:** `_bmad/custom/*.user.toml` and `_bmad/custom/config.toml` (`active_initiative`) are never touched by the installer.
- **`AGENTS.md`:** Only content between `<!-- bmad-template:start -->` and `<!-- bmad-template:end -->` is managed. Project rules outside those markers (and inside `<!-- bmad:context -->`) are preserved.
- **Optional Claude Code junction:** No `.claude` folder is created, and `.claude` is locally ignored in `.git/info/exclude`. This lets Claude Code users optionally create a directory junction (`mklink /J .claude .agents`) pointing at `.agents` so Claude Code discovers all installed skills without maintaining duplicate skill files or dirtying Git.

## Included custom skills

- **`bmad-goal`** — drives planned BMad work items (epics, stories, ranges, standalone specs/bugs) to verified local commits.
- **`azure-devops-sync`** — discovers and syncs BMad work items with Human Touch Hours estimates to Azure DevOps, auto-detecting `--org-url` and `--project` from `git remote get-url origin`.

## Repository layout

```text
bmad-template/
├── bootstrap/
│   └── bmad-sync.cmd           # Single-file Windows bootstrapper & CLI
├── installer/
│   ├── install.py              # Zero-dependency Python 3.12 installer/updater/doctor
│   ├── maintain.py             # Maintainer check & upstream refresh CLI
│   └── tests/                  # Automated unit & integration tests
├── upstream/
│   ├── LICENSE                 # Verbatim upstream BMad Method MIT & trademark license
│   ├── skills/                 # Pinned upstream BMad v7 skills snapshot (canonical source)
│   └── skills-lock.json        # Upstream skill lockfile
├── custom-skills/
│   ├── bmad-goal/              # Shared custom skill (canonical source)
│   └── azure-devops-sync/      # Shared custom skill (bundled scripts/sync_stories_to_ado.py)
├── customization/
│   ├── custom/                 # Inherited <skill>.toml overrides (canonical source)
│   ├── policies/               # Shared policy markdown files referenced via file:
│   └── agents-rules.md         # Managed block injected into AGENTS.md / local instructions
├── AGENTS.md                   # Repo maintainer instructions
├── LICENSE                     # MIT License for Shared BMad Template
└── manifest.toml               # Pinned tool versions, defaults, and upstream module sources
```

## Maintainer guide

This repository dogfoods its own BMad setup in **`local` mode** with `--local-rules agents` (so `.agents/`, `_bmad/`, and `_bmad-output/` stay excluded from the public template repo while `AGENTS.md` carries the synced managed shared-rules block). Always edit the canonical sources (`upstream/skills/`, `custom-skills/`, `customization/`), then re-sync your local dogfooded runtime and run the verification suite before committing:

```powershell
# Re-sync local dogfooded .agents/, _bmad/, and AGENTS.md managed block after payload changes
uv run --no-project --python 3.12 installer\install.py --template-root . --mode local --local-rules agents --non-interactive --no-shim .

# Validate manifest, bootstrap pins, TOML files, skills, and policy refs
uv run --no-project --python 3.12 installer/maintain.py check

# Run installer & custom skill test suites
uv run --no-project --python 3.12 -m unittest discover -s installer/tests -v
uv run --no-project --python 3.12 --with pyyaml -m unittest discover -s custom-skills/bmad-goal/scripts/tests -v
uv run --no-project --python 3.12 -m unittest discover -s custom-skills/azure-devops-sync/scripts/tests -v

# Refresh pinned upstream BMad skills (requires Node/npx on maintainer machine only)
uv run --no-project --python 3.12 installer/maintain.py update-upstream

# Publish a new bmad-sync.cmd GitHub Release (runs checks & attaches CRLF bmad-sync.cmd + SHA-256)
git tag v1.0.0 && git push origin v1.0.0
```

## Forking & hosting elsewhere

To fork or mirror this template for another organization or Git host (GitHub, Azure DevOps, GitLab, etc.), only the upstream URL needs to change:
- Update `default_url` in `manifest.toml` and `BMAD_REPO_URL` in `bootstrap/bmad-sync.cmd`.
- Override at runtime without editing files using `set BMAD_REPO_URL=<git-url>`.
- If hosting on Azure DevOps for a broad organization, place the template in a dedicated shared project where readers have Basic licenses and Read permission (avoid Deny rules on `Project Collection Valid Users`).

## License

- Template-authored files in this repository are licensed under the **MIT License** — see [`LICENSE`](LICENSE).
- Vendored upstream BMad Method skills under `upstream/skills/` (from [`bmad-code-org/BMAD-METHOD`](https://github.com/bmad-code-org/BMAD-METHOD)) remain under the **MIT License** by **BMad Code, LLC** — see [`upstream/LICENSE`](upstream/LICENSE) for the verbatim license and trademark notice.
- This repository is an independent distribution and is not affiliated with or endorsed by BMad Code, LLC.
