import unittest

from web.backend.api.rps_screener import _filter_by_strategy


class RpsScreenerStrategiesTest(unittest.TestCase):
    def setUp(self):
        self.rows = [
            {
                "ts_code": "600001.SH",
                "rps_50": 96.0,
                "rps_120": 97.0,
                "rps_250": 92.0,
                "rps_sum": 189.0,
                "is_daily_watch_v3": True,
                "dw_tags": ["创1年收盘新高"],
                "is_train_track": True,
                "is_blue_diamond": False,
            },
            {
                "ts_code": "000002.SZ",
                "rps_50": 98.8,
                "rps_120": 82.0,
                "rps_250": 75.0,
                "rps_sum": 157.0,
                "is_daily_watch_v3": False,
                "dw_tags": [],
                "is_train_track": False,
                "is_blue_diamond": True,
            },
            {
                "ts_code": "600003.SH",
                "rps_50": 86.0,
                "rps_120": 88.0,
                "rps_250": 87.5,
                "rps_sum": 175.5,
                "is_daily_watch_v3": False,
                "dw_tags": [],
                "is_train_track": False,
                "is_blue_diamond": False,
            },
        ]

    def test_five_strategies_filter_accurately(self):
        self.assertEqual([r["ts_code"] for r in _filter_by_strategy(self.rows, "daily_watch_v3", 90)], ["600001.SH"])
        self.assertEqual([r["ts_code"] for r in _filter_by_strategy(self.rows, "train_track", 90)], ["600001.SH"])
        self.assertEqual([r["ts_code"] for r in _filter_by_strategy(self.rows, "blue_diamond", 90)], ["000002.SZ"])
        self.assertEqual([r["ts_code"] for r in _filter_by_strategy(self.rows, "resonance", 90)], ["600001.SH"])
        self.assertEqual(
            [r["ts_code"] for r in _filter_by_strategy(self.rows, "resonance", 85)],
            ["600001.SH", "600003.SH"],
        )
        self.assertEqual([r["ts_code"] for r in _filter_by_strategy(self.rows, "redline", 90)], ["600001.SH"])
        self.assertEqual(
            [r["ts_code"] for r in _filter_by_strategy(self.rows, "redline", 87)],
            ["600001.SH", "600003.SH"],
        )


if __name__ == "__main__":
    unittest.main()
