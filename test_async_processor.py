"""Tests for the playlist generator that dbxm3u.py calls (async_processor.py).

No windows are opened. Dropbox is replaced by an in-memory fake.
"""
import asyncio
import datetime
import unittest
from types import SimpleNamespace
from urllib.parse import quote

import dropbox

from async_processor import AsyncM3UProcessor, run_async_processing

MEDIA = [".mp3", ".mp4", ".m4b"]


def file_meta(path_display):
    name = path_display.rsplit("/", 1)[-1]
    when = datetime.datetime(2024, 1, 1)
    return dropbox.files.FileMetadata(
        name=name,
        id="id:" + path_display,
        path_lower=path_display.lower(),
        path_display=path_display,
        client_modified=when,
        server_modified=when,
        rev="0123456789abcdef",
        size=1,
    )


def folder_meta(path_display):
    return dropbox.files.FolderMetadata(
        name=path_display.rsplit("/", 1)[-1],
        id="id:" + path_display,
        path_lower=path_display.lower(),
        path_display=path_display,
    )


class FakeDbx:
    """Fake Dropbox client.

    folders: {root_path: [page1_entries, page2_entries, ...]}
    existing_links: {path_lower: url} links that already exist
    fail_links: set of path_lower for which link creation fails
    """

    def __init__(self, folders, existing_links=None, fail_links=None, fail_folders=None):
        self.folders = folders
        self.existing_links = dict(existing_links or {})
        self.fail_links = set(fail_links or ())
        self.fail_folders = set(fail_folders or ())
        self.created_links = []

    def files_list_folder(self, path, recursive=False):
        if path in self.fail_folders:
            raise RuntimeError("folder exploded")
        pages = self.folders[path]
        return self._page(path, 0, pages)

    def files_list_folder_continue(self, cursor):
        path, idx = cursor.rsplit("|", 1)
        return self._page(path, int(idx), self.folders[path])

    def _page(self, path, idx, pages):
        has_more = idx + 1 < len(pages)
        return SimpleNamespace(entries=pages[idx], has_more=has_more, cursor=f"{path}|{idx + 1}")

    def sharing_list_shared_links(self, path, direct_only=True):
        url = self.existing_links.get(path)
        return SimpleNamespace(links=[SimpleNamespace(url=url)] if url else [])

    def sharing_create_shared_link_with_settings(self, path):
        if path in self.fail_links:
            raise RuntimeError("no link for you")
        self.created_links.append(path)
        # Real Dropbox links are URL-encoded, so encode the path the same way.
        return SimpleNamespace(url=f"https://www.dropbox.com/s/new{quote(path)}?dl=0")


def run(coro):
    return asyncio.run(coro)


class CollectFilesTests(unittest.TestCase):
    def test_keeps_only_media_extensions_case_insensitive_and_skips_folders(self):
        dbx = FakeDbx({"/Show": [[
            file_meta("/Show/a.MP3"),
            file_meta("/Show/notes.txt"),
            folder_meta("/Show/Extras"),
            file_meta("/Show/b.mp4"),
        ]]})
        p = AsyncM3UProcessor(dbx, extensions=MEDIA)
        files = run(p.collect_files(["/Show"]))
        self.assertEqual([f.name for f, _ in files], ["a.MP3", "b.mp4"])
        self.assertTrue(all(root == "/Show" for _, root in files))

    def test_follows_pagination(self):
        dbx = FakeDbx({"/Show": [[file_meta("/Show/1.mp3")], [file_meta("/Show/2.mp3")], [file_meta("/Show/3.mp3")]]})
        p = AsyncM3UProcessor(dbx, extensions=MEDIA)
        files = run(p.collect_files(["/Show"]))
        self.assertEqual([f.name for f, _ in files], ["1.mp3", "2.mp3", "3.mp3"])

    def test_natural_sort_puts_episode_2_before_episode_10(self):
        dbx = FakeDbx({"/Show": [[
            file_meta("/Show/Ep 10.mp3"),
            file_meta("/Show/Ep 2.mp3"),
            file_meta("/Show/Ep 1.mp3"),
        ]]})
        p = AsyncM3UProcessor(dbx, extensions=MEDIA)
        files = run(p.collect_files(["/Show"]))
        self.assertEqual([f.name for f, _ in files], ["Ep 1.mp3", "Ep 2.mp3", "Ep 10.mp3"])

    def test_error_in_one_folder_does_not_stop_the_others(self):
        logs = []
        dbx = FakeDbx({"/Good": [[file_meta("/Good/a.mp3")]]}, fail_folders={"/Bad"})
        p = AsyncM3UProcessor(dbx, progress_callback=lambda *a: logs.append(a), extensions=MEDIA)
        files = run(p.collect_files(["/Bad", "/Good"]))
        self.assertEqual([f.name for f, _ in files], ["a.mp3"])
        self.assertTrue(any(a[0] == "log" and "Error scanning /Bad" in a[1] for a in logs))

    def test_no_extensions_configured_collects_nothing(self):
        dbx = FakeDbx({"/Show": [[file_meta("/Show/a.mp3")]]})
        p = AsyncM3UProcessor(dbx, extensions=[])
        self.assertEqual(run(p.collect_files(["/Show"])), [])


class PlaylistLineTests(unittest.TestCase):
    def test_standard_mode_line_uses_subfolder_as_group_and_direct_url(self):
        dbx = FakeDbx({"/Audio": [[file_meta("/Audio/Book One/ch1.mp3")]]})
        lines, stats = run(run_async_processing(dbx, ["/Audio"], extensions=MEDIA))
        self.assertEqual(lines[0], "#EXTM3U")
        self.assertEqual(len(lines), 2)
        extinf, url = lines[1].split("\n")
        self.assertEqual(extinf, '#EXTINF:-1 group-title="Book One", ch1.mp3')
        self.assertEqual(url, "https://dl.dropboxusercontent.com/s/new/audio/book%20one/ch1.mp3?dl=1")
        self.assertEqual(stats, {"processed": 1, "skipped": 0, "total": 1})

    def test_file_directly_in_root_is_grouped_under_root_folder_name(self):
        dbx = FakeDbx({"/Music/Jazz": [[file_meta("/Music/Jazz/song.mp3")]]})
        lines, _ = run(run_async_processing(dbx, ["/Music/Jazz"], extensions=MEDIA))
        self.assertIn('group-title="Jazz", song.mp3', lines[1])

    def test_nested_subfolders_become_slash_separated_group(self):
        dbx = FakeDbx({"/A": [[file_meta("/A/Series/Season 1/e1.mp4")]]})
        lines, _ = run(run_async_processing(dbx, ["/A"], extensions=MEDIA))
        self.assertIn('group-title="Series / Season 1", e1.mp4', lines[1])

    def test_existing_shared_link_is_reused(self):
        dbx = FakeDbx(
            {"/A": [[file_meta("/A/x.mp3")]]},
            existing_links={"/a/x.mp3": "https://www.dropbox.com/s/old/x.mp3?dl=0"},
        )
        lines, _ = run(run_async_processing(dbx, ["/A"], extensions=MEDIA))
        self.assertTrue(lines[1].endswith("https://dl.dropboxusercontent.com/s/old/x.mp3?dl=1"))
        self.assertEqual(dbx.created_links, [])

    def test_file_whose_link_fails_is_skipped_and_counted(self):
        dbx = FakeDbx(
            {"/A": [[file_meta("/A/ok.mp3"), file_meta("/A/bad.mp3")]]},
            fail_links={"/a/bad.mp3"},
        )
        lines, stats = run(run_async_processing(dbx, ["/A"], extensions=MEDIA))
        self.assertEqual(len(lines), 2)
        self.assertIn("ok.mp3", lines[1])
        self.assertEqual(stats, {"processed": 1, "skipped": 1, "total": 2})

    def test_order_is_kept_across_concurrent_batches(self):
        names = [f"/A/{i:02d}.mp3" for i in range(1, 13)]
        dbx = FakeDbx({"/A": [[file_meta(n) for n in reversed(names)]]})
        lines, stats = run(run_async_processing(dbx, ["/A"], max_concurrent=5, extensions=MEDIA))
        got = [l.split("\n")[0].rsplit(", ", 1)[1] for l in lines[1:]]
        self.assertEqual(got, [n.rsplit("/", 1)[1] for n in names])
        self.assertEqual(stats["processed"], 12)

    def test_empty_folder_gives_header_only(self):
        dbx = FakeDbx({"/A": [[]]})
        lines, stats = run(run_async_processing(dbx, ["/A"], extensions=MEDIA))
        self.assertEqual(lines, ["#EXTM3U"])
        self.assertEqual(stats, {"processed": 0, "skipped": 0, "total": 0})

    def test_series_mode_line_has_logo_and_top_folder_as_group(self):
        dbx = FakeDbx({"/TV": [[file_meta("/TV/My Show/Season 1/S01E02 Pilot.mp4")]]})
        lines, _ = run(run_async_processing(
            dbx, ["/TV"], series_mode=True, series_logo="https://logo/x.png", extensions=MEDIA))
        extinf = lines[1].split("\n")[0]
        self.assertEqual(
            extinf,
            '#EXTINF:-1 tvg-id="" tvg-name="S01E02 Pilot" tvg-logo="https://logo/x.png" '
            'group-title="My Show", S01E02 Pilot',
        )


class CancelTests(unittest.TestCase):
    def test_cancel_before_processing_returns_no_entries(self):
        dbx = FakeDbx({"/A": [[file_meta("/A/a.mp3"), file_meta("/A/b.mp3")]]})
        lines, stats = run(run_async_processing(dbx, ["/A"], extensions=MEDIA, cancel_check=lambda: True))
        self.assertEqual(lines, ["#EXTM3U"])
        self.assertEqual(stats["processed"], 0)

    def test_cancel_check_that_raises_does_not_crash(self):
        def boom():
            raise RuntimeError("ui gone")
        dbx = FakeDbx({"/A": [[file_meta("/A/a.mp3")]]})
        lines, stats = run(run_async_processing(dbx, ["/A"], extensions=MEDIA, cancel_check=boom))
        self.assertEqual(stats["processed"], 1)


class ParseSeasonEpisodeTests(unittest.TestCase):
    def setUp(self):
        self.p = AsyncM3UProcessor(None)

    def test_patterns(self):
        cases = {
            "Show S01E02 Title.mp4": (1, 2, "Show  Title"),
            "s2 e10.mp4": (2, 10, ""),
            "01 - 03 The Return.mp3": (1, 3, "The Return"),
            "Lecture Part 4.mp3": (None, 4, "Lecture"),
            "Talk P05.mp3": (None, 5, "Talk"),
            "07 Chapter Seven.m4b": (None, 7, "Chapter Seven"),
            "Just A Name.mp3": (None, None, "Just A Name"),
        }
        for filename, expected in cases.items():
            with self.subTest(filename=filename):
                self.assertEqual(self.p.parse_season_episode(filename), expected)

    def test_format_as_series_keeps_real_name_visible(self):
        title, ep, display = self.p.format_as_series("My Show", "S01E02 Pilot.mp4")
        self.assertEqual((title, ep, display), ("My Show", "S01 E02", "S01E02 Pilot"))


if __name__ == "__main__":
    unittest.main()
