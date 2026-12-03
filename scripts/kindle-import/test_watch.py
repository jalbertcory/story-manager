from argparse import Namespace
from contextlib import ExitStack
import itertools
from pathlib import Path
import tempfile
import unittest

from unittest.mock import patch

from kindle_import import process
from kindle_usb import kindle_connections
from watch import import_connected, watch


class WatchTests(unittest.TestCase):
    def test_only_kindle_connections(self):
        def device(vendor, product, name, entry):
            return {"idVendor": vendor, "idProduct": product, "USB Product Name": name, "IORegistryEntryID": entry}

        tree = {
            "IORegistryEntryChildren": [
                device(0x1949, 0x9981, "Amazon device", 41),
                device(0x1949, 1, "Kindle", 42),
                device(0x1949, 2, "Fire TV", 43),
                device(1, 0x9981, "USB hub", 44),
            ]
        }
        self.assertEqual(kindle_connections(tree), {41, 42})

    def test_completed_titles_exclude_duplicates_and_resume_after_metadata_failure(self):
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
            directory = Path(tmp)
            files = [directory / name for name in ("new.epub", "duplicate.epub", "pending.epub")]
            for path in files:
                path.write_bytes(path.name.encode())
            stack.enter_context(patch("kindle_import.STATE", directory))
            stack.enter_context(
                patch(
                    "kindle_import.api",
                    side_effect=lambda _, url: {
                        "library-info": {"default_library": "books", "library_map": {"books": "Books"}},
                        "update": {"input_formats": ["epub"]},
                        "openapi.json": {"paths": {"/api/books/upload_epub": {"post": {}}}},
                    }[url.rsplit("/", 1)[-1]],
                )
            )
            stack.enter_context(patch("kindle_import.add_book", return_value=1))
            stack.enter_context(
                patch(
                    "kindle_import.ensure_epub",
                    side_effect=[
                        {"title": "New book"},
                        {"title": "Duplicate"},
                        {"title": "Pending", "series": "Saga"},
                    ],
                )
            )
            stack.enter_context(
                patch(
                    "kindle_import.send_epub",
                    side_effect=[
                        (1, "Story Manager book 1"),
                        (None, "Already imported"),
                        (2, "Story Manager book 2"),
                    ],
                )
            )
            stack.enter_context(patch("kindle_import.fill_metadata", side_effect=[ValueError("retry"), None]))
            args = Namespace(calibre="http://calibre", story_manager="http://story", user=None, check=False)
            titles = []
            self.assertEqual(process(args, files, titles.append), 1)
            self.assertEqual(titles, ["New book"])
            self.assertEqual(process(args, files, titles.append), 0)
            self.assertEqual(titles, ["New book", "pending"])
            self.assertEqual(process(args, files, titles.append), 0)
            self.assertEqual(titles, ["New book", "pending"])

    def test_one_banner_per_scan_with_completed_books(self):
        title = 'A "quoted" title'

        def partial_import(argv, *, on_imported):
            on_imported(title)
            on_imported("Another book")
            return 1

        with patch("watch.import_books", side_effect=partial_import), patch("watch.subprocess.run") as run:
            self.assertEqual(import_connected(), 1)
            run.assert_called_once()
            self.assertEqual(run.call_args.args[0][-1], f"2 books imported, including {title}")
        with patch("watch.import_books", return_value=0), patch("watch.subprocess.run") as run:
            self.assertEqual(import_connected(), 0)
            run.assert_not_called()

    def test_retry_and_reattach(self):
        # A missed unplug between polls still gives the new connection a new ID.
        samples = iter([(0, ()), (15, (1,)), (30, (1,)), (75, (1,)), (90, (1,)), (105, (2,)), (120, ()), (135, (3,))])
        attempts = []
        outcomes = itertools.chain([1], itertools.repeat(0))
        now = 0

        def detect():
            nonlocal now
            now, devices = next(samples)
            return frozenset(devices)

        def run_import():
            attempts.append(now)
            return next(outcomes)

        with self.assertRaises(StopIteration):
            watch(detect, run_import, sleep=lambda _: None, clock=lambda: now)
        self.assertEqual(attempts, [15, 75, 105, 135])


if __name__ == "__main__":
    unittest.main()
