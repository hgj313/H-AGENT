# -*- coding: utf-8 -*-
"""回写器：把 AI 分析结果写回飞书

1. 回写「保险单」表：保险单号、批单号、**保单类型、起始时间、起止时间**（按 record_id 更新）
   - 「保单类型」是单选字段，选项只有 `保单` / `批单`
   - 「起始时间」「起止时间」是日期型字段，须传 13 位毫秒 int
2. 回写「工人保险清单」表：人员信息
   - ⚠️ **一律新增，不替换**（2026-12-02 起）
     同一个人允许有多行（多保单批次 / 多次增减保 / 不同保单周期）
   - 批内去重：同一份保单内同一人只写一行
   - 状态 = 增保→正常，减保→失效
   - 判断「当前是否正常参保」请用 `policy_analysis/worker_status.py`
     （按证件号取起始时间最新的一条）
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
from .file_lock import cross_process_lock

logger = logging.getLogger(__name__)

# 「工人保险清单」写锁名称（同时也是锁文件名 .lock_worker_insurance）
WORKER_WRITE_LOCK = "worker_insurance"
# 拿锁等待超时（秒）。写入语义改为「纯新增」后不再有「存在性判定」，
# 但仍串行化写入以规避飞书侧冲突/限流。
# watcher 等不到就跳过本轮，下一轮轮询（30s）自动重试。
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


class PolicyWriter:
    def __init__(self, client: Any):
        self._client = client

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

    # ==================== 工人保险清单表：人员回写（新增，不替换） ====================

    def write_persons(self, persons: List[dict],
                     policy_info: Dict[str, Any]) -> Dict[str, int]:
        """**新增**人员记录，返回 {"created": n, "updated": 0}

        policy_info 需含：main_policy_number / batch_policy_number / policy_type /
        insurance_company / overall_start_date / overall_end_date

        ⚠️ 语义变更（2026-12-02，用户明确要求）
        ----------------------------------------
        **旧逻辑**：按「姓名 + 证件号码」查表，命中就 `batch_update` 替换该人的旧行。
        **新逻辑**：一律 `batch_create` 新增，**不查表、不替换**，
        允许同一个人在「工人保险清单」表里有多条记录
        （对应多个保单批次 / 多次增保减保 / 不同保单周期）。

        带来的变化：
        - ✅ **不再需要全表扫描建索引** → 每批写入省 6~7s（2579 行实测）
        - ✅ **「存在性判定」的竞态从根上消失** → 不再有并发重复行问题
        - ✅ 不再依赖「锁内重建索引」这一易错逻辑
        - ⚠️ 同一个人会有多行 → 判断「当前是否正常参保」必须按证件号取
          **起始时间最新**的一条，见 `policy_analysis/worker_status.py`
        - ⚠️ 幂等性改由上游保证：
          · 常驻监听：按 record_id + 附件指纹，已处理的保单不会重复处理
          · 批量导入：按上传日志 md5 去重 + 「附件名+字节数」回表查重
          残留风险：上传日志落盘失败后重跑 → 同一保单的人员会翻倍

        仍保留**跨进程排他锁**：虽然不再需要「存在性判定」，
        但同一张表同时被两个进程写入时，并发 `batch_create` 可能触发
        飞书侧的写入冲突/限流。锁让写入串行化，更稳且便于排查。
        """
        if not persons:
            return {"created": 0, "updated": 0}

        # 批内去重：同一份保单里同一个人只写一行
        # ⚠️ 只在**批内**去重，不跨保单 —— 跨保单的同一人要各写一行
        rows: List[dict] = []
        seen_keys = set()
        for p in persons:
            key = self._batch_key(p)
            if not key:
                continue  # 姓名、证件号都为空 → 无法定位，跳过
            if key in seen_keys:
                continue  # 同一份保单内重复
            seen_keys.add(key)
            # ⚠️ 这里存**纯 fields**，不要包 {"fields": ...}：
            #    下面 batch_create 还会再包一层，双重包装会变成
            #    {"fields": {"fields": {...}}} → 飞书报 1254045 FieldNameNotFound
            rows.append({"fields": self._build_person_fields(p, policy_info)})

        if not rows:
            return {"created": 0, "updated": 0}

        with cross_process_lock(WORKER_WRITE_LOCK, timeout=WRITE_LOCK_TIMEOUT) as acquired:
            if not acquired:
                logger.error("未获取到「工人保险清单」写锁，跳过本批人员回写")
                return {"created": 0, "updated": 0, "error": "未获取到写锁"}
            try:
                new_records = _batch_with_fallback(
                    self._client.batch_create,
                    rows,
                    WORKER_INSURANCE_TABLE,
                    "批量新增人员")
                created = len(new_records)
            except Exception as e:
                logger.exception("批量新增人员失败: %s", e)
                created = -1   # -1 = 失败（区别于「确实 0 条」）

        logger.info("人员回写完成（新增模式）：新增 %d，替换 0", created)
        stat = {"created": created, "updated": 0}
        if created < 0:
            stat["error"] = "写入失败（详见日志）"
        return stat

    # ==================== 内部工具 ====================

    @staticmethod
    def _batch_key(p: dict) -> str:
        """**批内**去重键：优先证件号码，缺失时退回姓名

        ⚠️ 只用于「同一份保单内」去重，**不跨保单** ——
        跨保单的同一个人必须各写一行（业务要求：允许一人多条保险数据）。
        """
        id_no = str(p.get("id_number", "") or "").strip()
        if id_no:
            return "id:" + id_no
        name = str(p.get("name", "") or "").strip()
        return ("name:" + name) if name else ""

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
            "保单类型": policy_info.get("policy_type", ""),
            "保单号": policy_info.get("main_policy_number", ""),
            "批单号": policy_info.get("batch_policy_number", ""),
        }
        # 空值过滤：飞书不接受空字符串写入文本字段会保留空，但为干净起见仅保留非空
        return {k: v for k, v in fields.items() if v not in ("", None)}
