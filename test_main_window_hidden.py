"""Smoke test that builds the real main window.

This test opens a real window, so it only runs on a hidden desktop. Start it with:

    uv run python run_hidden_desktop_tests.py

When run any other way (for example plain `python -m unittest`), it checks which
desktop it is on and skips itself if that is the normal "Default" desktop.
"""
import ctypes
import os
import sys
import tempfile
import unittest
from ctypes import wintypes
from unittest import mock


def current_desktop_name():
    if sys.platform != "win32":
        return None
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    user32.GetThreadDesktop.restype = wintypes.HANDLE
    user32.GetThreadDesktop.argtypes = [wintypes.DWORD]
    user32.GetUserObjectInformationW.argtypes = [
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    hdesk = user32.GetThreadDesktop(kernel32.GetCurrentThreadId())
    buf = ctypes.create_unicode_buffer(256)
    needed = wintypes.DWORD()
    UOI_NAME = 2
    if not user32.GetUserObjectInformationW(hdesk, UOI_NAME, buf, ctypes.sizeof(buf), ctypes.byref(needed)):
        return None
    return buf.value


DESKTOP = current_desktop_name()
ON_HIDDEN_DESKTOP = bool(DESKTOP) and DESKTOP.lower() != "default"


@unittest.skipUnless(ON_HIDDEN_DESKTOP, f"opens a window; run via run_hidden_desktop_tests.py (desktop is {DESKTOP!r})")
class MainWindowSmokeTest(unittest.TestCase):
    def test_main_window_builds_with_its_playlist_commands(self):
        import wx
        import dbxm3u

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        data = os.path.join(tmp.name, "data")
        patches = [
            # Never read the user's real Dropbox credentials or data folder.
            mock.patch.object(dbxm3u.keyring, "get_password", return_value=None),
            mock.patch.object(dbxm3u, "DATA_DIR", data),
            mock.patch.object(dbxm3u, "PROFILES_FILE", os.path.join(data, "streamer_profiles.json")),
            mock.patch.object(dbxm3u, "MANIFEST_FILE", os.path.join(data, "library_manifest.json")),
            mock.patch.object(dbxm3u, "PROFILE_UPDATE_SETTINGS_FILE", os.path.join(data, "pus.json")),
            mock.patch.object(dbxm3u, "MEDIA_EXTENSIONS_FILE", os.path.join(data, "media_extensions.json")),
            mock.patch.object(dbxm3u, "SERIES_LOGO_FILE", os.path.join(data, "series_logo.json")),
            # The "Run setup wizard?" question would wait forever for an answer.
            mock.patch.object(dbxm3u.SmartStreamer, "_maybe_prompt_setup", lambda self: None),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

        app = wx.App(False)
        frame = dbxm3u.SmartStreamer(None, title="Audio Streamer Pro")
        try:
            frame.Show()
            app.Yield(True)

            self.assertEqual(frame.GetTitle(), "Audio Streamer Pro - Not Connected")
            self.assertEqual(frame.augment_btn.GetLabel(), "Add to Existing M3U")

            menubar = frame.GetMenuBar()
            self.assertIsNotNone(menubar)
            labels = []
            for i in range(menubar.GetMenuCount()):
                for item in menubar.GetMenu(i).GetMenuItems():
                    if not item.IsSeparator():
                        labels.append(item.GetItemLabelText())
            self.assertTrue(all(l.strip() for l in labels), "a menu item has no text")
            joined = " | ".join(labels)
            for expected in ("Update Existing M3U", "Add to Existing M3U"):
                self.assertIn(expected, joined)
        finally:
            frame.Destroy()
            app.Yield(True)


if __name__ == "__main__":
    unittest.main()
