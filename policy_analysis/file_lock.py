# -*- coding: utf-8 -*-
"""跨进程排他锁（Windows `msvcrt.locking` / POSIX `fcntl.flock`）

背景
----
「工人保险清单」表会被**两个彼此独立的进程**写入：

1. `policy_analysis` 常驻监听（Session 0 / SYSTEM 身份，watchdog 守护）
2. `policy_analysis.import_local_pdfs`（人工触发的批量导入）

两者各自在内存里维护一份「这个人是否已存在」的快照。若不加锁：

    t0  进程A 建索引        → 认为「张某不存在」
    t1  进程B 写入张某      → 建行
    t2  进程A 仍按旧快照判定 → 又建一行
    ⇒ 同一证件号出现多行

2026-11-30 实测因此产生 **83 组重复行**（176 条记录参与）。

解决
----
把「读索引 → 判定存在与否 → 写表」整段临界区放进**同一把跨进程排他锁**：

    with cross_process_lock("worker_insurance"):
        index = writer._build_existing_index()   # 锁内读，必然新鲜
        writer.write_persons(..., index=index)    # 锁内写

⚠️ **2026-12-02 起写入语义已改为「纯新增」**
`write_persons()` 不再查表、不再替换，一律 `batch_create` →
「存在性判定」的竞态**从根上消失**，不再需要全表索引。
本锁**仍然保留**：同一张表并发写入时，锁能让 `batch_create` 串行化，
规避飞书侧写入冲突/限流，也便于排查。

    # 现在的写法（write_persons 内部自取锁）
    writer.write_persons(persons, policy_info)

特性
----
- **进程内可重入**：同一进程嵌套获取同一把锁不会自锁（用 `_HELD` 深度计数）。
- **崩溃自动释放**：锁绑定在文件描述符上，进程退出/文件关闭即释放，
  不会出现「进程挂了锁永远不释放」。
- **跨用户可用**：锁文件放在仓库根目录，SYSTEM 与普通用户都能读写。
"""

from __future__ import annotations

import contextlib
import logging
import os
import time
from typing import Dict, Iterator

try:  # Windows
    import msvcrt
except ImportError:  # pragma: no cover - POSIX
    msvcrt = None  # type: ignore[assignment]

try:  # POSIX
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

# 锁文件目录：仓库根（policy_analysis/ 的上一级）
_LOCK_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# 进程内已持有的锁：name → 深度
_HELD: Dict[str, int] = {}


def lock_path(name: str) -> str:
    """锁文件绝对路径"""
    return os.path.join(_LOCK_DIR, ".lock_%s" % name)


def is_held(name: str) -> bool:
    """当前进程是否已持有该锁（用于判断外部索引是否在锁内构建）"""
    return name in _HELD


def _try_lock(f) -> bool:
    """尝试立即加锁；成功返回 True，失败返回 False"""
    f.seek(0)
    try:
        if msvcrt is not None:
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        elif fcntl is not None:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        else:  # pragma: no cover - 两个库都没有
            return True
        return True
    except OSError:
        return False


def _unlock(f) -> None:
    try:
        f.seek(0)
        if msvcrt is not None:
            msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
        elif fcntl is not None:
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass


@contextlib.contextmanager
def cross_process_lock(
    name: str, timeout: float = 300.0, poll: float = 0.25
) -> Iterator[bool]:
    """获取跨进程排他锁

    Args:
        name: 锁名（会生成 `<仓库根>/.lock_<name>`）
        timeout: 等待超时（秒）
        poll: 轮询间隔（秒）

    Yields:
        True = 拿到锁；False = 超时未拿到（调用方应放弃本次写入而不是硬写）
    """
    # 进程内可重入
    if name in _HELD:
        _HELD[name] += 1
        try:
            yield True
        finally:
            _HELD[name] -= 1
            if _HELD[name] <= 0:
                _HELD.pop(name, None)
        return

    path = lock_path(name)
    try:
        f = open(path, "r+b")
    except FileNotFoundError:
        f = open(path, "w+b")

    try:
        # 锁区间至少要有 1 个字节
        f.seek(0, os.SEEK_END)
        if f.tell() == 0:
            f.write(b"0")
            f.flush()
        f.seek(0)

        deadline = time.time() + timeout
        acquired = False
        while True:
            if _try_lock(f):
                acquired = True
                break
            if time.time() >= deadline:
                break
            time.sleep(poll)

        if not acquired:
            logger.warning("获取锁 %s 超时（%ss），放弃本次写入", path, timeout)
            yield False
            return

        _HELD[name] = 1
        try:
            yield True
        finally:
            _HELD.pop(name, None)
            _unlock(f)
    finally:
        try:
            f.close()
        except OSError:
            pass
