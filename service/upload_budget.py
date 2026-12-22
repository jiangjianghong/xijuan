"""上传与管线排队预算管理器：原子预占/归还件数与总字节配额。

覆盖「在传 → 排队 → 执行 → 取消/异常/完成」全生命周期。
使用 threading.Lock 保护状态，保证线程安全与跨事件循环安全；
每个 ticket_id 仅释放一次（幂等），避免异常分支与 finally 重复归还造成负计数。
"""

from __future__ import annotations

import threading

_budget_lock = threading.Lock()
_active_files = 0
_reserved_bytes = 0
_leases: dict[str, int] = {}


def try_reserve_file_slot(ticket_id: str, max_files: int) -> bool:
    """原子尝试预占 1 个上传/排队文件槽位。

    Args:
        ticket_id: 本次上传的唯一预算票据 ID。
        max_files: 允许的并发上传+排队+执行最大件数（<=0 视为拒绝）。

    Returns:
        True 表示预占成功；False 表示已达上限。
    """
    global _active_files
    if not ticket_id:
        return False
    with _budget_lock:
        if ticket_id in _leases:
            return True
        if max_files <= 0 or _active_files >= max_files:
            return False
        _active_files += 1
        _leases[ticket_id] = 0
        return True


def add_reserved_bytes(ticket_id: str, num_bytes: int, max_bytes: int) -> bool:
    """为已预占槽位的票据原子追加字节预算。

    Args:
        ticket_id: 已通过 `try_reserve_file_slot` 登记的票据 ID。
        num_bytes: 待追加的字节数（负值按 0 处理）。
        max_bytes: 总字节预算上限（0 表示不限）。

    Returns:
        True 表示核对并记账成功；False 表示超出总字节上限或票据不存在。
        返回 False 时不修改既有计数，调用方需另行 `release_budget(ticket_id)` 归还槽位。
    """
    global _reserved_bytes
    size = max(0, int(num_bytes))
    limit = int(max_bytes)
    with _budget_lock:
        current = _leases.get(ticket_id)
        if current is None:
            return False
        if limit > 0 and (_reserved_bytes + size) > limit:
            return False
        _reserved_bytes += size
        _leases[ticket_id] = current + size
        return True


def release_budget(ticket_id: str | None) -> bool:
    """幂等归还票据占用的件数槽位与字节预算。"""
    global _active_files, _reserved_bytes
    if not ticket_id:
        return False
    with _budget_lock:
        size = _leases.pop(ticket_id, None)
        if size is None:
            return False
        _active_files = max(0, _active_files - 1)
        _reserved_bytes = max(0, _reserved_bytes - size)
        return True


def snapshot() -> dict[str, int]:
    """返回当前预算占用快照（供监控/诊断与测试断言）。"""
    with _budget_lock:
        return {
            "active_files": _active_files,
            "reserved_bytes": _reserved_bytes,
            "lease_count": len(_leases),
        }


def reset_upload_budget() -> None:
    """清空所有预算计数与票据（仅用于测试隔离）。"""
    global _active_files, _reserved_bytes
    with _budget_lock:
        _active_files = 0
        _reserved_bytes = 0
        _leases.clear()
