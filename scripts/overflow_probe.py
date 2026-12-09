#!/usr/bin/env python3
"""最小 inotify 队列溢出探针（配合 strace 取系统调用证据）。

不排空 inotify 队列，在监视目录里高速创建约 7000 个样例文件
（每个文件 create/write/close 产生 3 个事件，远超默认
fs.inotify.max_queued_events=16384），然后读取事件流，
直到拿到内核投递的 IN_Q_OVERFLOW 事件：

    struct inotify_event { int wd=-1; uint32_t mask=0x4000; ... len=0; }
    字节: ff ff ff ff 00 40 00 00 00 00 00 00 00 00 00 00

在 strace 下应能看到类似：
    read(3, "\\377\\377\\377\\377\\0@\\0\\0\\0\\0\\0\\0\\0\\0\\0\\0", 65536) = 16
"""

from __future__ import annotations

import argparse
import ctypes
import ctypes.util
import os
from pathlib import Path

libc = ctypes.CDLL(ctypes.util.find_library("c") or "libc.so.6", use_errno=True)
libc.inotify_init1.restype = ctypes.c_int
libc.inotify_init1.argtypes = [ctypes.c_int]
libc.inotify_add_watch.restype = ctypes.c_int
libc.inotify_add_watch.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]
libc.read.restype = ctypes.c_ssize_t
libc.read.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_size_t]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", default="/tmp/torque-overflow-probe")
    ap.add_argument("--files", type=int, default=7000)
    args = ap.parse_args()

    watched = Path(args.dir)
    watched.mkdir(parents=True, exist_ok=True)

    fd = libc.inotify_init1(0)
    if fd < 0:
        raise OSError(ctypes.get_errno(), "inotify_init1 failed")
    wd = libc.inotify_add_watch(fd, os.fsencode(str(watched)), 0x1FF)
    print(f"[probe] inotify fd={fd} watch wd={wd} dir={watched}", flush=True)

    for i in range(args.files):
        (watched / f"probe-{i:05d}.json").write_text(
            '{"workpiece_id": "P", "torque_nm": 100.0}', encoding="utf-8"
        )
    print(f"[probe] 已写入 {args.files} 个样例文件（未读取队列）", flush=True)

    buf = (ctypes.c_char * 65536)()
    overflow = None
    for _ in range(128):
        n = libc.read(fd, buf, 65536)
        if n <= 0:
            break
        raw = bytes(buf[:n])
        idx = raw.find(b"\xff\xff\xff\xff\x00\x40\x00\x00")
        if idx >= 0:
            overflow = raw[idx:idx + 16]
            break

    if overflow is None:
        print("[probe] 未捕获 IN_Q_OVERFLOW", flush=True)
        return 2
    print(f"[probe] 捕获 IN_Q_OVERFLOW 16 字节: {overflow.hex(' ')}", flush=True)
    print("[probe] wd=-1 (ffffffff) mask=0x00004000 (00 40 00 00) => 真实队列溢出", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
