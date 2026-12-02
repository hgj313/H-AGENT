# -*- coding: utf-8 -*-
"""「工人保险清单」当前有效状态查询（一人多条口径）

背景
----
2026-12-02 起，「工人保险清单」的写入语义改为**纯新增、不替换**：
同一个人可以有多行（多保单批次 / 多次增保减保 / 不同保单周期）。

这带来一个必须明确的问题：**「这个人当前是否有正常保险」该怎么判定？**

如果只看「表里是否存在状态=正常的行」，会把
「上一期正常、这一期已减保失效」的人误判为「有正常保险」。

判定口径（本模块）
----------------
以**证件号码**为主键分组，每组取 **「起始时间」最新**的一条作为
「当前有效记录」（`current record`）：

- 该记录「状态」= 正常 → 当前**参保中**
- 该记录「状态」= 失效 → 当前**已退保/失效**（历史行里的「正常」不作数）
- 找不到该证件号 → **未参保**

为什么用「起始时间」而不是「起止时间」？
- 「起始时间」= 本期保单的起保日 → 能唯一标识「当前处在哪一期」
- 「起止时间」= 本期保单的止期，可能为空（长期保单），排序不稳定

同起始时间的兜底排序（与 `dedup_workers.pick_keep` 保持一致）：
`起始时间` → `新增时间` → 字段最全 → `record_id` 最大。

用法::

    from policy_analysis.worker_status import WorkerStatusIndex
    idx = WorkerStatusIndex.build()
    st = idx.get("440301199001011234")
    if st and st.is_normal:
        ...  # 当前参保中

    # 批量筛出「打卡了但当前无正常保险」的人
    missing = idx.without_normal(punch_id_numbers)
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional, Sequence

from .config import WORKER_INSURANCE_TABLE, load_feishu_config

logger = logging.getLogger(__name__)

# 「工人保险清单」需要读的字段（轻量检索，避免把附件字段也拉回来）
_NEEDED_FIELDS = [
    "姓名",
    "证件号码",
    "状态",
    "起始时间",
    "起止时间",
    "保单号",
    "批单号",
    "岗位名称",
]

STATUS_NORMAL = "正常"
STATUS_INVALID = "失效"


def to_ms(raw: Any) -> int:
    """把日期值转成可比较的毫秒数；无法解析返回 0

    飞书日期字段（type=5）返回 13 位毫秒 int；
    历史字符串写法（'2026/10/18'）也要能比较。
    """
    if raw is None or raw == "":
        return 0
    if isinstance(raw, bool):
        return 0
    if isinstance(raw, (int, float)):
        v = int(raw)
        return v * 1000 if v < 10_000_000_000 else v
    s = str(raw).strip().replace("/", "-").replace(".", "-")
    if s.isdigit() and len(s) in (10, 13):
        v = int(s)
        return v * 1000 if len(s) == 10 else v
    m = re.match(r"^(\d{4})-(\d{1,2})-(\d{1,2})", s)
    if not m:
        return 0
    try:
        dt = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return 0
    return int(dt.timestamp() * 1000)


def _text(raw: Any) -> str:
    """取文本值；兼容飞书富文本片段数组 [{'text':..,'type':'text'}]"""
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


@dataclass
class WorkerRecord:
    """一条「工人保险清单」记录（精简视图）"""
    record_id: str
    name: str = ""
    id_number: str = ""
    status: str = ""
    start_ms: int = 0
    end_ms: int = 0
    policy_no: str = ""
    batch_no: str = ""
    job_title: str = ""
    raw_fields: Dict[str, Any] = field(default_factory=dict)

    @property
    def is_normal(self) -> bool:
        return self.status == STATUS_NORMAL

    @property
    def start_date(self) -> str:
        """起始时间（YYYY-MM-DD），用于展示"""
        if not self.start_ms:
            return ""
        return datetime.fromtimestamp(self.start_ms / 1000).strftime("%Y-%m-%d")


@dataclass
class WorkerStatusIndex:
    """按证件号索引的「当前有效状态」视图"""
    by_id: Dict[str, WorkerRecord] = field(default_factory=dict)
    # 同证件号的全部记录（按起始时间倒序），用于排查
    all_by_id: Dict[str, List[WorkerRecord]] = field(default_factory=dict)
    total_records: int = 0

    # ---------- 构建 ----------

    @classmethod
    def from_records(cls, records: Sequence[dict]) -> "WorkerStatusIndex":
        idx = cls(total_records=len(records))
        grouped: Dict[str, List[WorkerRecord]] = {}

        for r in records:
            f = r.get("fields") or {}
            rec = WorkerRecord(
                record_id=r.get("record_id", "") or "",
                name=_text(f.get("姓名")),
                id_number=_text(f.get("证件号码")),
                status=_text(f.get("状态")),
                start_ms=to_ms(f.get("起始时间")),
                end_ms=to_ms(f.get("起止时间")),
                policy_no=_text(f.get("保单号")),
                batch_no=_text(f.get("批单号")),
                job_title=_text(f.get("岗位名称")),
                raw_fields=f,
            )
            # 证件号为空 → 无法定位到人，单独归到空 key（查询时忽略）
            key = rec.id_number or ("__name__:" + rec.name)
            grouped.setdefault(key, []).append(rec)

        for key, items in grouped.items():
            items.sort(key=_current_sort_key, reverse=True)
            idx.all_by_id[key] = items
            if not key.startswith("__name__:"):
                idx.by_id[key] = items[0]
        return idx

    @classmethod
    def build(cls, client: Any = None) -> "WorkerStatusIndex":
        """从飞书拉取整表并构建索引

        优先用 `records/search` 轻量检索（只取需要的列），
        失败时回退 `list_records`。
        """
        if client is None:
            from insurance_agent.infrastructure.feishu_bitable_client import (
                load_client_from_config,
            )
            client = load_client_from_config(load_feishu_config())

        records = None
        search = getattr(client, "search_records", None)
        if callable(search):
            try:
                records = search(
                    WORKER_INSURANCE_TABLE,
                    field_names=_NEEDED_FIELDS,
                    page_size=500,
                )
            except Exception as e:
                logger.warning("轻量检索失败，回退 list_records: %s", e)
                records = None

        if records is None:
            records = client.list_records(WORKER_INSURANCE_TABLE, page_size=500)

        idx = cls.from_records(records)
        logger.info(
            "工人保险清单状态索引：%d 条记录 → %d 个证件号（其中 %d 个有多条记录）",
            idx.total_records,
            len(idx.by_id),
            sum(1 for v in idx.all_by_id.values() if len(v) > 1),
        )
        return idx

    # ---------- 查询 ----------

    def get(self, id_number: str) -> Optional[WorkerRecord]:
        """取该证件号的**当前有效记录**（起始时间最新的一条）；无则 None"""
        if not id_number:
            return None
        return self.by_id.get(str(id_number).strip())

    def is_normal(self, id_number: str) -> bool:
        """该证件号当前是否参保正常"""
        rec = self.get(id_number)
        return bool(rec and rec.is_normal)

    def without_normal(self, id_numbers: Iterable[str]) -> List[str]:
        """筛出「不在表里」或「当前状态非正常」的证件号

        用于「打卡人员中无正常保险」的排查。
        """
        out: List[str] = []
        for id_no in id_numbers:
            key = str(id_no or "").strip()
            if not key:
                continue
            rec = self.get(key)
            if rec is None or not rec.is_normal:
                out.append(key)
        return out

    def history(self, id_number: str) -> List[WorkerRecord]:
        """该证件号的全部记录（起始时间倒序）"""
        return list(self.all_by_id.get(str(id_number or "").strip(), []))


def _current_sort_key(r: WorkerRecord):
    """当前有效记录的排序键（取最大 = 最新）

    与 `dedup_workers.pick_keep` 的语义保持一致：
    起始时间 → 新增时间 → 字段最全 → record_id。
    """
    filled = sum(1 for v in (r.raw_fields or {}).values() if _nonempty(v))
    return (r.start_ms, filled, r.record_id)


def _nonempty(v: Any) -> bool:
    if v is None:
        return False
    if isinstance(v, str):
        return bool(v.strip())
    if isinstance(v, (list, tuple, dict)):
        return len(v) > 0
    return True


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    idx = WorkerStatusIndex.build()
    multi = {k: v for k, v in idx.all_by_id.items() if len(v) > 1}
    print("总记录: %d，证件号: %d，多条记录的证件号: %d"
          % (idx.total_records, len(idx.by_id), len(multi)))
    normal = sum(1 for r in idx.by_id.values() if r.is_normal)
    print("当前状态：正常 %d，失效/其它 %d" % (normal, len(idx.by_id) - normal))
    for k, v in list(multi.items())[:10]:
        print("  %s %s ×%d → 当前=%s 起始=%s" % (
            k, v[0].name, len(v), v[0].status, v[0].start_date))
