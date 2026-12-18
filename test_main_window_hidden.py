"""Tests that build the real main window and Settings dialog.

They open real windows, so they only run on a hidden desktop. Start them with:

    uv run python run_hidden_desktop_tests.py

When run any other way (for example plain `python -m unittest`), they check which
desktop they are on and skip themselves if that is the normal "Default" desktop,
unless DBXM3U_DESKTOP_TESTS=1 is set to run them on the real desktop on purpose.

Accessible names are read through MSAA (oleacc), the same interface NVDA uses for
these native controls, with plain ctypes so no extra package is needed.
"""
import ctypes
import os
import sys
import tempfile
import time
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
# Set DBXM3U_DESKTOP_TESTS=1 to run these on the real desktop on purpose, for
# example to listen to the windows with NVDA while they are built.
REAL_DESKTOP_OPT_IN = os.environ.get("DBXM3U_DESKTOP_TESTS") == "1"


# ---------------------------------------------------------------- MSAA through ctypes

class _GUID(ctypes.Structure):
    _fields_ = [("Data1", ctypes.c_ulong), ("Data2", ctypes.c_ushort),
                ("Data3", ctypes.c_ushort), ("Data4", ctypes.c_ubyte * 8)]


class _VARIANT(ctypes.Structure):
    # 24 bytes on 64-bit Windows: vt, three reserved words, then a 16-byte union.
    _fields_ = [("vt", ctypes.c_ushort), ("r1", ctypes.c_ushort), ("r2", ctypes.c_ushort),
                ("r3", ctypes.c_ushort), ("val", ctypes.c_longlong), ("pad", ctypes.c_void_p)]


_IID_IACCESSIBLE = _GUID(0x618736E0, 0x3C3D, 0x11CF,
                         (ctypes.c_ubyte * 8)(0x81, 0x0C, 0x00, 0xAA, 0x00, 0x38, 0x9B, 0x71))
_OBJID_CLIENT = 0xFFFFFFFC
_VT_I4 = 3
ROLE_GROUPING = 20


def msaa(window):
    """(name, role) of a window's client object, as a screen reader gets them."""
    oleacc = ctypes.WinDLL("oleacc")
    oleaut32 = ctypes.WinDLL("oleaut32")
    oleaut32.SysFreeString.argtypes = [ctypes.c_void_p]
    oleacc.AccessibleObjectFromWindow.argtypes = [
        wintypes.HWND, wintypes.DWORD, ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p)]
    acc = ctypes.c_void_p()
    hr = oleacc.AccessibleObjectFromWindow(window.GetHandle(), _OBJID_CLIENT,
                                           ctypes.byref(_IID_IACCESSIBLE), ctypes.byref(acc))
    if hr != 0 or not acc:
        raise OSError(f"AccessibleObjectFromWindow failed: {hr:#x}")
    vtbl = ctypes.cast(acc, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))[0]
    self_child = _VARIANT(vt=_VT_I4, val=0)  # CHILDID_SELF
    try:
        get_name = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, _VARIANT,
                                      ctypes.POINTER(ctypes.c_void_p))(vtbl[10])
        bstr = ctypes.c_void_p()
        name = None
        if get_name(acc, self_child, ctypes.byref(bstr)) == 0 and bstr.value:
            name = ctypes.wstring_at(bstr.value)
            oleaut32.SysFreeString(bstr)
        get_role = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, _VARIANT,
                                      ctypes.POINTER(_VARIANT))(vtbl[13])
        role = _VARIANT()
        get_role(acc, self_child, ctypes.byref(role))
        return name, role.val & 0xFFFFFFFF
    finally:
        ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(vtbl[2])(acc)  # Release


# ---------------------------------------------------------------- structure helpers

def controls_outside_their_group_box(top):
    """Windows placed in a StaticBoxSizer whose parent isn't that sizer's StaticBox.

    Screen readers only report a group box as the group of the controls that are
    its child windows; wx warns about the rest at run time.
    """
    import wx
    bad = []

    def walk_sizer(sizer, box):
        if isinstance(sizer, wx.StaticBoxSizer):
            box = sizer.GetStaticBox()
        for item in sizer.GetChildren():
            if item.IsWindow():
                w = item.GetWindow()
                if box is not None and w.GetParent().GetHandle() != box.GetHandle():
                    bad.append(f"{type(w).__name__} {w.GetLabel()!r} in group {box.GetLabel()!r}")
            elif item.IsSizer():
                walk_sizer(item.GetSizer(), box)

    def walk_window(w):
        if w.GetSizer():
            walk_sizer(w.GetSizer(), None)
        for child in w.GetChildren():
            walk_window(child)

    walk_window(top)
    return bad


def labels(window):
    return [c.GetLabel() for c in window.GetChildren()]


@unittest.skipUnless(ON_HIDDEN_DESKTOP or REAL_DESKTOP_OPT_IN,
                     f"opens windows; run via run_hidden_desktop_tests.py, or set DBXM3U_DESKTOP_TESTS=1 "
                     f"to run on the real desktop (desktop is {DESKTOP!r})")
class RealWindowTests(unittest.TestCase):
    def setUp(self):
        import wx
        import dbxm3u
        self.wx, self.dbxm3u = wx, dbxm3u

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

        self.app = wx.App(False)
        self.frame = dbxm3u.SmartStreamer(None, title="Audio Streamer Pro")
        self.frame.Show()
        self.app.Yield(True)
        self.addCleanup(self._close)

    def _close(self):
        # DBXM3U_DESKTOP_PAUSE=<seconds> keeps each test's windows up a while, so a
        # screen reader user can listen to them on the real desktop.
        pause = float(os.environ.get("DBXM3U_DESKTOP_PAUSE", "0") or 0)
        end = time.monotonic() + pause
        while time.monotonic() < end:
            self.app.Yield(True)
            time.sleep(0.05)
        for w in self.wx.GetTopLevelWindows():
            w.Destroy()
        self.app.Yield(True)

    def settings_dialog(self):
        dlg = self.dbxm3u.SettingsDialog(self.frame, "", "", None, False, "", [".mp3", ".mp4"])
        self.addCleanup(dlg.Destroy)
        return dlg

    # -- smoke

    def test_main_window_builds_with_its_playlist_commands(self):
        frame = self.frame
        self.assertEqual(frame.GetTitle(), "Audio Streamer Pro - Not Connected")
        self.assertEqual(frame.augment_btn.GetLabel(), "Add to Existing M3U")
        menubar = frame.GetMenuBar()
        item_labels = [item.GetItemLabelText()
                       for i in range(menubar.GetMenuCount())
                       for item in menubar.GetMenu(i).GetMenuItems() if not item.IsSeparator()]
        self.assertTrue(all(l.strip() for l in item_labels), "a menu item has no text")
        joined = " | ".join(item_labels)
        for expected in ("Update Existing M3U", "Add to Existing M3U"):
            self.assertIn(expected, joined)

    # -- group boxes

    def test_main_window_controls_are_inside_their_group_box(self):
        self.assertEqual(controls_outside_their_group_box(self.frame), [])

    def test_settings_dialog_controls_are_inside_their_group_boxes(self):
        self.assertEqual(controls_outside_their_group_box(self.settings_dialog()), [])

    def test_profile_group_reads_as_a_grouping_with_label_dropdown_and_buttons_in_order(self):
        box = self.frame.prof_box
        self.assertEqual(msaa(box), ("Playlist Profile", ROLE_GROUPING))
        # Creation order is Tab order and reading order inside the group.
        self.assertEqual(labels(box), ["Profile:", self.frame.prof_choice.GetLabel(), "New", "Rename", "Delete"])

    def test_profile_dropdown_has_a_name(self):
        name, _ = msaa(self.frame.prof_choice)
        self.assertEqual((name or "").rstrip(":"), "Profile")

    def test_settings_fields_keep_their_names(self):
        dlg = self.settings_dialog()
        expected = {
            dlg.key_input: "App Key",
            dlg.secret_input: "App Secret",
            dlg.series_logo_input: "Logo URL",
            dlg.extensions_input: "One extension per line (include the dot).",
            dlg.login_btn: "Connect (Recommended)…",
            dlg.adv_login_btn: "Connect (Manual OAuth)",
            dlg.series_checkbox: "Enable Series/VOD Mode (IPTV Players - formats as S01 Exx)",
        }
        for ctrl, want in expected.items():
            with self.subTest(want=want):
                name, _ = msaa(ctrl)
                self.assertEqual((name or "").rstrip(":"), want)

    def test_settings_groups_read_as_groupings(self):
        dlg = self.settings_dialog()
        want = ["Account Connection", "Danger Zone", "API Credentials (Advanced)",
                "Manual OAuth (Advanced)", "Series/VOD Mode", "Media Extensions"]
        boxes = []

        def collect(w):
            for c in w.GetChildren():
                if isinstance(c, self.wx.StaticBox):
                    boxes.append(c)
                collect(c)

        collect(dlg)
        self.assertEqual([msaa(b) for b in boxes], [(w, ROLE_GROUPING) for w in want])

    # -- progress window

    def progress_window(self):
        from progress_window import ProgressWindow
        win = ProgressWindow(self.frame, "Generating M3U Playlist")
        self.addCleanup(win.Destroy)
        return win

    def test_progress_window_controls_are_inside_their_group_boxes(self):
        self.assertEqual(controls_outside_their_group_box(self.progress_window()), [])

    def test_progress_log_has_its_own_name(self):
        win = self.progress_window()
        win.current_file_label.SetLabel("Processing: 03 Chapter Three.mp3")
        name, _ = msaa(win.log_text)
        self.assertEqual((name or "").rstrip(":"), "Log")

    # -- the profile group follows the connection state

    def test_profile_group_is_hidden_with_its_controls_until_connected(self):
        frame = self.frame
        self.assertFalse(frame.prof_box.IsShown())
        self.assertFalse(frame.prof_choice.IsShownOnScreen())
        self.assertFalse(frame.prof_choice.IsEnabled() and frame.prof_choice.IsShownOnScreen())

    def test_profile_group_and_its_controls_show_once_connected_and_dropdown_gets_focus(self):
        frame = self.frame
        frame.access_token = "test-token"  # has_auth() only checks that a token exists
        frame.refresh_ui()
        self.app.Yield(True)
        self.assertTrue(frame.prof_choice.IsShownOnScreen())
        self.assertIs(self.wx.Window.FindFocus(), frame.prof_choice)


if __name__ == "__main__":
    unittest.main()
