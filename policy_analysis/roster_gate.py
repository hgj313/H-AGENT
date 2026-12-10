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

口径（2026-12-11 重写）
----------------------
判期取「起始时间」的三级来源，**逐级下探，取到即用**：

1. `result["overall_start_date"]`（AI 提取的保险期间起始）
2. `PolicyPeriodResolver.resolve(main, batch)` —— **批单走主保单**：
   批单 PDF 本身没有保险期间，必须用主保单号（主保单号缺失时由批单号推导）
   去查主保单的起始/起止
3. 人员级 `persons[*].start_date` 的**最早**值（批单行该值 = 批单生效日）

⚠️ 三级都取不到 → **暂存，不入库**（2026-12-11 用户要求）。
   旧口径「空值即放行」是 12-15 起期的人 12-09 就进表的直接原因：
   「保险单」表里那批记录只落了保单号，类型/期间全空 → 闸门判定「空=放行」，
   实际人员行却带着 AI 给的 12-15。
   为避免期间永远解析不出导致人员永久缺失，暂存项按
   `UNRESOLVED_RETRY_SEC` 周期重试解析；重试 `UNRESOLVED_MAX_ATTEMPTS` 次
   仍解析不出 → 按旧口径入库并告警（宁写不丢，但留痕）。

- 按**人**拆分：同一批里已起期的人立即入库，未起期的人单独暂存
  （批单常同时含「续保」和「新加」人员，起期日不同）
- 今天 == 起始时间 → **视为已到**（用户原话「到达起始时间或者晚于起始时间」）
"""

import json
import os
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from .config import PROJECT_ROOT

# 期间解析不出时的重试节奏（秒）：给「保险单」表/本地库回填留出时间
UNRESOLVED_RETRY_SEC = 2 * 3600
# 期间始终解析不出时的最大重试次数（超过后按旧口径入库并告警）
UNRESOLVED_MAX_ATTEMPTS = 2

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

    ⚠️ 2026-12-11：**仅用于暂存队列条目的到期判定**（条目的 start_date 是
       已经判期确定下来的值）。真正的入库判期请用 `resolve_start()`，
       它对「三级来源全空」返回 unresolved，绝不无条件放行。
    """
    start = parse_date(start_raw)
    if start is None:
        return True
    today = today or date.today()
    return today >= start


@dataclass
class Gate:
    """人员入库判期结果"""

    started: bool                 # 是否允许立即入库
    start: Optional[date] = None  # 判出的起始日期
    raw: str = ""                 # 起始日期的原始字符串（暂存时落盘用）
    source: str = ""              # ai / resolver:<源> / person / unresolved
    unresolved: bool = False      # 三级来源全空 → 无法判期

    def describe(self) -> str:
        if self.unresolved:
            return "期间无法确定"
        return "%s（来源 %s）" % (self.raw or self.start, self.source or "-")


def resolve_start(result: Dict[str, Any], resolver: Any = None,
                  today: Optional[date] = None) -> Gate:
    """判定一条提取结果的人员能否入库（2026-12-11 新口径）

    三级来源依次下探：AI 期间 → 主保单期间（批单走主保单）→ 人员级最早起始。
    全取不到 → `unresolved=True`，调用方必须**暂存而不是放行**。

    Args:
        result: 含 overall_start_date / main_policy_number / batch_policy_number /
                persons 的提取结果（或暂存条目里的 policy_info）
        resolver: `policy_analysis.policy_period.PolicyPeriodResolver`，
                  传 None 则跳过第 2 级（离线/测试场景）
        today: 判定基准日，默认今天（测试可注入）
    """
    today = today or date.today()
    info = result or {}

    # 1. AI 提取的保险期间起始
    raw = str(info.get("overall_start_date") or "").strip()
    d = parse_date(raw)
    if d:
        return Gate(today >= d, d, raw, "ai")

    # 2. 批单 → 主保单期间（批单 PDF 本身没有保险期间）
    if resolver is not None:
        period = None
        try:
            period = resolver.resolve(
                str(info.get("main_policy_number") or "").strip(),
                str(info.get("batch_policy_number") or "").strip(),
            )
        except Exception:
            period = None
        if period is not None and getattr(period, "found", False):
            d2 = parse_date(getattr(period, "start_date", ""))
            if d2:
                return Gate(today >= d2, d2, str(period.start_date), "resolver:%s" % (period.source or "-"))

    # 3. 人员级起始时间（批单行 = 批单生效日）：取最早，够早的那部分先入库
    starts = [parse_date((p or {}).get("start_date")) for p in (info.get("persons") or [])]
    starts = [s for s in starts if s]
    if starts:
        d3 = min(starts)
        return Gate(today >= d3, d3, d3.strftime("%Y-%m-%d"), "person")

    return Gate(False, None, "", "unresolved", True)


def split_due(persons: List[dict], default_start: Optional[date] = None,
              today: Optional[date] = None) -> Tuple[List[dict], List[dict]]:
    """把人员按「自己那一行的起始时间」拆成（已起期, 未起期）

    人员行起始时间取值与 `writer._build_person_fields` 一致：
    `person.start_date` 优先，缺失才用判期结果 `default_start`。
    两者都空 → 视为已起期（无法证明未起期，按旧口径入库）。
    """
    today = today or date.today()
    due: List[dict] = []
    future: List[dict] = []
    for p in persons or []:
        s = parse_date((p or {}).get("start_date")) or default_start
        if s is None or today >= s:
            due.append(p)
        else:
            future.append(p)
    return due, future


def earliest_start(persons: List[dict], default_start: Optional[date] = None) -> str:
    """一批人员的**最早**起始日（暂存条目的 start_date，用于到期判定）"""
    starts = [parse_date((p or {}).get("start_date")) for p in (persons or [])]
    starts = [s for s in starts if s]
    if starts:
        return min(starts).strftime("%Y-%m-%d")
    if default_start is not None:
        return default_start.strftime("%Y-%m-%d")
    return ""


def make_entry(record_id: str, result: Dict[str, Any]) -> Dict[str, Any]:
    """把一次提取结果打包成暂存条目（只留必要字段，控制文件体积）"""
    return make_entry_from_info(
        record_id, result, result.get("persons") or [],
        start_raw=str(result.get("overall_start_date") or ""),
    )


def make_entry_from_info(record_id: str, policy_info: Dict[str, Any],
                         persons: List[dict], start_raw: str = "",
                         unresolved: bool = False) -> Dict[str, Any]:
    """按「保单信息 + 指定人员子集」打包暂存条目

    ⚠️ 支持人员子集（2026-12-11）：批单常同时含续保人员（已起期）与
       新增人员（未起期），只能把**未起期的那部分**暂存。
    """
    info = {k: (policy_info or {}).get(k, "") for k in RESULT_KEYS}
    now = datetime.now()
    entry: Dict[str, Any] = {
        "record_id": record_id,
        "start_date": start_raw or "",
        "policy_number": info.get("main_policy_number", ""),
        "batch_policy_number": info.get("batch_policy_number", ""),
        "persons": persons or [],
        "policy_info": info,
        "deferred_at": now.strftime("%Y-%m-%d %H:%M:%S"),
        "attempts": 0,
    }
    if unresolved:
        entry["unresolved"] = True
        entry["retry_after"] = _ts(now + timedelta(seconds=UNRESOLVED_RETRY_SEC))
        entry["last_error"] = "保险期间三级来源均为空（AI / 主保单 / 人员行）"
    return entry


def _ts(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def _parse_ts(raw: Any) -> Optional[datetime]:
    s = str(raw or "").strip()
    if not s:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(s[:19], fmt)
        except ValueError:
            continue
    return None


def _person_key(p: dict) -> str:
    return "%s|%s" % (str((p or {}).get("name", "")).strip(),
                      str((p or {}).get("id_number", "")).strip())


def _merge_persons(old: List[dict], new: List[dict]) -> List[dict]:
    """合并人员列表（按 姓名+证件号 去重，新数据覆盖旧的同名项）"""
    out: List[dict] = []
    seen = set()
    for p in (new or []) + (old or []):
        k = _person_key(p)
        if k in seen:
            continue
        seen.add(k)
        out.append(p)
    return out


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
    """把该记录的人员入库动作延后到起始时间（幂等覆盖）

    兼容旧调用：整批 persons + result 里的 overall_start_date。
    新代码请用 `defer_persons()`（支持人员子集与 unresolved 标记）。
    """
    entry = make_entry(record_id, result)
    pending = load_pending()
    pending[fingerprint] = _merge_entry(pending.get(fingerprint), entry)
    save_pending(pending)
    return pending[fingerprint]


def defer_persons(fingerprint: str, record_id: str, policy_info: Dict[str, Any],
                  persons: List[dict], start_raw: str = "",
                  unresolved: bool = False) -> Dict[str, Any]:
    """把**指定人员**的入库动作延后（幂等合并）

    Args:
        fingerprint: 队列键。监听用 `record_id:file_token`；
                     其它入口用 `policy:<保单号>:<起始>`，保证同一保单不重复暂存。
        unresolved: 期间三级来源全空 → 按周期重试解析（不是无条件放行）
    """
    entry = make_entry_from_info(record_id, policy_info, persons,
                                 start_raw=start_raw, unresolved=unresolved)
    pending = load_pending()
    old = pending.get(fingerprint)
    pending[fingerprint] = _merge_entry(old, entry)
    save_pending(pending)
    return pending[fingerprint]


def _merge_entry(old: Optional[Dict[str, Any]], new: Dict[str, Any]) -> Dict[str, Any]:
    """同一队列键的重复暂存 → 合并人员，而不是覆盖（避免丢失先前暂存的人）"""
    if not old:
        return new
    merged = dict(old)
    merged.update({k: v for k, v in new.items() if k != "persons"})
    merged["persons"] = _merge_persons(old.get("persons") or [], new.get("persons") or [])
    # 期间解析成功后要清掉旧的 unresolved 标记
    if not new.get("unresolved"):
        merged.pop("unresolved", None)
        merged.pop("retry_after", None)
    merged["deferred_at"] = old.get("deferred_at") or new.get("deferred_at")
    merged["attempts"] = 0
    return merged


def due_keys(pending: Optional[Dict[str, Dict[str, Any]]] = None,
             today: Optional[date] = None,
             now: Optional[datetime] = None) -> List[str]:
    """列出可以补写的 fingerprint

    - 普通条目：到了起始时间即到期（`is_started`）
    - `unresolved` 条目（期间三级来源全空）：**不立即到期**，
      到达 `retry_after` 才尝试重新解析（2026-12-11）
    """
    pending = load_pending() if pending is None else pending
    now = now or datetime.now()
    out: List[str] = []
    for k, e in pending.items():
        e = e or {}
        if e.get("unresolved"):
            ra = _parse_ts(e.get("retry_after"))
            if ra and now < ra:
                continue
            out.append(k)
            continue
        if is_started(e.get("start_date"), today):
            out.append(k)
    return out
