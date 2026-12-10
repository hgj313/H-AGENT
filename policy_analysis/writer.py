# -*- coding: utf-8 -*-
"""回写器：把 AI 分析结果写回飞书

1. 回写「保险单」表：保险单号、批单号、**保单类型、起始时间、起止时间**（按 record_id 更新）
   - 「保单类型」是单选字段，选项只有 `保单` / `批单`
   - 「起始时间」「起止时间」是日期型字段，须传 13 位毫秒 int
2. 回写「工人保险清单」表：人员信息
   - 去重键 = 姓名 + 证件号码
   - 命中已有记录 → batch_update **替换**（同一人多条历史行全部替换）
   - 未命中 → batch_create 新增
   - 状态 = 增保→正常，减保→失效
   - ⚠️ **起期闸门（2026-12-11）**：`write_persons` 是本表**唯一写入口**，
     闸门就装在这里 —— 未到保单起始时间的人一律暂存到
     `policy_roster_pending.json`，到期由 watcher 补写。
     这样 `import_local_pdfs` / `fill_missing_policy_no` / `reanalyze_pending`
     等旁路入口也无法绕过（12-09 那批 12-15 起期的人就是这么漏进去的）。
"""

import logging
import re
import time
from datetime import datetime
from typing import Any, Dict, List, Optional

from .config import (
    INSURANCE_POLICY_TABLE,
    WORKER_INSURANCE_TABLE,
    POLICY_NO_FIELD,
    BATCH_NO_FIELD,
    POLICY_TYPE_FIELD,
    POLICY_START_FIELD,
    POLICY_END_FIELD,
    POLICY_TYPE_OPTION_MAIN,
    POLICY_TYPE_OPTION_BATCH,
    STATUS_FIELD,
)
from .file_lock import cross_process_lock, is_held

logger = logging.getLogger(__name__)

# 「工人保险清单」写锁名称（同时也是锁文件名 .lock_worker_insurance）
WORKER_WRITE_LOCK = "worker_insurance"
# 拿锁等待超时（秒）。批量导入会长时间持锁，watcher 等不到就跳过本轮，
# 下一轮轮询（30s）自动重试 —— 绝不能因为等不到锁就把人重复建行。
WRITE_LOCK_TIMEOUT = 300.0

# 飞书瞬时错误码：偶发，重试即可
#   1254045 FieldNameNotFound —— 实测批量 create 偶发，逐条重试必成功
#   1254607 Data not ready     —— 元信息未就绪
#   1254291 rate limited       —— 频率限制
_RETRYABLE_CODES = (1254045, 1254607, 1254291, 99991400)
_RETRY_TIMES = 3
_RETRY_BACKOFF = 1.5


def _is_retryable(exc: Exception) -> bool:
    code = getattr(exc, "code", None)
    return code in _RETRYABLE_CODES


def _batch_with_fallback(op, records: List[dict], table_id: str,
                         label: str) -> List[dict]:
    """批量写入 + 降级：批量失败则退避重试，仍失败则逐条写入

    飞书 batch_create/batch_update 偶发返回 1254045 FieldNameNotFound，
    但同一条记录单独写入必定成功 —— 因此必须有逐条降级兜底。

    Returns:
        成功写入的记录列表；逐条阶段仍有失败时抛 RuntimeError（调用方据此记账）
    """
    if not records:
        return []
    try:
        return op(records, table_id=table_id)
    except Exception as e:
        if not _is_retryable(e):
            raise
        logger.warning("%s 批量失败(%s)，退避重试", label, e)
        for attempt in range(2, _RETRY_TIMES + 1):
            time.sleep(_RETRY_BACKOFF * attempt)
            try:
                return op(records, table_id=table_id)
            except Exception as e2:
                if not _is_retryable(e2):
                    raise
                logger.warning("%s 第 %d 次重试仍失败: %s", label, attempt, e2)

    # 逐条降级
    logger.warning("%s 降级为逐条写入（%d 条）", label, len(records))
    out: List[dict] = []
    failed: List[str] = []
    for rec in records:
        try:
            out.extend(op([rec], table_id=table_id))
        except Exception as e3:
            logger.error("%s 逐条写入失败 %s: %s", label,
                         rec.get("record_id", "?"), e3)
            failed.append(str(e3))
    if failed:
        raise RuntimeError("%s 逐条写入仍失败 %d/%d 条: %s"
                           % (label, len(failed), len(records), failed[:3]))
    return out


def to_date_millis(raw: Any) -> Optional[int]:
    """把日期值转成飞书日期字段接受的 13 位毫秒时间戳

    飞书日期字段（type=5）只接受 int 毫秒时间戳，传字符串报 1254064。
    支持 'YYYY-MM-DD' / 'YYYY/MM/DD' / 'YYYY.MM.DD' / 10 位秒 / 13 位毫秒。
    解析失败返回 None（该列不写入，避免污染）。
    """
    if raw is None or raw == "":
        return None
    if isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = int(raw)
        return val * 1000 if val < 10_000_000_000 else val

    s = str(raw).strip()
    if not s:
        return None
    s = s.replace("/", "-").replace(".", "-")
    # 去掉可能带的时间部分（日期字段只要日期）
    if " " in s:
        s = s.split(" ")[0]
    if "T" in s:
        s = s.split("T")[0]

    if s.isdigit() and len(s) in (10, 13):
        val = int(s)
        return val * 1000 if len(s) == 10 else val

    m = re.match(r"^(\d{4})-(\d{1,2})-(\d{1,2})$", s)
    if not m:
        logger.warning("无法解析为日期，跳过该字段: %r", raw)
        return None
    try:
        dt = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        logger.warning("非法日期，跳过该字段: %r", raw)
        return None
    return int(dt.timestamp() * 1000)


def text_value(raw: Any) -> str:
    """把飞书字段值统一转成纯文本

    `list_records` 返回的文本字段是普通字符串；
    `records/search`（指定 field_names）返回的是**富文本片段数组**：
        [{'text': '张三', 'type': 'text'}]
    两种格式都要能读，否则同一条记录在两条代码路径上解析结果不同。
    """
    if raw is None:
        return ""
    if isinstance(raw, list):
        parts = []
        for seg in raw:
            if isinstance(seg, dict):
                parts.append(str(seg.get("text", "") or ""))
            else:
                parts.append(str(seg))
        return "".join(parts).strip()
    return str(raw).strip()


def normalize_worker_policy_type(policy_info: Dict[str, Any]) -> str:
    """「工人保险清单」表的「保单类型」取值：`主保单` / `批单`

    ⚠️ 不能直接透传 AI 原值（2026-12-10 实测脏数据）：
       AI 对利宝 / 太保等保单常返回 "保单"，而本表口径是 "主保单"
       （文本字段 type=1，与「保险单」表的单选 "保单"/"批单" 不同）。
       透传会让表里同时出现 "保单" 和 "主保单" 两种值，筛选/统计口径分裂。

    判定顺序：有批单号 → 批单；AI 明确说批单 → 批单；其余 → 主保单。
    """
    if str(policy_info.get("batch_policy_number") or "").strip():
        return "批单"
    t = str(policy_info.get("policy_type") or "").strip()
    if t in ("批单", "endorsement", "batch"):
        return "批单"
    return "主保单"


class PolicyWriter:
    def __init__(self, client: Any):
        self._client = client
        self._period = None      # PolicyPeriodResolver（判期用，懒加载）

    # ==================== 保险单表：保单号/批单号/类型/期间 回写 ====================

    def write_policy_numbers(
        self,
        record_id: str,
        main_policy_number: str,
        batch_policy_number: str,
        policy_type: str = "",
        start_date: Any = "",
        end_date: Any = "",
    ) -> bool:
        """回写「保险单」表的保单号 / 批单号 / 保单类型 / 起始时间 / 起止时间

        2026-12-04 新增三字段（用户手动加的）：
        - 「保单类型」是**单选**字段，合法选项只有 `保单` / `批单`
          （⚠️ 与「工人保险清单」的文本值 `主保单` / `批单` 不同，别搞混）
        - 「起始时间」「起止时间」是**日期型**（type=5），必须传 13 位毫秒 int
        """
        fields: Dict[str, Any] = {}
        if main_policy_number:
            fields[POLICY_NO_FIELD] = main_policy_number
        if batch_policy_number:
            fields[BATCH_NO_FIELD] = batch_policy_number

        option = self._policy_type_option(policy_type, batch_policy_number)
        if option:
            fields[POLICY_TYPE_FIELD] = option

        start_ms = to_date_millis(start_date)
        if start_ms is not None:
            fields[POLICY_START_FIELD] = start_ms
        end_ms = to_date_millis(end_date)
        if end_ms is not None:
            fields[POLICY_END_FIELD] = end_ms

        if not fields:
            logger.info("保单号/批单号/期间均为空，跳过回写 record_id=%s", record_id)
            return False

        try:
            _batch_with_fallback(
                self._client.batch_update,
                [{"record_id": record_id, "fields": fields}],
                INSURANCE_POLICY_TABLE,
                "回写保险单号/批单号/期间")
            logger.info("已回写保险单表 record_id=%s fields=%s", record_id, fields)
            return True
        except Exception as e:
            logger.exception("回写保险单表失败 record_id=%s: %s", record_id, e)
            return False

    @staticmethod
    def _policy_type_option(policy_type: str, batch_policy_number: str = "") -> str:
        """把内部保单类型映射为「保险单」表单选字段的合法选项值

        内部类型（AI 提取）："主保单" / "批单"
        表内单选选项      ："保单"   / "批单"

        ⚠️ 「工人保险清单」的「保单类型」是**文本**字段，用 "主保单" / "批单"，
           两张表口径不同，勿混用。
        """
        t = str(policy_type or "").strip()
        if t in ("批单", "endorsement", "batch"):
            return POLICY_TYPE_OPTION_BATCH
        if t in ("主保单", "保单", "main", "policy"):
            return POLICY_TYPE_OPTION_MAIN
        # 类型缺失时按「有没有批单号」兜底
        if batch_policy_number:
            return POLICY_TYPE_OPTION_BATCH
        return ""

    # ==================== 工人保险清单表：人员回写（去重） ====================

    def write_persons(self, persons: List[dict], policy_info: Dict[str, Any],
                      index: Optional[Dict[str, List[str]]] = None,
                      *, gate: bool = True, record_id: str = "",
                      fingerprint: str = "",
                      resolver: Any = None) -> Dict[str, int]:
        """回写人员清单，返回 {"created": n, "updated": n, "deferred": n}

        policy_info 需含：main_policy_number / batch_policy_number / policy_type /
        insurance_company / overall_start_date / overall_end_date

        index: 可选的外部索引 {去重键: [record_id, ...]}。
            ⚠️ 批量场景必须传入，否则每个文件都要拉一次全表建索引，
            N 个文件 = N 次全表扫描。传入后会就地增量维护（新增记录也写回索引）。

        gate（2026-12-11）:
            True（默认）→ 先判期：未起期的人暂存到 `policy_roster_pending.json`，
                到期由 watcher `_flush_due_rosters` 补写；返回值里 `deferred`
                是本批被暂存的人数。
                ⚠️ 闸门装在这里而不是 watcher，就是为了让
                   `import_local_pdfs` / `fill_missing_policy_no` /
                   `reanalyze_pending` 这些旁路入口也绕不过去。
            False → 不判期，直接写（仅供 watcher 补写暂存队列时使用，
                队列本身已经判过期；重复判期会把条目再次丢回队列）。

        record_id / fingerprint: 暂存队列的归属标识。监听传 `record_id:file_token`；
            其它入口留空，自动用 `policy:<保单号>:<起期>`。

        ⚠️ **跨进程并发安全（2026-11-30 修复）**
        本表会被「常驻监听」与「批量导入」两个进程同时写入。
        两者各自的内存快照都可能过期 → 误判「此人不存在」→ 重复建行
        （实测产生 83 组重复行）。
        因此这里：
          1. 先取**跨进程排他锁**（`worker_insurance`），把
             「读索引 → 判定 → 写表」整段变成临界区；
          2. 若外部传入的 index 是在**锁外**构建的旧快照，则在锁内重建，
             避免用过期索引做「存在性判定」。
        """
        if not persons:
            return {"created": 0, "updated": 0}

        deferred = 0
        deferred_start = ""
        if gate:
            # ⚠️ 判期在锁外做：可能触发飞书/本地库查询（网络 IO），
            #    不能把它塞进人员写锁的临界区里拖慢其它进程。
            persons, gate_stat = self._gate_persons(
                persons, policy_info, record_id, fingerprint, resolver)
            deferred = int(gate_stat.get("deferred") or 0)
            deferred_start = str(gate_stat.get("deferred_start") or "")
            if not persons:
                return {"created": 0, "updated": 0,
                        "deferred": deferred, "deferred_start": deferred_start}

        # 记录进入函数时本进程是否已持有写锁：
        #   True  → 调用方（如批量导入）已持锁并在锁内建好 index → 索引必然新鲜
        #   False → 下面的 index 是锁外快照 → 必须在锁内重建
        preheld = is_held(WORKER_WRITE_LOCK)

        with cross_process_lock(WORKER_WRITE_LOCK, timeout=WRITE_LOCK_TIMEOUT) as acquired:
            if not acquired:
                logger.error("未获取到「工人保险清单」写锁，跳过本批人员回写")
                return {"created": 0, "updated": 0, "error": "未获取到写锁"}

            if index is None:
                existing = self._build_existing_index()
            elif preheld:
                # 调用方已持锁 → 索引在锁内构建，不会被其他进程插队
                existing = index
            else:
                # 外部索引可能是锁外快照 → 锁内重建，杜绝并发重复建行
                logger.warning("检测到锁外构建的索引，锁内重建「工人保险清单」索引")
                fresh = self._build_existing_index()
                if index is not None:
                    # 保持与调用方同一个对象，后续文件继续复用（省全表扫描）
                    index.clear()
                    index.update(fresh)
                    existing = index
                else:  # pragma: no cover
                    existing = fresh

            stat = self._write_persons_locked(persons, policy_info, existing, index)
            if deferred or deferred_start:
                stat["deferred"] = deferred
                stat["deferred_start"] = deferred_start
            return stat

    # ==================== 起期闸门：未到保单起始时间 → 暂存 ====================

    def _period_resolver(self):
        """懒加载保险期间解析器（批单 → 主保单期间）"""
        if self._period is None:
            from .policy_period import PolicyPeriodResolver
            self._period = PolicyPeriodResolver(client=self._client)
        return self._period

    @staticmethod
    def _defer_key(policy_info: Dict[str, Any], start_raw: str,
                   unresolved: bool = False) -> str:
        """非监听入口的暂存队列键：同一保单 + 同一起期 → 同一条目"""
        main = str((policy_info or {}).get("main_policy_number") or "").strip()
        batch = str((policy_info or {}).get("batch_policy_number") or "").strip()
        no = main or batch or "unknown"
        if unresolved:
            return "policy:%s:unresolved" % no
        return "policy:%s:%s" % (no, start_raw or "-")

    def _gate_persons(self, persons: List[dict], policy_info: Dict[str, Any],
                      record_id: str = "", fingerprint: str = "",
                      resolver: Any = None):
        """判期 + 按人拆分 → (可入库人员, {"deferred": n, "deferred_start": s})

        2026-12-11：闸门下沉到 `write_persons` 的唯一目的是让所有入口都受限。
        判期口径见 `roster_gate.resolve_start`：AI 期间 → 主保单期间（批单走
        主保单）→ 人员级最早起始；**三级全空则暂存，不再放行**。
        """
        from . import roster_gate

        if resolver is None:
            resolver = self._period_resolver()
        decision = roster_gate.resolve_start(policy_info, resolver=resolver)

        main = str((policy_info or {}).get("main_policy_number") or "").strip()
        batch = str((policy_info or {}).get("batch_policy_number") or "").strip()
        no = main or batch or "-"

        if decision.unresolved:
            key = fingerprint or self._defer_key(policy_info, "", True)
            roster_gate.defer_persons(key, record_id, policy_info, persons,
                                      start_raw="", unresolved=True)
            logger.warning(
                "人员入库暂存：保单 %s 的保险期间在 AI/主保单/人员行三处均为空，"
                "%d 人暂存，%d 小时后重试解析（不再「空值即放行」）",
                no, len(persons), roster_gate.UNRESOLVED_RETRY_SEC // 3600)
            return [], {"deferred": len(persons), "deferred_start": ""}

        due, future = roster_gate.split_due(persons, decision.start)
        if future:
            start_raw = roster_gate.earliest_start(future, decision.start)
            key = fingerprint or self._defer_key(policy_info, start_raw)
            roster_gate.defer_persons(key, record_id, policy_info, future,
                                      start_raw=start_raw)
            logger.info(
                "人员入库延后：保单 %s 起始时间未到（%s）→ %d 人暂存、%d 人已起期立即入库",
                no, decision.describe(), len(future), len(due))
            return due, {"deferred": len(future), "deferred_start": start_raw}

        logger.info("人员入库判期通过：保单 %s 起始 %s（来源 %s）→ %d 人",
                    no, decision.raw or "-", decision.source or "-", len(due))
        return due, {"deferred": 0, "deferred_start": ""}

    def _write_persons_locked(self, persons: List[dict], policy_info: Dict[str, Any],
                              existing: Dict[str, List[str]],
                              index: Optional[Dict[str, List[str]]]) -> Dict[str, int]:
        """临界区内的实际写入（调用方必须已持有写锁）"""
        to_create: List[tuple] = []   # (去重键, fields)
        to_update: List[dict] = []
        seen_keys = set()

        for p in persons:
            key = self._dedup_key(p)
            if not key:
                continue  # 姓名+证件号都为空，跳过
            fields = self._build_person_fields(p, policy_info)

            if key in existing:
                if key in seen_keys:
                    continue  # 同一批内重复（防重复新增）
                # 同一人可能有多条历史行 → 全部替换，保持数据一致
                for rid in existing[key]:
                    to_update.append({"record_id": rid, "fields": fields})
                if len(existing[key]) > 1:
                    logger.info(
                        "人员 %s 在表中已有 %d 条历史行，全部替换", key, len(existing[key])
                    )
            else:
                if key in seen_keys:
                    continue
                # ⚠️ 这里存**纯 fields**，不要包 {"fields": ...}：
                #    下面 batch_create 还会再包一层，双重包装会变成
                #    {"fields": {"fields": {...}}} → 飞书报 1254045 FieldNameNotFound
                to_create.append((key, fields))
            seen_keys.add(key)

        created = updated = 0
        new_records = []
        if to_create:
            try:
                new_records = _batch_with_fallback(
                    self._client.batch_create,
                    [{"fields": f} for _, f in to_create],
                    WORKER_INSURANCE_TABLE,
                    "批量新增人员")
                created = len(new_records)
            except Exception as e:
                logger.exception("批量新增人员失败: %s", e)
                created = -1   # -1 = 失败（区别于「确实 0 条」）
        if to_update:
            try:
                updated = len(_batch_with_fallback(
                    self._client.batch_update,
                    to_update,
                    WORKER_INSURANCE_TABLE,
                    "批量更新人员"))
            except Exception as e:
                logger.exception("批量更新人员失败: %s", e)
                updated = -1

        # 增量维护索引：把本批**实际写入成功**的人员写回，供下一批复用
        # （避免重复全表扫描）
        #
        # ⚠️ 绝不能对「创建失败」的 key 做 setdefault —— 那会让后续文件把
        #    表里根本不存在的记录误判为「已存在」，转而去 update 一个
        #    无效的 record_id，导致人员静默丢失。
        if index is not None:
            for (key, _), rec in zip(to_create, new_records or []):
                rid = (rec.get("record_id") or rec.get("id")) if isinstance(rec, dict) else None
                if rid:
                    existing.setdefault(key, [])
                    if rid not in existing[key]:
                        existing[key].append(rid)
            # 命中已有行（update）的 key 已在索引里，无需处理

        logger.info("人员回写完成：新增 %d，替换 %d", created, updated)
        stat = {"created": created, "updated": updated}
        if created < 0 or updated < 0:
            stat["error"] = "写入失败（详见日志）"
        return stat

    # ==================== 内部工具 ====================

    def _build_existing_index(self) -> Dict[str, List[str]]:
        """拉取工人保险清单全表，建立 姓名|证件号 → [record_id, ...] 索引

        ⚠️ 同一(姓名|证件号)可能有多条历史行（不同保单周期各一行，实测有 32 组）。
        因此索引存**列表**而非单个 record_id —— 否则只会更新第一条，
        留下另一条半新半旧的数据（保单号/状态不一致）。

        ⚠️ 2026-11-30 优化：改用 `records/search` 只取「姓名+证件号码」两列。
        原 `list_records` 会把附件字段（type=17）的 file_token/url/tmp_url
        一起拉回来，payload 巨大 —— 实测 2672 条要 27s，
        轻量检索同表只要 ~10s（本机网络）。检索失败时自动回退 list_records。
        """
        index: Dict[str, List[str]] = {}
        records = None

        search = getattr(self._client, "search_records", None)
        if callable(search):
            try:
                records = search(
                    WORKER_INSURANCE_TABLE,
                    field_names=["姓名", "证件号码"],
                    page_size=500,
                )
            except Exception as e:
                logger.warning("轻量检索失败，回退 list_records: %s", e)
                records = None

        if records is None:
            try:
                records = self._client.list_records(WORKER_INSURANCE_TABLE, page_size=500)
            except Exception as e:
                logger.exception("拉取工人保险清单全表失败（去重降级为全量新增）: %s", e)
                return index

        for r in records:
            f = r.get("fields") or {}
            name = text_value(f.get("姓名"))
            id_no = text_value(f.get("证件号码"))
            key = self._dedup_key({"name": name, "id_number": id_no})
            if key:
                index.setdefault(key, []).append(r["record_id"])

        multi = {k: v for k, v in index.items() if len(v) > 1}
        logger.info(
            "工人保险清单去重索引：%d 个键（其中 %d 个键对应多条历史行）",
            len(index), len(multi),
        )
        return index

    @staticmethod
    def _dedup_key(p: dict) -> str:
        """去重键：姓名 + 证件号码；证件号为空则仅姓名"""
        name = str(p.get("name", "") or "").strip()
        id_no = str(p.get("id_number", "") or "").strip()
        if not name and not id_no:
            return ""
        return f"{name}|{id_no}"

    @staticmethod
    def _build_person_fields(p: dict, policy_info: Dict[str, Any]) -> Dict[str, Any]:
        """组装飞书「工人保险清单」表的字段（人员级 + 保单级）

        起始/终止时间的取值层级（2026-12-04 批单口径）
        ----------------------------------------------
        起始时间 = 人员级起始 > **批单生效日期** > 保险期间起始
        终止时间 = 人员级终止 > 保险期间终止

        ⚠️ **批单场景下刻意用「批单生效日期」而不是主保单起保日**：
           批单里新增的人员，其实际参保起始日 = 批单生效日（如 2026-12-02），
           而主保单起保日（如 2026-11-29）是整张保单的起保日，
           两者相差几天，用后者会高估该员工的参保天数。
           止期则必须取主保单的保险期间终止日（批单本身不写止期）。
        """
        start = (p.get("start_date")
                 or policy_info.get("batch_effective_date")
                 or policy_info.get("overall_start_date", ""))
        end = p.get("end_date") or policy_info.get("overall_end_date", "")

        # ⚠️ 批单里 AI 常把「批单生效日期」同时当成人员的终止日期（批单只有一列日期），
        #    导致 起始 == 终止，而主保单止期明显更晚。
        #    ⚠️⚠️ 但**减保/换出**人员是例外：起=止=生效日 是事实（当天退出），
        #    其状态为「失效」——若一并改成主保单止期，会把已退保的人算成在保。
        #    判据：有批单号 + 状态=正常 + 终止日==起始日 + 主保单止期更晚 → 回落主保单止期。
        #    （2026-12-08 实测：严四向/韩学豪 是批单「换出/减少」人员，起=止 正确，不可改）
        overall_end = policy_info.get("overall_end_date", "") or ""
        if (policy_info.get("batch_policy_number") and end and start
                and end == start and overall_end and overall_end > end
                and (p.get("status") or "正常") == "正常"):
            end = overall_end

        fields = {
            "姓名": p.get("name", ""),
            "证件号码": p.get("id_number", ""),
            "证件类型": p.get("id_type", "") or "身份证",
            "出生日期": p.get("birth_date", ""),
            "所属公司": p.get("company", ""),
            STATUS_FIELD: p.get("status", "正常"),
            # ⚠️ 起始时间 / 起止时间 已是**日期型字段**（type=5），
            #    必须传 13 位毫秒时间戳（int），传字符串报 1254064。
            "起始时间": to_date_millis(start),
            "起止时间": to_date_millis(end),
            "岗位名称": p.get("job_title", ""),
            "保险公司": policy_info.get("insurance_company", ""),
            # ⚠️ 本表「保单类型」是**文本**字段（type=1），值用 "主保单" / "批单"
            "保单类型": normalize_worker_policy_type(policy_info),
            "保单号": policy_info.get("main_policy_number", ""),
            "批单号": policy_info.get("batch_policy_number", ""),
        }
        # 空值过滤：飞书不接受空字符串写入文本字段会保留空，但为干净起见仅保留非空
        return {k: v for k, v in fields.items() if v not in ("", None)}
