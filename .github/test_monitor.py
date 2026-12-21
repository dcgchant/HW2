import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import monitor


class DeploymentSummaryTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.directory = Path(folder.name)
        self.expected = "b" * 40
        # The deployment markers use a different offset than the request clock.
        self.markers = dict(start="2026-11-09T09:00:01.5000000+09:00",
                            end="2026-11-09T09:00:03.5000000+09:00",
                            version=self.expected, outcome="success")
        self.rows = [
            dict(start=f"2026-11-09T00:00:{second:02d}.000Z",
                 end=f"2026-11-09T00:00:{second:02d}.050Z",
                 status=200, elapsed_ms=50, analysis_ok=True, top1="고무나무",
                 version="a" * 40 if second < 3 else self.expected)
            for second in range(35)
        ]

    def report(self, valid=True):
        path = self.directory
        (path / "deployment.json").write_text(json.dumps(self.markers), encoding="utf-8")
        (path / "requests.jsonl").write_text("\n".join(map(json.dumps, self.rows)), encoding="utf-8")
        destination = path / "actions.md"
        with patch.dict("os.environ", GITHUB_STEP_SUMMARY=str(destination)), contextlib.redirect_stdout(io.StringIO()):
            with contextlib.nullcontext() if valid else self.assertRaises(SystemExit):
                monitor.summarize(path)
        summary = (path / "summary.md").read_text(encoding="utf-8")
        self.assertTrue(destination.read_text(encoding="utf-8").endswith(summary))
        return summary

    def test_transition(self):
        report = self.report()
        for fragment in ("aaaaaaaaaa → bbbbbbbbbb", "고무나무", "배포 전 | 2/2",
                         "배포 중 | 2/2", "배포 후 | 31/31", "최대 기록 공백 0.95초"):
            self.assertIn(fragment, report)

    def test_same_version(self):
        for row in self.rows:
            row["version"] = self.expected
        self.assertIn("동일 버전 재배포", self.report())

    def test_unknown_previous_version(self):
        self.rows[1]["version"] = None
        self.assertIn("배포 전 버전 미확인", self.report())

    def test_failure_during_switch(self):
        self.rows[2].update(analysis_ok=False, status=503, top1=None)
        self.assertIn("배포 중 | 1/2 | 00:00:02.000 | 503 | FAIL", self.report(valid=False))

    def test_unexpected_or_missing_post_version(self):
        for version in ("a" * 40, None):
            self.rows[6]["version"] = version
            self.assertIn("배포 후 버전 불일치", self.report(valid=False))

    def test_insufficient_coverage(self):
        self.rows.pop()
        self.assertIn("관측 구간 부족", self.report(valid=False))
        self.rows.clear()
        self.assertIn("0/0", self.report(valid=False))

    def test_failed_deployment(self):
        self.markers["outcome"] = "failed"
        self.assertIn("배포 미완료", self.report(valid=False))
