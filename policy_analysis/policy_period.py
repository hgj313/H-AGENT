# -*- coding: utf-8 -*-
"""主保单保险期间解析器（批单补齐起止时间用）

背景（2026-12-04 用户需求）
--------------------------
「批单」PDF 里**通常没有保险期间**，只有「批单生效日期」。
例：`批单-重庆优欣耀建筑劳务有限公司-7116013100260154699001.pdf`
    保险单号 8116013100260154699000 / 批单号 7116013100260154699001
    批单生效日期 自2026年12月02日零时起生效   ← 没有保险期间起止
因此批单需要**通过保单号找到主保单**，再从主保单取起始/起止时间。

数据源（按优先级）
------------------
1. **飞书「保险单」表**（`tblo8TZFs2eDqtXZ`）
   —— 主保单自己被分析时，会把「起始时间/起止时间」写进这张表，
      是最权威、最实时的数据源。
   ⚠️ **批单行也要算进来**（2026-12-08 修正）：这张表的批单行，
      其起止时间填的就是**该主保单的保险期间**
      （例：主保单 `6130101040320260000001` 的批单 `-114/-116/-119`
        起止全部是 `2026-01-15 ~ 2027-01-14`，与主保单期间一致）。
      早期版本把批单行整体排除，导致只能回退到「工人保险清单」——
      而工人表的批单行口径是「起始 = 批单生效日」（如 `2026-12-02`），
      **不是**主保单期间 → 期间错。
      现在批单行按 `(起, 止)` 配对计票取**众数**，主保单行仍优先。
2. **本地保单库索引** `policy_library/index_main.json`
   —— 离线快照，428 条主保单，含 `start_date` / `end_date`。
      飞书表里还没有该主保单（或期间尚未回写）时兜底。
3. **飞书「工人保险清单」表**（`tblJssCBnglzleHO`）
   —— 最后兜底：有些主保单**从未被上传**（只有批单），
      但其人员行里已带回了主保单的起止时间。
      ⚠️ 必须按**同一行内的 (起始, 起止) 配对**取众数，
         绝不能分别取两个字段的众数 —— 同一主保单下有多期保单时
         分别取众数会跨行组合出「起始 > 止期」的荒谬值
         （实测 6100601045020260000875 会得出 起=2027-06-15 / 止=2026-06-16）。
      优先使用「无批单号」的行（纯主保单行），其期间最干净。

三个数据源互相独立、互为备份，任一可用即可解析。

用法::

    resolver = PolicyPeriodResolver(client=feishu_client)
    period = resolver.resolve(main_policy_number="8116013100260154699000")
    period.start_date   # '2026-11-29'
    period.end_date     # '2026-12-28'
    period.source       # 'feishu' / 'library' / ''
"""

import json
import logging
import os
import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

# 本地保单库索引目录
LIBRARY_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "policy_library"
)
INDEX_MAIN_PATH = os.path.join(LIBRARY_DIR, "index_main.json")
INDEX_BATCH_PATH = os.path.join(LIBRARY_DIR, "index_batch.json")

# 飞书表缓存有效期（秒）—— 表内容变化不频繁，30 分钟足够
_FEISHU_TTL = 1800

# 本地索引文件 mtime 签名（变化即重载）
_INDEX_SIG_TTL = 60.0

# 「保险单」表的**批单行**能否作为主保单期间来源：至少要有几条一致的批单行
# 才可信。单条批单行的起止可能填的是「批单生效日」而非主保单期间（口径不定），
# 不足以当权威来源 → 交给本地库 / 工人表兜底。
# 依据：主保单 6130101040320260000001 的 7 条批单行起止**完全一致**
# （2026-01-15 ~ 2027-01-14），而单个批单的场景（如测试样例）不可靠。
_BATCH_ROW_MIN_VOTES = 2


def millis_to_date_str(ms: Any) -> str:
    """飞书日期字段（13 位毫秒 int）→ 'YYYY-MM-DD'

    支持 int / float / 'YYYY-MM-DD' 字符串 / None。
    解析失败返回 ""（不污染数据）。
    """
    if ms is None or ms == "":
        return ""
    if isinstance(ms, bool):
        return ""
    if isinstance(ms, (int, float)):
        if int(ms) <= 0:
            return ""   # 0 = 空值（飞书空日期字段可能返回 0）
        try:
            return datetime.fromtimestamp(int(ms) / 1000.0).strftime("%Y-%m-%d")
        except (ValueError, OSError, OverflowError):
            return ""
    s = str(ms).strip()
    if not s:
        return ""
    if s.isdigit() and len(s) in (10, 13):
        val = int(s)
        try:
            return datetime.fromtimestamp(val / (1000.0 if len(s) == 13 else 1.0)).strftime("%Y-%m-%d")
        except (ValueError, OSError, OverflowError):
            return ""
    # 已经是日期字符串 → 取前 10 位；其它格式一律视为无效
    if re.match(r"^\d{4}-\d{1,2}-\d{1,2}", s):
        return s[:10]
    return ""


@dataclass
class PolicyPeriod:
    """一份保单的保险期间"""

    start_date: str = ""
    end_date: str = ""
    source: str = ""                # "feishu" / "library" / ""
    main_policy_number: str = ""

    @property
    def found(self) -> bool:
        return bool(self.start_date or self.end_date)

    def as_dict(self) -> Dict[str, str]:
        return {
            "start_date": self.start_date,
            "end_date": self.end_date,
            "source": self.source,
            "main_policy_number": self.main_policy_number,
        }


class PolicyPeriodResolver:
    """按主保单号解析保险期间

    线程安全（watcher 单线程，但回填工具可能并发调用）。
    """

    def __init__(self, client: Any = None, library_dir: str = ""):
        self._client = client
        self._library_dir = library_dir or LIBRARY_DIR
        self._lock = threading.RLock()
        self._library_map: Dict[str, Dict[str, str]] = {}   # main_no → {start,end}
        self._batch_map: Dict[str, str] = {}                # batch_no → main_no
        self._index_sig = None
        self._index_loaded_at = 0.0
        self._feishu_map: Dict[str, Dict[str, str]] = {}
        self._feishu_loaded_at = 0.0
        self._feishu_failed = False
        self._worker_map: Dict[str, Dict[str, str]] = {}
        self._worker_loaded_at = 0.0
        self._worker_failed = False

    # ==================== 对外接口 ====================

    def resolve(self, main_policy_number: str = "",
                batch_policy_number: str = "") -> PolicyPeriod:
        """解析主保单的保险期间

        Args:
            main_policy_number: 主保单号（批单 PDF 里带「保险单号」的那个）
            batch_policy_number: 批单号（主保单号缺失时用它推导）

        Returns:
            PolicyPeriod；找不到时 start_date/end_date 均为空
        """
        main_no = (main_policy_number or "").strip()
        batch_no = (batch_policy_number or "").strip()

        if not main_no and batch_no:
            main_no = self._derive_main_from_batch(batch_no)

        if not main_no:
            return PolicyPeriod()

        # 1. 飞书表优先（最权威）
        feishu = self._lookup_feishu(main_no)
        if feishu and (feishu["start_date"] or feishu["end_date"]):
            return PolicyPeriod(
                start_date=feishu["start_date"],
                end_date=feishu["end_date"],
                source="feishu",
                main_policy_number=main_no,
            )

        # 2. 本地保单库兜底
        lib = self._lookup_library(main_no)
        if lib and (lib["start_date"] or lib["end_date"]):
            return PolicyPeriod(
                start_date=lib["start_date"],
                end_date=lib["end_date"],
                source="library",
                main_policy_number=main_no,
            )

        # 3. 「工人保险清单」兜底（主保单从未上传、但人员行里有期间）
        wk = self._lookup_worker(main_no)
        if wk and (wk["start_date"] or wk["end_date"]):
            return PolicyPeriod(
                start_date=wk["start_date"],
                end_date=wk["end_date"],
                source="worker",
                main_policy_number=main_no,
            )

        logger.info("未能解析主保单 %s 的保险期间（飞书表/本地库/工人表均无记录）", main_no)
        return PolicyPeriod(main_policy_number=main_no)

    def resolve_for_result(self, result: Dict[str, Any]) -> PolicyPeriod:
        """按分析结果解析期间（自动识别批单/主保单）"""
        return self.resolve(
            main_policy_number=result.get("main_policy_number", ""),
            batch_policy_number=result.get("batch_policy_number", ""),
        )

    def invalidate(self) -> None:
        """清空缓存（表数据或索引文件变化后调用）"""
        with self._lock:
            self._feishu_map = {}
            self._feishu_loaded_at = 0.0
            self._feishu_failed = False
            self._worker_map = {}
            self._worker_loaded_at = 0.0
            self._worker_failed = False
            self._index_sig = None
            self._index_loaded_at = 0.0

    # ==================== 批单号 → 主保单号 ====================

    def _derive_main_from_batch(self, batch_no: str) -> str:
        """批单号推导主保单号

        优先查本地批单索引（准确，含真实关联关系），
        再退回 `policy_number_rules.derive_main_from_batch()`（结构推导）。
        """
        batch_no = (batch_no or "").strip()
        if not batch_no:
            return ""
        self._ensure_library()
        hit = self._batch_map.get(batch_no)
        if hit:
            return hit
        try:
            from .policy_number_rules import derive_main_from_batch
            return derive_main_from_batch(batch_no)
        except Exception as e:
            logger.warning("批单号推导主保单号失败: %s", e)
            return ""

    # ==================== 本地保单库索引 ====================

    def _index_paths(self):
        return (os.path.join(self._library_dir, "index_main.json"),
                os.path.join(self._library_dir, "index_batch.json"))

    def _ensure_library(self) -> None:
        """加载（或按 mtime 重载）本地保单库索引"""
        with self._lock:
            now = time.time()
            if self._index_sig is not None and (now - self._index_loaded_at) < _INDEX_SIG_TTL:
                return
            main_p, batch_p = self._index_paths()
            sig = []
            for p in (main_p, batch_p):
                try:
                    sig.append(int(os.path.getmtime(p) * 1000))
                except OSError:
                    sig.append(0)
            sig = tuple(sig)
            if sig == self._index_sig and self._library_map:
                self._index_loaded_at = now
                return

            lib_map: Dict[str, Dict[str, str]] = {}
            batch_map: Dict[str, str] = {}
            try:
                with open(main_p, "r", encoding="utf-8") as f:
                    data = json.load(f)
                for r in data.get("records", []) or []:
                    no = str(r.get("policy_number") or r.get("main_policy_number") or "").strip()
                    if not no:
                        continue
                    lib_map[no] = {
                        "start_date": str(r.get("start_date") or "").strip(),
                        "end_date": str(r.get("end_date") or "").strip(),
                    }
            except Exception as e:
                logger.warning("加载主保单索引失败: %s", e)

            try:
                with open(batch_p, "r", encoding="utf-8") as f:
                    data = json.load(f)
                for r in data.get("records", []) or []:
                    bno = str(r.get("policy_number") or "").strip()
                    mno = str(r.get("main_policy_number") or "").strip()
                    if not mno:
                        continue
                    if bno:
                        batch_map[bno] = mno
                    # 批单记录里也可能带着主保单号（字段顺序相反的情况）
                    if bno and bno not in lib_map:
                        lib_map[bno] = {
                            "start_date": str(r.get("start_date") or "").strip(),
                            "end_date": str(r.get("end_date") or "").strip(),
                        }
            except Exception as e:
                logger.warning("加载批单索引失败: %s", e)

            self._library_map = lib_map
            self._batch_map = batch_map
            self._index_sig = sig
            self._index_loaded_at = now
            logger.info("已加载本地保单库索引：主保单 %d 条，批单映射 %d 条",
                        len(lib_map), len(batch_map))

    def _lookup_library(self, main_no: str) -> Optional[Dict[str, str]]:
        self._ensure_library()
        with self._lock:
            return self._library_map.get(main_no)

    # ==================== 飞书「保险单」表 ====================

    def _ensure_feishu(self) -> None:
        """拉取「保险单」表的保单号 → 期间映射（带 TTL 缓存）"""
        if not self._client:
            return
        with self._lock:
            now = time.time()
            if self._feishu_loaded_at and (now - self._feishu_loaded_at) < _FEISHU_TTL:
                return
            if self._feishu_failed:
                return

            from .config import (
                INSURANCE_POLICY_TABLE,
                POLICY_NO_FIELD,
                BATCH_NO_FIELD,
                POLICY_TYPE_FIELD,
                POLICY_START_FIELD,
                POLICY_END_FIELD,
            )

            try:
                recs = self._client.search_records(
                    INSURANCE_POLICY_TABLE,
                    field_names=[POLICY_NO_FIELD, BATCH_NO_FIELD, POLICY_TYPE_FIELD,
                                 POLICY_START_FIELD, POLICY_END_FIELD],
                    page_size=500,
                )
            except Exception as e:
                logger.warning("拉取「保险单」表期间信息失败（本次用本地库兜底）: %s", e)
                self._feishu_failed = True
                return

            from .writer import text_value

            fmap: Dict[str, Dict[str, str]] = {}
            # 批单行按 (起,止) 配对计票 —— 见下方说明
            batch_pairs: Dict[str, Dict[str, int]] = {}
            for rec in recs:
                f = rec.get("fields") or {}
                main_no = text_value(f.get(POLICY_NO_FIELD))
                if not main_no:
                    continue
                batch_no = text_value(f.get(BATCH_NO_FIELD))
                ptype = text_value(f.get(POLICY_TYPE_FIELD))
                start = millis_to_date_str(f.get(POLICY_START_FIELD))
                end = millis_to_date_str(f.get(POLICY_END_FIELD))
                if not start and not end:
                    continue
                if start and end and start > end:
                    continue          # 明显异常的行，丢弃
                # 「主保单行」（无批单号）最干净，直接作为来源
                if not batch_no and ptype != "批单":
                    prev = fmap.get(main_no)
                    if prev and (prev.get("start_date") or prev.get("end_date")):
                        continue
                    fmap[main_no] = {"start_date": start, "end_date": end}
                    continue
                # ⚠️ 2026-12-08 修正：
                #   原实现在这里直接 `continue` —— 把批单行**整体排除**在主保单期间来源之外。
                #   但「保险单」表的批单行，其起止时间填的就是**该主保单的保险期间**
                #   （例：主保单 6130101040320260000001 的批单 -114/-116/-119
                #     起止全部是 2026-01-15 ~ 2027-01-14，与主保单期间一致）。
                #   排除后只能回退到「工人保险清单」，而工人表的批单行口径是
                #   「起始 = 批单生效日」（如 2026-12-02），**不是**主保单期间 → 期间错。
                #   故改为：批单行按 (起,止) 配对计票，取众数作为该主保单的期间。
                key = "%s|%s" % (start, end)
                batch_pairs.setdefault(main_no, {})
                batch_pairs[main_no][key] = batch_pairs[main_no].get(key, 0) + 1

            for main_no, pairs in batch_pairs.items():
                if main_no in fmap:
                    continue          # 已有干净的主保单行，不用批单行
                # 票数最多的配对；票数相同时取 key 字典序最小（结果稳定可复现）
                best = min(pairs.items(), key=lambda kv: (-kv[1], kv[0]))
                votes = best[1]
                if votes < _BATCH_ROW_MIN_VOTES:
                    # 只有 1 条批单行 → 无法判断它的起止到底是「主保单期间」
                    # 还是「批单生效日」，不足以作为权威来源，交给本地库/工人表兜底。
                    logger.debug("主保单 %s 仅 1 条批单行，期间存疑，跳过", main_no)
                    continue
                s, e = best[0].split("|", 1)
                fmap[main_no] = {"start_date": s, "end_date": e}

            self._feishu_map = fmap
            self._feishu_loaded_at = now
            self._feishu_failed = False
            logger.info("已拉取「保险单」表期间信息：%d 条主保单有期间", len(fmap))

    def _lookup_feishu(self, main_no: str) -> Optional[Dict[str, str]]:
        self._ensure_feishu()
        with self._lock:
            return self._feishu_map.get(main_no)

    # ==================== 飞书「工人保险清单」表（最后兜底） ====================

    def _ensure_worker(self) -> None:
        """从「工人保险清单」聚合「主保单号 → 保险期间」（懒加载 + TTL）"""
        if not self._client:
            return
        with self._lock:
            now = time.time()
            if self._worker_loaded_at and (now - self._worker_loaded_at) < _FEISHU_TTL:
                return
            if self._worker_failed:
                return

            from .config import WORKER_INSURANCE_TABLE
            from .writer import text_value

            try:
                recs = self._client.search_records(
                    WORKER_INSURANCE_TABLE,
                    field_names=["保单号", "批单号", "起始时间", "起止时间"],
                    page_size=500,
                )
            except Exception as e:
                logger.warning("拉取「工人保险清单」期间信息失败: %s", e)
                self._worker_failed = True
                return

            # 按「同一行内的 (起始, 起止) 配对」计数
            #   clean_pairs: 无批单号的行（纯主保单行）—— 优先使用
            #   all_pairs:   全部行 —— 兜底
            clean_pairs: Dict[str, Dict[str, int]] = {}
            all_pairs: Dict[str, Dict[str, int]] = {}
            for rec in recs:
                f = rec.get("fields") or {}
                main_no = text_value(f.get("保单号"))
                if not main_no:
                    continue
                start = millis_to_date_str(f.get("起始时间"))
                end = millis_to_date_str(f.get("起止时间"))
                if not start and not end:
                    continue
                if start and end and start > end:
                    continue          # 明显异常的行，丢弃
                key = "%s|%s" % (start, end)
                all_pairs.setdefault(main_no, {})
                all_pairs[main_no][key] = all_pairs[main_no].get(key, 0) + 1
                if not text_value(f.get("批单号")):
                    clean_pairs.setdefault(main_no, {})
                    clean_pairs[main_no][key] = clean_pairs[main_no].get(key, 0) + 1

            wmap: Dict[str, Dict[str, str]] = {}
            for main_no, pairs in all_pairs.items():
                src = clean_pairs.get(main_no) or pairs
                # 票数最多的配对；票数相同时取 key 字典序最小（结果稳定可复现）
                best = min(src.items(), key=lambda kv: (-kv[1], kv[0]))
                s, e = best[0].split("|", 1)
                if not s and not e:
                    continue
                wmap[main_no] = {"start_date": s, "end_date": e,
                                 "votes": str(best[1])}
            self._worker_map = wmap
            self._worker_loaded_at = now
            self._worker_failed = False
            logger.info("已聚合「工人保险清单」期间信息：%d 个主保单号", len(wmap))

    def _lookup_worker(self, main_no: str) -> Optional[Dict[str, str]]:
        self._ensure_worker()
        with self._lock:
            return self._worker_map.get(main_no)
