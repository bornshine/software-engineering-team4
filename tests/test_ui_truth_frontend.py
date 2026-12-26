"""P1-9 UI Truth 前端回归测试。

覆盖：
- `studio_frontend/app.js`：三层有效模式展示（live / mock / mixed / 未知）、
  `RELEASED` 显示为“已发布”并在验收非真实时给出警示、QA-FINAL 摘要（verification_mode /
  build_smoke / L2 reviewer / 核查文件数 / blocking_reasons）展示，接口缺省时降级为“未知”。
- `frontend/execution.js`：delivery.verification 正确区分 PASS / FAIL / NOT_RUN，
  不再把 FAIL 渲染成“未运行”，并展示 NOT_RUN 原因与 verification_mode / mock 提示。

静态断言保证源码行为，`tests/ui_truth_frontend.test.mjs` 通过 Node 实际执行渲染函数断言输出 HTML。
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
STUDIO_APP = REPO_ROOT / "studio_frontend" / "app.js"
EXECUTION_JS = REPO_ROOT / "frontend" / "execution.js"
NODE_TEST = REPO_ROOT / "tests" / "ui_truth_frontend.test.mjs"
QA_FINAL_SAMPLE = (
    REPO_ROOT / ".orchestrator" / "proj-cc59fe" / "evidence" / "QA_FINAL_REPORT" / "qa_final_v1.0.0.json"
)


class TestUiTruthStaticSources(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.studio = STUDIO_APP.read_text(encoding="utf-8")
        cls.execution = EXECUTION_JS.read_text(encoding="utf-8")

    def test_released_label_is_published_not_completed(self) -> None:
        self.assertIn('RELEASED: "已发布"', self.studio, "RELEASED 必须显示为“已发布”")
        self.assertNotIn('RELEASED: "已完成"', self.studio, "RELEASED 不得再显示为“已完成”")

    def test_studio_exposes_effective_layer_modes(self) -> None:
        for needle in (
            "resolveEffectiveModes",
            's[`${name}_mock`]',
            '`${name}_mode`',
            "deliberation",
            "orchestrator",
            "execution",
            "studio-mode-pill",
            "studio-mode-layer",
            "studio-mode-overall",
        ):
            self.assertIn(needle, self.studio, f"studio app.js 缺少有效模式展示要素：{needle}")
        self.assertIn("mixed", self.studio)
        # 三层都未知时不得伪造成 live
        self.assertIn('overall = "unknown"', self.studio)

    def test_studio_renders_qa_final_truth(self) -> None:
        for needle in (
            "verification_mode",
            "build_smoke",
            "l2_reviewed_files_count",
            "blocking_reasons",
            "reviewer_model",
            "shouldShowVerificationBanner",
            "formatBlockingReasonZh",
            "未经真实验收",
            "真实验收通过",
            "缺少终检报告",
            "/evidence",
        ):
            self.assertIn(needle, self.studio, f"studio app.js 缺少 QA-FINAL 真实性要素：{needle}")
        # 回归保护：顶栏横幅不再直接裸露英文 snake_case 标签或刷屏“未知”胶囊
        self.assertNotIn("verification_mode：", self.studio)
        self.assertNotIn("build_smoke：", self.studio)
        self.assertNotIn("blocking_reasons：", self.studio)
        self.assertNotIn("未获取到 QA-FINAL 验收摘要", self.studio)

    def test_execution_distinguishes_pass_fail_not_run(self) -> None:
        self.assertIn("normalizeVerificationResult", self.execution)
        self.assertIn('label = "✓ 通过"', self.execution)
        self.assertIn('label = "✕ 未通过"', self.execution)
        self.assertIn('label = "○ 未运行"', self.execution)
        self.assertIn("verificationModeHint", self.execution)
        self.assertIn("mock_mode_skipped_real_build_smoke", self.execution)
        # 回归保护：旧的“非 PASS 一律未运行”写法不得再出现
        self.assertNotIn('check.result === "PASS" ? "✓ 通过" : "未运行"', self.execution)
        self.assertNotRegex(
            self.execution,
            r'verification\.map\(\(check\) =>\s*`<li[^`]*\$\{check\.result === "PASS" \? "✓ 通过" : "未运行"\}',
        )

    def test_execution_verification_block_uses_new_renderer(self) -> None:
        self.assertIn("renderVerificationChecks(delivery.verification, delivery)", self.execution)


class TestUiTruthNodeRendering(unittest.TestCase):
    def test_node_frontend_assertions(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node executable not available")
        result = subprocess.run(
            [node, str(NODE_TEST)],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=120,
        )
        self.assertEqual(
            result.returncode,
            0,
            f"node ui truth test failed:\nSTDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}",
        )
        self.assertIn("ui_truth_frontend_ok", result.stdout)


@unittest.skipUnless(QA_FINAL_SAMPLE.is_file(), "QA-FINAL sample report not present")
class TestUiTruthAgainstRealReport(unittest.TestCase):
    """用现场 proj-cc59fe 的真实 QA-FINAL 报告校验“非真实验收”判定依据存在。"""

    def test_real_report_carries_truth_fields(self) -> None:
        report = json.loads(QA_FINAL_SAMPLE.read_text(encoding="utf-8"))
        # 现场报告是旧版 schema：没有 blocking_reasons / release_eligible / l2_reviewed_files_count，
        # 前端必须靠 verification_mode + build_smoke + mock reviewer 也能判定“非真实验收”，
        # 其余字段缺省时显示“未知”。这里同时锁定这两类事实。
        self.assertEqual(report.get("verification_mode"), "mock")
        self.assertEqual((report.get("build_smoke") or {}).get("result"), "NOT_RUN")
        self.assertIn("mock", str((report.get("l2_report") or {}).get("reviewer_model", "")))
        self.assertTrue(report.get("passed") is True, "旧报告 passed=true 但 verification_mode=mock，前端必须仍判非真实")
        # 前端读取的字段名必须与后端实际输出一致
        studio = STUDIO_APP.read_text(encoding="utf-8")
        for field in ("verification_mode", "build_smoke", "l2_report", "reviewer_model", "blocking_reasons"):
            self.assertIn(field, studio, f"前端未消费后端真实字段：{field}")
        self.assertTrue(re.search(r"l2_reviewed_files_count|reviewed_files_count", studio))
        # 旧 schema 缺 blocking_reasons 时，前端不得因此崩溃/伪造成“真实验收”
        self.assertIn("Array.isArray(blockingRaw) ? blockingRaw.map", studio)


if __name__ == "__main__":
    unittest.main()
