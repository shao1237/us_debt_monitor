#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
Unit & CLI Integration Tests for US Debt & Corporate CDS Risk Monitor
"""

import importlib.util
import json
import math
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import corporate_credit as cc

_UDM_SPEC = importlib.util.spec_from_file_location(
    "us_debt_monitor_main", os.path.join(_HERE, "us_debt_monitor.py")
)
udm = importlib.util.module_from_spec(_UDM_SPEC)
_UDM_SPEC.loader.exec_module(udm)


class TestCorporateCreditModel(unittest.TestCase):
    def test_merton_distressed_coreweave(self):
        corp_data = {
            "ticker": "CRWV",
            "name": "CoreWeave",
            "market_cap": 25e9,
            "total_debt": 46.9e9,
            "total_cash": 2.8e9,
            "ebitda": 3.5e9,
            "free_cash_flow": -4.2e9,
            "vol_annualized": 0.92,
            "drawdown_60d_pct": -42.0,
            "debt_to_mcap": 46.9 / 25.0,
            "net_debt": 44.1e9,
        }
        macro_ctx = {"yield_10y": 4.2, "ig_oas_bps": 95.0, "hy_oas_bps": 330.0}
        res = cc.calculate_corporate_credit_risk(corp_data, news_score=90.0, macro_ctx=macro_ctx)

        self.assertFalse(res["model_degraded"])
        self.assertGreaterEqual(res["cds_5y_est_bps"], 1000.0)
        self.assertGreaterEqual(res["pd_5y_pct"], 55.0)
        self.assertEqual(res["risk_tier"], "distressed")

    def test_merton_elevated_oracle(self):
        corp_data = {
            "ticker": "ORCL",
            "name": "甲骨文 Oracle",
            "market_cap": 350e9,
            "total_debt": 110e9,
            "total_cash": 12e9,
            "ebitda": 25e9,
            "free_cash_flow": 1.0e9,
            "vol_annualized": 0.48,
            "drawdown_60d_pct": -22.0,
            "debt_to_mcap": 110.0 / 350.0,
            "net_debt": 98e9,
        }
        macro_ctx = {"yield_10y": 4.2, "ig_oas_bps": 95.0, "hy_oas_bps": 330.0}
        res = cc.calculate_corporate_credit_risk(corp_data, news_score=65.0, macro_ctx=macro_ctx)

        self.assertFalse(res["model_degraded"])
        self.assertGreaterEqual(res["cds_5y_est_bps"], 150.0)
        self.assertLessEqual(res["cds_5y_est_bps"], 500.0)
        self.assertEqual(res["risk_tier"], "high")

    def test_merton_cash_rich_alphabet(self):
        corp_data = {
            "ticker": "GOOGL",
            "name": "Alphabet Google",
            "market_cap": 2000e9,
            "total_debt": 30e9,
            "total_cash": 95e9,
            "ebitda": 125e9,
            "free_cash_flow": 65e9,
            "vol_annualized": 0.28,
            "drawdown_60d_pct": -5.0,
            "debt_to_mcap": 30.0 / 2000.0,
            "net_debt": -65e9,
        }
        macro_ctx = {"yield_10y": 4.2, "ig_oas_bps": 95.0, "hy_oas_bps": 330.0}
        res = cc.calculate_corporate_credit_risk(corp_data, news_score=0.0, macro_ctx=macro_ctx)

        self.assertFalse(res["model_degraded"])
        self.assertLess(res["cds_5y_est_bps"], 80.0)
        self.assertEqual(res["risk_tier"], "low")

    def test_missing_fields_zero_debt_and_nan(self):
        macro_ctx = {"yield_10y": 4.2, "ig_oas_bps": 95.0, "hy_oas_bps": 330.0}

        # Case A: 0.0 debt must NOT be treated as None/falsy
        zero_debt_data = {
            "market_cap": 100e9,
            "total_debt": 0.0,
            "vol_annualized": 0.30,
        }
        res_zero = cc.calculate_corporate_credit_risk(zero_debt_data, news_score=0.0, macro_ctx=macro_ctx)
        self.assertFalse(res_zero["model_degraded"])
        self.assertEqual(res_zero["components"]["merton_cds_bps"], 0.0)
        self.assertTrue(math.isfinite(res_zero["cds_5y_est_bps"]))

        # Case B: Missing total_debt triggers degraded mode gracefully
        missing_debt_data = {
            "market_cap": 100e9,
            "total_debt": None,
            "vol_annualized": 0.35,
        }
        res_missing = cc.calculate_corporate_credit_risk(missing_debt_data, news_score=10.0, macro_ctx=macro_ctx)
        self.assertTrue(res_missing["model_degraded"])
        self.assertIsNone(res_missing["merton_dd_5y"])
        self.assertTrue(math.isfinite(res_missing["cds_5y_est_bps"]))

        # Case C: NaN inputs are sanitized cleanly
        nan_data = {
            "market_cap": float("nan"),
            "total_debt": float("nan"),
            "vol_annualized": float("nan"),
            "drawdown_60d_pct": float("nan"),
        }
        res_nan = cc.calculate_corporate_credit_risk(nan_data, news_score=float("nan"), macro_ctx=macro_ctx)
        self.assertTrue(res_nan["model_degraded"])
        self.assertTrue(math.isfinite(res_nan["cds_5y_est_bps"]))
        self.assertTrue(math.isfinite(res_nan["pd_5y_pct"]))


class TestNewsAndFredParsing(unittest.TestCase):
    def test_extract_reported_cds_bps(self):
        self.assertEqual(
            cc.extract_reported_cds_bps("CoreWeave 5-year CDS surges 2.09 percentage points to 15.34%"),
            1534.0,
        )
        self.assertEqual(
            cc.extract_reported_cds_bps("Oracle 5-year CDS hits record 356 bps amid capex wave"),
            356.0,
        )
        self.assertEqual(
            cc.extract_reported_cds_bps("Nvidia 5Y credit default swaps climbed to 145 basis points"),
            145.0,
        )
        self.assertIsNone(
            cc.extract_reported_cds_bps("CoreWeave shares closed at $40.50 in 2026")
        )

    def test_corporate_news_false_positive_filtering(self):
        fake_entries = [
            {
                "title": "How to change default browser in Google Chrome",
                "summary": "<a href='https://example.com'>Make Chrome your default settings today</a>",
                "published": "Thu, 26 Nov 2026 10:00:00 GMT",
            }
        ]
        comp_googl = {"ticker": "GOOGL", "query_terms": ["Alphabet", "Google"], "aliases": ["alphabet", "google", "googl"]}
        res_fp = cc.analyze_corporate_news(comp_googl, lambda _url: fake_entries)
        self.assertEqual(res_fp["news_score"], 0.0)
        self.assertEqual(res_fp["alerts"], [])

        real_entries = [
            {
                "title": "S&P puts Nvidia AA credit rating on negative watch as CDS hits 145 bps",
                "summary": "Nvidia 5-year credit default swap widened amid customer financing risks.",
                "published": "Thu, 26 Nov 2026 11:00:00 GMT",
            }
        ]
        comp_nvda = {"ticker": "NVDA", "query_terms": ["Nvidia", "NVDA"], "aliases": ["nvidia", "nvda"]}
        res_real = cc.analyze_corporate_news(comp_nvda, lambda _url: real_entries)
        self.assertGreater(res_real["news_score"], 0.0)
        self.assertEqual(res_real["news_reported_cds_bps"], 145.0)
        self.assertEqual(len(res_real["alerts"]), 1)

    def test_parse_fred_csv(self):
        sample_csv = (
            "observation_date,BAMLC0A0CM\n"
            "2026-11-23,0.94\n"
            "2026-11-24,0.98\n"
            "2026-11-25,.\n"
        )
        bps, obs_date = cc.parse_fred_csv(sample_csv)
        self.assertEqual(bps, 98.0)
        self.assertEqual(obs_date, "2026-11-24")

    def test_us_sovereign_regex_us_dot(self):
        mock_entries = [
            {
                "title": "U.S. credit rating downgraded by Fitch on fiscal deficit",
                "summary": "Sovereign outlook revised.",
                "published": "Thu, 26 Nov 2026 09:00:00 GMT",
            }
        ]
        with mock.patch.object(udm, "parse_rss_feed", return_value=mock_entries):
            score, alerts, healthy = udm.analyze_news_sentiment()
        self.assertTrue(healthy)
        self.assertGreater(score, 0.0)
        self.assertEqual(len(alerts), 1)
        self.assertIn("credit rating", alerts[0]["kws"])
        self.assertIn("downgrade", alerts[0]["kws"])

    def test_display_width_cjk_alignment(self):
        s_zh = "甲骨文 Oracle"
        s_ansi = f"{cc.COLOR_RED}1506.0 bps{cc.COLOR_RESET}"
        self.assertEqual(cc.display_width(s_ansi), 10)
        self.assertEqual(cc.display_width(cc.pad_display(s_zh, 16)), 16)


class TestCLISubprocess(unittest.TestCase):
    def test_cli_simulate_once_and_json_log(self):
        script_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "us_debt_monitor.py")
        with tempfile.TemporaryDirectory() as tmpdir:
            log_path = os.path.join(tmpdir, "sim_log.json")
            proc = subprocess.run(
                [
                    sys.executable,
                    script_path,
                    "--simulate",
                    "--simulate-risk",
                    "critical",
                    "--once",
                    "--no-clear",
                    "--log",
                    log_path,
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            for ticker in ("CRWV", "ORCL", "NVDA", "GOOGL", "SPCX"):
                self.assertIn(ticker, proc.stdout)
            self.assertIn("FRED 投資級公司債利差", proc.stdout)
            self.assertIn("FRED 高收益債利差", proc.stdout)

            with open(log_path, "r", encoding="utf-8") as f:
                records = json.load(f)
            self.assertEqual(len(records), 1)
            rec = records[0]
            self.assertIn("fred_credit_spreads", rec)
            self.assertEqual(len(rec["corporate_credit"]), 5)
            for item in rec["corporate_credit"]:
                self.assertTrue(math.isfinite(item["cds_5y_est_bps"]))
                self.assertTrue(math.isfinite(item["pd_5y_pct"]))

            # Test --no-corporate
            log_no_corp = os.path.join(tmpdir, "sim_no_corp.json")
            proc2 = subprocess.run(
                [
                    sys.executable,
                    script_path,
                    "--simulate",
                    "--simulate-risk",
                    "low",
                    "--once",
                    "--no-clear",
                    "--no-corporate",
                    "--log",
                    log_no_corp,
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=30,
            )
            self.assertEqual(proc2.returncode, 0, msg=proc2.stderr)
            self.assertNotIn("重點企業債務與 5年期 CDS", proc2.stdout)

            # Test --interval 0 rejection
            proc_bad = subprocess.run(
                [sys.executable, script_path, "--interval", "0"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=15,
            )
            self.assertNotEqual(proc_bad.returncode, 0)


if __name__ == "__main__":
    unittest.main()
