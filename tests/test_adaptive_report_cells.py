"""Ensure the canonical report exposes the same training-only cell audit used by selection."""
import datetime as dt
import unittest
from unittest.mock import patch

import engine


class AdaptiveReportCellTests(unittest.TestCase):
    def test_report_includes_directional_horizon_training_guard(self):
        moment = dt.datetime(2026, 12, 11, 12, 0, tzinfo=dt.timezone.utc)
        original = engine.learner.analysis
        with patch.object(engine.learner, "analysis", wraps=original) as analysis:
            report = engine.summarize({}, moment)
        analysis.assert_called_once_with({}, include_cells=True)
        adaptive = report["adaptive_research"]
        self.assertIn("directional_horizon_cells", adaptive)
        self.assertIn("training_only_underperforming_cells", adaptive)
        self.assertIn("training_negative_cells_v1", adaptive)
        self.assertEqual(adaptive["champion"], None)


if __name__ == "__main__":
    unittest.main()
