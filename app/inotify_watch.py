"""通过 ctypes 直接调用 Linux inotify 系统调用的极简封装。

不依赖第三方 inotify 库；strace 下可以看到真实的
``inotify_init1`` / ``inotify_add_watch`` / ``read`` 调用，
溢出时 ``read`` 返回的事件 mask 含 ``IN_Q_OVERFLOW (0x4000)``。
"""

from __future__ import annotations

import ctypes
import ctypes.util
import errno
import select
import struct
import threading
from dataclasses import dataclass
from typing import Callable

# ---- inotify 掩码 / 常量（见 <linux/inotify.h>） ----
IN_ACCESS = 0x00000001
IN_MODIFY = 0x00000002
IN_ATTRIB = 0x00000004
IN_CLOSE_WRITE = 0x00000008
IN_CLOSE_NOWRITE = 0x00000010
IN_OPEN = 0x00000020
IN_MOVED_FROM = 0x00000040
IN_MOVED_TO = 0x00000080
IN_CREATE = 0x00000100
IN_DELETE = 0x00000200
IN_DELETE_SELF = 0x00000400
IN_MOVE_SELF = 0x00000800
IN_UNMOUNT = 0x00002000
IN_ISDIR = 0x40000000
IN_Q_OVERFLOW = 0x00004000
IN_IGNORED = 0x00008000

IN_NONBLOCK = 0o00004000  # Linux O_NONBLOCK
IN_CLOEXEC = 0o2000000

WATCH_ALL_EVENTS = (
    IN_ACCESS | IN_MODIFY | IN_ATTRIB | IN_CLOSE_WRITE | IN_CLOSE_NOWRITE
    | IN_OPEN | IN_MOVED_FROM | IN_MOVED_TO | IN_CREATE | IN_DELETE
    | IN_DELETE_SELF | IN_MOVE_SELF
)

_MASK_NAMES: list[tuple[int, str]] = [
    (IN_ACCESS, "IN_ACCESS"),
    (IN_MODIFY, "IN_MODIFY"),
    (IN_ATTRIB, "IN_ATTRIB"),
    (IN_CLOSE_WRITE, "IN_CLOSE_WRITE"),
    (IN_CLOSE_NOWRITE, "IN_CLOSE_NOWRITE"),
    (IN_OPEN, "IN_OPEN"),
    (IN_MOVED_FROM, "IN_MOVED_FROM"),
    (IN_MOVED_TO, "IN_MOVED_TO"),
    (IN_CREATE, "IN_CREATE"),
    (IN_DELETE, "IN_DELETE"),
    (IN_DELETE_SELF, "IN_DELETE_SELF"),
    (IN_MOVE_SELF, "IN_MOVE_SELF"),
    (IN_UNMOUNT, "IN_UNMOUNT"),
    (IN_Q_OVERFLOW, "IN_Q_OVERFLOW"),
    (IN_IGNORED, "IN_IGNORED"),
    (IN_ISDIR, "IN_ISDIR"),
]

_EVENT_HEADER = struct.Struct("=iIII")  # wd, mask, cookie, len
EVENT_HEADER_SIZE = _EVENT_HEADER.size  # 16


def decode_mask(mask: int) -> str:
    names = [name for bit, name in _MASK_NAMES if mask & bit]
    return "|".join(names) if names else f"0x{mask:x}"


@dataclass
class InotifyEvent:
    wd: int
    mask: int
    cookie: int
    name: str

    @property
    def is_overflow(self) -> bool:
        return bool(self.mask & IN_Q_OVERFLOW)

    def mask_text(self) -> str:
        return decode_mask(self.mask)


_libc = ctypes.CDLL(ctypes.util.find_library("c") or "libc.so.6", use_errno=True)
_libc.inotify_init1.restype = ctypes.c_int
_libc.inotify_init1.argtypes = [ctypes.c_int]
_libc.inotify_add_watch.restype = ctypes.c_int
_libc.inotify_add_watch.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]
_libc.inotify_rm_watch.restype = ctypes.c_int
_libc.inotify_rm_watch.argtypes = [ctypes.c_int, ctypes.c_int]
_libc.read.restype = ctypes.c_ssize_t
_libc.read.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_size_t]
_libc.close.restype = ctypes.c_int
_libc.close.argtypes = [ctypes.c_int]


class InotifyWatcher:
    """单个 inotify 实例；``read_events`` 非阻塞排空当前队列。"""

    def __init__(self, buffer_size: int = 65536):
        self.fd = _libc.inotify_init1(IN_NONBLOCK | IN_CLOEXEC)
        if self.fd < 0:
            code = ctypes.get_errno()
            raise OSError(code, f"inotify_init1 失败: {errno.errorcode.get(code)}")
        self._buffer = (ctypes.c_char * buffer_size)()
        self._buffer_size = buffer_size

    def add_watch(self, path: str, mask: int = WATCH_ALL_EVENTS) -> int:
        wd = _libc.inotify_add_watch(self.fd, os_fsencode(path), mask)
        if wd < 0:
            code = ctypes.get_errno()
            raise OSError(code, f"inotify_add_watch({path}) 失败: {errno.errorcode.get(code)}")
        return wd

    def remove_watch(self, wd: int) -> None:
        _libc.inotify_rm_watch(self.fd, wd)

    def close(self) -> None:
        if self.fd >= 0:
            _libc.close(self.fd)
            self.fd = -1

    def read_events(self, timeout: float = 0.2) -> list[InotifyEvent]:
        if self.fd < 0:
            return []
        ready, _, _ = select.select([self.fd], [], [], timeout)
        if not ready:
            return []
        events: list[InotifyEvent] = []
        while True:
            n = _libc.read(self.fd, self._buffer, self._buffer_size)
            if n < 0:
                code = ctypes.get_errno()
                if code == errno.EAGAIN or code == errno.EWOULDBLOCK:
                    break
                if code == errno.EINTR:
                    continue
                raise OSError(code, f"read(inotify) 失败: {errno.errorcode.get(code)}")
            if n == 0:
                break
            events.extend(self._parse(n))
            if n < self._buffer_size:
                break
        return events

    def _parse(self, n: int) -> list[InotifyEvent]:
        out: list[InotifyEvent] = []
        off = 0
        while off + EVENT_HEADER_SIZE <= n:
            wd, mask, cookie, name_len = _EVENT_HEADER.unpack_from(self._buffer, off)
            name = ""
            if name_len > 0:
                raw = bytes(self._buffer[off + EVENT_HEADER_SIZE: off + EVENT_HEADER_SIZE + name_len])
                name = raw.split(b"\x00", 1)[0].decode("utf-8", "replace")
            out.append(InotifyEvent(wd=wd, mask=mask, cookie=cookie, name=name))
            off += EVENT_HEADER_SIZE + name_len
        return out

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass


def os_fsencode(path: str) -> bytes:
    import os

    return os.fsencode(path)


EventCallback = Callable[[InotifyEvent], None]
OverflowCallback = Callable[[InotifyEvent], None]


class InotifyLoop(threading.Thread):
    """后台线程：循环读取 inotify 事件并回调；``stop_event`` 置位后退出。"""

    def __init__(
        self,
        watcher: InotifyWatcher,
        on_event: EventCallback,
        on_overflow: OverflowCallback | None = None,
        stop_event: threading.Event | None = None,
        poll_timeout: float = 0.25,
        name: str = "inotify-loop",
    ):
        super().__init__(name=name, daemon=True)
        self.watcher = watcher
        self.on_event = on_event
        self.on_overflow = on_overflow
        self.stop_event = stop_event or threading.Event()
        self.poll_timeout = poll_timeout
        self.overflow_count = 0

    def run(self) -> None:
        while not self.stop_event.is_set():
            try:
                events = self.watcher.read_events(timeout=self.poll_timeout)
            except OSError:
                if self.stop_event.is_set():
                    break
                raise
            for ev in events:
                if ev.is_overflow:
                    self.overflow_count += 1
                    if self.on_overflow:
                        try:
                            self.on_overflow(ev)
                        except Exception:
                            pass
                    continue
                try:
                    self.on_event(ev)
                except Exception:
                    # 单个事件处理失败不应杀死监视线程
                    pass
