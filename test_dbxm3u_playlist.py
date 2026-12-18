"""Tests for the playlist and update logic in dbxm3u.py.

The real handler code of the main window (SmartStreamer) is run, but against a
stand-in object instead of a real window. Every wx dialog, message box and the
progress window are replaced by recording fakes, and Dropbox by an in-memory
fake, so no window is ever opened and nothing touches the real Dropbox account
or the app's real data folder.

The background thread the app starts is real; the fake only waits for it.
"""
import contextlib
import json
import os
import re
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest import mock

import wx

import dbxm3u


# ---------------------------------------------------------------- helpers

def extinf(group, name):
    return f'#EXTINF:-1 group-title="{group}", {name}'


def block(group, name, url):
    """One entry as the playlist generator returns it."""
    return f"{extinf(group, name)}\n{url}"


def write_m3u(path, entries, newline="\n"):
    lines = ["#EXTM3U"]
    for group, name, url in entries:
        lines += [extinf(group, name), url]
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write(newline.join(lines) + newline)


def read_entries(path):
    """Parse a playlist file back into (group, name, url) triples."""
    with open(path, encoding="utf-8") as f:
        lines = [l.strip() for l in f.read().splitlines() if l.strip()]
    assert lines and lines[0] == "#EXTM3U", f"bad header in {path}: {lines[:1]}"
    out = []
    for i in range(1, len(lines), 2):
        m = re.match(r'#EXTINF:-1 group-title="([^"]*)", (.*)$', lines[i])
        assert m, f"not an EXTINF line: {lines[i]!r}"
        out.append((m.group(1), m.group(2), lines[i + 1]))
    return out


def read_text(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


# ---------------------------------------------------------------- fakes

class FakeButton:
    def __init__(self, label=""):
        self.enabled = True
        self.label = label
        self.handler = None
        self.focused = False

    def Enable(self, value=True):
        self.enabled = bool(value)

    def SetFocus(self):
        self.focused = True

    def SetLabel(self, label):
        self.label = label

    def Unbind(self, evt):
        self.handler = None

    def Bind(self, evt, handler):
        self.handler = handler


class FakeList:
    def __init__(self):
        self.items = []

    def Clear(self):
        self.items = []

    def Append(self, item):
        self.items.append(item)

    def SetItems(self, items):
        self.items = list(items)


class FakeProgressWindow:
    def __init__(self, title):
        self.title = title
        self.cancelled = False
        self.completed = False
        self.marked_cancelled = False
        self.logs = []

    def Show(self):
        pass

    def log(self, message, level="info"):
        self.logs.append((level, message))

    def set_total(self, n):
        pass

    def update_progress(self, *args):
        pass

    def increment_processed(self):
        pass

    def increment_skipped(self):
        pass

    def is_cancelled(self):
        return self.cancelled

    def mark_complete(self):
        self.completed = True

    def mark_cancelled(self):
        self.marked_cancelled = True


class FakeDbx:
    def __init__(self, upload_error=None, folder_error=None):
        self.uploads = []
        self.created_folders = []
        self.upload_error = upload_error
        self.folder_error = folder_error

    def files_upload(self, content, path, mode=None):
        if self.upload_error:
            raise self.upload_error
        self.uploads.append((path, content, mode))

    def files_create_folder_v2(self, path):
        self.created_folders.append(path)
        if self.folder_error:
            raise self.folder_error


class JoinedThread(threading.Thread):
    """A real thread that the test waits for, so results are ready afterwards."""

    def start(self):
        super().start()
        self.join(timeout=30)
        if self.is_alive():
            raise AssertionError("background thread did not finish within 30 seconds")


class FakeUI:
    """Patches every wx call the handlers make and records what happened.

    open_paths / save_paths: answers for open and save file dialogs, in order;
        None means the user pressed Cancel.
    answers: answers for yes/no questions, in order (True = Yes).
    scan_lines / scan_stats: what the Dropbox folder scan returns.
    cancel_during_scan: the user presses Cancel in the progress window.
    """

    def __init__(self, open_paths=(), save_paths=(), answers=(), scan_lines=None,
                 scan_stats=None, cancel_during_scan=False):
        self.open_paths = list(open_paths)
        self.save_paths = list(save_paths)
        self.answers = list(answers)
        self.scan_lines = ["#EXTM3U"] + list(scan_lines or [])
        n = len(self.scan_lines) - 1
        self.scan_stats = scan_stats or {"processed": n, "skipped": 0, "total": n}
        self.cancel_during_scan = cancel_during_scan

        self.messages = []        # (text, caption)
        self.questions = []       # question text
        self.file_dialogs = []    # dicts describing each file dialog shown
        self.scan_calls = []      # dicts describing each folder scan
        self.progress = []        # FakeProgressWindow instances

    # -- fakes handed to the code under test
    def _message_box(self, message, caption="Message", style=0, *args, **kwargs):
        self.messages.append((message, caption))
        return wx.OK

    def _call_after(self, fn, *args, **kwargs):
        fn(*args, **kwargs)

    def _progress_window(self, parent, title):
        w = FakeProgressWindow(title)
        self.progress.append(w)
        return w

    async def _scan(self, dbx, folders, progress_callback, max_concurrent=5, series_mode=False,
                    series_logo="", extensions=None, cancel_check=None):
        self.scan_calls.append({
            "folders": list(folders), "series_mode": series_mode,
            "series_logo": series_logo, "extensions": extensions,
        })
        if self.cancel_during_scan:
            self.progress[-1].cancelled = True
        return list(self.scan_lines), dict(self.scan_stats)

    def _file_dialog_class(ui):
        class _FileDialog:
            def __init__(self, parent, message="", defaultDir="", defaultFile="",
                         wildcard="", style=0, *args, **kwargs):
                self.is_save = bool(style & wx.FD_SAVE)
                queue = ui.save_paths if self.is_save else ui.open_paths
                if not queue:
                    raise AssertionError(f"unexpected file dialog: {message!r}")
                self.path = queue.pop(0)
                ui.file_dialogs.append({
                    "message": message, "save": self.is_save,
                    "defaultDir": defaultDir, "defaultFile": defaultFile,
                })

            def ShowModal(self):
                return wx.ID_CANCEL if self.path is None else wx.ID_OK

            def GetPath(self):
                return self.path

            def Destroy(self):
                pass

        return _FileDialog

    def _message_dialog_class(ui):
        class _MessageDialog:
            def __init__(self, parent, message, caption="", style=0, *args, **kwargs):
                if not ui.answers:
                    raise AssertionError(f"unexpected question: {message!r}")
                ui.questions.append(message)
                self.answer = ui.answers.pop(0)

            def ShowModal(self):
                return wx.ID_YES if self.answer else wx.ID_NO

            def Destroy(self):
                pass

        return _MessageDialog

    @contextlib.contextmanager
    def installed(self, settings_file):
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(wx, "MessageBox", self._message_box))
            stack.enter_context(mock.patch.object(wx, "CallAfter", self._call_after))
            stack.enter_context(mock.patch.object(wx, "FileDialog", self._file_dialog_class()))
            stack.enter_context(mock.patch.object(wx, "MessageDialog", self._message_dialog_class()))
            stack.enter_context(mock.patch.object(dbxm3u, "ProgressWindow", self._progress_window))
            stack.enter_context(mock.patch.object(dbxm3u, "run_async_processing", self._scan))
            stack.enter_context(mock.patch.object(dbxm3u, "threading", SimpleNamespace(Thread=JoinedThread)))
            stack.enter_context(mock.patch.object(dbxm3u, "PROFILE_UPDATE_SETTINGS_FILE", settings_file))
            yield self

    # -- convenience for assertions
    def message_texts(self):
        return "\n---\n".join(m for m, _ in self.messages)


class FakeStreamer:
    """Stands in for the main window. Its methods are the real ones from dbxm3u.py."""

    def __init__(self, dbx):
        self.dbx = dbx
        self.profiles = {"My Shows": ["/TV/Show A", "/TV/Show B"]}
        self.current_profile = "My Shows"
        self.series_mode = False
        self.series_logo = ""
        self.media_extensions = list(dbxm3u.DEFAULT_MEDIA_EXTENSIONS)
        self.profile_update_settings = {}
        self.sync_btn = FakeButton("Upload")
        self.save_local_btn = FakeButton("Save")
        self.augment_btn = FakeButton("Add to Existing M3U")
        self.prof_choice = FakeButton()
        self.playlist_list = FakeList()
        self.loaded_m3u_file = None
        self.loaded_m3u_entries = []
        self.augment_folders = []

    def require_connection(self, context_label="This action"):
        return True


for _name in (
    "on_update_existing_m3u", "_start_profile_update", "on_quick_update",
    "on_augment_m3u", "on_process_and_merge", "on_save_local", "on_smart_sync",
    "load_data", "save_data", "_profile_remote_m3u_name",
    "_ensure_remote_playlist_folder_exists", "_get_profile_update_setting",
    "_set_profile_update_setting",
):
    setattr(FakeStreamer, _name, getattr(dbxm3u.SmartStreamer, _name))


class HandlerTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.settings_file = os.path.join(self.dir, "data", "profile_update_settings.json")
        self.m3u = os.path.join(self.dir, "shows.m3u")
        self.dbx = FakeDbx()
        self.app = FakeStreamer(self.dbx)

    def run_with(self, ui, handler_name):
        with ui.installed(self.settings_file):
            getattr(self.app, handler_name)(None)
        return ui

    def assertButtonsEnabled(self, *names):
        for n in names:
            self.assertTrue(getattr(self.app, n).enabled, f"{n} was left disabled")


# ---------------------------------------------------------------- Update Existing M3U

EXISTING = [
    ("Show A", "Ep 1", "https://x/u1"),
    ("Show A", "Ep 2", "https://x/u2"),
    ("Show B", "Intro", "https://x/u3"),
]


class UpdateExistingM3UTests(HandlerTestCase):
    def setUp(self):
        super().setUp()
        write_m3u(self.m3u, EXISTING)

    def update(self, scan, sort=False, remove=False, save_path="same", **kw):
        save = self.m3u if save_path == "same" else save_path
        ui = FakeUI(open_paths=[self.m3u], save_paths=[save], answers=[sort, remove],
                    scan_lines=[block(*e) for e in scan], **kw)
        return self.run_with(ui, "on_update_existing_m3u")

    def test_new_item_is_added_into_its_group_and_duplicates_are_not_repeated(self):
        new = ("Show A", "Ep 3", "https://x/u4")
        self.update(EXISTING + [new])
        self.assertEqual(read_entries(self.m3u), [EXISTING[0], EXISTING[1], new, EXISTING[2]])

    def test_summary_counts_added_and_duplicates(self):
        ui = self.update(EXISTING + [("Show A", "Ep 3", "https://x/u4")])
        summary = ui.message_texts()
        self.assertIn("Added: 1", summary)
        self.assertIn("Duplicates skipped: 3", summary)
        self.assertIn("Total: 4", summary)

    def test_summary_missing_count_is_zero_when_every_item_is_still_found(self):
        ui = self.update(EXISTING)
        self.assertIn("Missing in scan: 0", ui.message_texts())

    def test_remove_missing_drops_only_items_no_longer_in_dropbox(self):
        # Ep 2 was deleted from Dropbox; Ep 1 and Intro are still there.
        self.update([EXISTING[0], EXISTING[2]], remove=True)
        self.assertEqual(read_entries(self.m3u), [EXISTING[0], EXISTING[2]])

    def test_remove_missing_off_keeps_items_not_found(self):
        self.update([EXISTING[0]], remove=False)
        self.assertEqual(read_entries(self.m3u), EXISTING)

    def test_sort_on_uses_natural_order_inside_each_group(self):
        write_m3u(self.m3u, [("S", "Ep 10", "https://x/10"), ("S", "Ep 2", "https://x/2")])
        self.update([("S", "Ep 1", "https://x/1")], sort=True)
        self.assertEqual([n for _, n, _ in read_entries(self.m3u)], ["Ep 1", "Ep 2", "Ep 10"])

    def test_sort_off_keeps_file_order_and_appends_new_items(self):
        write_m3u(self.m3u, [("S", "Ep 10", "https://x/10"), ("S", "Ep 2", "https://x/2")])
        self.update([("S", "Ep 1", "https://x/1")], sort=False)
        self.assertEqual([n for _, n, _ in read_entries(self.m3u)], ["Ep 10", "Ep 2", "Ep 1"])

    def test_new_groups_come_after_existing_groups_in_natural_order(self):
        write_m3u(self.m3u, [("Zed", "z", "https://x/z")])
        self.update([("Show 10", "a", "https://x/a"), ("Show 9", "b", "https://x/b")])
        self.assertEqual([g for g, _, _ in read_entries(self.m3u)], ["Zed", "Show 9", "Show 10"])

    def test_overwriting_the_same_file_keeps_a_backup_of_the_old_one(self):
        original = read_text(self.m3u)
        self.update(EXISTING + [("Show A", "Ep 3", "https://x/u4")])
        self.assertEqual(read_text(self.m3u + ".bak"), original)

    def test_saving_to_a_new_file_leaves_the_original_untouched(self):
        original = read_text(self.m3u)
        other = os.path.join(self.dir, "other.m3u")
        self.update(EXISTING + [("Show A", "Ep 3", "https://x/u4")], save_path=other)
        self.assertEqual(read_text(self.m3u), original)
        self.assertFalse(os.path.exists(self.m3u + ".bak"))
        self.assertEqual(len(read_entries(other)), 4)

    def test_saved_file_is_uploaded_to_the_profile_playlist_in_dropbox(self):
        self.update(EXISTING + [("Show A", "Ep 3", "https://x/u4")])
        self.assertEqual(self.dbx.created_folders, ["/dbxm3u8"])
        self.assertEqual(len(self.dbx.uploads), 1)
        path, content, _ = self.dbx.uploads[0]
        self.assertEqual(path, "/dbxm3u8/my_shows.m3u")
        with open(self.m3u, "rb") as f:
            self.assertEqual(content, f.read())

    def test_choices_and_path_are_remembered_for_one_click_update(self):
        self.update(EXISTING, sort=True, remove=False)
        with open(self.settings_file, encoding="utf-8") as f:
            saved = json.load(f)
        self.assertEqual(saved["My Shows"], {
            "last_local_m3u_path": self.m3u, "sort_within_groups": True, "remove_missing": False,
        })

    def test_scans_the_current_profile_folders(self):
        ui = self.update(EXISTING)
        self.assertEqual(ui.scan_calls[0]["folders"], ["/TV/Show A", "/TV/Show B"])

    def test_windows_line_endings_and_blank_lines_are_read_correctly(self):
        with open(self.m3u, "w", encoding="utf-8", newline="") as f:
            f.write("#EXTM3U\r\n\r\n" + extinf("Show A", "Ep 1") + "\r\nhttps://x/u1\r\n\r\n")
        ui = self.update([("Show A", "Ep 1", "https://x/u1")])
        self.assertEqual(read_entries(self.m3u), [("Show A", "Ep 1", "https://x/u1")])
        self.assertIn("Duplicates skipped: 1", ui.message_texts())

    def test_buttons_are_enabled_again_afterwards(self):
        self.update(EXISTING)
        self.assertButtonsEnabled("sync_btn", "save_local_btn", "augment_btn")

    def test_file_without_m3u_header_is_rejected(self):
        with open(self.m3u, "w", encoding="utf-8") as f:
            f.write("hello\nhttps://x/u1\n")
        ui = FakeUI(open_paths=[self.m3u], answers=[False, False])
        self.run_with(ui, "on_update_existing_m3u")
        self.assertIn("Not a valid M3U file", ui.message_texts())
        self.assertEqual(ui.scan_calls, [])

    def test_cancelling_the_open_dialog_does_nothing(self):
        ui = FakeUI(open_paths=[None], answers=[False, False])
        self.run_with(ui, "on_update_existing_m3u")
        self.assertEqual(ui.scan_calls, [])
        self.assertEqual(ui.messages, [])

    def test_cancelling_during_the_scan_changes_nothing(self):
        original = read_text(self.m3u)
        ui = FakeUI(open_paths=[self.m3u], save_paths=[self.m3u], answers=[False, False],
                    scan_lines=[block("Show A", "Ep 3", "https://x/u4")], cancel_during_scan=True)
        self.run_with(ui, "on_update_existing_m3u")
        self.assertEqual(read_text(self.m3u), original)
        self.assertTrue(ui.progress[0].marked_cancelled)
        self.assertEqual(self.dbx.uploads, [])
        self.assertButtonsEnabled("sync_btn", "save_local_btn", "augment_btn")

    def test_cancelling_the_save_dialog_changes_nothing(self):
        original = read_text(self.m3u)
        self.update(EXISTING + [("Show A", "Ep 3", "https://x/u4")], save_path=None)
        self.assertEqual(read_text(self.m3u), original)
        self.assertEqual(self.dbx.uploads, [])

    def test_cloud_upload_failure_is_reported_but_local_file_is_saved(self):
        self.dbx.upload_error = RuntimeError("network down")
        ui = self.update(EXISTING + [("Show A", "Ep 3", "https://x/u4")])
        self.assertEqual(len(read_entries(self.m3u)), 4)
        self.assertIn("Cloud upload failed", ui.message_texts())


# ---------------------------------------------------------------- 1-Click Update

class QuickUpdateTests(HandlerTestCase):
    def test_without_a_saved_path_it_explains_what_to_do(self):
        ui = self.run_with(FakeUI(), "on_quick_update")
        self.assertIn("No previous local M3U path", ui.message_texts())
        self.assertEqual(ui.scan_calls, [])

    def test_saved_path_that_no_longer_exists_is_reported(self):
        self.app.profile_update_settings = {"My Shows": {"last_local_m3u_path": self.m3u}}
        ui = self.run_with(FakeUI(), "on_quick_update")
        self.assertIn("No previous local M3U path", ui.message_texts())
        self.assertEqual(ui.scan_calls, [])

    def test_updates_saved_file_in_place_with_saved_options_and_no_dialogs(self):
        write_m3u(self.m3u, [("S", "Ep 10", "https://x/10"), ("S", "Ep 2", "https://x/2")])
        original = read_text(self.m3u)
        self.app.profile_update_settings = {"My Shows": {
            "last_local_m3u_path": self.m3u, "sort_within_groups": True, "remove_missing": False,
        }}
        ui = FakeUI(scan_lines=[block("S", "Ep 1", "https://x/1")])
        self.run_with(ui, "on_quick_update")
        self.assertEqual(ui.file_dialogs, [])
        self.assertEqual(ui.questions, [])
        self.assertEqual([n for _, n, _ in read_entries(self.m3u)], ["Ep 1", "Ep 2", "Ep 10"])
        self.assertEqual(read_text(self.m3u + ".bak"), original)
        self.assertEqual(self.dbx.uploads[0][0], "/dbxm3u8/my_shows.m3u")

    def test_saved_remove_missing_keeps_items_still_in_dropbox(self):
        # Regression: with remove_missing saved as Yes, every 1-Click Update emptied the playlist.
        write_m3u(self.m3u, EXISTING)
        self.app.profile_update_settings = {"My Shows": {
            "last_local_m3u_path": self.m3u, "sort_within_groups": False, "remove_missing": True,
        }}
        ui = FakeUI(scan_lines=[block(*EXISTING[0]), block(*EXISTING[2])])
        self.run_with(ui, "on_quick_update")
        self.assertEqual(read_entries(self.m3u), [EXISTING[0], EXISTING[2]])
        self.assertIn("Missing in scan: 1", ui.message_texts())


# ---------------------------------------------------------------- Add to Existing M3U

class AddToExistingM3UTests(HandlerTestCase):
    def setUp(self):
        super().setUp()
        write_m3u(self.m3u, EXISTING)

    def load(self):
        ui = FakeUI(open_paths=[self.m3u])
        return self.run_with(ui, "on_augment_m3u")

    def test_loading_lists_the_categories_and_switches_the_button(self):
        ui = self.load()
        self.assertEqual(self.app.loaded_m3u_file, self.m3u)
        self.assertEqual(len(self.app.loaded_m3u_entries), 3)
        self.assertEqual(self.app.playlist_list.items, ["[Existing M3U: 3 files]", "Show A", "Show B"])
        self.assertEqual(self.app.augment_btn.label, "Process & Merge New Folders")
        self.assertEqual(self.app.augment_btn.handler.__func__, dbxm3u.SmartStreamer.on_process_and_merge)
        self.assertIn("Total files: 3", ui.message_texts())

    def test_merge_without_new_folders_warns(self):
        self.load()
        ui = self.run_with(FakeUI(), "on_process_and_merge")
        self.assertIn("No new folders selected", ui.message_texts())
        self.assertEqual(ui.scan_calls, [])

    def test_merge_appends_new_items_skips_duplicates_and_resets(self):
        self.load()
        self.app.augment_folders = ["/TV/Show C"]
        new = ("Show C", "Pilot", "https://x/c1")
        ui = FakeUI(save_paths=[self.m3u], scan_lines=[block(*EXISTING[0]), block(*new)])
        self.run_with(ui, "on_process_and_merge")

        self.assertEqual(ui.scan_calls[0]["folders"], ["/TV/Show C"])
        self.assertEqual(read_entries(self.m3u), EXISTING + [new])
        summary = ui.message_texts()
        self.assertIn("Added: 1", summary)
        self.assertIn("Duplicates skipped: 1", summary)
        # state reset back to normal profile mode
        self.assertIsNone(self.app.loaded_m3u_file)
        self.assertEqual(self.app.augment_folders, [])
        self.assertEqual(self.app.augment_btn.label, "Add to Existing M3U")
        self.assertEqual(self.app.augment_btn.handler.__func__, dbxm3u.SmartStreamer.on_augment_m3u)
        self.assertEqual(self.app.playlist_list.items, ["/TV/Show A", "/TV/Show B"])

    def test_merge_over_the_same_file_keeps_a_backup(self):
        original = read_text(self.m3u)
        self.load()
        self.app.augment_folders = ["/TV/Show C"]
        ui = FakeUI(save_paths=[self.m3u], scan_lines=[block("Show C", "Pilot", "https://x/c1")])
        self.run_with(ui, "on_process_and_merge")
        self.assertEqual(read_text(self.m3u + ".bak"), original)


# ---------------------------------------------------------------- Generate / Upload

class GeneratePlaylistTests(HandlerTestCase):
    SCAN = [block("Show A", "Ep 1", "https://x/u1"), block("Show B", "Intro", "https://x/u3")]

    def test_save_local_writes_the_generated_playlist(self):
        out = os.path.join(self.dir, "new.m3u")
        ui = FakeUI(save_paths=[out], scan_lines=self.SCAN)
        self.run_with(ui, "on_save_local")
        self.assertEqual(read_text(out), "\n".join(["#EXTM3U"] + self.SCAN))
        self.assertEqual(ui.file_dialogs[0]["defaultFile"], "my_shows.m3u")
        self.assertIn("Profile saved successfully", ui.message_texts())
        self.assertButtonsEnabled("sync_btn", "save_local_btn")

    def test_save_local_with_nothing_processed_shows_error_and_no_dialog(self):
        ui = FakeUI(scan_lines=[], scan_stats={"processed": 0, "skipped": 2, "total": 2})
        self.run_with(ui, "on_save_local")
        self.assertIn("No files could be processed", ui.message_texts())
        self.assertEqual(ui.file_dialogs, [])

    def test_profile_without_folders_is_refused(self):
        self.app.profiles["My Shows"] = []
        ui = self.run_with(FakeUI(), "on_save_local")
        self.assertIn("No folders selected", ui.message_texts())
        self.assertEqual(ui.scan_calls, [])

    def test_series_mode_and_extensions_are_passed_to_the_scan(self):
        self.app.series_mode = True
        self.app.series_logo = "https://logo/x.png"
        self.app.media_extensions = [".mp3"]
        ui = FakeUI(save_paths=[None], scan_lines=self.SCAN)
        self.run_with(ui, "on_save_local")
        call = ui.scan_calls[0]
        self.assertEqual((call["series_mode"], call["series_logo"], call["extensions"]),
                         (True, "https://logo/x.png", [".mp3"]))

    def test_upload_sends_playlist_to_dropbox(self):
        ui = FakeUI(scan_lines=self.SCAN)
        self.run_with(ui, "on_smart_sync")
        path, content, _ = self.dbx.uploads[0]
        self.assertEqual(path, "/dbxm3u8/my_shows.m3u")
        self.assertEqual(content.decode("utf-8"), "\n".join(["#EXTM3U"] + self.SCAN))
        self.assertIn("Upload Complete", ui.message_texts())
        self.assertButtonsEnabled("sync_btn", "save_local_btn")

    def test_upload_failure_is_reported(self):
        self.dbx.upload_error = RuntimeError("quota full")
        ui = FakeUI(scan_lines=self.SCAN)
        self.run_with(ui, "on_smart_sync")
        self.assertIn("Upload failed", ui.message_texts())
        self.assertIn("quota full", ui.message_texts())


# ---------------------------------------------------------------- small helpers

class _PathConflict:
    def is_conflict(self):
        return True


class _ConflictError(Exception):
    error = SimpleNamespace(is_path=lambda: True, get_path=lambda: _PathConflict())


class HelperTests(HandlerTestCase):
    def test_remote_playlist_name(self):
        self.assertEqual(self.app._profile_remote_m3u_name("My Shows"), "/dbxm3u8/my_shows.m3u")
        self.assertEqual(self.app._profile_remote_m3u_name("  "), "/dbxm3u8/default.m3u")

    def test_existing_remote_folder_is_not_an_error(self):
        self.dbx.folder_error = _ConflictError("exists")
        self.app._ensure_remote_playlist_folder_exists()  # must not raise

    def test_other_remote_folder_errors_are_raised(self):
        self.dbx.folder_error = RuntimeError("forbidden")
        with self.assertRaises(RuntimeError):
            self.app._ensure_remote_playlist_folder_exists()

    def test_load_data_returns_default_for_missing_or_broken_files(self):
        broken = os.path.join(self.dir, "broken.json")
        with open(broken, "w", encoding="utf-8") as f:
            f.write("{not json")
        self.assertEqual(self.app.load_data(broken, {"d": 1}), {"d": 1})
        self.assertEqual(self.app.load_data(os.path.join(self.dir, "nope.json"), []), [])

    def test_save_then_load_round_trip_creates_folder(self):
        path = os.path.join(self.dir, "sub", "profiles.json")
        self.app.save_data(path, {"Default": ["/A"]})
        self.assertEqual(self.app.load_data(path, {}), {"Default": ["/A"]})


if __name__ == "__main__":
    unittest.main()
