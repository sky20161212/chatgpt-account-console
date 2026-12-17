"""Offline regression checks for JSON configuration persistence."""

from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import stat
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import config_store


class ConfigStoreTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.path = self.directory / "config.json"

    def test_missing_read_returns_default_without_creating_files(self):
        default = {"port": 1234}
        self.assertIs(config_store.load_json_object(self.path, default), default)
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_bom_input_and_merge_preserve_existing_keys(self):
        self.path.write_text('{"name": "本地", "port": 1234}', encoding="utf-8-sig")
        self.assertEqual(config_store.load_json_object(self.path)["name"], "本地")
        updated = config_store.update_json_object(self.path, {"port": 5678})
        self.assertEqual(updated, {"name": "本地", "port": 5678})
        self.assertEqual(config_store.load_json_object(self.path), updated)

    def test_invalid_existing_content_is_preserved(self):
        for content in (b'{"old":', b'[]', b'null', b'\xff', b'{"number": NaN}'):
            with self.subTest(content=content):
                self.path.write_bytes(content)
                with self.assertRaises(ValueError):
                    config_store.update_json_object(self.path, {"port": 5678})
                self.assertEqual(self.path.read_bytes(), content)
                self.assertEqual(list(self.directory.iterdir()), [self.path])

    def test_requires_object_arguments(self):
        for operation in (config_store.write_json_object, config_store.update_json_object):
            with self.subTest(operation=operation):
                with self.assertRaises(ValueError):
                    operation(self.path, [])
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_failed_replace_preserves_original_bytes_and_cleans_temp(self):
        original = b'\xef\xbb\xbf{"old": true}'
        self.path.write_bytes(original)
        with patch.object(config_store.os, "replace", side_effect=OSError("test failure")):
            with self.assertRaises(OSError):
                config_store.update_json_object(self.path, {"new": True})
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(list(self.directory.iterdir()), [self.path])

    def test_concurrent_thread_updates_preserve_all_keys(self):
        config_store.write_json_object(self.path, {"initial": True})
        workers = 12
        start = threading.Barrier(workers)

        def update(index):
            start.wait(timeout=5)
            return config_store.update_json_object(self.path, {f"worker_{index}": index})

        with ThreadPoolExecutor(max_workers=workers) as pool:
            for index, result in enumerate(pool.map(update, range(workers))):
                self.assertEqual(result[f"worker_{index}"], index)
        expected = {"initial": True, **{f"worker_{index}": index for index in range(workers)}}
        self.assertEqual(config_store.load_json_object(self.path), expected)
        self.assertEqual(list(self.directory.iterdir()), [self.path])

    def test_atomic_create_leaves_racing_winner_intact(self):
        operation = "rename" if os.name == "nt" else "link"
        publish = getattr(os, operation)
        winner = b'{"winner": true}'

        def racing_publish(source, destination):
            with self.path.open("xb") as file:
                file.write(winner)
            return publish(source, destination)

        with patch.object(config_store.os, operation, side_effect=racing_publish):
            with self.assertRaises(FileExistsError):
                config_store.write_json_object(self.path, {"loser": True})
        self.assertEqual(self.path.read_bytes(), winner)
        self.assertEqual(list(self.directory.iterdir()), [self.path])

    @unittest.skipIf(os.name == "nt", "POSIX permission modes are unavailable on Windows")
    def test_new_mode_is_private_and_update_retains_explicit_mode(self):
        config_store.update_json_object(self.path, {"initial": True})
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        self.path.chmod(0o640)
        config_store.update_json_object(self.path, {"updated": True})
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o640)


if __name__ == "__main__":
    unittest.main()
