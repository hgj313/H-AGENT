# -*- coding: utf-8 -*-
"""人员入库前置条件：到了保单起始时间才写「工人保险清单」

需求（2026-12-08 用户提出）
--------------------------
「保险单」表新增一条保单时，只有 **今天 >= 保单起始时间** 才把提取到的人员
写入「工人保险清单」表；起始时间在未来 → 先暂存，到期后自动补写。

为什么必须暂存，不能直接跳过
----------------------------
监听对每条记录**只处理一次**（处理完状态写 `done`，之后永久跳过）。
若未到期时直接丢掉 persons，等到期也**不会**有人再来写 → 人员永久缺失。
所以未到期的结果连 persons 一起落盘到 `policy_roster_pending.json`，
由每轮轮询的 `due_keys()` 检出到期项补写，**不重跑 LLM**
（省额度，也避免再被内容审核 1026 拦住）。

口径
----
- 起始时间取 `result["overall_start_date"]`
  - 主保单：AI 提取期间
  - 批单：**主保单**期间（`policy_period.py` 统一口径），故批单生效日在主保单
    期间内 → 立即入库；只有主保单本身尚未起期时才延后
- 空值 / 无法解析 → **不拦截**（历史缺期间的数据保持原行为，宁写不丢）
- 今天 == 起始时间 → **视为已到**（用户原话「到达起始时间或者晚于起始时间」）
"""

import json
import os
import re
from datetime import date, datetime
from typing import Any, Dict, List, Optional

from .config import PROJECT_ROOT

# 未到期人员清单的暂存文件（与状态文件同目录）
PENDING_PATH = os.path.join(PROJECT_ROOT, "policy_roster_pending.json")

# 暂存时保留的 result 键（足够 write_persons 组装人员行字段）
RESULT_KEYS = (
    "main_policy_number",
    "batch_policy_number",
    "policy_type",
    "insurance_company",
    "overall_start_date",
    "overall_end_date",
)

_CN_DATE_RE = re.compile(r"^(\d{4})\s*[年\-/.]\s*(\d{1,2})\s*[月\-/.]\s*(\d{1,2})\s*日?$")


def parse_date(raw: Any) -> Optional[date]:
    """宽松解析日期 → date；解析不出返回 None

    支持：`2026-01-15` / `2026/1/15` / `2026.01.15` / `2026年1月15日`
    / 带时间（`2026-01-15 00:00:00`、ISO `T`）/ 10 位秒 / 13 位毫秒时间戳。
    """
    if raw is None or raw == "":
        return None
    if isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = int(raw)
        if val <= 0:
            return None
        sec = val / 1000.0 if val > 10_000_000_000 else float(val)
        try:
            return datetime.fromtimestamp(sec).date()
        except (OverflowError, OSError, ValueError):
            return None

    s = str(raw).strip()
    if not s:
        return None

    # 纯数字时间戳
    if s.isdigit() and len(s) in (10, 13):
        return parse_date(int(s))

    # 去掉时间部分，统一分隔符
    s = s.split("T")[0].split(" ")[0].strip()
    m = _CN_DATE_RE.match(s)
    if not m:
        return None
    try:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


def is_started(start_raw: Any, today: Optional[date] = None) -> bool:
    """保单是否已到起始时间（可入库）

    - 空值 / 无法解析 → True（不拦截）
    - today >= start   → True
    - today <  start   → False（需延后）
    """
    start = parse_date(start_raw)
    if start is None:
        return True
    today = today or date.today()
    return today >= start


def make_entry(record_id: str, result: Dict[str, Any]) -> Dict[str, Any]:
    """把一次提取结果打包成暂存条目（只留必要字段，控制文件体积）"""
    info = {k: result.get(k, "") for k in RESULT_KEYS}
    return {
        "record_id": record_id,
        "start_date": result.get("overall_start_date", ""),
        "policy_number": result.get("main_policy_number", ""),
        "batch_policy_number": result.get("batch_policy_number", ""),
        "persons": result.get("persons") or [],
        "policy_info": info,
        "deferred_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "attempts": 0,
    }


# ==================== 暂存文件读写 ====================

def load_pending() -> Dict[str, Dict[str, Any]]:
    if not os.path.exists(PENDING_PATH):
        return {}
    try:
        with open(PENDING_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        # 文件损坏不能拖垮监听：当作空队列，下轮会重新暂存
        return {}


def save_pending(pending: Dict[str, Dict[str, Any]]) -> None:
    try:
        tmp = PENDING_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(pending, f, ensure_ascii=False, indent=1)
        os.replace(tmp, PENDING_PATH)
    except Exception:
        pass


def defer(fingerprint: str, record_id: str, result: Dict[str, Any]) -> Dict[str, Any]:
    """把该记录的人员入库动作延后到起始时间（幂等覆盖）"""
    pending = load_pending()
    entry = make_entry(record_id, result)
    pending[fingerprint] = entry
    save_pending(pending)
    return entry


def due_keys(pending: Optional[Dict[str, Dict[str, Any]]] = None,
             today: Optional[date] = None) -> List[str]:
    """列出已到起始时间、可以补写的 fingerprint"""
    pending = load_pending() if pending is None else pending
    return [k for k, e in pending.items()
            if is_started((e or {}).get("start_date"), today)]
