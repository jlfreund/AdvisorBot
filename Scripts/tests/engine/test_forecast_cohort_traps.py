#!/usr/bin/env python3
"""Regression and Python-JS parity tests for forecast half-life, multiplier equilibrium floor, cohort real-return demeaning, and cashflow attribution."""

from __future__ import annotations

import copy
import json
import math
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent.parent
SCRIPTS = ROOT / "Scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from settings import FLAT_HALF_LIFE_YEARS, default_settings_snapshot  # noqa: E402
from tests.support import env as _env_support, pipeline as _pipe_support, roots as _roots_support  # noqa: E402
from valuation.simulator import (  # noqa: E402
    _build_cohort_asset_monthly_rates,
    _build_year_rate_adjuster,
    _compute_cohort_year_weights,
    _effective_multiplied_curve_rate,
    build_effective_settings,
    compute_asset_monthly_rates,
    run_historical_cohorts,
    run_monte_carlo,
    run_simulation,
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


def _make_tier1_equity_payload() -> dict:
    return {
        "today_iso": "2026-01-01",
        "reference_annual_burn": 0,
        "project": {
            "household_name": "Synthetic Forecast Household",
            "primary_equity_symbol": "ACME",
            "symbols": ["ACME"],
            "investors": [
                {
                    "id": "alex",
                    "name": "Alex",
                    "birth_date": "1975-01",
                    "milestone_age": 85,
                    "is_rmd_owner": True,
                }
            ],
            "tax_rates": {
                "state_code": "WA",
                "state_rate": 0.0,
                "ltcg_top": 0.238,
                "ordinary_top": 0.408,
            },
        },
        "ssn_model": {"investors": []},
        "retirement_sim_assets": [
            {
                "id": "eq_hot",
                "forecast_key": "ACME",
                "symbol": "ACME",
                "default_rank": 1,
                "title": "ACME Equity",
                "short_title": "ACME",
                "bucket": "goog",
                "is_goog": True,
                "current_value": 1000.0,
                "cost_basis": 1000.0,
                "shares": 10.0,
                "tax_wrapper": "TAXABLE",
                "tax_model": "LTCG_POOL",
                "tax_rate": 0.238,
                "default_growth_pct": 20.0,
                "ref_growth_pct": 20.0,
                "default_risk_class": "single_stock",
                "growth_evidence": [
                    {"tier": 1, "projected_return_pct": 20.0, "source_detail": "10Y trailing CAGR"},
                    {"tier": 2, "projected_return_pct": 12.0, "source_detail": "Peer index"},
                    {"tier": 3, "projected_return_pct": 8.5, "source_detail": "Long-run equity equilibrium"},
                ],
            }
        ],
    }


class ForecastAndCohortTrapTests(unittest.TestCase):
    def test_conservative_manual_overrides_default_to_flat_while_optimistic_and_ingested_decay(self):
        """Conservative explicit overrides (<= equilibrium) hold flat unless half-life is explicitly <31."""
        payload = _make_tier1_equity_payload()

        # 1. Explicit 0.0% override without holdingHalfLives -> stays flat at $1,000 across all 40 years
        res_zero = run_simulation(
            payload,
            {
                "simAnnualBurn": 0,
                "simInflationPct": 0.0,
                "simIncludeSSN": False,
                "holdingForecasts": {"ACME": {"growth_pct": 0.0, "risk_class": "single_stock"}},
            },
        )
        self.assertAlmostEqual(res_zero["bars"][-1]["totalVal"], 1000.0, places=2)

        # 2. Explicit 5.0% override (below 8.5% Tier-3 equilibrium) -> compounds at flat 5.0%/yr (1000 * 1.05^40)
        res_five = run_simulation(
            payload,
            {
                "simAnnualBurn": 0,
                "simInflationPct": 0.0,
                "simIncludeSSN": False,
                "holdingForecasts": {"ACME": {"growth_pct": 5.0, "risk_class": "single_stock"}},
            },
        )
        self.assertAlmostEqual(res_five["bars"][-1]["totalVal"], 1000.0 * (1.05 ** 40), delta=2.0)

        # 3. Explicit 5.0% override WITH explicit holdingHalfLives={"ACME": 5} -> user opted into upward reversion (> 1.05^40)
        res_five_revert = run_simulation(
            payload,
            {
                "simAnnualBurn": 0,
                "simInflationPct": 0.0,
                "simIncludeSSN": False,
                "holdingForecasts": {"ACME": {"growth_pct": 5.0, "risk_class": "single_stock"}},
                "holdingHalfLives": {"ACME": 5},
            },
        )
        self.assertGreater(res_five_revert["bars"][-1]["totalVal"], res_five["bars"][-1]["totalVal"] * 1.5)

        # 4. Explicit 16.0% override (above 8.5% equilibrium) -> still decays down toward 8.5% (< 1.16^40)
        res_sixteen = run_simulation(
            payload,
            {
                "simAnnualBurn": 0,
                "simInflationPct": 0.0,
                "simIncludeSSN": False,
                "holdingForecasts": {"ACME": {"growth_pct": 16.0, "risk_class": "single_stock"}},
            },
        )
        self.assertLess(res_sixteen["bars"][-1]["totalVal"], 1000.0 * (1.16 ** 40) * 0.25)
        self.assertEqual(FLAT_HALF_LIFE_YEARS, 31)

    def test_optimism_multiplier_avoids_double_haircut_on_decayed_equilibrium(self):
        """0 < simOptimismMultiplier < 1 scales Year-1 down without double-cutting already-decayed Year-40 equilibrium."""
        # At mult=0.50 on base=20.0%, eq_floor=8.5%: Year 0 starts at 10.0% and Year 39 approaches 8.5% (NOT 4.25%!)
        self.assertAlmostEqual(_effective_multiplied_curve_rate(20.0, 20.0, 8.5, 0.50), 10.0, places=6)
        self.assertAlmostEqual(_effective_multiplied_curve_rate(8.5, 20.0, 8.5, 0.50), 8.5, places=6)
        # At mult=0.25 on base=20.0%, eq_floor=8.5%: eff_start=5.0% <= 8.5%, so holds flat at 5.0% (never double-cut to 2.125%)
        self.assertAlmostEqual(_effective_multiplied_curve_rate(20.0, 20.0, 8.5, 0.25), 5.0, places=6)
        self.assertAlmostEqual(_effective_multiplied_curve_rate(8.5, 20.0, 8.5, 0.25), 5.0, places=6)
        # At mult=1.00 and mult=0.00: exact identity and zero
        self.assertAlmostEqual(_effective_multiplied_curve_rate(11.2, 20.0, 8.5, 1.00), 11.2, places=6)
        self.assertAlmostEqual(_effective_multiplied_curve_rate(11.2, 20.0, 8.5, 0.00), 0.0, places=6)

        payload = _make_tier1_equity_payload()
        assets = payload["retirement_sim_assets"]
        eff_half = build_effective_settings(payload, {"simOptimismMultiplier": 0.50})
        base_rates = compute_asset_monthly_rates(assets, eff_half, "ACME")
        adj = _build_year_rate_adjuster(assets, eff_half, "ACME")
        yr1_ann = ((1.0 + base_rates["eq_hot"]) ** 12 - 1.0) * 100.0
        yr39_ann = ((1.0 + adj(base_rates, 39)["eq_hot"]) ** 12 - 1.0) * 100.0
        self.assertAlmostEqual(yr1_ann, 10.0, places=4)
        self.assertGreater(yr39_ann, 8.45)
        self.assertLess(yr39_ann, 8.65)

    def test_historical_anchor_window_matched_overlap_weighted_real_return_demeaning(self):
        """Historical Anchor demeans real log returns using active cohort-overlap weights and excludes pre-window years."""
        years_rows = []
        for y in range(1929, 2026):
            if y < 1947:
                sp_ret = -35.0
                cpi = -4.0
            else:
                # Deterministic cycle across 1947..2025 with high-inflation 1973-1981 regime
                cpi = 11.0 if 1973 <= y <= 1981 else 2.5
                real_shock = 12.0 if (y % 2 == 0) else -8.0
                sp_ret = ((1.0 + cpi / 100.0) * (1.0 + real_shock / 100.0) - 1.0) * 100.0
            years_rows.append({
                "year": y,
                "sp_ret_pct": sp_ret,
                "sp_total_ret_pct": sp_ret,
                "ust_10y_ret_pct": cpi + 1.5,
                "tbill_3m_pct": max(0.1, cpi + 0.5),
                "gold_ret_pct": cpi + 1.0,
                "inflation_pct": cpi,
            })

        all_years = [r["year"] for r in years_rows]
        w_post47 = _compute_cohort_year_weights(all_years, start_year_from=1947, start_year_to=2025, horizon_months=480)
        for y in range(1929, 1947):
            self.assertEqual(w_post47[y], 0.0)
        self.assertAlmostEqual(sum(w_post47.values()), 1.0, places=9)
        # Middle decade (1980) participates in far more 40-yr cohorts than 1947
        self.assertGreater(w_post47[1980], w_post47[1947] * 10)

        payload = _make_tier1_equity_payload()
        payload["retirement_sim_assets"][0]["default_risk_class"] = "broad_equity"
        payload["retirement_sim_assets"][0]["bucket"] = "non_goog"
        payload["retirement_sim_assets"][0]["is_goog"] = False
        payload["cohorts"] = {"years": years_rows}

        eff = {
            "simAnnualBurn": 0,
            "simInflationPct": 0.0,
            "simIncludeSSN": False,
            "cohortStartFrom": 1947,
            "cohortCenterMode": "anchor",
            "cohortInflationMode": "real_cpi",
            "holdingForecasts": {"ACME": {"growth_pct": 0.0, "risk_class": "broad_equity"}},
        }
        coh_a = run_historical_cohorts(payload, eff)

        # Mutate 1929..1946 wildly (+90%/yr) and verify post-1947 anchored results are 100% invariant
        payload_b = copy.deepcopy(payload)
        for r in payload_b["cohorts"]["years"]:
            if r["year"] < 1947:
                r["sp_ret_pct"] = 90.0
                r["sp_total_ret_pct"] = 90.0
                r["inflation_pct"] = 20.0
        coh_b = run_historical_cohorts(payload_b, eff)
        self.assertEqual(coh_a["band"][-1]["real"]["p50"], coh_b["band"][-1]["real"]["p50"])

        # Verify overlap-weighted real log return across 1947..2025 is centered at 0.0000% (no +1.3%/yr drift)
        ydata = {r["year"]: r for r in years_rows}
        eff_built = build_effective_settings(payload, eff)
        by_yr = _build_cohort_asset_monthly_rates(
            payload["retirement_sim_assets"],
            eff_built,
            "ACME",
            all_years,
            ydata,
            "anchor",
            start_year_from=1947,
            start_year_to=2025,
            horizon_months=480,
            inflation_mode="real_cpi",
        )
        weighted_real_log = 0.0
        for y in all_years:
            ann_nom = (1.0 + by_yr[y]["eq_hot"]) ** 12
            ann_cpi = 1.0 + ydata[y]["inflation_pct"] / 100.0
            weighted_real_log += w_post47[y] * math.log(ann_nom / ann_cpi)
        self.assertAlmostEqual(weighted_real_log, 0.0, places=9)

    def test_cashflow_vs_growth_attribution_identity(self):
        """Cumulative vested RSU + work 401k + deposits - outflows + vested growth equals totalVal at every month."""
        payload = _make_tier1_equity_payload()
        payload["project"]["investors"][0]["work_plan"] = {
            "is_working": True,
            "default_retirement_age": 56,
            "covers_full_burn": False,
            "annual_budget_offset": 24000,
            "contributions": [
                {
                    "target_asset_id": "eq_hot",
                    "employee_annual": 18000,
                    "employer_match_annual": 6000,
                    "age_50_catchup": False,
                }
            ],
        }
        payload["retirement_sim_assets"].append({
            "id": "future_unvested_goog",
            "forecast_key": "ACME",
            "symbol": "ACME",
            "default_rank": 2,
            "title": "Unvested RSUs",
            "short_title": "Unvested",
            "bucket": "goog",
            "is_goog": True,
            "is_unvested_goog": True,
            "current_value": 0.0,
            "cost_basis": 0.0,
            "tax_wrapper": "TAXABLE",
            "tax_model": "LTCG_TRANCHES",
            "tax_rate": 0.238,
            "default_growth_pct": 20.0,
            "ref_growth_pct": 20.0,
            "default_risk_class": "single_stock",
            "tranches": [
                {"vest_date": "2026-06-15", "shares": 100.0, "current_value": 50000.0},
                {"vest_date": "2027-06-15", "shares": 100.0, "current_value": 50000.0},
            ],
        })

        # At 0% growth, cumVestedGrowthNom is literally $0, while totalVal rises from vesting + 401k inflows!
        res0 = run_simulation(
            payload,
            {
                "simAnnualBurn": 36000,
                "simInflationPct": 3.0,
                "simIncludeUnvested": True,
                "simIncludeSSN": False,
                "holdingForecasts": {"ACME": {"growth_pct": 0.0, "risk_class": "single_stock"}},
            },
        )
        start_val = res0["bars"][0]["totalVal"]
        self.assertGreater(res0["bars"][24]["cumVestedInflow"], 99000.0)
        self.assertGreater(res0["bars"][24]["cumWorkContrib"], 40000.0)
        for b in res0["bars"][1:]:
            self.assertAlmostEqual(b["cumVestedGrowthNom"], 0.0, places=4)
            recon = start_val + b["cumInflowsNom"] - b["cumOutflowsNom"] + b["cumVestedGrowthNom"]
            self.assertAlmostEqual(recon, b["totalVal"], places=2)

    def test_python_js_parity_for_all_fixes(self):
        """Python and Browser JS match 1:1 across conservative overrides, 0.55x multiplier floor, and post-1947 cohorts."""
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
            base = default_settings_snapshot(payload)

            # Test A: 0.55x multiplier on ingested growth across Single-Path, MC, and post-1947 Historical Anchor
            eff_mult = build_effective_settings(
                payload,
                base,
                overrides={
                    "simOptimismMultiplier": 0.55,
                    "simAnnualBurn": 75000,
                    "cohortStartFrom": 1947,
                    "cohortCenterMode": "anchor",
                    "cohortInflationMode": "real_cpi",
                },
            )
            py_sp = run_simulation(payload, eff_mult)
            js_sp = _invoke_js_harness(index_path, eff_mult, "run")
            self.assertAlmostEqual(py_sp["milestones"]["year_40"]["nominal_usd"], js_sp["y40_nominal"], delta=2.0)

            mc_cfg = {"simulations": 50, "returnModel": "normal"}
            py_mc = run_monte_carlo(payload, eff_mult, mc=mc_cfg, n_paths=50, seed=17)
            js_mc = _invoke_js_harness(index_path, {**eff_mult, "__mc": mc_cfg, "__seed": 17}, "montecarlo")
            self.assertAlmostEqual(py_mc["ms_real"]["p50"], js_mc["ms_real"]["p50"], delta=2.0)

            py_coh = run_historical_cohorts(
                payload,
                eff_mult,
                opts={"center_mode": "anchor", "inflation_mode": "real_cpi", "start_year_from": 1947},
            )
            js_coh = _invoke_js_harness(
                index_path,
                {**eff_mult, "__opts": {"centerMode": "anchor", "inflationMode": "real_cpi", "startYearFrom": 1947}},
                "cohorts",
            )
            self.assertAlmostEqual(py_coh["ms_real"]["p50"], js_coh["ms_real"]["p50"], delta=2.0)
            self.assertAlmostEqual(py_coh["band"][-1]["real"]["p50"], js_coh["band"][-1]["real"]["p50"], delta=2.0)

            # Test B: Flat 0% variable overrides across Python and JS Historical Cohorts
            zero_hf = {
                (a.get("forecast_key") or a["id"]): {"growth_pct": 0.0, "risk_class": a.get("default_risk_class") or "broad_equity"}
                for a in (payload.get("retirement_sim_assets") or [])
                if a.get("rate_model") != "fixed"
            }
            eff_zero = build_effective_settings(
                payload,
                base,
                overrides={
                    "holdingForecasts": zero_hf,
                    "simAnnualBurn": 60000,
                    "cohortStartFrom": 1947,
                    "cohortCenterMode": "anchor",
                    "cohortInflationMode": "real_cpi",
                },
            )
            py_z = run_historical_cohorts(payload, eff_zero)
            js_z = _invoke_js_harness(index_path, eff_zero, "cohorts")
            self.assertAlmostEqual(py_z["ms_real"]["p50"], js_z["ms_real"]["p50"], delta=2.0)


if __name__ == "__main__":
    unittest.main()
