import json
import os
import sqlite3
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import agy_backup  # noqa: E402


def _make_varint(val: int) -> bytes:
    return agy_backup._encode_varint(val)


def _make_jetbox_entry(cid: str, payload_extra: bytes = b"\x12\x05hello") -> bytes:
    cid_bytes = cid.encode("utf-8")
    inner = b"\x0a" + _make_varint(len(cid_bytes)) + cid_bytes + payload_extra
    return b"\x0a" + _make_varint(len(inner)) + inner


def _create_mock_data_dir(root: Path, conversations: list[dict]) -> None:
    (root / "conversations").mkdir(parents=True, exist_ok=True)
    (root / "brain").mkdir(parents=True, exist_ok=True)
    (root / "annotations").mkdir(parents=True, exist_ok=True)

    sum_db = root / "conversation_summaries.db"
    con = sqlite3.connect(str(sum_db))
    con.executescript(
        """
        CREATE TABLE `conversation_summaries` (
            `conversation_id` text,
            `title` text NOT NULL DEFAULT "",
            `preview` text NOT NULL DEFAULT "",
            `step_count` integer NOT NULL DEFAULT 0,
            `last_modified_time` datetime NOT NULL,
            `workspace_uris` text NOT NULL,
            `status` text NOT NULL DEFAULT "",
            `source` text NOT NULL DEFAULT "",
            `project_id` text NOT NULL DEFAULT "",
            `agent_name` text NOT NULL DEFAULT "",
            `parent_conversation_id` text NOT NULL DEFAULT "",
            `nesting_depth` integer NOT NULL DEFAULT 0,
            `battle_id` text NOT NULL DEFAULT "",
            `winning_conversation_id` text NOT NULL DEFAULT "",
            `not_fully_idle` numeric NOT NULL DEFAULT false,
            `killed` numeric NOT NULL DEFAULT false,
            `last_user_input_time` datetime NOT NULL,
            `last_user_input_step_index` integer NOT NULL DEFAULT -1,
            `app_data_dir` text NOT NULL DEFAULT "",
            `raw_summary` blob,
            `group_id` text NOT NULL DEFAULT "",
            PRIMARY KEY (`conversation_id`)
        );
        CREATE INDEX `idx_conversation_summaries_last_modified_time`
            ON `conversation_summaries`(`last_modified_time`);
        CREATE TABLE search_schema_version (version INTEGER PRIMARY KEY);
        INSERT INTO search_schema_version(version) VALUES (1);
        CREATE VIRTUAL TABLE conversations_fts USING fts5(
            conversation_id UNINDEXED,
            chunk_index UNINDEXED,
            chunk_first_step UNINDEXED,
            chunk_last_step UNINDEXED,
            last_modified_time UNINDEXED,
            step_count UNINDEXED,
            last_step_created_at UNINDEXED,
            archived UNINDEXED,
            user_step_byte_offsets UNINDEXED,
            agent_step_byte_offsets UNINDEXED,
            title,
            workspace,
            project,
            user_body,
            agent_body
        );
        CREATE TABLE conversation_parents (
            conversation_id TEXT PRIMARY KEY,
            parent_id TEXT NOT NULL
        ) WITHOUT ROWID;
        """
    )

    history_lines = []
    jetbox_chunks = []

    for c in conversations:
        cid = c["id"]
        # Conversation DB with WAL mode enabled
        cdb_path = root / "conversations" / f"{cid}.db"
        cdb = sqlite3.connect(str(cdb_path))
        cdb.execute("PRAGMA journal_mode=WAL")
        cdb.execute(
            "CREATE TABLE steps (idx integer PRIMARY KEY, content text)"
        )
        cdb.execute("INSERT INTO steps (idx, content) VALUES (0, ?)", (c["title"],))
        cdb.commit()
        cdb.close()

        if "mtime" in c:
            os.utime(cdb_path, (c["mtime"], c["mtime"]))

        # Brain files
        bdir = root / "brain" / cid / ".system_generated" / "logs"
        bdir.mkdir(parents=True, exist_ok=True)
        (bdir / "transcript.jsonl").write_text(
            json.dumps({"step_index": 0, "content": c["title"]}) + "\n",
            encoding="utf-8",
        )

        # Annotation
        (root / "annotations" / f"{cid}.pbtxt").write_text(
            f'title:"{c["title"]}"\n', encoding="utf-8"
        )

        # Summaries row
        con.execute(
            """
            INSERT INTO conversation_summaries (
                conversation_id, title, step_count, last_modified_time,
                workspace_uris, status, not_fully_idle, last_user_input_time,
                app_data_dir, raw_summary
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'antigravity-cli', ?)
            """,
            (
                cid,
                c["title"],
                c.get("steps", 1),
                c.get("last_modified_time", "2026-12-01T10:00:00Z"),
                json.dumps(c.get("workspace_uris", ["file:///home/alice/proj"])),
                c.get("status", "CASCADE_RUN_STATUS_IDLE"),
                c.get("not_fully_idle", 0),
                "2026-12-01T10:00:00Z",
                b"dummy-proto",
            ),
        )
        con.execute(
            """
            INSERT INTO conversations_fts (
                conversation_id, title, workspace, project, user_body, agent_body
            ) VALUES (?, ?, 'proj', 'CLI', ?, 'ok')
            """,
            (cid, c["title"], c["title"]),
        )
        if c.get("parent_id"):
            con.execute(
                "INSERT INTO conversation_parents (conversation_id, parent_id) VALUES (?, ?)",
                (cid, c["parent_id"]),
            )

        history_lines.append(
            json.dumps(
                {
                    "display": c["title"],
                    "timestamp": 1700000000000,
                    "workspace": c.get("history_workspace", "/home/alice/proj"),
                    "conversationId": cid,
                }
            )
        )
        jetbox_chunks.append(_make_jetbox_entry(cid))

    con.commit()
    con.close()

    (root / "history.jsonl").write_text(
        "\n".join(history_lines) + "\n", encoding="utf-8"
    )
    (root / "jetbox_summaries_proto.pb").write_bytes(b"".join(jetbox_chunks))


class AgyBackupTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_zip_backup_and_fresh_restore(self) -> None:
        src = self.tmp_path / "src_cli"
        dst = self.tmp_path / "dst_cli"
        archive = self.tmp_path / "backup.zip"

        cid1 = "11111111-1111-1111-1111-111111111111"
        cid2 = "22222222-2222-2222-2222-222222222222"
        _create_mock_data_dir(
            src,
            [
                {
                    "id": cid1,
                    "title": "First Chat",
                    "steps": 12,
                    "mtime": 1730000000.0,
                    "status": "CASCADE_RUN_STATUS_RUNNING",
                    "not_fully_idle": 1,
                },
                {
                    "id": cid2,
                    "title": "Child Chat",
                    "steps": 4,
                    "mtime": 1730001000.0,
                    "parent_id": cid1,
                },
            ],
        )

        # Keep cid1 open in WAL mode with an uncommitted/uncheckpointed WAL write
        live_con = sqlite3.connect(str(src / "conversations" / f"{cid1}.db"))
        live_con.execute("INSERT INTO steps (idx, content) VALUES (1, 'live-wal-step')")
        live_con.commit()
        try:
            rc = agy_backup.main(["--data-dir", str(src), "backup", str(archive)])
            self.assertEqual(rc, 0)
        finally:
            live_con.close()

        self.assertTrue(archive.is_file())
        rc = agy_backup.main(["inspect", str(archive)])
        self.assertEqual(rc, 0)

        rc = agy_backup.main(["--data-dir", str(dst), "restore", str(archive)])
        self.assertEqual(rc, 0)

        # Verify WAL transaction was captured into restored DB
        rcon = sqlite3.connect(str(dst / "conversations" / f"{cid1}.db"))
        rows = rcon.execute("SELECT idx, content FROM steps ORDER BY idx").fetchall()
        rcon.close()
        self.assertEqual(rows, [(0, "First Chat"), (1, "live-wal-step")])

        # Verify mtime preserved
        self.assertAlmostEqual(
            (dst / "conversations" / f"{cid2}.db").stat().st_mtime,
            1730001000.0,
            delta=1.0,
        )

        # Verify summaries merged & running status normalized to idle
        scon = sqlite3.connect(str(dst / "conversation_summaries.db"))
        row = scon.execute(
            "SELECT title, status, not_fully_idle FROM conversation_summaries WHERE conversation_id = ?",
            (cid1,),
        ).fetchone()
        self.assertEqual(row, ("First Chat", "CASCADE_RUN_STATUS_IDLE", 0))
        fts_cnt = scon.execute(
            "SELECT count(*) FROM conversations_fts WHERE conversations_fts MATCH 'First'"
        ).fetchone()[0]
        self.assertEqual(fts_cnt, 1)
        parent = scon.execute(
            "SELECT parent_id FROM conversation_parents WHERE conversation_id = ?",
            (cid2,),
        ).fetchone()
        self.assertEqual(parent, (cid1,))
        scon.close()

        # Verify jetbox proto restored
        entries, _ = agy_backup.parse_jetbox_proto(
            (dst / "jetbox_summaries_proto.pb").read_bytes()
        )
        self.assertEqual(set(entries.keys()), {cid1, cid2})

    def test_targz_merge_on_existing_device_and_conflicts(self) -> None:
        src = self.tmp_path / "src_cli"
        dst = self.tmp_path / "dst_cli"
        archive = self.tmp_path / "backup.tar.gz"

        cid1 = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
        cid2 = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
        cid_existing = "cccccccc-cccc-cccc-cccc-cccccccccccc"

        _create_mock_data_dir(
            src,
            [
                {"id": cid1, "title": "Migrated One"},
                {"id": cid2, "title": "Migrated Two"},
            ],
        )
        _create_mock_data_dir(
            dst,
            [
                {"id": cid1, "title": "Existing Local Version"},
                {"id": cid_existing, "title": "Device Only Chat"},
            ],
        )

        # Selective backup of both via prefix
        rc = agy_backup.main(
            ["--data-dir", str(src), "backup", str(archive), "--id", "aaaa", "--id", "bbbb"]
        )
        self.assertEqual(rc, 0)

        # Default restore skips cid1, restores cid2, preserves cid_existing
        rc = agy_backup.main(["--data-dir", str(dst), "restore", str(archive)])
        self.assertEqual(rc, 0)

        scon = sqlite3.connect(str(dst / "conversation_summaries.db"))
        titles = dict(
            scon.execute("SELECT conversation_id, title FROM conversation_summaries").fetchall()
        )
        scon.close()
        self.assertEqual(titles[cid1], "Existing Local Version")
        self.assertEqual(titles[cid2], "Migrated Two")
        self.assertEqual(titles[cid_existing], "Device Only Chat")

        # Overwrite mode replaces cid1
        rc = agy_backup.main(
            [
                "--data-dir",
                str(dst),
                "restore",
                str(archive),
                "--on-conflict",
                "overwrite",
            ]
        )
        self.assertEqual(rc, 0)

        scon = sqlite3.connect(str(dst / "conversation_summaries.db"))
        titles = dict(
            scon.execute("SELECT conversation_id, title FROM conversation_summaries").fetchall()
        )
        scon.close()
        self.assertEqual(titles[cid1], "Migrated One")
        self.assertEqual(titles[cid_existing], "Device Only Chat")

        # History deduplicated and preserved
        hist_lines = [
            json.loads(line)
            for line in (dst / "history.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        hist_cids = {h["conversationId"] for h in hist_lines}
        self.assertEqual(hist_cids, {cid1, cid2, cid_existing})

    def test_cross_os_workspace_remapping(self) -> None:
        src = self.tmp_path / "src_cli"
        dst = self.tmp_path / "dst_cli"
        archive = self.tmp_path / "cross_os.zip"

        cid = "dddddddd-dddd-dddd-dddd-dddddddddddd"
        _create_mock_data_dir(
            src,
            [
                {
                    "id": cid,
                    "title": "Cross OS Chat",
                    "workspace_uris": ["file:///home/alice/Projects/app"],
                    "history_workspace": "/home/alice/Projects/app",
                }
            ],
        )

        agy_backup.main(["--data-dir", str(src), "backup", str(archive)])
        agy_backup.main(
            [
                "--data-dir",
                str(dst),
                "restore",
                str(archive),
                "--remap-workspace",
                r"/home/alice=C:\Users\alice",
            ]
        )

        scon = sqlite3.connect(str(dst / "conversation_summaries.db"))
        uris = scon.execute(
            "SELECT workspace_uris FROM conversation_summaries WHERE conversation_id = ?",
            (cid,),
        ).fetchone()[0]
        scon.close()
        self.assertEqual(json.loads(uris), ["file:///C:/Users/alice/Projects/app"])

        hist = json.loads((dst / "history.jsonl").read_text(encoding="utf-8").strip())
        self.assertEqual(hist["workspace"], r"C:\Users\alice\Projects\app")

    def test_zip_slip_rejected(self) -> None:
        bad_zip = self.tmp_path / "evil.zip"
        with zipfile.ZipFile(bad_zip, "w") as zf:
            zf.writestr("../../evil.txt", "pwned")
        with self.assertRaises(ValueError):
            agy_backup._extract_archive_safely(bad_zip, self.tmp_path / "out")

    def test_settings_backup_and_restore(self) -> None:
        src = self.tmp_path / "src_cli"
        dst = self.tmp_path / "dst_cli"
        archive = self.tmp_path / "with_settings.zip"
        cid = "eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee"
        _create_mock_data_dir(src, [{"id": cid, "title": "Settings Chat"}])
        (src / "settings.json").write_text('{"model":"pro"}\n', encoding="utf-8")
        (src / "implicit").mkdir(exist_ok=True)
        (src / "implicit" / "imp.pb").write_bytes(b"\x01\x02\x03")

        agy_backup.main(
            ["--data-dir", str(src), "backup", str(archive), "--include-settings"]
        )
        agy_backup.main(
            ["--data-dir", str(dst), "restore", str(archive), "--restore-settings"]
        )

        self.assertEqual(
            (dst / "settings.json").read_text(encoding="utf-8"), '{"model":"pro"}\n'
        )
        self.assertEqual((dst / "implicit" / "imp.pb").read_bytes(), b"\x01\x02\x03")


if __name__ == "__main__":
    unittest.main()
