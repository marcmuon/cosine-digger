---
name: taste-backup
description: Back up, list or restore local Cosine Digger taste database snapshots and an optional scan manifest. Use when the user requests a snapshot or recovery of Digger history or library data.
allowed-tools: Bash Read Glob
metadata:
  short-description: Back up and restore local taste snapshots
---

# Taste backup

Resolve the live database in the same installation and directory the user runs. From a source checkout prefix the command with `uv run`.

```sh
cosine-digger doctor --offline --json
```

Read `config.db_path` and `checks.db`, even if a different check exits nonzero. A full scan can leave `manifest.jsonl` beside that database. Incremental scans may have no manifest. The database is authoritative. Keep credentials and settings out of snapshots.

Use a private, local Git directory such as `~/.cosine-digger-backups`. Reuse an existing user-specified backup repository when it is separate from the live database. Older snapshots may be in `~/.cosine-taste`. **Creating `~/.cosine-taste/taste.db` can redirect Digger to that file.** Never use a live database as a Git working copy. Keep backups out of source control for the application and never push them.

## Backup

1. Check that the source exists. Resolve paths to rule out aliases. Create a separate backup directory with private permissions if needed. Initialize Git there only for a requested backup. If an existing snapshot repository has unrelated edits, preserve them.
2. Use Python's SQLite backup API from a read-only connection to a fresh temporary file. A plain file copy can omit committed changes that are still in the write-ahead log. Check that `PRAGMA quick_check` returns only `ok` before replacing the snapshot's `taste.db`.
3. Include `manifest.jsonl` only if present for this source. Avoid carrying a prior manifest into a revision with none. Stage only the snapshot files and commit just those paths with the requested message or a dated description. Report the local path, revision and sizes. If nothing changed, report the existing revision.

## List or restore

List revisions with `git log --oneline -- taste.db manifest.jsonl` in the backup repository. A list request never creates a snapshot or restores files.

For a requested restore, resolve the selected revision to a commit first. Use `git show <commit>:taste.db` with binary output into a fresh temporary file and check SQLite integrity there. Extract the optional manifest from the same revision. Avoid checking out old files over the working tree.

Before replacing a live database, confirm the intended destination and that Digger and other writers are stopped. Preserve a verified snapshot of current data separately. If a writer is active or recovery files are outstanding, keep the validated restore staged and explain the blocker. Never discard SQLite sidecars. Use SQLite backup into the intended destination, verify the restored database, and report the revision and absolute path. Restore a matching manifest only when available and requested. Leave unrelated files alone.
