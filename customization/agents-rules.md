## Shared BMad & Engineering Standards

- **BMad updates:** Never run `npx skills` to install or update BMad skills. BMad skills, custom skills, and shared policies are managed via the shared BMad template — re-run `bmad-sync` (or `bmad-setup.cmd`) to update this project.
- **Managed blocks:** Never hand-edit `AGENTS.md` inside `<!-- bmad-template:start -->` / `<!-- bmad-template:end -->` or `<!-- bmad:context -->` markers. Put project-specific rules outside these markers (or update `bmad-project-context` for the BMad context block).
- **Project skill overrides:** Put project-specific overrides for inherited BMad skills in `_bmad/custom/project/<skill>.toml` so `bmad-sync` merges them cleanly with inherited defaults instead of overwriting them.
- **Git safety & commit hygiene:**
  - Never run destructive git commands (`git clean`, `git reset --hard`, `git checkout .`) that destroy uncommitted work; use `git stash` instead.
  - Never run `git push` without explicit user approval in the current request.
  - Commit messages and pull request titles/descriptions must carry no AI attribution (no `Co-Authored-By` trailer for a model or agent, no model or harness name, no "Generated with ..." line).
- **Secrets:** Never commit a secret (PAT, password, token, client secret, or connection string with credentials).
- **Windows long paths (Git setting only):** When creating git worktrees on Windows, pass `git -c core.longpaths=true worktree add <path> <rev>` and set `git config core.longpaths true` inside the worktree (this configures Git per-repo and does not require enabling Windows OS registry long paths).
