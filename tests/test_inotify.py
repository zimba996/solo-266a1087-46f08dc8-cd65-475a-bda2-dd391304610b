"""原生 ctypes inotify 封装的真实事件测试（不依赖第三方库）。"""

import tempfile
import threading
import time
import unittest
from pathlib import Path

from app.inotify_watch import (
    IN_CLOSE_WRITE,
    InotifyLoop,
    InotifyWatcher,
    decode_mask,
)


class InotifyWatchTest(unittest.TestCase):
    def test_receives_close_write_event(self):
        with tempfile.TemporaryDirectory() as d:
            dir_path = Path(d)
            watcher = InotifyWatcher()
            wd = watcher.add_watch(str(dir_path), IN_CLOSE_WRITE | 0x00000100)  # CLOSE_WRITE|CREATE
            events = []
            got = threading.Event()

            def on_event(ev):
                events.append(ev)
                if ev.mask & IN_CLOSE_WRITE and ev.name == "sample.json":
                    got.set()

            stop = threading.Event()
            loop = InotifyLoop(watcher, on_event, stop_event=stop, poll_timeout=0.1)
            loop.start()
            try:
                target = dir_path / "sample.json"
                target.write_text('{"workpiece_id": "W-T", "torque_nm": 100}', encoding="utf-8")
                self.assertTrue(got.wait(timeout=5), "未在 5s 内收到 IN_CLOSE_WRITE")
                close_events = [e for e in events if e.name == "sample.json" and e.mask & IN_CLOSE_WRITE]
                self.assertTrue(close_events)
                self.assertIn("IN_CLOSE_WRITE", decode_mask(close_events[0].mask))
                self.assertEqual(close_events[0].wd, wd)
            finally:
                stop.set()
                loop.join(timeout=2)
                watcher.close()

    def test_overflow_constant_decodes(self):
        self.assertIn("IN_Q_OVERFLOW", decode_mask(0x4000))


if __name__ == "__main__":
    unittest.main()
