#!/usr/bin/env python3
"""Tests for Today's Holdings Scale (`simHoldingsMultiplier` [0.0..5.0]) and 1:1 Python-JS parity."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent.parent
SCRIPTS = ROOT / "Scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from privacy.translator import PrivacyTranslator  # noqa: E402
from settings import SETTINGS_SCHEMA, canonicalize_model_settings, default_settings_snapshot  # noqa: E402
from tests.support import env as _env_support, pipeline as _pipe_support, roots as _roots_support  # noqa: E402
from valuation.simulator import (  # noqa: E402
    build_effective_settings,
    materialize_sim_assets,
    run_historical_cohorts,
    run_monte_carlo,
    run_simulation,
    solve_simulation,
)

HARNESS = SCRIPTS / "tests" / "parity_harness.mjs"


def _invoke_js_harness(index_path: Path, cfg: dict, mode: str = "run"):
    with tempfile.TemporaryDirectory() as td:
        in_fp = Path(td) / "in.json"
        out_fp = Path(td) / "out.json"
        in_fp.write_text(json.dumps(cfg), encoding="utf-8")
        proc = subprocess.run(
            ["node", str(HARNESS), str(index_path), str(in_fp), mode, str(out_fp)],
            capture_output=True,
            text=True,
            timeout=180,
        )
        if proc.returncode != 0 or not out_fp.exists():
            raise AssertionError(f"JS harness ({mode}) failed rc={proc.returncode}: {proc.stderr}")
        return json.loads(out_fp.read_text(encoding="utf-8"))


def _make_10m_payload() -> dict:
    return {
        "today_iso": "2026-06-01",
        "reference_annual_burn": 120000,
        "project": {
            "household_name": "Synthetic Scale Household",
            "primary_equity_symbol": "ACME",
            "symbols": ["ACME"],
            "investors": [
                {
                    "id": "alex",
                    "name": "Alex",
                    "birth_date": "1970-06",
                    "milestone_age": 85,
                    "is_rmd_owner": True,
                    "work_plan": {
                        "is_working": True,
                        "default_retirement_age": 60,
                        "covers_full_burn": False,
                        "annual_budget_offset": 60000,
                        "contributions": [
                            {
                                "target_asset_id": "acct_401k",
                                "employee_annual": 24000,
                                "employer_match_annual": 12000,
                                "age_50_catchup": False,
                            }
                        ],
                    },
                }
            ],
            "tax_rates": {
                "state_code": "WA",
                "state_rate": 0.0,
                "ltcg_top": 0.238,
                "ordinary_top": 0.408,
            },
        },
        "ssn_model": {
            "investors": [
                {
                    "id": "alex",
                    "name": "Alex",
                    "birth_year": 1970,
                    "birth_month": 6,
                    "birth_day": 1,
                    "milestone_age": 85,
                    "pia_monthly_2026": 3000.0,
                    "fra_age": 67.0,
                    "default_claim_age": 67,
                    "claim_setting_key": "ssnAlexClaimAge",
                }
            ]
        },
        "retirement_sim_assets": [
            {
                "id": "acct_taxable",
                "forecast_key": "acct_taxable",
                "default_rank": 1,
                "title": "Taxable Index",
                "short_title": "Taxable",
                "bucket": "non_goog",
                "current_value": 6_000_000.0,
                "cost_basis": 3_000_000.0,
                "shares": 30000.0,
                "tax_wrapper": "TAXABLE",
                "tax_model": "LTCG_POOL",
                "tax_rate": 0.238,
                "default_growth_pct": 7.0,
                "ref_growth_pct": 7.0,
                "default_risk_class": "broad_equity",
            },
            {
                "id": "acct_401k",
                "forecast_key": "acct_401k",
                "default_rank": 2,
                "title": "Employer 401(k)",
                "short_title": "401(k)",
                "bucket": "non_goog",
                "current_value": 4_000_000.0,
                "cost_basis": 0.0,
                "tax_wrapper": "401K",
                "tax_model": "ORDINARY_FULL",
                "tax_rate": 0.37,
                "owner_birth_year": 1970,
                "default_growth_pct": 7.0,
                "ref_growth_pct": 7.0,
                "default_risk_class": "broad_equity",
            },
            {
                "id": "future_unvested_acme",
                "forecast_key": "ACME",
                "default_rank": 3,
                "title": "Future Unvested ACME",
                "short_title": "Unvested ACME",
                "bucket": "goog",
                "is_unvested_goog": True,
                "is_goog_priced": True,
                "current_value": 500_000.0,
                "cost_basis": 500_000.0,
                "tax_wrapper": "TAXABLE",
                "tax_model": "UNVESTED_GOOG",
                "tax_rate": 0.238,
                "default_growth_pct": 8.0,
                "ref_growth_pct": 8.0,
                "default_risk_class": "single_stock",
                "tranches": [
                    {
                        "vest_date": "2027-06-01",
                        "shares": 2500.0,
                        "current_value": 500_000.0,
                        "cost_basis": 500_000.0,
                    }
                ],
            },
        ],
    }


class HoldingsScaleSliderTest(unittest.TestCase):
    """Domain, privacy, solver, and 1:1 JS parity tests for `simHoldingsMultiplier` [0.0..5.0]."""

    def test_schema_clamping_and_privacy_mode_c_invariance(self):
        """`simHoldingsMultiplier` defaults to 1.0, clamps to [0.0, 5.0], and stays unscaled in Mode C."""
        self.assertEqual(SETTINGS_SCHEMA["simHoldingsMultiplier"], {"min": 0.0, "max": 5.0, "step": 0.05})
        self.assertEqual(default_settings_snapshot({})["simHoldingsMultiplier"], 1.0)
        self.assertEqual(canonicalize_model_settings({"simHoldingsMultiplier": 0.1})["simHoldingsMultiplier"], 0.1)
        self.assertEqual(canonicalize_model_settings({"simHoldingsMultiplier": -1.5})["simHoldingsMultiplier"], 0.0)
        self.assertEqual(canonicalize_model_settings({"simHoldingsMultiplier": 9.25})["simHoldingsMultiplier"], 5.0)
        self.assertEqual(canonicalize_model_settings({"simHoldingsMultiplier": True})["simHoldingsMultiplier"], 1.0)

        tr = PrivacyTranslator(
            {
                "ai_shield": {"mode": "identity_and_values", "scale_factor": 0.25},
                "entities": [],
            }
        )
        wire = tr.to_alias({"simHoldingsMultiplier": 0.10, "simAnnualBurn": 120000})
        self.assertEqual(wire["simHoldingsMultiplier"], 0.10)
        self.assertEqual(wire["simAnnualBurn"], 30000)

    def test_scales_vested_holdings_while_preserving_flows_and_reoptimize_idempotency(self):
        """Scaling $10M holdings by 0.10 starts at $1M while keeping burn, SSN, 401(k) contributions, and unvested grants intact."""
        payload = _make_10m_payload()

        mat_tenth = materialize_sim_assets(payload["retirement_sim_assets"], {"simHoldingsMultiplier": 0.10}, payload)
        by_id = {a["id"]: a for a in mat_tenth}
        self.assertAlmostEqual(by_id["acct_taxable"]["current_value"], 600_000.0, places=2)
        self.assertAlmostEqual(by_id["acct_taxable"]["cost_basis"], 300_000.0, places=2)
        self.assertAlmostEqual(by_id["acct_taxable"]["shares"], 3000.0, places=4)
        self.assertAlmostEqual(by_id["acct_401k"]["current_value"], 400_000.0, places=2)
        self.assertAlmostEqual(by_id["future_unvested_acme"]["current_value"], 500_000.0, places=2)

        res_ref = run_simulation(payload, {"simHoldingsMultiplier": 1.0})
        res_tenth = run_simulation(payload, {"simHoldingsMultiplier": 0.10})
        res_zero = run_simulation(payload, {"simHoldingsMultiplier": 0.0})
        res_five = run_simulation(payload, {"simHoldingsMultiplier": 5.0})

        self.assertAlmostEqual(res_ref["bars"][0]["totalVal"], 10_000_000.0, places=2)
        self.assertAlmostEqual(res_tenth["bars"][0]["totalVal"], 1_000_000.0, places=2)
        self.assertAlmostEqual(res_zero["bars"][0]["totalVal"], 0.0, places=2)
        self.assertAlmostEqual(res_five["bars"][0]["totalVal"], 50_000_000.0, places=2)

        # Unvested grants, monthly 401(k) contributions, paycheck burn offset, and SSN benefits remain identical!
        self.assertAlmostEqual(res_tenth["bars"][0]["googVal"], 500_000.0, places=2)
        self.assertAlmostEqual(
            res_tenth["bars"][6]["monthlyWorkContrib"],
            res_ref["bars"][6]["monthlyWorkContrib"],
            places=2,
        )
        self.assertAlmostEqual(
            res_tenth["bars"][6]["monthlyPaycheckOffset"],
            res_ref["bars"][6]["monthlyPaycheckOffset"],
            places=2,
        )
        self.assertAlmostEqual(
            res_tenth["work_plan_summary"]["cum_work_contrib_nominal_usd"],
            res_ref["work_plan_summary"]["cum_work_contrib_nominal_usd"],
            places=2,
        )
        # Per-holding growth rates stay 7.0% (vested) and 8.0% (unvested), so dollar-weighted average across $1.0M + $0.5M is 7.33%
        self.assertAlmostEqual(res_ref["weighted_holding_growth_pct"], 7.05, places=2)
        self.assertAlmostEqual(res_tenth["weighted_holding_growth_pct"], 7.33, places=2)

        # Idempotent under `reoptimize_order=True` (never double-scales 0.10 * 0.10)
        res_tenth_opt = run_simulation(payload, {"simHoldingsMultiplier": 0.10}, reoptimize_order=True)
        self.assertAlmostEqual(res_tenth_opt["bars"][0]["totalVal"], 1_000_000.0, places=2)

        # Goal-seek solver supports `solve_for="simHoldingsMultiplier"`
        target_ms = res_tenth["milestones"]["investor_1_milestone"]["real_today_usd"]
        solved = solve_simulation(
            payload,
            solve_for="simHoldingsMultiplier",
            target_metric="alex_85_real",
            target_value=target_ms,
        )
        self.assertAlmostEqual(solved["solved_value_exact"], 0.10, delta=0.01)
        self.assertAlmostEqual(solved["solved_slider_step"], 0.10, delta=0.05)

    def test_python_js_parity_for_holdings_scale_across_all_lenses(self):
        """Python and JS engines produce identical milestone, Year-40, MC, and Cohort metrics across `simHoldingsMultiplier`."""
        with tempfile.TemporaryDirectory() as td:
            troot = Path(td)
            _roots_support.assemble_root(troot, ["p2_equity_comp_rsu"])
            with _env_support.pointed_at(troot):
                _pipe_support.clear_payload_cache()
                payload = _pipe_support.build_payload("p2_equity_comp_rsu")
                html = _pipe_support.rendered_html("p2_equity_comp_rsu")
                _pipe_support.clear_payload_cache()

            index_path = troot / "index.html"
            index_path.write_text(html, encoding="utf-8")

            for mult in (0.0, 0.10, 0.50, 2.50, 5.0):
                eff_det = build_effective_settings(
                    payload,
                    {},
                    overrides={"simHoldingsMultiplier": mult, "simActiveModel": "single_path"},
                )
                py_det = run_simulation(payload, eff_det)
                js_det = _invoke_js_harness(index_path, eff_det, mode="run")
                inv1_ms = py_det["milestones"]["investor_1_milestone"]
                self.assertAlmostEqual(inv1_ms["nominal_usd"], js_det["ms_nominal"], delta=2.0)
                self.assertAlmostEqual(inv1_ms["real_today_usd"], js_det["ms_real"], delta=2.0)
                self.assertAlmostEqual(py_det["milestones"]["year_40"]["nominal_usd"], js_det["y40_nominal"], delta=2.0)

            eff_mc = build_effective_settings(
                payload,
                {},
                overrides={"simHoldingsMultiplier": 0.25, "simActiveModel": "range", "mcSimulations": 60},
            )
            mc_in = {**eff_mc, "__mc": {"simulations": 60}, "__seed": 1}
            py_mc = run_monte_carlo(payload, eff_mc, {"simulations": 60}, n_paths=60, seed=1)
            js_mc = _invoke_js_harness(index_path, mc_in, mode="montecarlo")
            self.assertAlmostEqual(py_mc["ms_real"]["p50"], js_mc["ms_real"]["p50"], delta=2.0)

            eff_coh = build_effective_settings(
                payload,
                {},
                overrides={"simHoldingsMultiplier": 0.25, "simActiveModel": "historical"},
            )
            py_coh = run_historical_cohorts(payload, eff_coh)
            js_coh = _invoke_js_harness(index_path, eff_coh, mode="cohorts")
            if py_coh.get("available"):
                self.assertAlmostEqual(py_coh["ms_real"]["p50"], js_coh["ms_real"]["p50"], delta=2.0)


if __name__ == "__main__":
    unittest.main()
