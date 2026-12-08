# -*- coding: utf-8 -*-
"""批单期间补齐 + 「保险单」表三字段回写 单测（2026-12-04）

覆盖：
1. `policy_period.PolicyPeriodResolver` —— 主保单期间解析
   · 本地保单库索引命中
   · 飞书「保险单」表优先于本地索引
   · 批单号 → 主保单号推导（本地索引优先，其次结构推导）
2. `policy_period.millis_to_date_str` —— 毫秒 ↔ 'YYYY-MM-DD' 往返（防时区偏移一天）
3. `writer._policy_type_option` —— 主保单→"保单" / 批单→"批单"（单选字段）
4. `writer.write_policy_numbers` —— 回写保单类型 + 起始/起止时间（毫秒 int）
5. `writer._build_person_fields` —— 起始时间层级：人员级 > 批单生效日 > 保险期间起始
6. `ai_analyzer._extract_endorsement_date` —— 批单生效日期正则兜底
7. `watcher.PolicyWatcher._fill_period` —— 批单一律取主保单期间；主保单只补空缺

⚠️ 全部离线：不连飞书、不调 LLM、不碰真实表。
"""
import json
import os
import sys
import tempfile
import unittest
from typing import Any, Dict, List

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.stdout.reconfigure(encoding="utf-8")

from policy_analysis.ai_analyzer import AIAnalyzer  # noqa: E402
from policy_analysis.policy_period import (  # noqa: E402
    PolicyPeriod,
    PolicyPeriodResolver,
    millis_to_date_str,
)
from policy_analysis.writer import PolicyWriter, to_date_millis  # noqa: E402


# ==================== 测试替身 ====================

class _FakeFeishuClient:
    """模拟飞书客户端：按 table_id 分表返回预置记录

    · records       → 「保险单」表
    · worker_records → 「工人保险清单」表
    """

    def __init__(self, records: List[dict] = None, worker_records: List[dict] = None):
        self.records = list(records or [])
        self.worker_records = list(worker_records or [])
        self.search_calls = 0

    def get_token(self) -> str:
        return "fake"

    def search_records(self, table_id: str = "", field_names=None, **kw):
        from policy_analysis.config import WORKER_INSURANCE_TABLE
        self.search_calls += 1
        src = self.worker_records if table_id == WORKER_INSURANCE_TABLE else self.records
        out = []
        for r in src:
            fields = r.get("fields", {})
            if field_names:
                fields = {k: v for k, v in fields.items() if k in field_names}
            out.append({"record_id": r.get("record_id", ""), "fields": fields})
        return out

    def batch_update(self, records: List[dict], table_id: str = "", **kw):
        self.updated = getattr(self, "updated", [])
        self.updated.extend(records)
        return list(records)


def _write_index(directory: str, main_records: List[dict], batch_records: List[dict] = None):
    with open(os.path.join(directory, "index_main.json"), "w", encoding="utf-8") as f:
        json.dump({"records": main_records}, f, ensure_ascii=False)
    with open(os.path.join(directory, "index_batch.json"), "w", encoding="utf-8") as f:
        json.dump({"records": batch_records or []}, f, ensure_ascii=False)


# ==================== 1. 日期转换 ====================

class TestMillisToDateStr(unittest.TestCase):
    def test_roundtrip_no_timezone_shift(self):
        """毫秒 → 'YYYY-MM-DD' → 毫秒 必须完全一致（否则会偏移一天）"""
        for ms in [1788451200000, 1796227200000, 1789056000000,
                   1798387200000, 1779379200000]:
            s = millis_to_date_str(ms)
            self.assertEqual(to_date_millis(s), ms, "往返不一致: %s" % ms)

    def test_invalid_inputs(self):
        for bad in [None, "", 0, False, "abc"]:
            self.assertEqual(millis_to_date_str(bad), "", "非法输入应返回空串")

    def test_date_string_passthrough(self):
        self.assertEqual(millis_to_date_str("2026-12-02"), "2026-12-02")


# ==================== 2. PolicyPeriodResolver ====================

class TestPolicyPeriodResolver(unittest.TestCase):
    def _resolver(self, main_records=None, batch_records=None, feishu_records=None,
                  worker_records=None):
        tmp = tempfile.mkdtemp(prefix="policy_period_")
        _write_index(tmp, main_records or [], batch_records or [])
        if feishu_records is None and worker_records is None:
            client = None
        else:
            client = _FakeFeishuClient(feishu_records or [], worker_records or [])
        return PolicyPeriodResolver(client=client, library_dir=tmp)

    def test_resolve_from_local_index(self):
        r = self._resolver(main_records=[{
            "policy_number": "8116013100260154699000",
            "start_date": "2026-11-29",
            "end_date": "2026-12-28",
        }])
        p = r.resolve("8116013100260154699000")
        self.assertTrue(p.found)
        self.assertEqual(p.start_date, "2026-11-29")
        self.assertEqual(p.end_date, "2026-12-28")
        self.assertEqual(p.source, "library")

    def test_feishu_wins_over_library(self):
        """飞书「保险单」表的期间优先于本地索引快照"""
        r = self._resolver(
            main_records=[{
                "policy_number": "8116013100260154699000",
                "start_date": "2026-11-29",
                "end_date": "2026-12-28",
            }],
            feishu_records=[{
                "record_id": "rec1",
                "fields": {
                    "保险单号": "8116013100260154699000",
                    "批单号": "",
                    "保单类型": "保单",
                    "起始时间": to_date_millis("2026-12-01"),
                    "起止时间": to_date_millis("2026-12-30"),
                },
            }],
        )
        p = r.resolve("8116013100260154699000")
        self.assertEqual(p.source, "feishu")
        self.assertEqual(p.start_date, "2026-12-01")
        self.assertEqual(p.end_date, "2026-12-30")

    def test_feishu_batch_row_not_used_as_main_period(self):
        """批单行（有批单号）不能被当成主保单期间来源"""
        r = self._resolver(
            main_records=[{
                "policy_number": "8116013100260154699000",
                "start_date": "2026-11-29",
                "end_date": "2026-12-28",
            }],
            feishu_records=[{
                "record_id": "recB",
                "fields": {
                    "保险单号": "8116013100260154699000",
                    "批单号": "7116013100260154699001",
                    "保单类型": "批单",
                    "起始时间": to_date_millis("2026-12-02"),
                    "起止时间": to_date_millis("2026-12-28"),
                },
            }],
        )
        p = r.resolve("8116013100260154699000")
        self.assertEqual(p.source, "library", "批单行不应作为主保单期间来源")
        self.assertEqual(p.start_date, "2026-11-29")

    def test_many_consistent_batch_rows_used_as_main_period(self):
        """多条批单行期间**完全一致** → 可作为主保单期间来源

        2026-12-08 实测：主保单 6130101040320260000001 在「保险单」表里
        没有干净的主保单行，只有 7 条批单行（-097/-108/-112/-116/-118/-119），
        起止全部是 2026-01-15 ~ 2027-01-14（即主保单期间）。
        原实现把批单行整体排除 → 只能回退到工人表，拿到「批单生效日」
        （2026-12-02）→ 期间算错。
        """
        feishu = []
        for suf in ("097", "108", "112", "116", "118", "119"):
            feishu.append({
                "record_id": "rec%s" % suf,
                "fields": {
                    "保险单号": "6130101040320260000001",
                    "批单号": "6130101040320260000001-%s" % suf,
                    "保单类型": "批单",
                    "起始时间": to_date_millis("2026-01-15"),
                    "起止时间": to_date_millis("2027-01-14"),
                },
            })
        r = self._resolver(main_records=[], feishu_records=feishu)
        p = r.resolve("6130101040320260000001")
        self.assertEqual(p.source, "feishu")
        self.assertEqual(p.start_date, "2026-01-15")
        self.assertEqual(p.end_date, "2027-01-14")

    def test_single_batch_row_still_not_trusted(self):
        """只有 1 条批单行时仍不可信（起止可能是批单生效日）→ 不采用"""
        r = self._resolver(
            main_records=[],
            feishu_records=[{
                "record_id": "recOnly",
                "fields": {
                    "保险单号": "6130101040320260000099",
                    "批单号": "6130101040320260000099-001",
                    "保单类型": "批单",
                    "起始时间": to_date_millis("2026-12-02"),
                    "起止时间": to_date_millis("2027-01-14"),
                },
            }],
        )
        p = r.resolve("6130101040320260000099")
        # 飞书/本地库都没有权威期间 → 不应返回 feishu 的单条批单值
        self.assertNotEqual(p.source, "feishu")

    def test_resolve_by_batch_number(self):
        """只给批单号 → 也能解析到主保单期间"""
        r = self._resolver(
            main_records=[{
                "policy_number": "8116013100260154699000",
                "start_date": "2026-11-29",
                "end_date": "2026-12-28",
            }],
            batch_records=[{
                "policy_number": "7116013100260154699001",
                "main_policy_number": "8116013100260154699000",
                "start_date": "",
                "end_date": "",
            }],
        )
        p = r.resolve("", "7116013100260154699001")
        self.assertEqual(p.main_policy_number, "8116013100260154699000")
        self.assertEqual(p.start_date, "2026-11-29")

    def test_resolve_derives_main_from_batch_suffix(self):
        """批单号带批改序号 → 结构推导主保单号"""
        r = self._resolver(main_records=[{
            "policy_number": "6130104121920260000000162",
            "start_date": "2026-01-01",
            "end_date": "2026-01-31",
        }])
        p = r.resolve("", "6130104121920260000000162-019")
        self.assertEqual(p.main_policy_number, "6130104121920260000000162")
        self.assertEqual(p.start_date, "2026-01-01")

    def test_not_found_returns_empty(self):
        r = self._resolver(main_records=[])
        p = r.resolve("NOT_EXIST_123456789")
        self.assertFalse(p.found)
        self.assertEqual(p.start_date, "")
        self.assertEqual(p.end_date, "")

    def test_empty_input(self):
        r = self._resolver(main_records=[])
        p = r.resolve("", "")
        self.assertFalse(p.found)
        self.assertEqual(p.main_policy_number, "")

    def test_worker_table_fallback(self):
        """飞书表/本地库都没有 → 用「工人保险清单」里人员行的期间兜底"""
        r = self._resolver(
            main_records=[],
            worker_records=[
                {"record_id": "recW1", "fields": {
                    "保单号": "8116013100260154699000", "批单号": "",
                    "起始时间": to_date_millis("2026-11-29"),
                    "起止时间": to_date_millis("2026-12-28"),
                }},
                {"record_id": "recW2", "fields": {
                    "保单号": "8116013100260154699000", "批单号": "",
                    "起始时间": to_date_millis("2026-11-29"),
                    "起止时间": to_date_millis("2026-12-28"),
                }},
            ],
        )
        p = r.resolve("8116013100260154699000")
        self.assertTrue(p.found)
        self.assertEqual(p.source, "worker")
        self.assertEqual(p.start_date, "2026-11-29")
        self.assertEqual(p.end_date, "2026-12-28")

    def test_worker_fallback_uses_row_pair_not_separate_modes(self):
        """⚠️ 关键回归：必须按**同一行内**的 (起始,止期) 配对取众数

        若分别取两个字段的众数，会跨行组合出「起始 > 止期」的荒谬值。
        """
        r = self._resolver(
            main_records=[],
            worker_records=[
                {"record_id": "w1", "fields": {
                    "保单号": "M1", "批单号": "",
                    "起始时间": to_date_millis("2026-06-16"),
                    "起止时间": to_date_millis("2027-06-15")}},
                {"record_id": "w2", "fields": {
                    "保单号": "M1", "批单号": "",
                    "起始时间": to_date_millis("2027-06-16"),
                    "起止时间": to_date_millis("2028-06-15")}},
                {"record_id": "w3", "fields": {
                    "保单号": "M1", "批单号": "",
                    "起始时间": to_date_millis("2026-06-16"),
                    "起止时间": to_date_millis("2027-06-15")}},
            ],
        )
        p = r.resolve("M1")
        self.assertEqual(p.source, "worker")
        self.assertEqual(p.start_date, "2026-06-16")
        self.assertEqual(p.end_date, "2027-06-15")
        self.assertLessEqual(p.start_date, p.end_date, "起始不得晚于止期")

    def test_worker_fallback_prefers_rows_without_batch_no(self):
        """优先用「无批单号」的行（纯主保单行），其期间最干净"""
        r = self._resolver(
            main_records=[],
            worker_records=[
                {"record_id": "b1", "fields": {
                    "保单号": "M2", "批单号": "7116013",
                    "起始时间": to_date_millis("2026-12-02"),
                    "起止时间": to_date_millis("2026-12-28")}},
                {"record_id": "m1", "fields": {
                    "保单号": "M2", "批单号": "",
                    "起始时间": to_date_millis("2026-11-29"),
                    "起止时间": to_date_millis("2026-12-28")}},
            ],
        )
        p = r.resolve("M2")
        self.assertEqual(p.start_date, "2026-11-29")


# ==================== 3. 保单类型单选映射 ====================

class TestPolicyTypeOption(unittest.TestCase):
    def test_main_policy_maps_to_baodan_option_name(self):
        """主保单 → 单选选项 "保单"（不是 "主保单"！）"""
        self.assertEqual(PolicyWriter._policy_type_option("主保单"), "保单")
        self.assertEqual(PolicyWriter._policy_type_option("保单"), "保单")

    def test_batch_maps_to_pidan_option(self):
        self.assertEqual(PolicyWriter._policy_type_option("批单"), "批单")

    def test_fallback_by_batch_number(self):
        """类型缺失时按「有没有批单号」兜底"""
        self.assertEqual(PolicyWriter._policy_type_option("", "7116013"), "批单")
        self.assertEqual(PolicyWriter._policy_type_option("", ""), "")


# ==================== 4. write_policy_numbers 回写三字段 ====================

class TestWritePolicyNumbers(unittest.TestCase):
    def test_writes_all_five_fields(self):
        client = _FakeFeishuClient()
        writer = PolicyWriter(client)
        ok = writer.write_policy_numbers(
            "rec1",
            "8116013100260154699000",
            "7116013100260154699001",
            policy_type="批单",
            start_date="2026-11-29",
            end_date="2026-12-28",
        )
        self.assertTrue(ok)
        f = client.updated[0]["fields"]
        self.assertEqual(f["保险单号"], "8116013100260154699000")
        self.assertEqual(f["批单号"], "7116013100260154699001")
        self.assertEqual(f["保单类型"], "批单")
        # 日期型字段必须传 13 位毫秒 int
        self.assertIsInstance(f["起始时间"], int)
        self.assertIsInstance(f["起止时间"], int)
        self.assertEqual(f["起始时间"], to_date_millis("2026-11-29"))
        self.assertEqual(f["起止时间"], to_date_millis("2026-12-28"))

    def test_empty_dates_are_not_written(self):
        """期间为空 → 不写日期字段（避免写入 None 污染）"""
        client = _FakeFeishuClient()
        writer = PolicyWriter(client)
        writer.write_policy_numbers("rec1", "A1", "", policy_type="主保单")
        f = client.updated[0]["fields"]
        self.assertNotIn("起始时间", f)
        self.assertNotIn("起止时间", f)
        self.assertEqual(f["保单类型"], "保单")


# ==================== 5. 人员起始时间层级 ====================

class TestPersonFieldsDateHierarchy(unittest.TestCase):
    def _fields(self, person, policy_info):
        return PolicyWriter._build_person_fields(person, policy_info)

    def test_batch_effective_date_wins_over_period_start(self):
        """批单场景：人员起始时间应取**批单生效日**，而不是主保单起保日"""
        f = self._fields({"name": "李在洪", "id_number": "X"},
                         {"policy_type": "批单",
                          "overall_start_date": "2026-11-29",
                          "overall_end_date": "2026-12-28",
                          "batch_effective_date": "2026-12-02"})
        self.assertEqual(f["起始时间"], to_date_millis("2026-12-02"))
        self.assertEqual(f["起止时间"], to_date_millis("2026-12-28"))

    def test_person_level_start_wins(self):
        """人员级起始时间优先于批单生效日"""
        f = self._fields({"name": "张三", "id_number": "X",
                          "start_date": "2026-12-05"},
                         {"overall_start_date": "2026-11-29",
                          "batch_effective_date": "2026-12-02"})
        self.assertEqual(f["起始时间"], to_date_millis("2026-12-05"))

    def test_period_start_as_last_resort(self):
        """都没有 → 回落保险期间起始"""
        f = self._fields({"name": "张三", "id_number": "X"},
                         {"overall_start_date": "2026-11-29"})
        self.assertEqual(f["起始时间"], to_date_millis("2026-11-29"))

    def test_worker_table_policy_type_stays_text(self):
        """「工人保险清单」的保单类型是文本字段，用 主保单/批单"""
        f = self._fields({"name": "张三", "id_number": "X"},
                         {"policy_type": "主保单"})
        self.assertEqual(f["保单类型"], "主保单")


# ==================== 6. 批单生效日期正则兜底 ====================

class TestEndorsementDateExtraction(unittest.TestCase):
    def test_chinese_date_format(self):
        text = "批单生效日期 自2026年12月02日零时起生效"
        self.assertEqual(AIAnalyzer._extract_endorsement_date(text), "2026-12-02")

    def test_iso_date_format(self):
        text = "生效日期：2026-12-02"
        self.assertEqual(AIAnalyzer._extract_endorsement_date(text), "2026-12-02")

    def test_no_date_returns_empty(self):
        self.assertEqual(AIAnalyzer._extract_endorsement_date("保险单号 123456"), "")

    def test_fallback_only_when_ai_missing_and_is_batch(self):
        r = {"policy_type": "批单", "batch_effective_date": "", "warnings": []}
        AIAnalyzer._endorsement_date_fallback(r, "批单生效日期 自2026年12月02日零时起生效")
        self.assertEqual(r["batch_effective_date"], "2026-12-02")

        r2 = {"policy_type": "主保单", "batch_effective_date": "", "warnings": []}
        AIAnalyzer._endorsement_date_fallback(r2, "批单生效日期 自2026年12月02日零时起生效")
        self.assertEqual(r2["batch_effective_date"], "", "主保单不应填批单生效日")


# ==================== 7. watcher._fill_period 口径 ====================

class TestWatcherFillPeriod(unittest.TestCase):
    def _watcher(self, resolver):
        from policy_analysis.watcher import PolicyWatcher
        w = PolicyWatcher.__new__(PolicyWatcher)   # 绕过 __init__（不连飞书/不建 LLM）
        w._period = resolver
        return w

    def _resolver(self):
        tmp = tempfile.mkdtemp(prefix="policy_period_")
        _write_index(tmp, [{
            "policy_number": "8116013100260154699000",
            "start_date": "2026-11-29",
            "end_date": "2026-12-28",
        }])
        return PolicyPeriodResolver(client=None, library_dir=tmp)

    def test_batch_overrides_ai_dates(self):
        """批单：保险期间一律取主保单的（覆盖 AI 值）"""
        w = self._watcher(self._resolver())
        r = {"policy_type": "批单",
             "main_policy_number": "8116013100260154699000",
             "batch_policy_number": "7116013100260154699001",
             "overall_start_date": "2026-12-02",
             "overall_end_date": ""}
        w._fill_period(r)
        self.assertEqual(r["overall_start_date"], "2026-11-29")
        self.assertEqual(r["overall_end_date"], "2026-12-28")

    def test_main_policy_only_fills_gaps(self):
        """主保单：只在缺失时补，不覆盖 AI 已提取的值"""
        w = self._watcher(self._resolver())
        r = {"policy_type": "主保单",
             "main_policy_number": "8116013100260154699000",
             "batch_policy_number": "",
             "overall_start_date": "2026-11-30",
             "overall_end_date": ""}
        w._fill_period(r)
        self.assertEqual(r["overall_start_date"], "2026-11-30", "已有值不应被覆盖")
        self.assertEqual(r["overall_end_date"], "2026-12-28")

    def test_main_policy_complete_skips_lookup(self):
        """主保单期间齐全 → 不查库"""
        w = self._watcher(self._resolver())
        r = {"policy_type": "主保单",
             "main_policy_number": "8116013100260154699000",
             "batch_policy_number": "",
             "overall_start_date": "2026-11-29",
             "overall_end_date": "2026-12-28"}
        w._fill_period(r)
        self.assertEqual(r["overall_start_date"], "2026-11-29")
        self.assertEqual(r["overall_end_date"], "2026-12-28")

    def test_main_policy_not_found_keeps_ai_value(self):
        """主保单查不到 → 保留 AI 提取值，不清空"""
        w = self._watcher(self._resolver())
        r = {"policy_type": "批单",
             "main_policy_number": "NOT_EXIST_123456789",
             "batch_policy_number": "7116013999999999999",
             "overall_start_date": "2026-12-02",
             "overall_end_date": ""}
        w._fill_period(r)
        self.assertEqual(r["overall_start_date"], "2026-12-02")
        self.assertEqual(r["overall_end_date"], "")


if __name__ == "__main__":
    unittest.main(verbosity=2)
