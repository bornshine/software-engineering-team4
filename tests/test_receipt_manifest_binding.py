# -*- coding: utf-8 -*-
"""波48-50 TG-M03 回归：回执 manifest 绑定冻结摘要 + 铸错回执重签补发。"""
import unittest

from execution_plane.total_adapter import build_v6_context


class ReceiptManifestBindingTest(unittest.TestCase):
    def test_v6_context_binds_frozen_candidate_manifest(self):
        group = {
            "manifest": {"authorization_id": "a1", "revision_seq": 7,
                         "groups": [{"group_id": "TG-M03"}]},
            "candidate": {"manifest_sha256": "7" * 64},
            "delivery": {"manifest_sha256": "7" * 64},
        }
        ctx = build_v6_context({}, group=group, task_ids=["T1"])
        self.assertEqual(ctx["artifact_manifest_sha256"], "7" * 64)

    def test_v6_context_falls_back_to_live_manifest(self):
        group = {"manifest": {"authorization_id": "a1", "revision_seq": 1,
                              "groups": [{"group_id": "TG-M01"}]}}
        ctx = build_v6_context({}, group=group, task_ids=["T1"])
        self.assertRegex(ctx["artifact_manifest_sha256"], r"^[0-9a-f]{64}$")


if __name__ == "__main__":
    unittest.main()
