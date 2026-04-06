import os
import shutil
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock

from driver import ICloudSyncEngine, LocalMirror, SyncState
from pyicloud.exceptions import PyiCloudAPIResponseException, PyiCloudFailedLoginException


class DriverStateTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="icloud-linux-test-")
        self.mirror = LocalMirror(self.root)
        self.state = SyncState(os.path.join(self.root, "state.sqlite3"))

    def tearDown(self):
        shutil.rmtree(self.root)

    def test_mirror_read_write_truncate(self):
        self.mirror.create_file("/docs/a.txt")
        self.mirror.write("/docs/a.txt", b"hello", 0)
        self.assertEqual(self.mirror.read("/docs/a.txt", 5, 0), b"hello")

        self.mirror.truncate("/docs/a.txt", 2)
        self.assertEqual(self.mirror.read("/docs/a.txt", 10, 0), b"he")

    def test_rename_tree_preserves_old_synced_paths_for_local_rename(self):
        self.state.upsert_entry(
            {
                "path": "/docs",
                "type": "folder",
                "parent_path": "/",
                "hydrated": True,
                "dirty": False,
                "tombstone": False,
                "synced_path": "/docs",
            }
        )
        self.state.upsert_entry(
            {
                "path": "/docs/a.txt",
                "type": "file",
                "parent_path": "/docs",
                "hydrated": True,
                "dirty": False,
                "tombstone": False,
                "synced_path": "/docs/a.txt",
            }
        )

        self.state.rename_tree("/docs", "/archive", root_dirty=True)

        folder = self.state.get_entry("/archive")
        child = self.state.get_entry("/archive/a.txt")
        self.assertEqual(folder["synced_path"], "/docs")
        self.assertEqual(child["synced_path"], "/docs/a.txt")
        self.assertEqual(folder["dirty"], 1)
        self.assertEqual(child["dirty"], 0)

    def test_rename_tree_updates_synced_paths_for_remote_rename(self):
        self.state.upsert_entry(
            {
                "path": "/docs",
                "type": "folder",
                "parent_path": "/",
                "hydrated": True,
                "dirty": False,
                "tombstone": False,
                "synced_path": "/docs",
            }
        )
        self.state.upsert_entry(
            {
                "path": "/docs/a.txt",
                "type": "file",
                "parent_path": "/docs",
                "hydrated": True,
                "dirty": False,
                "tombstone": False,
                "synced_path": "/docs/a.txt",
            }
        )

        self.state.rename_tree("/docs", "/remote-docs", root_dirty=False, update_synced=True)

        folder = self.state.get_entry("/remote-docs")
        child = self.state.get_entry("/remote-docs/a.txt")
        self.assertEqual(folder["synced_path"], "/remote-docs")
        self.assertEqual(child["synced_path"], "/remote-docs/a.txt")

    def test_detach_subtree_as_conflict_clears_remote_identity(self):
        self.state.upsert_entry(
            {
                "path": "/docs",
                "type": "folder",
                "parent_path": "/",
                "remote_drivewsid": "folder-1",
                "hydrated": True,
                "dirty": True,
                "tombstone": False,
                "synced_path": "/docs",
            }
        )
        self.state.upsert_entry(
            {
                "path": "/docs/a.txt",
                "type": "file",
                "parent_path": "/docs",
                "remote_drivewsid": "file-1",
                "remote_docwsid": "doc-1",
                "remote_etag": "etag-1",
                "remote_zone": "zone",
                "hydrated": True,
                "dirty": True,
                "tombstone": False,
                "synced_path": "/docs/a.txt",
            }
        )

        self.state.detach_subtree_as_conflict("/docs", "/docs.local-conflict-123")

        folder = self.state.get_entry("/docs.local-conflict-123")
        child = self.state.get_entry("/docs.local-conflict-123/a.txt")
        self.assertIsNone(folder["remote_drivewsid"])
        self.assertIsNone(child["remote_docwsid"])
        self.assertEqual(folder["dirty"], 1)
        self.assertEqual(child["dirty"], 1)

    def test_reconcile_persistent_cache_keeps_placeholder_unhydrated(self):
        self.state.upsert_entry(
            {
                "path": "/docs/a.txt",
                "type": "file",
                "parent_path": "/docs",
                "remote_drivewsid": "file-1",
                "size": 128,
                "mtime": 123,
                "hydrated": False,
                "dirty": False,
                "tombstone": False,
                "synced_path": "/docs/a.txt",
            }
        )
        self.mirror.ensure_dir("/docs")
        self.mirror.materialize_placeholder("/docs/a.txt", 128, 123)

        api = Mock()
        api.drive.root = Mock()
        engine = ICloudSyncEngine(api, self.mirror, self.state, Mock())
        engine._reconcile_persistent_cache()

        entry = self.state.get_entry("/docs/a.txt")
        self.assertEqual(entry["hydrated"], 0)

    def test_remote_shareid_round_trips_through_state(self):
        self.state.upsert_entry(
            {
                "path": "/shared/a.txt",
                "type": "file",
                "parent_path": "/shared",
                "remote_drivewsid": "file-1",
                "remote_docwsid": "doc-1",
                "remote_etag": "etag-1",
                "remote_zone": "zone-1",
                "remote_shareid": {"share-zone": "abc"},
                "hydrated": False,
                "dirty": False,
                "tombstone": False,
                "synced_path": "/shared/a.txt",
            }
        )

        entry = self.state.get_entry("/shared/a.txt")

        self.assertEqual(entry["remote_shareid"], {"share-zone": "abc"})

    def test_existing_state_db_is_migrated_for_remote_shareid(self):
        legacy_db = os.path.join(self.root, "legacy.sqlite3")
        conn = sqlite3.connect(legacy_db)
        conn.execute(
            """
            CREATE TABLE entries (
                path TEXT PRIMARY KEY,
                type TEXT NOT NULL,
                parent_path TEXT NOT NULL,
                remote_drivewsid TEXT,
                remote_docwsid TEXT,
                remote_etag TEXT,
                remote_zone TEXT,
                size INTEGER NOT NULL DEFAULT 0,
                mtime INTEGER NOT NULL DEFAULT 0,
                hydrated INTEGER NOT NULL DEFAULT 0,
                dirty INTEGER NOT NULL DEFAULT 0,
                tombstone INTEGER NOT NULL DEFAULT 0,
                local_sha256 TEXT,
                last_synced_at INTEGER,
                synced_path TEXT
            )
            """
        )
        conn.commit()
        conn.close()

        migrated = SyncState(legacy_db)
        columns = migrated.conn.execute("PRAGMA table_info(entries)").fetchall()

        self.assertIn("remote_shareid", {column["name"] for column in columns})


class SyncEngineStartupTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="icloud-linux-test-")
        self.mirror = LocalMirror(self.root)
        self.state = SyncState(os.path.join(self.root, "state.sqlite3"))
        self.logger = Mock()
        api = Mock()
        api.drive.root = Mock()
        self.engine = ICloudSyncEngine(api, self.mirror, self.state, self.logger)
        self.engine._start_background_threads = Mock()
        self.engine._schedule_all_unhydrated = Mock()
        self.engine.initial_scan = Mock()
        self.engine._reconcile_persistent_cache = Mock()

    def tearDown(self):
        shutil.rmtree(self.root)

    def test_start_uses_persistent_cache_without_initial_scan(self):
        self.state.upsert_entry(
            {
                "path": "/docs",
                "type": "folder",
                "parent_path": "/",
                "hydrated": True,
                "dirty": False,
                "tombstone": False,
                "synced_path": "/docs",
            }
        )

        self.engine.start()

        self.engine.initial_scan.assert_not_called()
        self.engine._reconcile_persistent_cache.assert_called_once()
        self.engine._schedule_all_unhydrated.assert_called_once()
        self.engine._start_background_threads.assert_called_once()

    def test_start_performs_initial_scan_on_first_run(self):
        self.engine.start()

        self.engine.initial_scan.assert_called_once()
        self.engine._reconcile_persistent_cache.assert_not_called()
        self.engine._schedule_all_unhydrated.assert_called_once()
        self.engine._start_background_threads.assert_called_once()

    def test_failed_download_is_retried_with_backoff(self):
        self.engine.ensure_local_file = Mock(side_effect=RuntimeError("500"))
        self.engine._schedule_download_with_delay = Mock()
        self.engine.scheduled_downloads.add("/docs/a.txt")

        self.engine._download_job("/docs/a.txt")

        self.engine._schedule_download_with_delay.assert_called_once()
        args = self.engine._schedule_download_with_delay.call_args[0]
        self.assertEqual(args[0], "/docs/a.txt")
        self.assertGreater(args[1], 0)

    def test_auth_failure_is_not_retried(self):
        self.engine.ensure_local_file = Mock(
            side_effect=PyiCloudFailedLoginException("bad session")
        )
        self.engine._schedule_download_with_delay = Mock()
        self.engine.scheduled_downloads.add("/docs/a.txt")

        self.engine._download_job("/docs/a.txt")

        self.engine._schedule_download_with_delay.assert_not_called()

    def test_generic_500_auth_message_is_still_retried(self):
        self.engine.ensure_local_file = Mock(
            side_effect=PyiCloudAPIResponseException(
                "Authentication required for Account.",
                500,
            )
        )
        self.engine._schedule_download_with_delay = Mock()
        self.engine.scheduled_downloads.add("/docs/a.txt")

        self.engine._download_job("/docs/a.txt")

        self.engine._schedule_download_with_delay.assert_called_once()

    def test_schedule_download_ignores_executor_shutdown_race(self):
        self.engine.executor.submit = Mock(side_effect=RuntimeError("cannot schedule new futures after interpreter shutdown"))

        self.engine._schedule_download_with_delay("/docs/a.txt", 0)

        self.assertNotIn("/docs/a.txt", self.engine.scheduled_downloads)

    def test_node_from_entry_reuses_persisted_file_metadata(self):
        shareid = {"share-zone": "abc"}
        node = self.engine._node_from_entry(
            {
                "path": "/docs/a.txt",
                "type": "file",
                "remote_drivewsid": "file-1",
                "remote_docwsid": "doc-1",
                "remote_etag": "etag-1",
                "remote_zone": "zone-1",
                "remote_shareid": shareid,
                "size": 5,
            }
        )

        self.engine.api.drive.get_node_data.assert_not_called()
        self.assertEqual(node.data["docwsid"], "doc-1")
        self.assertEqual(node.data["shareID"], shareid)
        self.assertEqual(node.data["size"], 5)


if __name__ == "__main__":
    unittest.main()


class SyncPathsFilterTests(unittest.TestCase):
    """Tests for _should_crawl_path and _is_writable_path with sync_paths."""

    def _make_engine(self, sync_paths=None):
        root = tempfile.mkdtemp(prefix="icloud-linux-test-")
        mirror = LocalMirror(root)
        state = SyncState(os.path.join(root, "state.sqlite3"))
        api = Mock()
        api.drive.root = Mock()
        engine = ICloudSyncEngine(api, mirror, state, Mock(), sync_paths=sync_paths)
        self._root = root
        self._mirror = mirror
        self._state = state
        return engine

    def tearDown(self):
        if hasattr(self, "_root"):
            shutil.rmtree(self._root)

    # _should_crawl_path tests

    def test_should_crawl_none_syncs_everything(self):
        engine = self._make_engine(sync_paths=None)
        self.assertTrue(engine._should_crawl_path("/Documents"))
        self.assertTrue(engine._should_crawl_path("/Desktop/file.txt"))

    def test_should_crawl_exact_match(self):
        engine = self._make_engine(sync_paths=["/Documents/obsidian/wli5"])
        self.assertTrue(engine._should_crawl_path("/Documents/obsidian/wli5"))

    def test_should_crawl_ancestor_of_sync_path(self):
        engine = self._make_engine(sync_paths=["/Documents/obsidian/wli5"])
        self.assertTrue(engine._should_crawl_path("/Documents"))
        self.assertTrue(engine._should_crawl_path("/Documents/obsidian"))

    def test_should_crawl_descendant_of_sync_path(self):
        engine = self._make_engine(sync_paths=["/Documents/obsidian/wli5"])
        self.assertTrue(engine._should_crawl_path("/Documents/obsidian/wli5/notes.md"))
        self.assertTrue(engine._should_crawl_path("/Documents/obsidian/wli5/sub/deep.txt"))

    def test_should_crawl_unrelated_path_blocked(self):
        engine = self._make_engine(sync_paths=["/Documents/obsidian/wli5"])
        self.assertFalse(engine._should_crawl_path("/Desktop"))
        self.assertFalse(engine._should_crawl_path("/Photos"))
        self.assertFalse(engine._should_crawl_path("/Documents/other.txt"))
        self.assertFalse(engine._should_crawl_path("/Documents/obsidian/other"))

    def test_should_crawl_root_always_true(self):
        engine = self._make_engine(sync_paths=["/Documents"])
        self.assertTrue(engine._should_crawl_path("/"))

    def test_should_crawl_multiple_sync_paths(self):
        engine = self._make_engine(sync_paths=["/Documents", "/Desktop"])
        self.assertTrue(engine._should_crawl_path("/Documents"))
        self.assertTrue(engine._should_crawl_path("/Desktop"))
        self.assertTrue(engine._should_crawl_path("/Documents/file.txt"))
        self.assertFalse(engine._should_crawl_path("/Photos"))

    # _is_writable_path tests

    def test_writable_none_allows_all(self):
        engine = self._make_engine(sync_paths=None)
        self.assertTrue(engine._is_writable_path("/Documents"))
        self.assertTrue(engine._is_writable_path("/Documents/file.txt"))

    def test_writable_exact_match_allowed(self):
        engine = self._make_engine(sync_paths=["/Documents/obsidian/wli5"])
        self.assertTrue(engine._is_writable_path("/Documents/obsidian/wli5"))

    def test_writable_descendant_allowed(self):
        engine = self._make_engine(sync_paths=["/Documents/obsidian/wli5"])
        self.assertTrue(engine._is_writable_path("/Documents/obsidian/wli5/notes.md"))

    def test_writable_ancestor_blocked(self):
        engine = self._make_engine(sync_paths=["/Documents/obsidian/wli5"])
        self.assertFalse(engine._is_writable_path("/Documents"))
        self.assertFalse(engine._is_writable_path("/Documents/obsidian"))

    def test_writable_root_blocked(self):
        engine = self._make_engine(sync_paths=["/Documents"])
        self.assertFalse(engine._is_writable_path("/"))

    def test_writable_unrelated_blocked(self):
        engine = self._make_engine(sync_paths=["/Documents/obsidian/wli5"])
        self.assertFalse(engine._is_writable_path("/Desktop"))
        self.assertFalse(engine._is_writable_path("/Documents/other.txt"))

    def test_writable_sibling_in_ancestor_blocked(self):
        engine = self._make_engine(sync_paths=["/Documents/obsidian/wli5"])
        self.assertFalse(engine._is_writable_path("/Documents/datafile"))
        self.assertFalse(engine._is_writable_path("/Documents/obsidian/other"))


class SyncPathsCrawlTests(unittest.TestCase):
    """Tests for _crawl_remote_snapshot filtering with sync_paths."""

    def _make_child(self, name, folder=False, drivewsid=None):
        child = Mock()
        child.name = name
        data = {"drivewsid": drivewsid or name}
        if folder:
            data["type"] = "FOLDER"
        else:
            data["type"] = "FILE"
            data["size"] = 100
            data["dateModified"] = "2025-01-01T00:00:00Z"
        child.data = data
        child.get_children = Mock(return_value=[])
        return child

    def _make_engine(self, sync_paths=None):
        root = tempfile.mkdtemp(prefix="icloud-linux-test-")
        mirror = LocalMirror(root)
        state = SyncState(os.path.join(root, "state.sqlite3"))
        api = Mock()
        api.drive.root = Mock()
        engine = ICloudSyncEngine(api, mirror, state, Mock(), sync_paths=sync_paths)
        engine._start_background_threads = Mock()
        self._root = root
        return engine

    def tearDown(self):
        if hasattr(self, "_root"):
            shutil.rmtree(self._root)

    def test_crawl_filters_by_sync_paths(self):
        engine = self._make_engine(sync_paths=["/Documents/obsidian/wli5"])

        obsidian_wli5 = self._make_child("wli5", folder=True, drivewsid="wli5-id")
        obsidian_other = self._make_child("other", folder=True, drivewsid="other-id")
        obsidian = self._make_child("obsidian", folder=True, drivewsid="obsidian-id")
        obsidian.get_children = Mock(return_value=[obsidian_wli5, obsidian_other])

        docs = self._make_child("Documents", folder=True, drivewsid="docs-id")
        docs.get_children = Mock(return_value=[obsidian])

        desktop = self._make_child("Desktop", folder=True, drivewsid="desktop-id")

        root = Mock()
        root.get_children = Mock(return_value=[docs, desktop])
        engine.api.drive.root = root

        snapshot = engine._crawl_remote_snapshot()

        ids = set(snapshot.keys())
        self.assertIn("docs-id", ids)
        self.assertIn("obsidian-id", ids)
        self.assertIn("wli5-id", ids)
        self.assertNotIn("desktop-id", ids)
        self.assertNotIn("other-id", ids)

    def test_crawl_no_sync_paths_crawls_everything(self):
        engine = self._make_engine(sync_paths=None)

        docs = self._make_child("Documents", folder=True, drivewsid="docs-id")
        desktop = self._make_child("Desktop", folder=True, drivewsid="desktop-id")

        root = Mock()
        root.get_children = Mock(return_value=[docs, desktop])
        engine.api.drive.root = root

        snapshot = engine._crawl_remote_snapshot()

        ids = set(snapshot.keys())
        self.assertIn("docs-id", ids)
        self.assertIn("desktop-id", ids)


class SyncPathsReconcileTests(unittest.TestCase):
    """Tests for _reconcile_persistent_cache with sync_paths."""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="icloud-linux-test-")
        self.mirror = LocalMirror(self.root)
        self.state = SyncState(os.path.join(self.root, "state.sqlite3"))

    def tearDown(self):
        shutil.rmtree(self.root)

    def test_reconcile_removes_clean_entries_outside_sync_paths(self):
        self.state.upsert_entry(
            {
                "path": "/Documents/notes.txt",
                "type": "file",
                "parent_path": "/Documents",
                "remote_drivewsid": "docs-notes-id",
                "size": 10,
                "mtime": 100,
                "hydrated": False,
                "dirty": False,
                "tombstone": False,
                "synced_path": "/Documents/notes.txt",
            }
        )
        self.state.upsert_entry(
            {
                "path": "/Desktop/file.txt",
                "type": "file",
                "parent_path": "/Desktop",
                "remote_drivewsid": "desktop-file-id",
                "size": 20,
                "mtime": 200,
                "hydrated": False,
                "dirty": False,
                "tombstone": False,
                "synced_path": "/Desktop/file.txt",
            }
        )
        self.mirror.ensure_dir("/Documents")
        self.mirror.ensure_dir("/Desktop")

        api = Mock()
        api.drive.root = Mock()
        engine = ICloudSyncEngine(api, self.mirror, self.state, Mock(), sync_paths=["/Documents"])
        engine._reconcile_persistent_cache()

        self.assertIsNotNone(self.state.get_entry("/Documents/notes.txt"))
        self.assertIsNone(self.state.get_entry("/Desktop/file.txt"))

    def test_reconcile_keeps_dirty_entries_outside_sync_paths(self):
        self.state.upsert_entry(
            {
                "path": "/Desktop/local-work.txt",
                "type": "file",
                "parent_path": "/Desktop",
                "remote_drivewsid": None,
                "size": 5,
                "mtime": 300,
                "hydrated": True,
                "dirty": True,
                "tombstone": False,
                "synced_path": None,
            }
        )
        self.mirror.ensure_dir("/Desktop")
        self.mirror.create_file("/Desktop/local-work.txt")
        self.mirror.write("/Desktop/local-work.txt", b"hello", 0)

        api = Mock()
        api.drive.root = Mock()
        engine = ICloudSyncEngine(api, self.mirror, self.state, Mock(), sync_paths=["/Documents"])
        engine._reconcile_persistent_cache()

        self.assertIsNotNone(self.state.get_entry("/Desktop/local-work.txt"))


class SyncPathsApplySnapshotTests(unittest.TestCase):
    """Tests for _apply_remote_snapshot protection with sync_paths."""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="icloud-linux-test-")
        self.mirror = LocalMirror(self.root)
        self.state = SyncState(os.path.join(self.root, "state.sqlite3"))
        self.mirror.ensure_dir("/Desktop")

    def tearDown(self):
        shutil.rmtree(self.root)

    def test_apply_snapshot_does_not_delete_entries_outside_sync_paths(self):
        self.state.upsert_entry(
            {
                "path": "/Desktop/file.txt",
                "type": "file",
                "parent_path": "/Desktop",
                "remote_drivewsid": "desktop-file-id",
                "size": 10,
                "mtime": 100,
                "hydrated": False,
                "dirty": False,
                "tombstone": False,
                "synced_path": "/Desktop/file.txt",
            }
        )

        api = Mock()
        api.drive.root = Mock()
        engine = ICloudSyncEngine(api, self.mirror, self.state, Mock(), sync_paths=["/Documents"])

        snapshot = {}
        engine._apply_remote_snapshot(snapshot)

        self.assertIsNotNone(self.state.get_entry("/Desktop/file.txt"))

