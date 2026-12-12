## Shared BMad & Engineering Standards

- **BMad updates:** Never run `npx skills` to install or update BMad skills. BMad skills, custom skills, and shared policies are managed via the shared BMad template — re-run `bmad-sync` to update this project.
- **Managed blocks:** Never hand-edit `AGENTS.md` inside `<!-- bmad-template:start -->` / `<!-- bmad-template:end -->` or `<!-- bmad:context -->` markers. Put project-specific rules outside these markers (or update `bmad-project-context` for the BMad context block).
- **Project skill overrides:** Put project-specific overrides for inherited BMad skills in `_bmad/custom/project/<skill>.toml` so `bmad-sync` merges them cleanly with inherited defaults instead of overwriting them.
- **Git safety & commit hygiene:**
  - Never run destructive git commands (`git clean`, `git reset --hard`, `git checkout .`) or force-push; use `git stash` instead.
  - Never commit or push code, test, build, or CI changes directly to protected branches (`main`, `master`, `develop`). Strictly non-code updates (`docs/`, `README.md`, `AGENTS.md`, synced `.agents/` or `_bmad/`) may be committed and pushed directly on `main` (fall back to a feature branch if remote branch protection blocks it).
  - Pushing feature branches is allowed. Always ask the user before opening a pull request to merge into a protected branch — and permission to open a PR is not permission to merge it.
  - Commit messages and pull request titles/descriptions must carry no AI attribution (no `Co-Authored-By` trailer for a model or agent, no model or harness name, no "Generated with ..." line).
- **Secrets:** Never commit a secret (PAT, password, token, client secret, or connection string with credentials).
- **Windows long paths (Git setting only):** When creating git worktrees on Windows, pass `git -c core.longpaths=true worktree add <path> <rev>` and set `git config core.longpaths true` inside the worktree (this configures Git per-repo and does not require enabling Windows OS registry long paths).
