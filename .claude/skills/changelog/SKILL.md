---
name: changelog
description: Update CHANGELOG.md in the project root with dated entries for the work on the current branch. If there is no changelog yet, build one from the full git history. Run it manually before merging a branch into the default branch.
disable-model-invocation: true
---

# Changelog

Keep `CHANGELOG.md` in the repo root. It is a human-readable history of the project, grouped by date with the newest date first. The user runs this skill just before merging a feature branch, so the changelog lands on the default branch together with the work it describes.

## File format

```markdown
# Changelog

All notable changes to this project, newest first.

## 2026-03-14

- Added a settings page where users can change their display name and email.
- Fixed the login form so it shows an error instead of hanging when the server is unreachable.

## 2026-03-10

- Set up the project with linting, formatting, and a test runner.
```

- Each heading is a date in `## YYYY-MM-DD` form. Only include dates that have something to report.
- Under each date, write one bullet per meaningful change, as a short past-tense sentence a teammate would understand without reading the diff.
- Rewrite commits rather than copying their subject lines. Fold related commits into one bullet. For example, a design or spec commit and the commit that implements it become one line.
- Leave out noise: merge commits, pure formatting or lint fixes, typo fixes, reverted work, and commits that only change `CHANGELOG.md` itself. If you're unsure, ask whether a user or developer would want to know about it.
- Don't include commit hashes or author names. The point is a readable history; `git log` already has those details.
- If the file already exists with a different but consistent style, follow the existing style instead.

## Steps

### 1. Look at the repo

```bash
git branch --show-current
git status --short
git symbolic-ref --short refs/remotes/origin/HEAD 2>/dev/null || echo "no origin HEAD"
test -f CHANGELOG.md && echo exists || echo missing
```

Work out the default branch (usually `main` or `master`). The `symbolic-ref` line prints it with the remote prefix, e.g. `origin/main`: drop the `origin/`. It is often not set in a local clone; if so, use `git branch` and pick `main` or `master`. The steps below call it `<default>`.

All commands below show the commit date (`%cd`), not the author date, because `git log --since` filters on the commit date and the two can differ after a rebase or amend. Use the commit date for every heading.

### 2a. No CHANGELOG.md: bootstrap from history

Read every commit, oldest first, with dates and bodies so you understand what each one did:

```bash
git log --reverse --date=short --pretty='--- %cd %h%n%s%n%b'
```

Group the commits by their commit date (`%cd`), write bullets for each date following the format above, and create the file with the newest date at the top. Include the work on the current branch too, because it is about to be merged.

### 2b. CHANGELOG.md exists: add the branch's work

Find the commits on this branch that aren't on the default branch yet:

```bash
git log <default>..HEAD --date=short --pretty='--- %cd %h%n%s%n%b'
```

If that list is empty (for example, when you're already on the default branch), use the commits after the newest date in the changelog instead:

```bash
git log --since='<newest date in CHANGELOG.md> 00:00' --date=short --pretty='--- %cd %h%n%s%n%b'
```

Read the existing entries first, so you don't add a bullet for something that's already covered. Then, for each commit date:

- If a heading for that date already exists, add the new bullets under it.
- If not, add a new heading in the right place so the dates stay newest first.

If `git log` doesn't make it clear what a commit actually did, look at `git show --stat <hash>`.

If `git status` shows uncommitted changes, don't write bullets for them. Tell the user they won't be in the changelog until they're committed, and offer to rerun the skill afterwards.

### 3. Format and report

If the project has a Markdown formatter or linter configured (for example Prettier or markdownlint), run it on `CHANGELOG.md` so the file passes the project's checks.

Then show the user `git diff CHANGELOG.md`, or the whole file if it's new.

Edit the file only. Don't stage or commit it. The user reviews the changelog and commits it themselves, together with the rest of the branch.
