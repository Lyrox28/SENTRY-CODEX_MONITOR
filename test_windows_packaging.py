import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

import quota

class WindowsPackagingTests(unittest.TestCase):
    def test_taskbar_identity_and_native_icon_before_window_is_shown(self):
        events = Mock()
        tk = SimpleNamespace(Tk=events.Tk, TclError=RuntimeError)
        icon = str(Path(quota.__file__).resolve().with_name("icons") / "SENTRY.ico")
        with patch.object(quota.sys, "platform", "win32"), patch.object(
            quota, "set_windows_app_id", events.set_app_id
        ):
            _, identity, icon_ok = quota.create_root(tk)
        self.assertTrue(identity)
        self.assertTrue(icon_ok)
        self.assertEqual(events.mock_calls, [
            call.set_app_id(), call.Tk(), call.Tk().withdraw(),
            call.Tk().iconbitmap(icon), call.Tk().iconbitmap(default=icon),
        ])

    def test_icon_fallback_after_tk_error(self):
        root = Mock()
        root.iconbitmap.side_effect = RuntimeError("Tk error")
        tk = SimpleNamespace(Tk=lambda: root, TclError=RuntimeError)
        with patch.object(quota, "set_windows_app_id", return_value=False), patch.object(
            quota.sys, "platform", "win32"
        ):
            self.assertEqual(quota.create_root(tk), (root, False, False))

    def test_unfrozen_smoke_check_fails_without_writing(self):
        with tempfile.TemporaryDirectory() as folder:
            report = Path(folder) / "report.json"
            result = subprocess.run([sys.executable, quota.__file__,
                                     "--windows-smoke-report", str(report)],
                                    capture_output=True, timeout=10)
            self.assertEqual(result.returncode, 2)
            self.assertIn(b"packaged Windows application", result.stderr)
            self.assertFalse(report.exists())

if __name__ == "__main__":
    unittest.main()
