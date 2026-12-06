import os
import sqlite3
import stat
import tempfile
import unittest
from contextlib import chdir, closing
from pathlib import Path
from unittest.mock import patch

from lectro.database import connect_database
from lectro.storage import Store


def mode(path):
    return stat.S_IMODE(path.stat().st_mode)


@unittest.skipUnless(os.name == "posix", "POSIX file modes")
class DatabasePermissionsTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def test_new_standalone_database_and_wal_are_private(self):
        previous_mask = os.umask(0o022)
        self.addCleanup(os.umask, previous_mask)
        with chdir(self.root):
            db = Path("data/lectro.sqlite3")
            with closing(Store(str(db))):
                self.assertEqual(mode(db.parent), 0o700)
                for suffix in ("", "-wal", "-shm"):
                    self.assertEqual(mode(Path(str(db) + suffix)), 0o600)

    def test_upgrade_protects_existing_database_and_live_journals(self):
        with chdir(self.root):
            db = Path("data/lectro.sqlite3")
            db.parent.mkdir()
            db.parent.chmod(0o755)
            with closing(sqlite3.connect(db)) as existing:
                existing.execute("PRAGMA journal_mode=WAL")
                existing.execute("CREATE TABLE example (value TEXT)")
                with existing:
                    existing.execute("INSERT INTO example VALUES ('preserved')")
                files = [Path(str(db) + suffix) for suffix in ("", "-wal", "-shm")]
                for file in files:
                    file.chmod(0o644)
                with closing(Store(str(db))):
                    self.assertEqual(mode(db.parent), 0o700)
                    self.assertEqual([mode(file) for file in files], [0o600] * 3)
                self.assertEqual(existing.execute("SELECT value FROM example").fetchone(), ("preserved",))

    def test_custom_parent_is_preserved_and_existing_rollback_journal_is_private(self):
        self.root.chmod(0o755)
        db = self.root / "custom.sqlite3"
        with closing(sqlite3.connect(db)) as existing:
            existing.execute("CREATE TABLE example (value TEXT)")
            with existing:
                existing.execute("INSERT INTO example VALUES ('pending')")
                journal = Path(str(db) + "-journal")
                journal.chmod(0o644)
                with closing(connect_database(db)):
                    self.assertEqual(mode(journal), 0o600)
                    self.assertEqual(mode(self.root), 0o755)
            self.assertEqual(existing.execute("SELECT value FROM example").fetchone(), ("pending",))

    def test_special_memory_database_uses_no_files(self):
        with chdir(self.root), closing(Store(":memory:")) as store:
            self.assertEqual(store.courses(), [])
            self.assertEqual(list(self.root.iterdir()), [])

    def test_unsafe_custom_directory_is_preserved_and_database_is_not_created(self):
        self.root.chmod(0o777)
        db = self.root / "custom.sqlite3"
        with self.assertRaises(PermissionError):
            connect_database(db)
        self.assertEqual(mode(self.root), 0o777)
        self.assertFalse(db.exists())

    def test_foreign_owned_custom_directory_is_rejected_before_creating_database(self):
        db = self.root / "custom.sqlite3"
        fields = list(self.root.stat())
        fields[stat.ST_UID] = os.geteuid() + 1
        fields[stat.ST_MODE] = stat.S_IFDIR | 0o755
        with patch.object(Path, "stat", return_value=os.stat_result(fields)):
            with self.assertRaises(PermissionError):
                connect_database(db)
        self.assertFalse(db.exists())
