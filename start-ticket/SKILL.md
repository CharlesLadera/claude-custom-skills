---
name: start-ticket
description: Use when starting work on a ticket — provisions an isolated git worktree on a fresh branch, scaffolds a ticket task file, and (if a tracker is configured) moves the ticket to In Progress. Works in any repo; resolves project conventions from config or by detecting/asking.
---

# Start Ticket — Provision Worktree

## Overview
Provisions an isolated worktree for a ticket so you can work multiple tickets in parallel without branch-switch churn. Project-agnostic: it resolves a small set of conventions (worktree location, base branch, optional integration branch, tracker, task-file dir, dev command) from an optional config file, or by detecting/asking. The ticket reference (e.g. `PROJ-123`, a GitHub issue number, or a freeform name) is provided by the user.

Run this from the **main checkout** (the repo root), not inside an existing worktree — syncing branches requires them to be checked out, and a branch can only live in one working tree.

## Steps

### 0. Resolve project conventions
Find the config — the **main checkout's** copy first, because a worktree branched from the base may not carry `docs/custom-agents/` at all (see **Context home** below):
```bash
HUB=$(git worktree list --porcelain | sed -n 's/^worktree //p' | head -1)   # main checkout is always first
CFG="$HUB/docs/custom-agents/ticket-workflow.config.json"
[ -f "$CFG" ] || CFG="$(git rev-parse --show-toplevel)/docs/custom-agents/ticket-workflow.config.json"
```
Read `$CFG` if it exists. Expected keys (all optional):
```json
{
  "worktreeDir": ".worktrees",
  "baseBranch": "main",
  "branchFrom": null,
  "integrationBranch": null,
  "contextBranch": null,
  "contextRemote": "origin",
  "tracker": "linear",
  "branchPrefix": "",
  "taskFilesDir": "docs/custom-agents/tasks",
  "project": "web",
  "devCommand": "pnpm dev",
  "setupCommand": null
}
```
For any key not in the config, detect or ask:
- **worktreeDir** — use an existing `.worktrees/` or `.claude/worktrees/`; else default `.worktrees/`. Ensure it's gitignored (`git check-ignore -q <worktreeDir>/.probe`: a path inside it, never `<worktreeDir>/` with a trailing slash, for the CRLF reason under **Context home**); if not, add + commit the ignore entry.
- **baseBranch** — the PR target. Detect: prefer `origin/staging`, else `origin/develop`, else the repo default (`git symbolic-ref refs/remotes/origin/HEAD`). Confirm if ambiguous.
- **branchFrom** — OPTIONAL. The branch new ticket branches are cut from, when that differs from the PR target. Example: PRs go to `qa`, but `qa` holds unreleased work, so branches are cut from `master` to keep that work out of the PR. Unset ⇒ `baseBranch`. When it differs from `baseBranch`, **never merge `baseBranch` into the ticket branch**, not even to fix PR conflicts; ask the user how the team resolves those.
- **integrationBranch** — OPTIONAL personal test-bed branch that all in-flight work is merged into for combined testing. If unset, skip every integration-branch step. It is disposable: **rebuild-integration** resets it to the base branch and re-merges the open ticket branches, so nothing may live only there. Never cut a ticket branch from it and never commit to it directly. With `contextBranch` set it must be a different branch, since the context branch is never rebuilt, and it lives in its own worktree, `<worktreeDir>/<integrationBranch>`, created on first use; the hub stays on `contextBranch`.
- **tracker** — `linear` (MCP), `github` (`gh issue view`), `jira` (Atlassian plugin MCP; also set `trackerSite`, e.g. `acme.atlassian.net`, and `trackerProject`, e.g. `PROJ`), or `none` (user provides title/branch). If the tracker's tools are not loaded in this session, say so and name the plugin or server to enable. Don't fall back to `none` silently.
- **branchPrefix** — optional namespace prepended to branch names (e.g. `yourname/`).
- **taskFilesDir** — where ticket markdown lives; default `docs/custom-agents/tasks`.
- **setupCommand** — OPTIONAL. A command run inside each new worktree to make it runnable (e.g. `sh scripts/worktree-setup.sh` that links env files from the main checkout and installs dependencies). It must be safe to re-run, since **resume-ticket** runs it too. Unset ⇒ skip; never invent one.
- **reviewSkills** — OPTIONAL. Stack best-practice skills that **finish-ticket** step 2 runs after `/code-review`, each scoped to the files it covers: `[{ "skill": "<skill name>", "paths": ["<glob>", …], "imports": ["<string>", …] }]`, e.g. `{ "skill": "vercel-react-best-practices", "paths": ["web/**/*.tsx", "web/**/*.ts"] }`. Globs use git's `:(glob)` pathspec syntax, so `**` spans directories. `imports` is optional and narrows the match to files that contain one of the strings (e.g. `"@tanstack/react-query"`), for library code that can live in any file; pair it with code-file `paths`, or docs that mention the library match too. A skill runs only when a changed file matches. Unset ⇒ `/code-review` alone. Never invent entries: the user chooses which skills review their stack.
- **project** — the app/sub-project this ticket belongs to. It is a folder under `taskFilesDir`, so every task-file path is `<taskFilesDir>/<project>/<status-folder>/<ticket-id>-<slug>.md`. Resolve: config, else the monorepo package the ticket touches, else the repo name. Ask once when ambiguous, and pin it in the config. **Every ticket skill reads this same key** — if it is missing they will each guess differently and lose track of the file.

  **Local draft** — work that has no tracker ticket yet: an idea, a follow-up found mid-ticket, or a ticket drafted but not yet approved for creation. Write it as a task file with `id: LOCAL-<NNN>` (the next free number in that `<project>`), `source: local`, `ticket: none`, under `backlog/` (or `in-progress/` once it's being worked), named `LOCAL-<NNN>-<slug>.md`. Once the real ticket exists, either rename the file to `<ticket-id>-<slug>.md` and set `id`, `source` and `url`, or keep the LOCAL file and add the key as `jira:` or `tracker_id:`. Until one of those happens, treat the file as "no ticket yet".

- **contextBranch** — OPTIONAL. Set it (e.g. `"dev-yourname"`) when `docs/custom-agents/` must live **only** on that branch, in the main checkout, and never on the base branch or a feature branch. Unset ⇒ everything below behaves exactly as before, unless the folder is gitignored (local mode, below). **contextRemote** is the remote it pushes to (default `origin`).

If the config file was absent, offer to write it with the resolved values so future runs are zero-friction.

#### Context home (`contextBranch`, local mode) — the rule every skill that touches `docs/custom-agents/` follows
This skill owns the rule; `resume-ticket`, `finish-ticket`, `ticket-status`, `end-of-day`, `side-note`, `start-of-day`, `save-conversation` and `daily-report` apply it by reference, as does any skill that reads journals.

- **Unset, folder not gitignored** → `CA` is the current checkout's `docs/custom-agents/` — today's behavior, nothing else changes.
- **Unset, folder gitignored** → **local mode**: the folder is private to this machine and never reaches git. Detect it from the patterns alone (`--no-index`, so a folder that is still tracked mid-migration counts too). Test a path **inside** the folder, never the folder with a trailing slash:
  ```bash
  git -C "$HUB" check-ignore -q --no-index docs/custom-agents/.probe && CTX_MODE=local
  CA="$HUB/docs/custom-agents"
  ```
  Why the probe path: git reads a blank line with a Windows line ending (`\r\n`) in `.gitignore` as an empty pattern, and that pattern matches any path ending in `/`. So `check-ignore docs/custom-agents/` says "ignored" in any repo whose `.gitignore` has a CRLF blank line, even with no rule for the folder. A file path inside the folder isn't affected, and it still matches every real rule (`docs/custom-agents/`, `docs/custom-agents`, `/docs/custom-agents/*`).
  Paths resolve exactly as in the **Set** case below — everything under `$CA`, repo-relative keys against `$HUB`, because a worktree never inherits ignored files. There is no branch to check. **Nothing under `$CA` is ever staged, committed, pushed or PR'd** — every sibling's commit step is skipped, and its report says "local only, not committed" instead of a sha. When git refuses a path as ignored, that refusal is the point: never `git add -f` it.
- **Set** → the folder's only home is the main checkout ("hub"), which must have `contextBranch` checked out:
  ```bash
  CTX_BRANCH=<contextBranch>; CTX_REMOTE=<contextRemote, default origin>
  CA="$HUB/docs/custom-agents"
  [ "$(git -C "$HUB" branch --show-current)" = "$CTX_BRANCH" ] || echo "STOP: main checkout is on '$(git -C "$HUB" branch --show-current)', not '$CTX_BRANCH'"
  ```
  If the check fails, **STOP and tell the user.** Never switch the hub's branch to fix it — other sessions share that checkout. Every read and write of `sessions/`, `conversations/`, `tasks/`, `notes/`, `standups/` and the config itself goes under `$CA`, never the current worktree's `docs/custom-agents/`. Config path keys like `taskFilesDir` are repo-relative, so resolve them against `$HUB`.
- **Committing under `$CA`** (`contextBranch` set only — never in local mode) — the folder is gitignored on the base branch (and so on `contextBranch` too, which merges it), so stage with force, name every path, and commit **only** those paths so a parallel session's staged work is never swept in. For a move, pass both the old and the new path:
  ```bash
  git -C "$HUB" add -f -A -- <paths relative to $HUB>
  git -C "$HUB" commit -m "<msg>" -- <same paths>
  git -C "$HUB" push "$CTX_REMOTE" "$CTX_BRANCH"
  ```
  If the push is rejected (remote ahead), stop and report — don't pull, rebase or force in the shared checkout. **Never** open a PR for these files, and never commit `docs/custom-agents/` into a feature branch.
- **Feature branches (`contextBranch` set or local mode)** — before any feature-branch push or PR, run `git diff --name-only origin/<baseBranch>...HEAD -- docs/custom-agents`; if it lists anything, warn that the branch carries context files (they belong on `contextBranch`, or nowhere in local mode), and don't push until the user has dealt with them. In local mode, if the folder is still tracked, tell the user to finish the migration (`git rm -r --cached docs/custom-agents`, gitignore entry) in its own commit.

### 1. Guardrail — not inside a worktree
```bash
TOP=$(git rev-parse --show-toplevel); CDIR=$(cd "$(git rev-parse --git-common-dir)" && pwd -P)
[ "$CDIR" = "$TOP/.git" ] && echo "main checkout OK" || echo "looks like a worktree — run from the main checkout"
```
If in a worktree because this session moved there earlier (step 8 of a previous run), go back first: `ExitWorktree` with `action: "keep"` (never `"remove"`), then re-run the check. Otherwise STOP and tell the user to run from the main checkout.

### 2. Get the ticket
- **linear** → fetch via Linear MCP by identifier; capture title, `gitBranchName`, and any app/component label; lift description + acceptance criteria.
- **github** → `gh issue view <number> --json title,body,labels,url`.
- **jira** → `getJiraIssue` with the key (e.g. `PROJ-123`) on `trackerSite`; capture summary, components or labels; lift description + acceptance criteria.
- **none** → ask the user for the title and a short slug.

Derive the branch name: use the tracker's suggested branch name if present, else `<branchPrefix><ticket-id>-<kebab-title>`. Derive a short worktree **dir** slug `<ticket-id>-<2-4 keywords>` and **ask the user to confirm or edit** it before creating anything.

### 2b. Sibling check — agree who owns what before touching anything
Worktrees keep files apart, not goals: two sessions can still edit the same area on different branches, deploy over each other on a shared live system, or claim the same migration number. Before creating anything, find the other sessions working in this repo, ask what they are on, and draw a line.

**Sibling check** — the rule `resume-ticket` step 1 and `finish-ticket` step 7 apply by reference:

1. **Find siblings.** Call `ListAgents` (load it first if deferred). A session's name follows the folder it was started in, so a **sibling** is any peer whose name starts with the main checkout's folder name or with the slug of one of this repo's worktrees (`git worktree list`). Leave out this session. If `ListAgents` isn't available, skip to the local evidence and say so in the report. Also read the local evidence: `git worktree list` (branches in flight), `<taskFilesDir>/<project>/in-progress/` (tickets in flight), and `gh pr list --author @me --state open`.
2. **Ask each sibling once.** `SendMessage` to its name with one message. The first line must stand on its own (the receiving human sees only that line in the preview). Template:
   ```
   Sibling check from <this session's name>: starting <ticket-id> "<title>" in <repo> — what are you working on, so we don't collide?
   My scope: <areas/files>. Shared things I may touch: <live workflow ids, migration range, env, database branch, deploys>.
   Please reply with: your ticket/goal · branch/worktree · files or areas you're changing · shared live resources you own right now · rough ETA. "No overlap" is a fine answer.
   ```
   Send it to busy and idle siblings alike; an idle one answers only when its user next prompts it, so never wait on it. Never ask a sibling to do something this session's permissions would block. To learn when a busy sibling is done, pass `notify_when_idle: true` once; never poll `ListAgents` or send "are you done?".
3. **Keep going while they answer.** Replies arrive on their own, wrapped as `<cross-session-message from="…">`. Run the read-only steps (3 duplicate check, 4 fetch) meanwhile. Before step 5 creates anything, read what came back. Silence is not agreement: list silent siblings in the report and the task file, then go on.
4. **Draw the line.**
   - **Overlap** (same files or area, the same live workflow, a clashing migration number, the same env or deploy target) → stop and `AskUserQuestion`: show each sibling's answer next to this ticket's scope and propose a split (who owns which files or resource, and the order things land). Don't create the worktree until the user decides.
   - **Another session already in this ticket's worktree** (a sibling named after this ticket's slug) → say so loudly. Two sessions in one worktree share one index, so stage only named paths (`git add -- <paths>`, never `git add -A`), check `git show --stat HEAD` after every commit, and never remove that worktree while the session is live (`finish-ticket` step 7).
   - **No overlap** → go on.
5. **Record and announce.** Step 6 writes a `## Boundaries` section in the task file: each sibling, its scope as it described it (or "no reply"), and what this ticket stays out of. Then send each sibling that replied one line with this ticket's final scope, so the line holds from both sides.

### 3. Duplicate-work check
```bash
git fetch origin
gh pr list --search "<ticket-id>" --state all 2>/dev/null || true
git log --oneline origin/<baseBranch> | grep -i "<ticket-id>" || true
```
Use content-based checks, never `git branch --contains` (squash-merges hide the SHA). Also check the integration branch if configured. If the ticket already shipped or is in flight, STOP and report before creating a worktree.

### 4. Sync the base (and integration) branch
```bash
git checkout <integrationBranch or baseBranch>
git merge origin/<baseBranch> --no-edit
```
If an integration branch is configured, this is where you check it out and bring it up to date. If a generated/lockfile conflict blocks the merge, reset that path and re-merge.

**With `contextBranch` set, never check out anything in the main checkout** — it must stay on `contextBranch`. Just `git fetch origin` (step 5 branches from `origin/<branchFrom or baseBranch>`, so the local base needn't move). If `integrationBranch` equals `contextBranch`, the hub already has it checked out: `git merge origin/<baseBranch> --no-edit` there is the sync. If it names a different branch, skip the sync and say so rather than switching the hub.

### 5. Create the worktree off the base branch
First read the sibling replies (step 2b). With an unresolved overlap, stop here until the user has drawn the line.

Base the new branch on **`branchFrom`** when set, else the **base branch** (the PR target). Never base it on the integration branch's tip, which would drag other in-flight work into the PR.
```bash
git worktree add <worktreeDir>/<slug> -b <branch-name> origin/<branchFrom or baseBranch>
```

A worktree is a fresh directory, so it does **not** inherit `.claude/settings.local.json` — that file is gitignored, and gitignored files don't come along. Everything the main checkout has enabled locally (plugin opt-ins, the `permissions.allow` list) is silently absent until seeded:
```bash
WT=<worktreeDir>/<slug>
SRC="$(git rev-parse --show-toplevel)/.claude/settings.local.json"
if [ -f "$SRC" ]; then
  mkdir -p "$WT/.claude" && cp "$SRC" "$WT/.claude/settings.local.json"
  echo "seeded local Claude settings into $WT"
fi
```
No-op when the main checkout has no local settings. The copy stays gitignored inside the worktree, so it adds nothing to `git status`. Copy the **whole file**, not just one key — a worktree missing `permissions.allow` re-prompts for commands you already approved.

Then, if the config sets **setupCommand**, run it inside the new worktree:
```bash
(cd "$WT" && <setupCommand>)
```
It makes the worktree runnable before any work starts, e.g. env files linked from the main checkout and dependencies installed, so DB and e2e tests run on the branch instead of after merge. If it fails, report the output in step 9 and keep going; the worktree itself is fine. Never copy secret files by hand to make up for a missing or failing setup command.

### 6. Scaffold the ticket task file
`ls <taskFilesDir>/<project>/{backlog,in-progress,complete,canceled}/` FIRST — you may be enriching an existing stub, not creating one. Write `<taskFilesDir>/<project>/in-progress/<ticket-id>-<slug>.md`:
```yaml
---
id: <ticket-id>
title: <title verbatim>
status: in progress
source: <tracker>
url: <ticket URL, if any>
project: <project/app>
synced_at: <today YYYY-MM-DD>
git_branch: <branch-name>
---
```
Body: lift the tracker description + acceptance criteria, add scope notes / technical hints, and the `## Boundaries` section from step 2b (siblings, their scope or "no reply", what this ticket stays out of). Rich is good — this is the offline pickup context for a cold start.

**With `contextBranch` set**, the task file goes under `$HUB/<taskFilesDir>/…` (never into the new worktree), and is committed and pushed to `contextBranch` right away per **Context home** — `git -C "$HUB" add -f -A -- <taskFilesDir>/<project>/in-progress/<ticket-id>-<slug>.md`, commit those paths only with `docs(task): <ticket-id> start`, push. Enriching an existing stub is the same commit. In local mode, write it under `$HUB/<taskFilesDir>/…` the same way and commit nothing. Otherwise, leave it as today.

### 7. Update the tracker
If `tracker` is set (not `none`), set the ticket's status to In Progress: Linear MCP; `gh issue edit`/project status; or `transitionJiraIssue` to the project's In Progress transition (list the transitions first, since names vary per workflow).

### 8. Move the session into the worktree
Don't send the user to a new terminal. Switch this session in place with the harness's `EnterWorktree` tool, passing the **absolute** path of the existing worktree (load it first if it is deferred):
```
EnterWorktree(path: "<absolute path to worktreeDir>/<slug>")
```
The session's working directory, the project instructions it loads and the files it may write all move to the worktree. The main checkout stays exactly as it was, on its branch, untouched, so a shared dev process or another session there is unaffected.

**Session move** — the rule every ticket skill that needs to be inside a worktree follows (`resume-ticket` step 1, `finish-ticket` step 7 apply it by reference):
- **Enter:** `EnterWorktree(path: …)`. Use `path`, never `name` — `name` makes a *new* worktree and branch off the default branch, ignoring `branchFrom`, the slug and the branch name chosen in step 2.
- **Switching tickets:** `EnterWorktree(path: …)` again works from inside another worktree when both live under `.claude/worktrees/` of the same repo. If `worktreeDir` is elsewhere, `ExitWorktree(action: "keep")` first, then enter.
- **Leaving:** only `ExitWorktree(action: "keep")`. `ExitWorktree` never removes a worktree entered by `path`, and branch/worktree removal stays with **finish-ticket** after the PR merges.
- **Fallback:** if `EnterWorktree` isn't available (another harness, a subagent pinned to its directory) or rejects the path, print `cd <worktree path> && claude`, then **resume-ticket** — the old flow.
- **Confinement — leave to touch the hub.** Once moved, the harness confines the session's git and file writes to this worktree. It refuses `git -C "$HUB" …`, `git worktree add` run against the hub, and git on any other repo, even in the plainest form. So every step that runs git or writes outside the worktree does this: `ExitWorktree(action: "keep")` → run the step from the main checkout → `EnterWorktree(path: …)` back if ticket work continues. That covers **Context home** commits, integration-branch merges, finish-ticket's hub sync and cleanup, and the journaling and conversation skills (`end-of-day`, `side-note`, `save-conversation`). Git on the ticket's own branch (commit, push, `gh pr create`) runs fine from inside.

### 9. Report
Print: the sibling check (who was asked, who answered, any line drawn, who stayed silent), worktree path (and whether the session is now in it), branch (and the branch it was cut from: `branchFrom` or the base branch), ticket file path (and, with `contextBranch`, the commit that landed it there; in local mode, "local only, not committed"), the `setupCommand` result (ran / failed with why / not configured), and the next step — "Session is in the worktree; continue with **resume-ticket** here (recap + dev server), or start the work." With the fallback, give the `cd` line instead. Do NOT start a dev server here; if an integration branch / shared backend dev process runs from the main checkout, leave the main checkout free for it.
