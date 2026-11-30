# -*- coding: utf-8 -*-
"""保单号推导规则单测（derive_main_from_batch 等）"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.stdout.reconfigure(encoding="utf-8")

from policy_analysis.policy_number_rules import (  # noqa: E402
    derive_main_from_batch,
    classify_by_prefix,
    _pick_more_specific,
)


class TestDeriveMainFromBatch(unittest.TestCase):
    def test_strip_batch_sequence(self):
        self.assertEqual(
            derive_main_from_batch("6100601045020260000875-006"),
            "6100601045020260000875")
        self.assertEqual(
            derive_main_from_batch("662290212192026BZN00000765-001"),
            "662290212192026BZN00000765")
        self.assertEqual(
            derive_main_from_batch("8116013100260152276000-2"),
            "8116013100260152276000")

    def test_no_suffix_returns_empty(self):
        self.assertEqual(derive_main_from_batch("6100601045020260000875"), "")
        self.assertEqual(derive_main_from_batch(""), "")
        self.assertEqual(derive_main_from_batch(None), "")

    def test_too_short_prefix_returns_empty(self):
        """主号前缀太短（<12 位）不应被当作有效主保单号"""
        self.assertEqual(derive_main_from_batch("ABC-001"), "")

    def test_lowercase_normalised(self):
        self.assertEqual(
            derive_main_from_batch("6100601045020260000875-006"),
            "6100601045020260000875")


class TestRelatedRules(unittest.TestCase):
    def test_pick_more_specific_keeps_batch_suffix(self):
        """判定批单号时绝不能截断批改序号"""
        self.assertEqual(
            _pick_more_specific("662290212192026BZN00000765",
                                "662290212192026BZN00000765-004"),
            "662290212192026BZN00000765-004")
        self.assertEqual(
            _pick_more_specific("662290212192026BZN00000765-004",
                                "662290212192026BZN00000765"),
            "662290212192026BZN00000765-004")

    def test_classify_by_prefix(self):
        self.assertEqual(classify_by_prefix("8116013100260152276000"), "主")
        self.assertEqual(classify_by_prefix("7116013100260152276004"), "批")
        self.assertEqual(classify_by_prefix("PS07999261189939146786"), "主")
        self.assertEqual(classify_by_prefix("PE07999226116821802857"), "批")


if __name__ == "__main__":
    unittest.main(verbosity=2)
