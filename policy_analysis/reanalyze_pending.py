# -*- coding: utf-8 -*-
"""强制重分析工具：补齐「保险单」表缺失字段 + 同步人员到「工人保险清单」

背景（2026-12-08）
------------------
「保险单」表里最近上传的一批保单，字段没提取全，分两类：

* **A 类 · 完全未提取**（状态 failed）
  根因：MiniMax 对**整篇保单全文**做输入内容审核，命中保险条款正文
  （死亡/伤残/精神损害赔偿等表述）即返回 `input new_sensitive (1026)`。
  → 已由 `ai_analyzer` 的「细粒度分页」降级路径解决。

* **B 类 · 有保险单号，但缺 保单类型/起始时间/起止时间**
  根因：watcher 的 `if policy_no: continue` —— 只要有单号就永远跳过，
  这类记录**永远**不会被补齐（实测 7 条卡了数天）。
  → 已由 watcher 的 `incomplete` 标记机制解决。

本工具用来**一次性重跑**这些记录：
    下载附件 → AI 提取（含 1026 降级）→ 补齐保险期间（批单查主保单）
    → 回写「保险单」表 5 字段 → 人员写入「工人保险清单」（姓名+证件号替换）

用法
----
    # 1. 看清单（只读，不调 LLM）
    python -m policy_analysis.reanalyze_pending --list

    # 2. 试跑：只提取不写表（看会得到什么）
    python -m policy_analysis.reanalyze_pending --incomplete

    # 3. 真写（自动备份原字段 + 同步状态文件）
    python -m policy_analysis.reanalyze_pending --incomplete --apply

    # 4. 指定 record_id
    python -m policy_analysis.reanalyze_pending --record reczz28ibhaXOktX --apply

默认 dry-run：不加 `--apply` 时只做提取和报告，不写任何表。
"""

import argparse
import json
import logging
import os
import re
import sys
import time
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from .config import (  # noqa: E402
    ATTACHMENT_FIELD,
    BATCH_NO_FIELD,
    INSURANCE_POLICY_TABLE,
    POLICY_END_FIELD,
    POLICY_NO_FIELD,
    POLICY_START_FIELD,
    POLICY_TYPE_FIELD,
    PROCESSED_STATE_PATH,
    PROJECT_ROOT,
)
from .file_lock import cross_process_lock  # noqa: E402
from .policy_period import millis_to_date_str  # noqa: E402
from .watcher import (  # noqa: E402
    PolicyWatcher,
    _download_attachment,
    _load_state,
    _save_state,
)
from .writer import WORKER_WRITE_LOCK, PolicyWriter, text_value  # noqa: E402

logger = logging.getLogger("reanalyze")

# 报告输出目录
REPORT_DIR = os.path.join(PROJECT_ROOT, "_reanalyze_reports")


def _missing_fields(fields: dict) -> list:
    """「保险单」表该记录仍缺的字段（列表）"""
    missing = []
    main_no = text_value(fields.get(POLICY_NO_FIELD))
    batch_no = text_value(fields.get(BATCH_NO_FIELD))
    ptype = text_value(fields.get(POLICY_TYPE_FIELD))
    start = millis_to_date_str(fields.get(POLICY_START_FIELD))
    end = millis_to_date_str(fields.get(POLICY_END_FIELD))
    if not main_no:
        missing.append(POLICY_NO_FIELD)
    if not ptype:
        missing.append(POLICY_TYPE_FIELD)
    if not start:
        missing.append(POLICY_START_FIELD)
    if not end:
        missing.append(POLICY_END_FIELD)
    if ptype == "批单" and not batch_no:
        missing.append(BATCH_NO_FIELD)
    return missing


def _fingerprint(id_no: str) -> str:
    """证件号指纹：前 6 位 + 后 4 位（掩码行也用它比对）

    历史行（2026-11-13 批量导入）的证件号是**掩码**的，如 `412702********2432`，
    与 AI 提取的完整个证号对不上 → 去重键失配 → 重复建行。
    用指纹（前6+后4）可以把这两种写法对上。
    """
    s = re.sub(r"\s+", "", str(id_no or "")).upper()
    if len(s) < 10:
        return ""
    return s[:6] + "|" + s[-4:]


def _summary(fields: dict) -> dict:
    """一条记录的字段摘要（用于报告）"""
    return {
        POLICY_NO_FIELD: text_value(fields.get(POLICY_NO_FIELD)),
        BATCH_NO_FIELD: text_value(fields.get(BATCH_NO_FIELD)),
        POLICY_TYPE_FIELD: text_value(fields.get(POLICY_TYPE_FIELD)),
        POLICY_START_FIELD: millis_to_date_str(fields.get(POLICY_START_FIELD)),
        POLICY_END_FIELD: millis_to_date_str(fields.get(POLICY_END_FIELD)),
    }


def _setup_logging(verbose: bool = True) -> None:
    logger.setLevel(logging.DEBUG if verbose else logging.INFO)
    logger.handlers.clear()
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    fh = logging.FileHandler(os.path.join(PROJECT_ROOT, "reanalyze.log"),
                              encoding="utf-8")
    fh.setFormatter(fmt)
    logger.addHandler(fh)
    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    logger.addHandler(sh)


class Reanalyzer:
    def __init__(self):
        self.watcher = PolicyWatcher()
        self.client = self.watcher._client
        self.analyzer = self.watcher._analyzer
        self.writer = self.watcher._writer
        self.period = self.watcher._period
        self.state = _load_state()

    # ==================== 选取目标 ====================

    def list_records(self) -> dict:
        recs = self.client.list_records(INSURANCE_POLICY_TABLE, page_size=500)
        return {r["record_id"]: r for r in recs}

    def select(self, records: dict, record_ids: list, mode: str) -> list:
        """按参数挑出待重分析的记录"""
        out = []
        if record_ids:
            for rid in record_ids:
                if rid not in records:
                    logger.warning("record_id %s 不存在，跳过", rid)
                    continue
                out.append(records[rid])
            return out
        if mode == "incomplete":
            for rid, r in sorted(records.items()):
                fields = r.get("fields") or {}
                if not fields.get(ATTACHMENT_FIELD):
                    continue
                if _missing_fields(fields):
                    out.append(r)
        elif mode == "period":
            # 「仅补期间」：必须有保险单号（说明 PDF 已解析成功过）
            for rid, r in sorted(records.items()):
                fields = r.get("fields") or {}
                if not fields.get(ATTACHMENT_FIELD):
                    continue
                if not text_value(fields.get(POLICY_NO_FIELD)):
                    continue
                if _missing_fields(fields):
                    out.append(r)
        return out

    # ==================== 主流程 ====================

    def run_period_only(self, targets: list, apply: bool = False) -> dict:
        """**不调用 LLM** 的补齐：只补「保单类型 + 起始时间 + 起止时间」

        适用场景：记录已有保险单号（说明 PDF 已被成功解析过），
        只是当时（2026-12-04 之前）还没回写这三列。
        保险期间从「主保单索引 / 工人保险清单」直接解析，零 LLM 成本。

        保单类型判定优先级：
          1. 号段规则按文件名判定（含「批单/BSHH/PE07」→ 批单）
          2. 记录里已有批单号 → 批单
          3. 否则 → 保单
        """
        from .policy_number_rules import resolve_policy_numbers
        from .writer import to_date_millis

        report = {"at": time.strftime("%Y-%m-%d %H:%M:%S"),
                  "mode": "period-only", "apply": apply, "items": []}

        planned = []
        for rec in targets:
            rid = rec["record_id"]
            fields = rec.get("fields") or {}
            atts = fields.get(ATTACHMENT_FIELD) or []
            file_name = atts[0].get("name", "") if atts else ""
            before = _summary(fields)
            missing = _missing_fields(fields)

            main_no = before[POLICY_NO_FIELD]
            batch_no = before[BATCH_NO_FIELD]
            item = {"record_id": rid, "file_name": file_name,
                    "before": before, "before_missing": missing}

            if not main_no:
                item["status"] = "跳过：无保险单号（需读 PDF 重新提取）"
                report["items"].append(item)
                continue

            # --- 保单类型 ---
            ptype = before[POLICY_TYPE_FIELD]
            if not ptype:
                reg_type = ""
                try:
                    _m, _b, reg_type = resolve_policy_numbers("", file_name)
                except Exception:
                    reg_type = ""
                if reg_type == "批单":
                    ptype = "批单"
                elif reg_type == "主保单":
                    ptype = "保单"
                elif batch_no:
                    ptype = "批单"
                else:
                    ptype = "保单"
                item["derived_type"] = ptype

            # --- 保险期间 ---
            start = before[POLICY_START_FIELD]
            end = before[POLICY_END_FIELD]
            if not start or not end:
                try:
                    period = self.period.resolve(main_no, batch_no)
                except Exception as e:
                    logger.warning("解析期间失败 %s: %s", rid, e)
                    period = None
                if period and period.found:
                    start = start or period.start_date
                    end = end or period.end_date
                    item["period_source"] = period.source
                else:
                    item["status"] = "跳过：主保单期间解析不到（需读 PDF）"
                    report["items"].append(item)
                    continue

            after = {
                POLICY_NO_FIELD: main_no,
                BATCH_NO_FIELD: batch_no,
                POLICY_TYPE_FIELD: ptype,
                POLICY_START_FIELD: start,
                POLICY_END_FIELD: end,
            }
            item["after"] = after
            if not missing:
                item["status"] = "已完整，无需处理"
                report["items"].append(item)
                continue

            write_fields = {}
            if not before[POLICY_TYPE_FIELD] and ptype:
                write_fields[POLICY_TYPE_FIELD] = ptype
            if not before[POLICY_START_FIELD] and start:
                write_fields[POLICY_START_FIELD] = to_date_millis(start)
            if not before[POLICY_END_FIELD] and end:
                write_fields[POLICY_END_FIELD] = to_date_millis(end)
            item["write_fields"] = {k: v for k, v in write_fields.items()}
            item["status"] = "待补齐"
            planned.append((rec, item, write_fields))
            report["items"].append(item)

        if apply and planned:
            from .writer import _batch_with_fallback
            from .config import INSURANCE_POLICY_TABLE
            for rec, item, write_fields in planned:
                if not write_fields:
                    continue
                try:
                    _batch_with_fallback(
                        self.client.batch_update,
                        [{"record_id": rec["record_id"], "fields": write_fields}],
                        INSURANCE_POLICY_TABLE, "仅补期间")
                    item["status"] = "已写入"
                    logger.info("已补齐 %s: %s", rec["record_id"], write_fields)
                except Exception as e:
                    item["status"] = "写入失败: %s" % str(e)[:150]
                    logger.exception("写入 %s 失败", rec["record_id"])
                # 状态文件同步
                fp = PolicyWatcher._fingerprint(rec)
                self.state[fp] = {
                    "done": True,
                    "at": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "policy_number": item["after"][POLICY_NO_FIELD],
                    "batch_policy_number": item["after"][BATCH_NO_FIELD],
                    "period_filled": True,
                }
            _save_state(self.state)

        os.makedirs(REPORT_DIR, exist_ok=True)
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        rp = os.path.join(REPORT_DIR, "period_only_%s.json" % ts)
        with open(rp, "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=2)
        report["_report_path"] = rp
        return report

    def run(self, targets: list, apply: bool = False,
            write_persons: bool = True) -> dict:
        report = {
            "at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "apply": apply,
            "items": [],
        }

        # ---------- 阶段 1：提取（不持锁，避免长时间阻塞监听） ----------
        analyzed = []
        for rec in targets:
            rid = rec["record_id"]
            fields = rec.get("fields") or {}
            atts = fields.get(ATTACHMENT_FIELD) or []
            item = {
                "record_id": rid,
                "file_name": atts[0].get("name", "") if atts else "",
                "before": _summary(fields),
                "before_missing": _missing_fields(fields),
            }
            if not atts:
                item["status"] = "无附件"
                report["items"].append(item)
                continue

            att = atts[0]
            url = att.get("url", "")
            if not url:
                item["status"] = "附件无下载地址"
                report["items"].append(item)
                continue

            logger.info("=== %s  %s ===", rid, item["file_name"])
            pdf_path = ""
            try:
                pdf_bytes = _download_attachment(self.client, url)
                tmp_dir = os.path.join(PROJECT_ROOT, "_reanalyze_tmp")
                os.makedirs(tmp_dir, exist_ok=True)
                safe = att.get("name", "policy.pdf")
                if not safe.lower().endswith(".pdf"):
                    safe += ".pdf"
                pdf_path = os.path.join(tmp_dir, "%s_%s" % (rid, safe))
                with open(pdf_path, "wb") as f:
                    f.write(pdf_bytes)

                result = self.analyzer.analyze(pdf_path, file_name=att.get("name", ""))
                item["method"] = result.get("method", "")
                item["warnings"] = result.get("warnings", [])
                item["after"] = {
                    POLICY_NO_FIELD: result.get("main_policy_number", ""),
                    BATCH_NO_FIELD: result.get("batch_policy_number", ""),
                    POLICY_TYPE_FIELD: result.get("policy_type", ""),
                    POLICY_START_FIELD: result.get("overall_start_date", ""),
                    POLICY_END_FIELD: result.get("overall_end_date", ""),
                }
                item["persons"] = len(result.get("persons") or [])
                item["persons_detail"] = [
                    {"name": p.get("name", ""), "id": p.get("id_number", ""),
                     "status": p.get("status", "")}
                    for p in (result.get("persons") or [])
                ]
                if result.get("error"):
                    item["status"] = "提取失败: %s" % result["error"]
                    report["items"].append(item)
                    continue

                # 批单补期间（与 watcher 同一口径）
                self.watcher._fill_period(result)
                item["after"][POLICY_START_FIELD] = result.get("overall_start_date", "")
                item["after"][POLICY_END_FIELD] = result.get("overall_end_date", "")
                item["status"] = "OK"
                item["_result"] = result
                item["_record"] = rec
                analyzed.append(item)
            except Exception as e:
                logger.exception("处理 %s 失败: %s", rid, e)
                item["status"] = "异常: %s" % str(e)[:200]
            finally:
                try:
                    if pdf_path and os.path.exists(pdf_path):
                        os.remove(pdf_path)
                except Exception:
                    pass
            report["items"].append(item)

        # ---------- 阶段 2：写表（持锁，人员索引只建一次） ----------
        if apply and analyzed:
            backup = {
                "at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "records": {it["record_id"]: it["before"] for it in analyzed},
            }
            os.makedirs(REPORT_DIR, exist_ok=True)
            ts = datetime.now().strftime("%Y%m%d_%H%M%S")
            bp = os.path.join(PROJECT_ROOT, "_backup_reanalyze_%s.json" % ts)
            with open(bp, "w", encoding="utf-8") as f:
                json.dump(backup, f, ensure_ascii=False, indent=2)
            logger.info("已备份原字段 → %s", bp)

            with cross_process_lock(WORKER_WRITE_LOCK, timeout=1800) as acquired:
                if not acquired:
                    logger.error("未获取到「工人保险清单」写锁，终止写入")
                else:
                    index = (self.writer._build_existing_index()
                             if write_persons else None)
                    for it in analyzed:
                        self._write_one(it, index, write_persons)

        # ---------- 报告 ----------
        os.makedirs(REPORT_DIR, exist_ok=True)
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        rp = os.path.join(REPORT_DIR, "reanalyze_%s.json" % ts)
        clean = []
        for it in report["items"]:
            c = {k: v for k, v in it.items() if not k.startswith("_")}
            clean.append(c)
        report["items"] = clean
        with open(rp, "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=2)
        report["_report_path"] = rp
        return report

    @staticmethod
    def _augment_index(index: dict, persons: list) -> list:
        """用「证件号指纹」给去重索引补上掩码历史行

        背景：2026-11-13 批量导入的 430 行证件号是**掩码**的
        （如 `412702********2432`），与 AI 提取的完整个证号
        （`412702199001242432`）对不上 → 去重键失配 → 重复建行。

        这里按「姓名 + 指纹(前6+后4)」匹配，把完整个证号映射到已有的历史行，
        写回时顺带把掩码补成完整个证号（顺带治好掩码）。

        Returns:
            合并记录清单 [{"name","id","from_id","to_id"}] —— 供人工复核
        """
        fp_map = {}
        for key, rids in index.items():
            name, _, id_no = key.partition("|")
            fp = _fingerprint(id_no)
            if fp:
                fp_map.setdefault((name, fp), []).extend(rids)

        merged = []
        for p in persons:
            key = PolicyWriter._dedup_key(p)
            if key in index:
                continue
            fp = _fingerprint(p.get("id_number", ""))
            if not fp:
                continue
            hits = fp_map.get((str(p.get("name", "") or "").strip(), fp))
            if not hits:
                continue
            index[key] = list(hits)
            merged.append({
                "name": p.get("name", ""),
                "id": p.get("id_number", ""),
                "from_id": "（掩码历史行）",
                "to_id": hits[0],
            })
        return merged

    def _write_one(self, item: dict, index, write_persons: bool) -> None:
        """写回单条记录（保险单表 5 字段 + 工人保险清单人员）"""
        result = item["_result"]
        rid = item["record_id"]
        ok = self.writer.write_policy_numbers(
            rid,
            result.get("main_policy_number", ""),
            result.get("batch_policy_number", ""),
            policy_type=result.get("policy_type", ""),
            start_date=result.get("overall_start_date", ""),
            end_date=result.get("overall_end_date", ""),
        )
        item["write_policy"] = "OK" if ok else "失败"
        if write_persons and result.get("persons"):
            merged = self._augment_index(index, result["persons"])
            if merged:
                item["masked_merged"] = merged
                logger.info("记录 %s 指纹匹配到掩码历史行 %d 人（顺带补全证件号）",
                            rid, len(merged))
            stat = self.writer.write_persons(result["persons"], result, index=index)
            item["write_persons"] = stat
        # 同步状态文件：标记已完成；若字段仍缺则标 incomplete 供 watcher 继续补
        # ⚠️ 先重新加载磁盘上的状态再合并 —— 常驻 watcher 也在写同一个文件，
        #    用启动时的旧快照直接覆盖会把 watcher 的新条目冲掉。
        fp = PolicyWatcher._fingerprint(item["_record"])
        missing = PolicyWatcher._missing_policy_fields(result)
        entry = {
            "done": True,
            "at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "policy_number": result.get("main_policy_number", ""),
            "batch_policy_number": result.get("batch_policy_number", ""),
            "persons": len(result.get("persons") or []),
            "reanalyzed": True,
        }
        if missing:
            entry["incomplete"] = True
            entry["missing"] = missing
        self.state = _load_state()
        self.state[fp] = entry
        _save_state(self.state)


def print_list(records: dict) -> None:
    """打印所有记录的字段完整度"""
    rows = []
    for rid, r in sorted(records.items(), key=lambda kv: kv[0]):
        fields = r.get("fields") or {}
        atts = fields.get(ATTACHMENT_FIELD) or []
        if not atts:
            continue
        s = _summary(fields)
        miss = _missing_fields(fields)
        rows.append((rid, atts[0].get("name", "")[:44], s, miss))
    print("%-20s %-46s %-22s %-22s %s" %
          ("record_id", "附件", "单号/类型", "起止", "缺失"))
    print("-" * 150)
    for rid, name, s, miss in rows:
        no = s[POLICY_NO_FIELD] or "-"
        bt = s[BATCH_NO_FIELD]
        no_s = no + ("/" + bt if bt else "")
        pt = s[POLICY_TYPE_FIELD] or "-"
        period = "%s ~ %s" % (s[POLICY_START_FIELD] or "?", s[POLICY_END_FIELD] or "?")
        flag = "✅完整" if not miss else "⚠️缺:" + ",".join(miss)
        print("%-20s %-46s %-22s %-22s %s" % (rid, name, no_s + "/" + pt, period, flag))
    print()
    print("总记录 %d，带附件 %d，其中字段不全 %d 条"
          % (len(records), len(rows), sum(1 for r in rows if r[3])))


def main():
    ap = argparse.ArgumentParser(description="保单强制重分析")
    ap.add_argument("--list", action="store_true", help="列出所有记录的字段完整度（只读）")
    ap.add_argument("--record", action="append", default=[], help="指定 record_id（可重复）")
    ap.add_argument("--incomplete", action="store_true", help="自动选择「字段不全」的记录")
    ap.add_argument("--period-only", action="store_true",
                    help="仅补 保单类型/起止时间（不调 LLM，从主保单索引解析期间）")
    ap.add_argument("--apply", action="store_true", help="真正写入（默认 dry-run）")
    ap.add_argument("--no-persons", action="store_true", help="只回写保单表，不写人员")
    ap.add_argument("--report", default="", help="报告输出路径（json）")
    args = ap.parse_args()

    _setup_logging()

    rea = Reanalyzer()
    records = rea.list_records()

    if args.list or (not args.record and not args.incomplete and not args.period_only):
        print_list(records)
        return

    if args.period_only:
        mode = "period"
    elif args.incomplete:
        mode = "incomplete"
    else:
        mode = "record"
    targets = rea.select(records, args.record, mode)
    print("待处理 %d 条：%s" % (len(targets), ", ".join(t["record_id"] for t in targets)))
    if not targets:
        return

    if args.period_only:
        report = rea.run_period_only(targets, apply=args.apply)
        print("\n================ 仅补期间 结果 ================")
        for it in report["items"]:
            print("%-20s %-46s %s" % (it["record_id"],
                                      it.get("file_name", "")[:46], it.get("status", "")))
            if it.get("after"):
                a = it["after"]
                print("    类型 %s | 期间 %s ~ %s%s" % (
                    a.get(POLICY_TYPE_FIELD) or "-",
                    a.get(POLICY_START_FIELD) or "?", a.get(POLICY_END_FIELD) or "?",
                    ("  [来源 %s]" % it["period_source"]) if it.get("period_source") else ""))
        print("\n报告: %s" % report.get("_report_path", ""))
        return

    report = rea.run(targets, apply=args.apply, write_persons=not args.no_persons)

    print("\n================ 重分析结果 ================")
    for it in report["items"]:
        before = it.get("before", {})
        after = it.get("after", {})
        print("%-20s %-40s %s" % (it["record_id"],
                                  it.get("file_name", "")[:40], it.get("status", "")))
        if after:
            print("    单号 %s → %s | 批单 %s → %s | 类型 %s → %s" % (
                before.get(POLICY_NO_FIELD) or "-", after.get(POLICY_NO_FIELD) or "-",
                before.get(BATCH_NO_FIELD) or "-", after.get(BATCH_NO_FIELD) or "-",
                before.get(POLICY_TYPE_FIELD) or "-", after.get(POLICY_TYPE_FIELD) or "-"))
            print("    期间 %s~%s → %s~%s | 人员 %s 人 | 方法 %s" % (
                before.get(POLICY_START_FIELD) or "?", before.get(POLICY_END_FIELD) or "?",
                after.get(POLICY_START_FIELD) or "?", after.get(POLICY_END_FIELD) or "?",
                it.get("persons", 0), it.get("method", "")))
        if it.get("warnings"):
            print("    告警: %s" % it["warnings"])
    print("\n报告: %s" % report.get("_report_path", ""))


if __name__ == "__main__":
    main()
