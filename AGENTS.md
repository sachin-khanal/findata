# Working on findata

Instructions for every agent and developer working in this repo. What findata is: `README.md`.
Setup, configuration and commands: `docs/DEV_SETUP.txt`. Why the design is what it is:
`docs/adr/`; read the relevant ADR before changing something it decides.

## Workspace

- **Virtualenv outside the repo.** Set `UV_PROJECT_ENVIRONMENT="$HOME/.venvs/findata"`, and a
  separate `~/.venvs/findata-<topic>` per worktree. The repo sits in a synced Desktop folder
  that hides dot-folders, which breaks an in-repo `.venv` (DEV_SETUP section 7b).
- **The repo holds findata only.** Install tools and scaffold experiments (another framework's
  starter project, a scratch app) in their own directories outside it. When a tool insists on
  writing state into the repo, add its path to the "Dev tooling" block of `.gitignore` in the
  same change.
- **Test data stays separate.** `~/.findata` is the default data directory and can hold real
  bank data. Experiment with `FINDATA_DATA_DIR=~/.findata-sandbox` and Plaid Sandbox keys.

## Git

- Branch from `main` for every change (`feature/`, `fix/`, `docs/`, `refactor/`, `plan/`,
  `design/`) and merge back with `git merge --no-ff`, message
  `Merge <branch>: <what it brings>`. Larger work gets a worktree at
  `~/.worktrees/findata-<topic>`.
- Agents commit when the user asks. Pre-commit runs ruff and secret checks; fix what it reports.
- Done means `uv run ruff check`, `uv run ruff format --check` and `uv run pytest -q` all pass.

## changelog.txt

One line per commit, oldest first: `<sha>  <date>  [<branch>]  <what changed and why>`. A
merge is listed under the branch it was merged into. Claude Code gets a reminder from
`.claude/hooks/changelog-reminder.sh`; other agents add the line themselves after each commit.
Leave the changelog edit uncommitted so it rides along with the next commit, and keep the two
footer lines (`Uncommitted changes`, `Branch notes`) true.

## Running things

- Run servers, the daemon, `sandbox-link` and test suites in a tmux session the user can watch:
  `tmux new-session -d -s findata-<name> -c <repo>`, then open it with
  `osascript -e 'tell application "Terminal" to do script "tmux attach -t findata-<name>"'`.
  Quick read-only commands can run directly.
- Read output from your `findata-*` tmux panes yourself (`tmux capture-pane -p`) alongside the
  daemon and audit logs instead of asking the user to paste terminal output. Ask the user only
  for what requires a person off-screen (such as touching or cancelling the macOS Touch ID prompt).
- **Clean up when the task ends:** stop every process you started and `tmux kill-session` each
  `findata-*` session you created.

## Multi-task builds

Design specs live in `docs/superpowers/specs/` and implementation plans in
`docs/superpowers/plans/`. A plan is built task by task: tick its checkboxes as tasks finish.
Working notes (briefs, reports, rulings, review diffs) live in
`.superpowers/sdd/<plan>/progress.md` inside the worktree, which is git-ignored; archive that
folder to `~/.findata-notes/<plan>/` before removing a worktree (`git worktree remove`) so the
record is not lost. Record the outcome of every agent you dispatch there; a dispatch with no
recorded outcome is unfinished work.

## Human-in-the-loop & ownership

- **Design before code:** For multi-file, architectural, security, or schema changes, propose
  options, trade-offs, and anti-goals first and wait for human approval before editing.
- **Small reviewable slices:** Work one cohesive slice (~100–250 lines or one plan task) at a
  time and pause for review before continuing.
- **Mandatory Review Brief before commit/merge:** Before asking to commit or merge, provide:
  (1) mental model / data flow in 3–5 bullets, (2) trade-offs and assumptions, (3) exact files
  and line ranges to inspect first, and (4) 2 comprehension/failure-mode questions.
- **Stop & ask on ambiguity:** Never silently decide security boundaries, schema changes,
  dependencies, or public CLI/API contracts.
- **Repo policy:** `.hitl-policy.json` is enforced across agents by `~/agent/bin/hitl-gate.py`
  (blocking direct commits to `main` and access to real `~/.findata`, and requiring explicit
  confirmation on sensitive security/auth/migration/config paths and git/dependency mutations).
