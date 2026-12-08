# -*- coding: utf-8 -*-
"""重分析 / 细粒度分页 / watcher 完整性判定 单测（2026-12-08）

覆盖三个新改动：
  1. **watcher 完整性判定**（`_needs_work`）
     旧逻辑「保险单号非空 → 跳过」导致「有单号但缺类型/起止」的记录永远补不齐；
     新逻辑：无单号 → 处理；状态文件标 `incomplete` → 重试（有次数上限）。
  2. **1026 内容审核降级**（`ai_analyzer` 细粒度分页）
     整篇全文被拦截时，自动降级为「前 N 页取元信息 + 逐页取人员」。
  3. **掩码证件号指纹兜底**（`reanalyze_pending`）
     历史行证件号被掩码时，用「前6+后4」指纹把完整个证号映射到已有行，避免重复建行。
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.stdout.reconfigure(encoding="utf-8")

from policy_analysis import watcher as W  # noqa: E402
from policy_analysis.ai_analyzer import AIAnalyzer  # noqa: E402
from policy_analysis.reanalyze_pending import _fingerprint  # noqa: E402


def _rec(record_id="rec1", file_token="ft1", **fields):
    f = {"保单": [{"file_token": file_token, "name": "x.pdf"}]}
    f.update(fields)
    return {"record_id": record_id, "fields": f}


class TestWatcherCompleteness(unittest.TestCase):
    """watcher 的「是否还需处理」判定"""

    def setUp(self):
        # 只测纯逻辑，不构造真实的 PolicyWatcher（要连飞书 + LLM）
        self.w = W.PolicyWatcher.__new__(W.PolicyWatcher)
        self.w._state = {}
        self.w._gave_up_warned = set()

    def test_no_policy_no_means_need_work(self):
        """没有保险单号 → 从未提取过 → 必须处理"""
        self.assertTrue(self.w._needs_work(_rec()))

    def test_no_attachment_skipped(self):
        r = {"record_id": "r", "fields": {}}
        self.assertFalse(self.w._needs_work(r))

    def test_complete_record_skipped(self):
        """有单号且状态文件无 incomplete 标记 → 跳过（不烧 LLM）"""
        r = _rec(保险单号="8116013100260162220000")
        self.assertFalse(self.w._needs_work(r))

    def test_incomplete_record_reprocessed(self):
        """有单号但状态文件标 incomplete → 重试"""
        r = _rec(保险单号="8116013100260162220000")
        fp = self.w._fingerprint(r)
        self.w._state[fp] = {"done": True, "incomplete": True,
                             "missing": ["保单类型"], "incomplete_attempts": 1}
        self.assertTrue(self.w._needs_work(r))

    def test_incomplete_gives_up_after_max(self):
        """incomplete 重试达上限 → 停止（避免批单止期永远补不上时白烧额度）"""
        r = _rec(保险单号="8116013100260162220000")
        fp = self.w._fingerprint(r)
        self.w._state[fp] = {"done": True, "incomplete": True,
                             "missing": ["起止时间"],
                             "incomplete_attempts": W.INCOMPLETE_MAX_ATTEMPTS}
        self.assertFalse(self.w._needs_work(r))
        self.assertIn(fp, self.w._gave_up_warned)

    def test_fingerprint_uses_file_token(self):
        """指纹 = record_id + 附件 file_token（换附件即视为新件）"""
        self.assertEqual(self.w._fingerprint(_rec("rec9", "tok9")), "rec9:tok9")
        self.assertNotEqual(self.w._fingerprint(_rec("rec9", "tok9")),
                            self.w._fingerprint(_rec("rec9", "tok8")))

    def test_missing_policy_fields_detection(self):
        """结果里缺哪些字段要能算出来"""
        miss = self.w._missing_policy_fields({
            "main_policy_number": "", "batch_policy_number": "",
            "policy_type": "", "overall_start_date": "",
            "overall_end_date": "", "batch_effective_date": "",
        })
        self.assertIn("保险单号", miss)
        self.assertIn("保单类型", miss)
        self.assertIn("起始时间", miss)
        self.assertIn("起止时间", miss)

        miss2 = self.w._missing_policy_fields({
            "main_policy_number": "A", "batch_policy_number": "",
            "policy_type": "主保单", "overall_start_date": "2026-12-01",
            "overall_end_date": "2026-12-31", "batch_effective_date": "",
        })
        self.assertEqual(miss2, [])       # 主保单没有批单号是正常的

        miss3 = self.w._missing_policy_fields({
            "main_policy_number": "A", "batch_policy_number": "",
            "policy_type": "批单", "overall_start_date": "2026-12-01",
            "overall_end_date": "2026-12-31", "batch_effective_date": "",
        })
        self.assertIn("批单号", miss3)    # 批单必须有批单号


class _FakeLLM:
    """按 prompt 内容返回预设结果的假 LLM"""

    def __init__(self, meta=None, chunks=None, fail_pages=()):
        self.meta = meta or {}
        self.chunks = chunks or {}      # {页内特征: persons}
        self.fail_pages = set(fail_pages)
        self.calls = []

    def invoke(self, messages):
        text = messages[-1].content
        self.calls.append(text)
        if "元信息" in text:
            if self.fail_pages and "META" in self.fail_pages:
                raise RuntimeError("input new_sensitive (1026)")
            class R:
                content = __import__("json").dumps(self.meta, ensure_ascii=False)
            return R()
        if "被保险人员清单" in text:
            if self.fail_pages and "CHUNK" in self.fail_pages:
                raise RuntimeError("input new_sensitive (1026)")
            persons = []
            for key, arr in self.chunks.items():
                if key in text:
                    persons = arr
            class R:
                content = __import__("json").dumps(persons, ensure_ascii=False)
            return R()
        raise RuntimeError("未知 prompt")


class _FakePage:
    def __init__(self, text):
        self.text = text
        self.has_meaningful_text = bool(text.strip())


class _FakeDoc:
    def __init__(self, pages):
        self.pages = [_FakePage(p) for p in pages]
        self.is_scanned = not any(p.strip() for p in pages)
        self.total_pages = len(pages)


class _FakeParser:
    def __init__(self, pages):
        self._pages = pages

    def parse(self, path):
        return _FakeDoc(self._pages)


class TestFineGrainedFallback(unittest.TestCase):
    """1026 内容审核 → 细粒度分页降级"""

    def test_sensitive_error_detected(self):
        exc = RuntimeError("Error code: 500 - input new_sensitive (1026)")
        self.assertTrue(AIAnalyzer._is_sensitive_error(exc))
        self.assertFalse(AIAnalyzer._is_sensitive_error(RuntimeError("PDF 损坏")))

    def test_page_may_have_persons(self):
        self.assertTrue(AIAnalyzer._page_may_have_persons("姓名 张三 身份证 500221198702265116"))
        self.assertTrue(AIAnalyzer._page_may_have_persons("雇员清单 姓名 证件号码"))
        self.assertFalse(AIAnalyzer._page_may_have_persons("本保险合同由保险条款组成"))

    def test_fine_grained_extracts_meta_and_persons(self):
        pages = [
            "保险单号：8116013100260162220000 投保员工人数 4 "
            "保险期间 自2026年12月10日 00:00:00起至2027年01月09日 00:00:00止",
            "序号 姓名 证件类型 证件号码 岗位名称 起期 止期",
            "1 余雨 身份证 500221198702265116 管道工 2026-12-10 2027-01-09",
            "2 冯戈 身份证 510216197205020413 管道工 2026-12-10 2027-01-09",
        ]
        llm = _FakeLLM(
            meta={"main_policy_number": "8116013100260162220000",
                  "batch_policy_number": "", "policy_type": "主保单",
                  "insurance_company": "利宝保险", "overall_start_date": "2026-12-10",
                  "overall_end_date": "2027-01-09", "persons_total": 2},
            chunks={"余雨": [{"name": "余雨", "id_number": "500221198702265116",
                              "modification_type": "增保"}],
                    "冯戈": [{"name": "冯戈", "id_number": "510216197205020413",
                              "modification_type": "增保"}]},
        )
        a = AIAnalyzer(llm_client=llm, pdf_parser=_FakeParser(pages))
        out = a._analyze_fine_grained(pages, "保单.pdf", "\n".join(pages))
        self.assertIsNotNone(out)
        self.assertEqual(out["main_policy_number"], "8116013100260162220000")
        self.assertEqual(out["overall_start_date"], "2026-12-10")
        self.assertEqual(len(out["persons"]), 2)
        self.assertEqual(out["persons"][0]["status"], "正常")

    def test_fine_grained_reports_persons_total_mismatch(self):
        """实际人数与 persons_total 不一致 → 必须告警（可能漏人）"""
        pages = [
            "保险单号 A 保险期间 2026-12-10 至 2027-01-09",
            "1 余雨 身份证 500221198702265116",
        ]
        llm = _FakeLLM(
            meta={"main_policy_number": "A", "policy_type": "主保单",
                  "overall_start_date": "2026-12-10", "overall_end_date": "2027-01-09",
                  "persons_total": 9},
            chunks={"余雨": [{"name": "余雨", "id_number": "500221198702265116"}]},
        )
        a = AIAnalyzer(llm_client=llm, pdf_parser=_FakeParser(pages))
        out = a._analyze_fine_grained(pages, "保单.pdf", "\n".join(pages))
        self.assertTrue(any("可能漏人" in w for w in out["warnings"]))

    def test_fine_grained_returns_none_when_nothing(self):
        pages = ["全是条款，没有保单信息"]
        llm = _FakeLLM(meta={}, chunks={}, fail_pages=("META", "CHUNK"))
        a = AIAnalyzer(llm_client=llm, pdf_parser=_FakeParser(pages))
        self.assertIsNone(a._analyze_fine_grained(pages, "x.pdf", "x"))


class TestMaskedFingerprint(unittest.TestCase):
    """掩码证件号 → 指纹兜底匹配"""

    def test_fingerprint_same_for_masked_and_full(self):
        full = "500221198702265116"
        masked = "500221********5116"
        self.assertEqual(_fingerprint(full), _fingerprint(masked))

    def test_fingerprint_differs_for_different_person(self):
        self.assertNotEqual(_fingerprint("500221198702265116"),
                            _fingerprint("500221199002265117"))

    def test_fingerprint_empty_for_short(self):
        self.assertEqual(_fingerprint(""), "")
        self.assertEqual(_fingerprint("123"), "")

    def test_augment_index_maps_masked_row(self):
        from policy_analysis.reanalyze_pending import Reanalyzer
        index = {"黄蒙|412702********2432": ["recOld"]}
        persons = [{"name": "黄蒙", "id_number": "412702199001242432"}]
        merged = Reanalyzer._augment_index(index, persons)
        self.assertEqual(len(merged), 1)
        self.assertIn("黄蒙|412702199001242432", index)
        self.assertEqual(index["黄蒙|412702199001242432"], ["recOld"])

    def test_augment_index_keeps_exact_key(self):
        """已有完整个证号的行 → 不动索引"""
        from policy_analysis.reanalyze_pending import Reanalyzer
        index = {"黄蒙|412702199001242432": ["recNew"]}
        persons = [{"name": "黄蒙", "id_number": "412702199001242432"}]
        merged = Reanalyzer._augment_index(index, persons)
        self.assertEqual(merged, [])
        self.assertEqual(index["黄蒙|412702199001242432"], ["recNew"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
