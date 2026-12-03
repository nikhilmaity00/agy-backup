# agy-backup

An OS-agnostic, zero-dependency CLI tool for **Linux**, **macOS**, and **Windows** to back up and restore Antigravity CLI (`agy`) conversations when switching devices.

## What It Backs Up

For each conversation (or selected `--id`s), `agy-backup` captures a portable, checksummed archive (`.zip` by default, or `.tar.gz` / `.tgz`):

- `conversations/<id>.db` — snapshotted safely via SQLite's online backup API (`sqlite3.Connection.backup()`), so WAL transactions are cleanly flushed even if `agy` is open.
- `brain/<id>/` — artifacts, scratch files, uploaded media, and `transcript.jsonl` / `transcript_full.jsonl`.
- `annotations/<id>.pbtxt` — conversation title, pins, stars, archive status, and tags.
- `conversation_summaries.db` — filtered summary rows, FTS5 search index (`conversations_fts`), and parent links (`conversation_parents`).
- `history.jsonl` — prompt input history entries linked to backed-up conversations.
- `jetbox_summaries_proto.pb` — summary cache entries for backed-up conversations.
- `manifest.json` — SHA-256 checksums, source OS/home metadata, and exact UTC file timestamps (`os.utime`).

With `--include-settings`, it also backs up `settings.json`, `jetski_state.pbtxt`, and `implicit/`.

## Installation

Zero external dependencies (Python 3.9+ standard library only).

### Linux & macOS

```bash
chmod +x /path/to/agy-backup/agy_backup.py
ln -sf /path/to/agy-backup/agy_backup.py ~/.local/bin/agy-backup
```

### Windows (CMD / PowerShell)

Add the `agy-backup` folder to your `PATH` (uses `agy-backup.cmd` / `agy-backup.ps1`), or install as a Python CLI tool on any OS:

```bash
pip install -e /path/to/agy-backup
# or: uv tool install /path/to/agy-backup
```

## Switching Devices Workflow

### 1. On the old device

```bash
# List local conversations
agy-backup list

# Back up all conversations into a portable ZIP archive
agy-backup backup

# Or specify an output path / format / specific conversations
agy-backup backup ~/agy-migration.zip
agy-backup backup ~/agy-migration.tar.gz --include-settings
agy-backup backup work-only.zip --id 3496947d --id 2c25bffa
```

### 2. Copy the archive to the new device

Transfer the `.zip` (or `.tar.gz`) file via USB, cloud drive, `scp`, `rsync`, etc.

### 3. On the new device

```bash
# Preview the archive before restoring
agy-backup inspect ~/agy-migration.zip

# Dry-run restore
agy-backup restore ~/agy-migration.zip --dry-run

# Restore (merges safely into existing conversations; skips conflicts by default)
agy-backup restore ~/agy-migration.zip

# If switching OS or username (e.g. /home/alice -> /Users/alice or C:\Users\alice):
agy-backup restore ~/agy-migration.zip --remap-home

# Or remap a specific workspace path prefix:
agy-backup restore ~/agy-migration.zip --remap-workspace "/home/alice/Projects=C:\Users\alice\Projects"

# Overwrite existing conversations with the same ID, and restore settings:
agy-backup restore ~/agy-migration.zip --on-conflict overwrite --restore-settings
```

Then verify on the new device:

```bash
agy conversations list
agy --conversation <id>
```

## Safety Guarantees

- **Non-destructive merge by default**: `restore` defaults to `--on-conflict skip` and merges into `conversation_summaries.db`, `history.jsonl`, and `jetbox_summaries_proto.pb` without wiping conversations already created on the new device.
- **SQLite WAL-safe**: Snapshots `.db` files via `sqlite3.Connection.backup()` and cleans stale target `-wal`/`-shm` files on overwrite.
- **Checksum & path-traversal protection**: Validates archive member paths against zip-slip / symlinks and verifies SHA-256 checksums of conversation DBs before applying writes.
- **Active status normalization**: Conversations captured while running are normalized to idle (`CASCADE_RUN_STATUS_IDLE`) on restore.

## Contributions

This is a personal utility repository published for reference and personal multi-device use. It is **not open to external contributions** (issues and external pull requests are disabled/auto-closed).
