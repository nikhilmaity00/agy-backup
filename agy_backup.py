#!/usr/bin/env python3
"""
agy-backup: OS-agnostic CLI tool to back up and restore Antigravity CLI (agy)
conversations across Linux, macOS, and Windows devices.

Zero external dependencies (Python 3.9+ standard library only).
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import platform
import posixpath
import shutil
import socket
import sqlite3
import sys
import tarfile
import tempfile
import urllib.parse
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

FORMAT_VERSION = 1
DEFAULT_DATA_SUBPATH = Path(".gemini") / "antigravity-cli"
ARCHIVE_PREFIX = ""
MANIFEST_NAME = "manifest.json"
SUMMARIES_DB_NAME = "conversation_summaries.db"
HISTORY_NAME = "history.jsonl"
JETBOX_PB_NAME = "jetbox_summaries_proto.pb"
SETTINGS_NAME = "settings.json"
JETSKI_STATE_NAME = "jetski_state.pbtxt"

# Enable ANSI colors on Windows 10+ consoles when interactive
if sys.platform.startswith("win"):
    os.system("")

USE_COLOR = sys.stdout.isatty() and not os.environ.get("NO_COLOR")


def _c(text: str, code: str) -> str:
    return f"\033[{code}m{text}\033[0m" if USE_COLOR else text


def bold(text: str) -> str:
    return _c(text, "1")


def dim(text: str) -> str:
    return _c(text, "2")


def green(text: str) -> str:
    return _c(text, "32")


def yellow(text: str) -> str:
    return _c(text, "33")


def cyan(text: str) -> str:
    return _c(text, "36")


def red(text: str) -> str:
    return _c(text, "31")


def resolve_data_dir(explicit: Optional[str] = None) -> Path:
    """Resolve the Antigravity CLI data directory in an OS-agnostic way."""
    if explicit:
        return Path(explicit).expanduser().resolve()
    env_dir = os.environ.get("ANTIGRAVITY_CLI_DATA_DIR")
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    return (Path.home() / DEFAULT_DATA_SUBPATH).resolve()


def human_size(num_bytes: int) -> str:
    size = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024.0 or unit == "TB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024.0
    return f"{num_bytes} B"


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def dir_size(path: Path) -> int:
    if not path.exists():
        return 0
    if path.is_file():
        return path.stat().st_size
    total = 0
    for root, _, files in os.walk(path):
        for fn in files:
            fp = Path(root) / fn
            try:
                total += fp.stat().st_size
            except OSError:
                pass
    return total


# ---------------------------------------------------------------------------
# Protobuf wire helpers for jetbox_summaries_proto.pb
# ---------------------------------------------------------------------------

def _read_varint(buf: bytes, pos: int) -> Tuple[int, int]:
    val = 0
    shift = 0
    while pos < len(buf):
        b = buf[pos]
        pos += 1
        val |= (b & 0x7F) << shift
        if not (b & 0x80):
            return val, pos
        shift += 7
    raise ValueError("Truncated protobuf varint")


def _encode_varint(val: int) -> bytes:
    out = bytearray()
    while True:
        b = val & 0x7F
        val >>= 7
        if val:
            out.append(b | 0x80)
        else:
            out.append(b)
            break
    return bytes(out)


def _skip_wire_field(buf: bytes, pos: int, wire_type: int) -> int:
    if wire_type == 0:
        _, pos = _read_varint(buf, pos)
        return pos
    if wire_type == 1:
        return pos + 8
    if wire_type == 2:
        length, pos = _read_varint(buf, pos)
        return pos + length
    if wire_type == 5:
        return pos + 4
    raise ValueError(f"Unsupported protobuf wire type: {wire_type}")


def _extract_entry_conversation_id(payload: bytes) -> Optional[str]:
    pos = 0
    while pos < len(payload):
        tag, pos = _read_varint(payload, pos)
        field_no = tag >> 3
        wire_type = tag & 0x07
        if field_no == 1 and wire_type == 2:
            length, pos = _read_varint(payload, pos)
            return payload[pos : pos + length].decode("utf-8", errors="replace")
        pos = _skip_wire_field(payload, pos, wire_type)
    return None


def parse_jetbox_proto(data: bytes) -> Tuple[Dict[str, bytes], List[bytes]]:
    """
    Parse jetbox_summaries_proto.pb into:
      - map of conversation_id -> full wire-encoded field-1 chunk
      - list of any other non-field-1 wire chunks to preserve verbatim
    """
    entries: Dict[str, bytes] = {}
    other_chunks: List[bytes] = []
    pos = 0
    while pos < len(data):
        start = pos
        tag, pos = _read_varint(data, pos)
        field_no = tag >> 3
        wire_type = tag & 0x07
        if field_no == 1 and wire_type == 2:
            length, pos = _read_varint(data, pos)
            end = pos + length
            if end > len(data):
                raise ValueError("Truncated jetbox protobuf entry")
            payload = data[pos:end]
            cid = _extract_entry_conversation_id(payload)
            if cid:
                entries[cid] = data[start:end]
            else:
                other_chunks.append(data[start:end])
            pos = end
        else:
            pos = _skip_wire_field(data, pos, wire_type)
            other_chunks.append(data[start:pos])
    return entries, other_chunks


def build_jetbox_proto(entries: Dict[str, bytes], other_chunks: Sequence[bytes]) -> bytes:
    parts = list(entries.values())
    parts.extend(other_chunks)
    return b"".join(parts)


# ---------------------------------------------------------------------------
# Path / Workspace URI remapping helpers (OS-agnostic)
# ---------------------------------------------------------------------------

def _path_to_file_uri(path_str: str) -> str:
    p = path_str.replace("\\", "/")
    if len(p) >= 2 and p[1] == ":":
        # Windows drive path like C:/Users/foo -> file:///C:/Users/foo
        if not p.startswith("/"):
            p = "/" + p
        return "file://" + urllib.parse.quote(p, safe="/:")
    if not p.startswith("/"):
        p = "/" + p
    return "file://" + urllib.parse.quote(p, safe="/:")


def _file_uri_to_norm_path(uri: str) -> Optional[str]:
    if not uri.startswith("file://"):
        return None
    parsed = urllib.parse.urlparse(uri)
    raw_path = urllib.parse.unquote(parsed.path)
    # Handle /C:/Users/... on Windows URIs
    if len(raw_path) >= 3 and raw_path[0] == "/" and raw_path[2] == ":":
        raw_path = raw_path[1:]
    return raw_path


def _remap_single_path(value: str, mappings: Sequence[Tuple[str, str]]) -> str:
    """Remap a filesystem path using ordered (old_prefix, new_prefix) pairs."""
    norm_val = value.replace("\\", "/")
    for old_raw, new_raw in mappings:
        old_norm = old_raw.replace("\\", "/").rstrip("/")
        new_norm = new_raw.replace("\\", "/").rstrip("/")
        if not old_norm:
            continue
        # Case-insensitive match if old looks like Windows drive path
        is_win_old = len(old_norm) >= 2 and old_norm[1] == ":"
        lhs = norm_val.lower() if is_win_old else norm_val
        rhs = old_norm.lower() if is_win_old else old_norm
        if lhs == rhs or lhs.startswith(rhs + "/"):
            suffix = norm_val[len(old_norm) :]
            mapped = new_norm + suffix
            # Use OS-appropriate separators when target looks like Windows path
            if len(new_norm) >= 2 and new_norm[1] == ":":
                return mapped.replace("/", "\\")
            return mapped
    return value


def remap_workspace_uris_json(raw_json: str, mappings: Sequence[Tuple[str, str]]) -> str:
    if not raw_json or not mappings:
        return raw_json
    try:
        items = json.loads(raw_json)
    except json.JSONDecodeError:
        return raw_json
    if not isinstance(items, list):
        return raw_json
    updated: List[Any] = []
    changed = False
    for item in items:
        if isinstance(item, str) and item.startswith("file://"):
            p = _file_uri_to_norm_path(item)
            if p is not None:
                remapped = _remap_single_path(p, mappings)
                if remapped != p:
                    updated.append(_path_to_file_uri(remapped))
                    changed = True
                    continue
        updated.append(item)
    return json.dumps(updated) if changed else raw_json


# ---------------------------------------------------------------------------
# Conversation Discovery
# ---------------------------------------------------------------------------

@dataclass
class ConversationRecord:
    conversation_id: str
    title: str
    step_count: int
    last_modified_time: str
    workspace_uris: str
    status: str
    db_path: Optional[Path]
    brain_path: Optional[Path]
    annotation_path: Optional[Path]
    total_bytes: int
    mtime_epoch: float


def _read_annotation_title(pbtxt_path: Path) -> str:
    if not pbtxt_path.exists():
        return ""
    try:
        text = pbtxt_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("title:"):
            val = line[len("title:") :].strip()
            if len(val) >= 2 and val[0] == '"' and val[-1] == '"':
                return val[1:-1].replace('\\"', '"').replace("\\\\", "\\")
            return val
    return ""


def _load_summaries_map(summaries_db: Path) -> Dict[str, Dict[str, Any]]:
    result: Dict[str, Dict[str, Any]] = {}
    if not summaries_db.exists():
        return result
    con = sqlite3.connect(f"file:{summaries_db}?mode=ro", uri=True, timeout=10.0)
    con.row_factory = sqlite3.Row
    try:
        cur = con.execute(
            """
            SELECT conversation_id, title, step_count, last_modified_time,
                   workspace_uris, status
            FROM conversation_summaries
            """
        )
        for row in cur:
            result[row["conversation_id"]] = dict(row)
    except sqlite3.Error:
        pass
    finally:
        con.close()
    return result


def discover_conversations(data_dir: Path) -> List[ConversationRecord]:
    conv_dir = data_dir / "conversations"
    brain_dir = data_dir / "brain"
    ann_dir = data_dir / "annotations"

    ids: Set[str] = set()
    if conv_dir.is_dir():
        for p in conv_dir.glob("*.db"):
            ids.add(p.stem)
    if brain_dir.is_dir():
        for p in brain_dir.iterdir():
            if p.is_dir():
                ids.add(p.name)

    summaries = _load_summaries_map(data_dir / SUMMARIES_DB_NAME)

    records: List[ConversationRecord] = []
    for cid in sorted(ids):
        db_path = conv_dir / f"{cid}.db"
        b_path = brain_dir / cid
        a_path = ann_dir / f"{cid}.pbtxt"

        has_db = db_path.is_file()
        has_brain = b_path.is_dir()
        has_ann = a_path.is_file()

        meta = summaries.get(cid, {})
        title = meta.get("title") or (_read_annotation_title(a_path) if has_ann else "") or "(untitled)"
        step_count = int(meta.get("step_count") or 0)
        workspace_uris = meta.get("workspace_uris") or ""
        status = meta.get("status") or ""

        mtime = 0.0
        if has_db:
            mtime = db_path.stat().st_mtime
        elif has_brain:
            mtime = b_path.stat().st_mtime
        elif has_ann:
            mtime = a_path.stat().st_mtime

        last_mod = meta.get("last_modified_time") or (
            datetime.datetime.fromtimestamp(mtime, tz=datetime.timezone.utc).isoformat()
            if mtime
            else ""
        )

        size = (
            (db_path.stat().st_size if has_db else 0)
            + (dir_size(b_path) if has_brain else 0)
            + (a_path.stat().st_size if has_ann else 0)
        )

        records.append(
            ConversationRecord(
                conversation_id=cid,
                title=title,
                step_count=step_count,
                last_modified_time=last_mod,
                workspace_uris=workspace_uris,
                status=status,
                db_path=db_path if has_db else None,
                brain_path=b_path if has_brain else None,
                annotation_path=a_path if has_ann else None,
                total_bytes=size,
                mtime_epoch=mtime,
            )
        )

    records.sort(key=lambda r: r.mtime_epoch, reverse=True)
    return records


def resolve_id_filters(
    available_ids: Sequence[str], requested: Optional[Sequence[str]]
) -> List[str]:
    if not requested:
        return list(available_ids)
    selected: List[str] = []
    seen: Set[str] = set()
    for token in requested:
        matches = [cid for cid in available_ids if cid == token or cid.startswith(token)]
        if not matches:
            raise SystemExit(f"Error: no conversation found matching '{token}'.")
        if len(matches) > 1:
            sample = ", ".join(m[:12] for m in matches[:5])
            raise SystemExit(
                f"Error: prefix '{token}' is ambiguous ({len(matches)} matches: {sample})."
            )
        cid = matches[0]
        if cid not in seen:
            seen.add(cid)
            selected.append(cid)
    return selected


# ---------------------------------------------------------------------------
# SQLite Safe Snapshot & Merge Helpers
# ---------------------------------------------------------------------------

def sqlite_safe_snapshot(src_db: Path, dst_db: Path) -> None:
    """Create a self-contained, WAL-flushed SQLite backup of src_db at dst_db."""
    dst_db.parent.mkdir(parents=True, exist_ok=True)
    if dst_db.exists():
        dst_db.unlink()
    src_con = sqlite3.connect(f"file:{src_db}?mode=ro", uri=True, timeout=15.0)
    dst_con = sqlite3.connect(str(dst_db), timeout=15.0)
    try:
        src_con.backup(dst_con)
        dst_con.commit()
    finally:
        dst_con.close()
        src_con.close()


def _create_filtered_summaries_db(
    src_db: Path, dst_db: Path, conversation_ids: Set[str]
) -> None:
    sqlite_safe_snapshot(src_db, dst_db)
    con = sqlite3.connect(str(dst_db), timeout=15.0)
    try:
        with con:
            existing_tables = {
                row[0]
                for row in con.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            if "conversation_summaries" in existing_tables:
                all_ids = [
                    r[0]
                    for r in con.execute(
                        "SELECT conversation_id FROM conversation_summaries"
                    )
                ]
                drop_ids = [(cid,) for cid in all_ids if cid not in conversation_ids]
                if drop_ids:
                    con.executemany(
                        "DELETE FROM conversation_summaries WHERE conversation_id = ?",
                        drop_ids,
                    )
                # Normalize active status so restored conversations start idle on new device
                con.execute(
                    """
                    UPDATE conversation_summaries
                    SET status = 'CASCADE_RUN_STATUS_IDLE', not_fully_idle = 0
                    WHERE status = 'CASCADE_RUN_STATUS_RUNNING' OR not_fully_idle != 0
                    """
                )
            if "conversations_fts" in existing_tables:
                fts_ids = {
                    r[0]
                    for r in con.execute(
                        "SELECT DISTINCT conversation_id FROM conversations_fts"
                    )
                }
                drop_fts = [(cid,) for cid in fts_ids if cid not in conversation_ids]
                if drop_fts:
                    con.executemany(
                        "DELETE FROM conversations_fts WHERE conversation_id = ?",
                        drop_fts,
                    )
            if "conversation_parents" in existing_tables:
                p_ids = {
                    r[0]
                    for r in con.execute(
                        "SELECT conversation_id FROM conversation_parents"
                    )
                }
                drop_p = [(cid,) for cid in p_ids if cid not in conversation_ids]
                if drop_p:
                    con.executemany(
                        "DELETE FROM conversation_parents WHERE conversation_id = ?",
                        drop_p,
                    )
    finally:
        con.close()


def _ensure_summaries_schema(target_db: Path, backup_db: Path) -> None:
    if target_db.exists():
        return
    target_db.parent.mkdir(parents=True, exist_ok=True)
    src_con = sqlite3.connect(f"file:{backup_db}?mode=ro", uri=True, timeout=15.0)
    dst_con = sqlite3.connect(str(target_db), timeout=15.0)
    try:
        # Copy schema objects (tables, virtual tables, indexes) without copying rows
        rows = src_con.execute(
            """
            SELECT type, name, sql FROM sqlite_master
            WHERE sql IS NOT NULL
              AND name NOT LIKE 'sqlite_%'
              AND name NOT LIKE 'conversations_fts_%'
            ORDER BY CASE type WHEN 'table' THEN 0 WHEN 'index' THEN 1 ELSE 2 END
            """
        ).fetchall()
        with dst_con:
            for _, _, sql in rows:
                dst_con.execute(sql)
            # Preserve search_schema_version if present
            has_ver = src_con.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='search_schema_version'"
            ).fetchone()
            if has_ver:
                ver_rows = src_con.execute(
                    "SELECT version FROM search_schema_version"
                ).fetchall()
                if ver_rows:
                    dst_con.executemany(
                        "INSERT OR IGNORE INTO search_schema_version(version) VALUES (?)",
                        ver_rows,
                    )
    finally:
        dst_con.close()
        src_con.close()


def merge_summaries_db(
    target_db: Path,
    backup_db: Path,
    restore_ids: Sequence[str],
    mappings: Sequence[Tuple[str, str]],
) -> None:
    """Merge summary, FTS, and parent rows for restore_ids into target_db."""
    if not backup_db.exists() or not restore_ids:
        return

    _ensure_summaries_schema(target_db, backup_db)

    src_con = sqlite3.connect(f"file:{backup_db}?mode=ro", uri=True, timeout=15.0)
    src_con.row_factory = sqlite3.Row
    dst_con = sqlite3.connect(str(target_db), timeout=15.0)
    try:
        src_tables = {
            r[0]
            for r in src_con.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        dst_tables = {
            r[0]
            for r in dst_con.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }

        with dst_con:
            if (
                "conversation_summaries" in src_tables
                and "conversation_summaries" in dst_tables
            ):
                src_cols = [
                    r[1]
                    for r in src_con.execute(
                        "PRAGMA table_info(conversation_summaries)"
                    )
                ]
                dst_cols = [
                    r[1]
                    for r in dst_con.execute(
                        "PRAGMA table_info(conversation_summaries)"
                    )
                ]
                common_cols = [c for c in src_cols if c in dst_cols]
                col_list = ", ".join(f"`{c}`" for c in common_cols)
                placeholders = ", ".join("?" for _ in common_cols)

                for cid in restore_ids:
                    row = src_con.execute(
                        f"SELECT {col_list} FROM conversation_summaries WHERE conversation_id = ?",
                        (cid,),
                    ).fetchone()
                    if row is None:
                        continue
                    values = []
                    for col in common_cols:
                        val = row[col]
                        if col == "workspace_uris" and isinstance(val, str) and mappings:
                            val = remap_workspace_uris_json(val, mappings)
                        elif col == "status" and val == "CASCADE_RUN_STATUS_RUNNING":
                            val = "CASCADE_RUN_STATUS_IDLE"
                        elif col == "not_fully_idle":
                            val = 0
                        values.append(val)
                    dst_con.execute(
                        "DELETE FROM conversation_summaries WHERE conversation_id = ?",
                        (cid,),
                    )
                    dst_con.execute(
                        f"INSERT INTO conversation_summaries ({col_list}) VALUES ({placeholders})",
                        values,
                    )

            if "conversations_fts" in src_tables and "conversations_fts" in dst_tables:
                fts_cols = [
                    r[1] for r in src_con.execute("PRAGMA table_info(conversations_fts)")
                ]
                dst_fts_cols = [
                    r[1] for r in dst_con.execute("PRAGMA table_info(conversations_fts)")
                ]
                common_fts = [c for c in fts_cols if c in dst_fts_cols]
                fts_col_list = ", ".join(f"`{c}`" for c in common_fts)
                fts_placeholders = ", ".join("?" for _ in common_fts)

                for cid in restore_ids:
                    rows = src_con.execute(
                        f"SELECT {fts_col_list} FROM conversations_fts WHERE conversation_id = ?",
                        (cid,),
                    ).fetchall()
                    dst_con.execute(
                        "DELETE FROM conversations_fts WHERE conversation_id = ?",
                        (cid,),
                    )
                    if rows:
                        dst_con.executemany(
                            f"INSERT INTO conversations_fts ({fts_col_list}) VALUES ({fts_placeholders})",
                            [tuple(r[c] for c in common_fts) for r in rows],
                        )

            if (
                "conversation_parents" in src_tables
                and "conversation_parents" in dst_tables
            ):
                for cid in restore_ids:
                    row = src_con.execute(
                        "SELECT conversation_id, parent_id FROM conversation_parents WHERE conversation_id = ?",
                        (cid,),
                    ).fetchone()
                    dst_con.execute(
                        "DELETE FROM conversation_parents WHERE conversation_id = ?",
                        (cid,),
                    )
                    if row is not None:
                        dst_con.execute(
                            "INSERT INTO conversation_parents (conversation_id, parent_id) VALUES (?, ?)",
                            (row["conversation_id"], row["parent_id"]),
                        )
    finally:
        dst_con.close()
        src_con.close()


# ---------------------------------------------------------------------------
# Archive Read/Write Abstractions (ZIP + TAR.GZ, with Zip-Slip Protection)
# ---------------------------------------------------------------------------

def _validate_archive_relpath(relpath: str) -> str:
    """Validate and normalize an archive member path (rejects traversal/absolute paths)."""
    cleaned = relpath.replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    if not cleaned or cleaned.startswith("/") or ":" in cleaned.split("/")[0]:
        raise ValueError(f"Unsafe archive member path: {relpath!r}")
    norm = posixpath.normpath(cleaned)
    if norm == ".." or norm.startswith("../") or "/../" in norm or norm.startswith("/"):
        raise ValueError(f"Path traversal detected in archive member: {relpath!r}")
    return norm


def _is_tar_archive(path: Path) -> bool:
    name = path.name.lower()
    return name.endswith(".tar.gz") or name.endswith(".tgz") or name.endswith(".tar")


def _write_archive_from_dir(staging_dir: Path, archive_path: Path) -> None:
    archive_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_archive = archive_path.with_name(f".{archive_path.name}.tmp-{os.getpid()}")
    try:
        if _is_tar_archive(archive_path):
            mode = "w:gz" if archive_path.name.lower().endswith((".tar.gz", ".tgz")) else "w"
            with tarfile.open(tmp_archive, mode) as tf:
                for root, dirs, files in os.walk(staging_dir):
                    dirs.sort()
                    files.sort()
                    for fn in files:
                        fp = Path(root) / fn
                        arcname = fp.relative_to(staging_dir).as_posix()
                        tf.add(fp, arcname=arcname, recursive=False)
        else:
            with zipfile.ZipFile(
                tmp_archive, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6
            ) as zf:
                for root, dirs, files in os.walk(staging_dir):
                    dirs.sort()
                    files.sort()
                    for fn in files:
                        fp = Path(root) / fn
                        arcname = fp.relative_to(staging_dir).as_posix()
                        zf.write(fp, arcname=arcname)
        os.replace(tmp_archive, archive_path)
    except Exception:
        if tmp_archive.exists():
            tmp_archive.unlink()
        raise


def _safe_join(dst_dir: Path, rel: str) -> Path:
    dst_resolved = dst_dir.resolve()
    target = (dst_resolved / rel).resolve()
    try:
        target.relative_to(dst_resolved)
    except ValueError as exc:
        raise ValueError(f"Unsafe target path outside destination: {rel!r}") from exc
    return target


def _extract_archive_safely(archive_path: Path, dst_dir: Path) -> None:
    if _is_tar_archive(archive_path):
        with tarfile.open(archive_path, "r:*") as tf:
            for member in tf.getmembers():
                if member.isdir():
                    rel = _validate_archive_relpath(member.name)
                    if rel != ".":
                        _safe_join(dst_dir, rel).mkdir(parents=True, exist_ok=True)
                    continue
                if member.issym() or member.islnk() or not member.isfile():
                    raise ValueError(f"Refusing non-regular tar member: {member.name!r}")
                rel = _validate_archive_relpath(member.name)
                target = _safe_join(dst_dir, rel)
                target.parent.mkdir(parents=True, exist_ok=True)
                src_f = tf.extractfile(member)
                if src_f is None:
                    continue
                with src_f, target.open("wb") as out_f:
                    shutil.copyfileobj(src_f, out_f)
                if member.mtime:
                    os.utime(target, (member.mtime, member.mtime))
    else:
        with zipfile.ZipFile(archive_path, "r") as zf:
            for info in zf.infolist():
                if info.is_dir():
                    rel = _validate_archive_relpath(info.filename)
                    if rel != ".":
                        _safe_join(dst_dir, rel).mkdir(parents=True, exist_ok=True)
                    continue
                # Reject symlinks encoded in POSIX external_attr
                unix_mode = (info.external_attr >> 16) & 0o170000
                if unix_mode == 0o120000:
                    raise ValueError(f"Refusing symlink inside zip archive: {info.filename!r}")
                rel = _validate_archive_relpath(info.filename)
                target = _safe_join(dst_dir, rel)
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info, "r") as src_f, target.open("wb") as out_f:
                    shutil.copyfileobj(src_f, out_f)


def _read_manifest_from_archive(archive_path: Path) -> Dict[str, Any]:
    if _is_tar_archive(archive_path):
        with tarfile.open(archive_path, "r:*") as tf:
            for member in tf.getmembers():
                if member.isfile() and _validate_archive_relpath(member.name) == MANIFEST_NAME:
                    f = tf.extractfile(member)
                    if f is None:
                        break
                    with f:
                        return json.loads(f.read().decode("utf-8"))
        raise FileNotFoundError(f"{MANIFEST_NAME} not found in archive: {archive_path}")
    else:
        with zipfile.ZipFile(archive_path, "r") as zf:
            for info in zf.infolist():
                if not info.is_dir() and _validate_archive_relpath(info.filename) == MANIFEST_NAME:
                    with zf.open(info, "r") as f:
                        return json.loads(f.read().decode("utf-8"))
        raise FileNotFoundError(f"{MANIFEST_NAME} not found in archive: {archive_path}")


# ---------------------------------------------------------------------------
# Subcommands
# ---------------------------------------------------------------------------

def cmd_list(args: argparse.Namespace) -> int:
    data_dir = resolve_data_dir(args.data_dir)
    if not data_dir.exists():
        print(f"No Antigravity CLI directory found at {data_dir}", file=sys.stderr)
        return 1

    records = discover_conversations(data_dir)
    if args.search:
        q = args.search.lower()
        records = [
            r
            for r in records
            if q in r.title.lower()
            or q in r.conversation_id.lower()
            or q in r.workspace_uris.lower()
        ]

    if args.json:
        payload = [
            {
                "conversation_id": r.conversation_id,
                "title": r.title,
                "step_count": r.step_count,
                "last_modified_time": r.last_modified_time,
                "workspace_uris": r.workspace_uris,
                "size_bytes": r.total_bytes,
            }
            for r in records
        ]
        print(json.dumps(payload, indent=2))
        return 0

    total_bytes = sum(r.total_bytes for r in records)
    print(
        f"{bold('Data dir:')} {data_dir}  "
        f"({len(records)} conversation{'s' if len(records) != 1 else ''}, {human_size(total_bytes)})"
    )
    if not records:
        return 0

    print(
        f"\n{dim('ID'):<38}  {dim('STEPS'):>5}  {dim('SIZE'):>9}  {dim('MODIFIED'):<19}  {dim('TITLE')}"
    )
    for r in records:
        mod_disp = (
            datetime.datetime.fromtimestamp(r.mtime_epoch).strftime("%Y-%m-%d %H:%M")
            if r.mtime_epoch
            else "unknown"
        )
        title = r.title if len(r.title) <= 55 else r.title[:52] + "..."
        print(
            f"{cyan(r.conversation_id):<38}  {r.step_count:>5}  "
            f"{human_size(r.total_bytes):>9}  {mod_disp:<19}  {title}"
        )
    return 0


def _default_archive_name() -> str:
    host = re_sanitize(socket.gethostname() or "device")
    ts = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    return f"agy-conversations-{host}-{ts}.zip"


def re_sanitize(name: str) -> str:
    cleaned = "".join(ch if ch.isalnum() or ch in "-_" else "-" for ch in name)
    return cleaned.strip("-_") or "device"


def _copy_tree_with_mtimes(
    src_dir: Path, dst_dir: Path, archive_root: Path, file_mtimes: Dict[str, float]
) -> None:
    for root, dirs, files in os.walk(src_dir):
        dirs.sort()
        files.sort()
        rel_root = Path(root).relative_to(src_dir)
        target_root = dst_dir / rel_root
        target_root.mkdir(parents=True, exist_ok=True)
        for fn in files:
            src_file = Path(root) / fn
            if src_file.is_symlink():
                continue
            dst_file = target_root / fn
            shutil.copy2(src_file, dst_file)
            rel_arc = dst_file.relative_to(archive_root).as_posix()
            file_mtimes[rel_arc] = src_file.stat().st_mtime


def _filter_history_jsonl(
    src_history: Path, dst_history: Path, selected_ids: Set[str]
) -> int:
    if not src_history.is_file():
        return 0
    kept_lines: List[str] = []
    with src_history.open("r", encoding="utf-8", errors="replace") as f:
        for line in f:
            stripped = line.strip()
            if not stripped:
                continue
            try:
                obj = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            cid = obj.get("conversationId")
            if cid in selected_ids:
                kept_lines.append(json.dumps(obj, ensure_ascii=False))
    if kept_lines:
        dst_history.write_text("\n".join(kept_lines) + "\n", encoding="utf-8")
    return len(kept_lines)


def _filter_jetbox_proto(
    src_pb: Path, dst_pb: Path, selected_ids: Set[str]
) -> int:
    if not src_pb.is_file():
        return 0
    raw = src_pb.read_bytes()
    entries, _ = parse_jetbox_proto(raw)
    filtered = {cid: chunk for cid, chunk in entries.items() if cid in selected_ids}
    if filtered:
        dst_pb.write_bytes(build_jetbox_proto(filtered, []))
    return len(filtered)


def cmd_backup(args: argparse.Namespace) -> int:
    data_dir = resolve_data_dir(args.data_dir)
    if not data_dir.exists():
        print(f"Error: Antigravity CLI data directory not found: {data_dir}", file=sys.stderr)
        return 1

    records = discover_conversations(data_dir)
    if not records:
        print(f"No conversations found in {data_dir}", file=sys.stderr)
        return 1

    by_id = {r.conversation_id: r for r in records}
    selected_ids = resolve_id_filters([r.conversation_id for r in records], args.id)
    selected_set = set(selected_ids)

    archive_path = Path(args.output or _default_archive_name()).expanduser().resolve()

    if args.dry_run:
        est_size = sum(by_id[cid].total_bytes for cid in selected_ids)
        print(
            f"{bold('[dry-run]')} Would back up {len(selected_ids)} conversation(s) "
            f"({human_size(est_size)} uncompressed) -> {archive_path}"
        )
        for cid in selected_ids:
            print(f"  - {cid}  {by_id[cid].title}")
        return 0

    file_mtimes: Dict[str, float] = {}
    conv_manifest: List[Dict[str, Any]] = []

    with tempfile.TemporaryDirectory(prefix="agy-backup-") as tmp:
        stage = Path(tmp)
        (stage / "conversations").mkdir(parents=True, exist_ok=True)
        (stage / "brain").mkdir(parents=True, exist_ok=True)
        (stage / "annotations").mkdir(parents=True, exist_ok=True)

        for cid in selected_ids:
            rec = by_id[cid]
            db_sha256 = ""
            if rec.db_path and rec.db_path.is_file():
                dst_db = stage / "conversations" / f"{cid}.db"
                sqlite_safe_snapshot(rec.db_path, dst_db)
                mtime = rec.db_path.stat().st_mtime
                os.utime(dst_db, (mtime, mtime))
                file_mtimes[f"conversations/{cid}.db"] = mtime
                db_sha256 = sha256_file(dst_db)

            if rec.brain_path and rec.brain_path.is_dir():
                _copy_tree_with_mtimes(
                    rec.brain_path, stage / "brain" / cid, stage, file_mtimes
                )

            if rec.annotation_path and rec.annotation_path.is_file():
                dst_ann = stage / "annotations" / f"{cid}.pbtxt"
                shutil.copy2(rec.annotation_path, dst_ann)
                file_mtimes[f"annotations/{cid}.pbtxt"] = rec.annotation_path.stat().st_mtime

            conv_manifest.append(
                {
                    "id": cid,
                    "title": rec.title,
                    "step_count": rec.step_count,
                    "last_modified_time": rec.last_modified_time,
                    "workspace_uris": rec.workspace_uris,
                    "db_sha256": db_sha256,
                    "mtime": rec.mtime_epoch,
                    "size_bytes": rec.total_bytes,
                }
            )

        src_summaries = data_dir / SUMMARIES_DB_NAME
        if src_summaries.is_file():
            _create_filtered_summaries_db(
                src_summaries, stage / SUMMARIES_DB_NAME, selected_set
            )

        history_count = _filter_history_jsonl(
            data_dir / HISTORY_NAME, stage / HISTORY_NAME, selected_set
        )
        jetbox_count = _filter_jetbox_proto(
            data_dir / JETBOX_PB_NAME, stage / JETBOX_PB_NAME, selected_set
        )

        has_settings = False
        if args.include_settings:
            settings_dir = stage / "settings"
            settings_dir.mkdir(parents=True, exist_ok=True)
            for fname in (SETTINGS_NAME, JETSKI_STATE_NAME):
                src_f = data_dir / fname
                if src_f.is_file():
                    shutil.copy2(src_f, settings_dir / fname)
                    file_mtimes[f"settings/{fname}"] = src_f.stat().st_mtime
                    has_settings = True
            src_implicit = data_dir / "implicit"
            if src_implicit.is_dir():
                _copy_tree_with_mtimes(
                    src_implicit, settings_dir / "implicit", stage, file_mtimes
                )
                has_settings = True

        manifest = {
            "format_version": FORMAT_VERSION,
            "created_at": datetime.datetime.now(tz=datetime.timezone.utc).isoformat(),
            "source_os": platform.system(),
            "source_platform": sys.platform,
            "source_hostname": socket.gethostname(),
            "source_home": str(Path.home()),
            "source_data_dir": str(data_dir),
            "conversation_count": len(conv_manifest),
            "history_entry_count": history_count,
            "jetbox_entry_count": jetbox_count,
            "has_settings": has_settings,
            "conversations": conv_manifest,
            "file_mtimes": file_mtimes,
        }
        (stage / MANIFEST_NAME).write_text(
            json.dumps(manifest, indent=2), encoding="utf-8"
        )

        _write_archive_from_dir(stage, archive_path)

    archive_bytes = archive_path.stat().st_size
    print(
        f"{green('Backup complete:')} {archive_path} "
        f"({len(conv_manifest)} conversation(s), {human_size(archive_bytes)})"
    )
    return 0


def cmd_inspect(args: argparse.Namespace) -> int:
    archive_path = Path(args.archive).expanduser().resolve()
    if not archive_path.is_file():
        print(f"Error: archive not found: {archive_path}", file=sys.stderr)
        return 1

    manifest = _read_manifest_from_archive(archive_path)
    if args.json:
        print(json.dumps(manifest, indent=2))
        return 0

    print(f"{bold('Archive:')}      {archive_path} ({human_size(archive_path.stat().st_size)})")
    print(f"{bold('Created at:')}   {manifest.get('created_at', 'unknown')}")
    print(
        f"{bold('Source host:')}  {manifest.get('source_hostname', '?')} "
        f"({manifest.get('source_os', '?')}, home={manifest.get('source_home', '?')})"
    )
    print(
        f"{bold('Contents:')}     {manifest.get('conversation_count', 0)} conversation(s), "
        f"settings={'yes' if manifest.get('has_settings') else 'no'}"
    )

    convs = manifest.get("conversations", [])
    if convs:
        print(f"\n{dim('ID'):<38}  {dim('STEPS'):>5}  {dim('SIZE'):>9}  {dim('TITLE')}")
        for c in convs:
            title = c.get("title", "(untitled)")
            if len(title) > 55:
                title = title[:52] + "..."
            print(
                f"{cyan(c['id']):<38}  {c.get('step_count', 0):>5}  "
                f"{human_size(int(c.get('size_bytes', 0))):>9}  {title}"
            )
    return 0


def _merge_history_jsonl(
    src_history: Path,
    dst_history: Path,
    restore_ids: Set[str],
    mappings: Sequence[Tuple[str, str]],
) -> int:
    if not src_history.is_file():
        return 0

    existing_keys: Set[Tuple[str, Any, str]] = set()
    existing_lines: List[str] = []
    if dst_history.is_file():
        with dst_history.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                s = line.rstrip("\n")
                if not s:
                    continue
                existing_lines.append(s)
                try:
                    obj = json.loads(s)
                    existing_keys.add(
                        (
                            str(obj.get("conversationId", "")),
                            obj.get("timestamp"),
                            str(obj.get("display", "")),
                        )
                    )
                except json.JSONDecodeError:
                    pass

    added = 0
    with src_history.open("r", encoding="utf-8", errors="replace") as f:
        for line in f:
            s = line.strip()
            if not s:
                continue
            try:
                obj = json.loads(s)
            except json.JSONDecodeError:
                continue
            cid = str(obj.get("conversationId", ""))
            if cid not in restore_ids:
                continue
            if mappings and isinstance(obj.get("workspace"), str):
                obj["workspace"] = _remap_single_path(obj["workspace"], mappings)
            key = (cid, obj.get("timestamp"), str(obj.get("display", "")))
            if key in existing_keys:
                continue
            existing_keys.add(key)
            existing_lines.append(json.dumps(obj, ensure_ascii=False))
            added += 1

    if added > 0 or not dst_history.exists():
        dst_history.parent.mkdir(parents=True, exist_ok=True)
        tmp = dst_history.with_name(f".{dst_history.name}.tmp-{os.getpid()}")
        tmp.write_text(
            ("\n".join(existing_lines) + "\n") if existing_lines else "",
            encoding="utf-8",
        )
        os.replace(tmp, dst_history)
    return added


def _merge_jetbox_proto(
    src_pb: Path, dst_pb: Path, restore_ids: Set[str]
) -> int:
    if not src_pb.is_file() or not restore_ids:
        return 0
    src_entries, _ = parse_jetbox_proto(src_pb.read_bytes())
    to_merge = {cid: chunk for cid, chunk in src_entries.items() if cid in restore_ids}
    if not to_merge:
        return 0

    if dst_pb.is_file():
        dst_entries, other_chunks = parse_jetbox_proto(dst_pb.read_bytes())
    else:
        dst_entries, other_chunks = {}, []

    dst_entries.update(to_merge)
    merged = build_jetbox_proto(dst_entries, other_chunks)
    tmp = dst_pb.with_name(f".{dst_pb.name}.tmp-{os.getpid()}")
    tmp.write_bytes(merged)
    os.replace(tmp, dst_pb)
    return len(to_merge)


def _build_path_mappings(
    args: argparse.Namespace, manifest: Dict[str, Any]
) -> List[Tuple[str, str]]:
    mappings: List[Tuple[str, str]] = []
    if args.remap_home:
        src_home = manifest.get("source_home")
        if src_home:
            mappings.append((str(src_home), str(Path.home())))
    for spec in args.remap_workspace or []:
        if "=" not in spec:
            raise SystemExit(
                f"Error: --remap-workspace must be OLD=NEW, got {spec!r}"
            )
        old_p, new_p = spec.split("=", 1)
        mappings.append((old_p, new_p))
    return mappings


def cmd_restore(args: argparse.Namespace) -> int:
    archive_path = Path(args.archive).expanduser().resolve()
    if not archive_path.is_file():
        print(f"Error: archive not found: {archive_path}", file=sys.stderr)
        return 1

    data_dir = resolve_data_dir(args.data_dir)
    manifest = _read_manifest_from_archive(archive_path)
    convs = manifest.get("conversations", [])
    avail_ids = [c["id"] for c in convs]
    if not avail_ids:
        print("Archive contains 0 conversations.", file=sys.stderr)
        return 1

    target_ids = resolve_id_filters(avail_ids, args.id)
    mappings = _build_path_mappings(args, manifest)
    file_mtimes: Dict[str, float] = manifest.get("file_mtimes", {})
    by_id = {c["id"]: c for c in convs}

    conv_dir = data_dir / "conversations"
    brain_dir = data_dir / "brain"
    ann_dir = data_dir / "annotations"

    to_restore: List[str] = []
    skipped: List[str] = []
    overwritten: List[str] = []

    for cid in target_ids:
        exists = (conv_dir / f"{cid}.db").exists() or (brain_dir / cid).exists()
        if exists and args.on_conflict == "skip":
            skipped.append(cid)
        else:
            to_restore.append(cid)
            if exists:
                overwritten.append(cid)

    if args.dry_run:
        print(
            f"{bold('[dry-run]')} Target: {data_dir} | "
            f"restore={len(to_restore)}, overwrite={len(overwritten)}, skip={len(skipped)}"
        )
        for cid in to_restore:
            tag = yellow("overwrite") if cid in overwritten else green("restore")
            print(f"  [{tag}] {cid}  {by_id[cid].get('title', '(untitled)')}")
        for cid in skipped:
            print(f"  [{dim('skip')}]      {cid}  {by_id[cid].get('title', '(untitled)')}")
        return 0

    if not to_restore and not args.restore_settings:
        print(
            f"Nothing to restore ({len(skipped)} existing conversation(s) skipped; "
            f"use --on-conflict overwrite to replace them)."
        )
        return 0

    data_dir.mkdir(parents=True, exist_ok=True)
    conv_dir.mkdir(parents=True, exist_ok=True)
    brain_dir.mkdir(parents=True, exist_ok=True)
    ann_dir.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="agy-restore-") as tmp:
        stage = Path(tmp)
        _extract_archive_safely(archive_path, stage)

        # Verify DB SHA-256 checksums before applying changes
        for cid in to_restore:
            expected_sha = by_id[cid].get("db_sha256")
            src_db = stage / "conversations" / f"{cid}.db"
            if expected_sha and src_db.is_file():
                actual_sha = sha256_file(src_db)
                if actual_sha != expected_sha:
                    raise SystemExit(
                        f"Checksum mismatch for {cid}.db (expected {expected_sha}, got {actual_sha})."
                    )

        for cid in to_restore:
            # 1. Conversation SQLite DB (+ remove stale WAL/SHM on target)
            src_db = stage / "conversations" / f"{cid}.db"
            if src_db.is_file():
                dst_db = conv_dir / f"{cid}.db"
                for suffix in (".db-wal", ".db-shm"):
                    stale = conv_dir / f"{cid}{suffix}"
                    if stale.exists():
                        stale.unlink()
                shutil.copy2(src_db, dst_db)
                mtime = file_mtimes.get(f"conversations/{cid}.db") or by_id[cid].get("mtime")
                if mtime:
                    os.utime(dst_db, (float(mtime), float(mtime)))

            # 2. Brain directory
            src_brain = stage / "brain" / cid
            if src_brain.is_dir():
                dst_brain = brain_dir / cid
                if dst_brain.exists():
                    shutil.rmtree(dst_brain)
                shutil.copytree(src_brain, dst_brain)
                for root, _, files in os.walk(dst_brain):
                    for fn in files:
                        fp = Path(root) / fn
                        rel_key = f"brain/{cid}/{fp.relative_to(dst_brain).as_posix()}"
                        mtime = file_mtimes.get(rel_key)
                        if mtime:
                            os.utime(fp, (float(mtime), float(mtime)))

            # 3. Annotation file
            src_ann = stage / "annotations" / f"{cid}.pbtxt"
            if src_ann.is_file():
                dst_ann = ann_dir / f"{cid}.pbtxt"
                shutil.copy2(src_ann, dst_ann)
                mtime = file_mtimes.get(f"annotations/{cid}.pbtxt")
                if mtime:
                    os.utime(dst_ann, (float(mtime), float(mtime)))

        restore_set = set(to_restore)
        if to_restore:
            # 4. Merge conversation_summaries.db
            merge_summaries_db(
                data_dir / SUMMARIES_DB_NAME,
                stage / SUMMARIES_DB_NAME,
                to_restore,
                mappings,
            )
            # 5. Merge history.jsonl
            _merge_history_jsonl(
                stage / HISTORY_NAME,
                data_dir / HISTORY_NAME,
                restore_set,
                mappings,
            )
            # 6. Merge jetbox_summaries_proto.pb
            _merge_jetbox_proto(
                stage / JETBOX_PB_NAME,
                data_dir / JETBOX_PB_NAME,
                restore_set,
            )

        # 7. Optional settings restore
        if args.restore_settings:
            src_settings = stage / "settings"
            if src_settings.is_dir():
                for fname in (SETTINGS_NAME, JETSKI_STATE_NAME):
                    sf = src_settings / fname
                    if sf.is_file():
                        shutil.copy2(sf, data_dir / fname)
                src_imp = src_settings / "implicit"
                if src_imp.is_dir():
                    dst_imp = data_dir / "implicit"
                    dst_imp.mkdir(parents=True, exist_ok=True)
                    for pb in src_imp.glob("*.pb"):
                        shutil.copy2(pb, dst_imp / pb.name)

    print(
        f"{green('Restore complete:')} {len(to_restore)} restored "
        f"({len(overwritten)} overwritten), {len(skipped)} skipped -> {data_dir}"
    )
    if to_restore:
        print(
            f"Run {cyan('agy conversations list')} or "
            f"{cyan(f'agy --conversation {to_restore[0]}')} to verify."
        )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agy-backup",
        description="OS-agnostic backup and restoration CLI for Antigravity CLI (agy) conversations.",
    )
    parser.add_argument(
        "--data-dir",
        help="Path to Antigravity CLI data dir (default: ~/.gemini/antigravity-cli or $ANTIGRAVITY_CLI_DATA_DIR)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # list
    p_list = sub.add_parser("list", help="List local Antigravity CLI conversations")
    p_list.add_argument("-s", "--search", help="Filter by ID, title, or workspace URI")
    p_list.add_argument("--json", action="store_true", help="Output JSON")
    p_list.set_defaults(func=cmd_list)

    # backup
    p_bak = sub.add_parser(
        "backup", help="Back up conversations into a portable .zip or .tar.gz archive"
    )
    p_bak.add_argument(
        "output",
        nargs="?",
        help="Output archive path (.zip default, or .tar.gz/.tgz). Auto-named if omitted.",
    )
    p_bak.add_argument(
        "--id",
        action="append",
        help="Conversation ID or unique prefix to back up (repeatable; defaults to all)",
    )
    p_bak.add_argument(
        "--include-settings",
        action="store_true",
        help="Also include settings.json, jetski_state.pbtxt, and implicit/",
    )
    p_bak.add_argument(
        "--dry-run", action="store_true", help="Preview conversations to be backed up"
    )
    p_bak.set_defaults(func=cmd_backup)

    # inspect
    p_ins = sub.add_parser("inspect", help="Inspect contents of a backup archive")
    p_ins.add_argument("archive", help="Path to backup .zip or .tar.gz archive")
    p_ins.add_argument("--json", action="store_true", help="Output JSON manifest")
    p_ins.set_defaults(func=cmd_inspect)

    # restore
    p_res = sub.add_parser(
        "restore", help="Restore conversations from a backup archive (merges safely)"
    )
    p_res.add_argument("archive", help="Path to backup .zip or .tar.gz archive")
    p_res.add_argument(
        "--id",
        action="append",
        help="Conversation ID or unique prefix to restore (repeatable; defaults to all)",
    )
    p_res.add_argument(
        "--on-conflict",
        choices=("skip", "overwrite"),
        default="skip",
        help="What to do if a conversation ID already exists on this device (default: skip)",
    )
    p_res.add_argument(
        "--remap-home",
        action="store_true",
        help="Remap source device home directory to current user's home in workspace URIs and history",
    )
    p_res.add_argument(
        "--remap-workspace",
        action="append",
        metavar="OLD=NEW",
        help="Remap a workspace path prefix (repeatable, e.g. /home/alice=C:\\Users\\alice)",
    )
    p_res.add_argument(
        "--restore-settings",
        action="store_true",
        help="Restore settings.json, jetski_state.pbtxt, and implicit/ if included in archive",
    )
    p_res.add_argument(
        "--dry-run", action="store_true", help="Preview restore actions without modifying disk"
    )
    p_res.set_defaults(func=cmd_restore)

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
