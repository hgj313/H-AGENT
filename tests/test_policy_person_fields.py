# -*- coding: utf-8 -*-
"""`PolicyWriter._build_person_fields` 期间口径单测（2026-12-08 批单单日误判回归）

背景：批单 PDF 只有一列「批单生效日期」，AI 常把它同时填进人员的终止日期，
导致「工人保险清单」出现 起始 == 终止（如 2026-07-14~2026-07-14），
而主保单止期其实是 2027-06-15 → 该员工被当成当天就失效。

修法：有批单号 + 终止日==起始日 + 主保单止期更晚 → 终止日回落到主保单止期。
"""
import os
import sys
import unittest
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.stdout.reconfigure(encoding="utf-8")

from policy_analysis.writer import PolicyWriter  # noqa: E402


def _d(ms):
    return datetime.fromtimestamp(ms / 1000).strftime("%Y-%m-%d") if ms else ""


class TestPersonDateFields(unittest.TestCase):
    def _fields(self, person, policy_info):
        return PolicyWriter._build_person_fields(person, policy_info)

    def test_batch_same_day_falls_back_to_main_end(self):
        """批单新增人员：终止日 == 批单生效日但主保单止期更晚 → 取主保单止期"""
        f = self._fields(
            {"name": "谢大强", "id_number": "511027197103284396",
             "end_date": "2026-07-14", "status": "正常"},
            {"batch_policy_number": "6100601045020260000875-006",
             "batch_effective_date": "2026-07-14",
             "overall_start_date": "2026-06-16", "overall_end_date": "2027-06-15",
             "main_policy_number": "6100601045020260000875", "policy_type": "批单"},
        )
        self.assertEqual(_d(f["起始时间"]), "2026-07-14")
        self.assertEqual(_d(f["起止时间"]), "2027-06-15", "应回落到主保单止期")

    def test_batch_true_single_day_is_kept(self):
        """批单生效日恰为主保单最后一天 → 单日有效是事实，不能改"""
        f = self._fields(
            {"name": "杨廷林", "id_number": "532625198302112510", "end_date": "2026-11-13"},
            {"batch_policy_number": "662290212192026BZN00000765-008",
             "batch_effective_date": "2026-11-13",
             "overall_start_date": "2026-05-14", "overall_end_date": "2026-11-13",
             "policy_type": "批单"},
        )
        self.assertEqual(_d(f["起始时间"]), "2026-11-13")
        self.assertEqual(_d(f["起止时间"]), "2026-11-13")

    def test_main_policy_single_day_untouched(self):
        """主保单单日保单（如大地 12-04 零时~24时）无批单号 → 不受影响"""
        f = self._fields(
            {"name": "梁腊妹", "id_number": "432822197012******",
             "start_date": "2026-12-04", "end_date": "2026-12-04"},
            {"main_policy_number": "PEIC26310921000000044931", "policy_type": "主保单",
             "overall_start_date": "2026-12-04", "overall_end_date": "2026-12-04"},
        )
        self.assertEqual(_d(f["起始时间"]), "2026-12-04")
        self.assertEqual(_d(f["起止时间"]), "2026-12-04")

    def test_batch_normal_person_end_kept(self):
        """批单里人员有独立终止日且不等于起始日 → 保留人员级值"""
        f = self._fields(
            {"name": "张三", "id_number": "110101199001011234",
             "start_date": "2026-07-01", "end_date": "2026-08-31"},
            {"batch_policy_number": "X-001", "batch_effective_date": "2026-07-14",
             "overall_end_date": "2027-06-15", "policy_type": "批单"},
        )
        self.assertEqual(_d(f["起止时间"]), "2026-08-31")

    def test_batch_removal_same_day_untouched(self):
        """批单「换出/减少」人员：起=止=生效日 是事实，状态应为失效，不得改止期"""
        f = self._fields(
            {"name": "严四向", "id_number": "422301198210203252",
             "end_date": "2026-07-14", "status": "失效"},
            {"batch_policy_number": "6100601045020260000875-006",
             "batch_effective_date": "2026-07-14",
             "overall_start_date": "2026-06-16", "overall_end_date": "2027-06-15",
             "policy_type": "批单"},
        )
        self.assertEqual(_d(f["起止时间"]), "2026-07-14",
                         "减保人员当天退出，止期不能被拉长到主保单止期")


if __name__ == "__main__":
    unittest.main(verbosity=2)
