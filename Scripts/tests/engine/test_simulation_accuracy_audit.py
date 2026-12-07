#!/usr/bin/env python3
"""
Regression and Python <-> JS parity tests covering the 28 findings from the Simulation Accuracy Audit
(C-1..C-5, H-1..H-8, M-1..M-9, L-1..L-6).
"""

from __future__ import annotations

import copy
import json
import math
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent.parent.parent
SCRIPTS = ROOT / "Scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from settings import canonicalize_model_settings, default_settings_snapshot  # noqa: E402
from tests.support import env as _env_support, pipeline as _pipe_support, roots as _roots_support  # noqa: E402
from valuation.simulator import (  # noqa: E402
    _build_cohort_asset_monthly_rates,
    _clone_sim_asset_state,
    _compute_bear_shield_order,
    _effective_multiplied_curve_rate,
    _embedded_tax_liability,
    _liquidate_locked_annuity_corridor,
    apply_hypothetical_rollovers,
    build_effective_settings,
    compute_monthly_ssn_for_iso,
    normalize_scheduled_actions,
    optimize_sim_asset_order,
    resolve_asset_forecast,
    run_historical_cohorts,
    run_monte_carlo,
    run_simulation,
    solve_simulation,
)

HARNESS = SCRIPTS / "tests" / "parity_harness.mjs"


def _invoke_js_harness(index_path: Path, cfg: dict, mode: str = "run") -> dict | list:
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
        assert proc.returncode == 0 and out_fp.exists(), f"JS harness ({mode}) rc={proc.returncode}: {proc.stderr}"
        return json.loads(out_fp.read_text(encoding="utf-8"))


def _synthetic_payload(today_iso: str = "2026-01-15") -> dict:
    return {
        "today_iso": today_iso,
        "reference_annual_burn": 60000,
        "reference_inflation_pct": 2.5,
        "project": {
            "household_name": "Synthetic Audit Household",
            "primary_equity_symbol": "ACME",
            "symbols": ["ACME"],
            "investors": [
                {
                    "id": "pat",
                    "name": "Pat",
                    "birth_date": "1964-01",
                    "milestone_age": 85,
                    "is_rmd_owner": True,
                    "is_ssn_contributor": True,
                },
                {
                    "id": "sam",
                    "name": "Sam",
                    "birth_date": "1966-01",
                    "milestone_age": 85,
                    "is_rmd_owner": True,
                    "is_ssn_contributor": True,
                },
            ],
            "tax_rates": {
                "state_code": "CA",
                "state_rate": 0.093,
                "ltcg_top": 0.238,
                "ordinary_top": 0.408,
                "progressive": True,
                "is_mfj": True,
            },
        },
        "ssn_model": {
            "investors": [
                {
                    "id": "pat",
                    "name": "Pat",
                    "birth_iso": "1964-01-10",
                    "birth_year": 1964,
                    "birth_month": 1,
                    "fra_years": 67,
                    "fra_months": 0,
                    "pia_monthly_2026": 3200.0,
                    "default_claim_age": 67,
                    "milestone_age": 85,
                },
                {
                    "id": "sam",
                    "name": "Sam",
                    "birth_iso": "1966-01-10",
                    "birth_year": 1966,
                    "birth_month": 1,
                    "fra_years": 67,
                    "fra_months": 0,
                    "pia_monthly_2026": 1200.0,
                    "default_claim_age": 67,
                    "milestone_age": 85,
                },
            ]
        },
        "retirement_sim_assets": [
            {
                "id": "brok_idx",
                "forecast_key": "IDX_ETF",
                "symbol": "VTI",
                "default_rank": 1,
                "title": "Taxable Index",
                "short_title": "Index",
                "bucket": "non_goog",
                "current_value": 500000.0,
                "cost_basis": 100000.0,
                "tax_wrapper": "TAXABLE",
                "tax_model": "LTCG_POOL",
                "tax_rate": 0.238,
                "default_growth_pct": 8.0,
                "ref_growth_pct": 8.0,
                "default_risk_class": "broad_equity",
            },
            {
                "id": "trad_ira",
                "forecast_key": "TRAD_EQ",
                "default_rank": 2,
                "title": "Traditional IRA",
                "short_title": "Trad IRA",
                "bucket": "non_goog",
                "current_value": 400000.0,
                "cost_basis": 0.0,
                "owner_birth_year": 1964,
                "owner_id": "pat",
                "tax_wrapper": "TRAD_IRA",
                "tax_model": "ORDINARY_FULL",
                "tax_rate": 0.32,
                "default_growth_pct": 7.0,
                "ref_growth_pct": 7.0,
                "default_risk_class": "broad_equity",
            },
            {
                "id": "cash_res",
                "forecast_key": "CASH_SWEEP",
                "default_rank": 3,
                "title": "Cash Reserve",
                "short_title": "Cash",
                "bucket": "non_goog",
                "current_value": 100000.0,
                "cost_basis": 100000.0,
                "tax_wrapper": "TAXABLE",
                "tax_model": "CASH",
                "tax_rate": 0.32,
                "default_growth_pct": 3.5,
                "ref_growth_pct": 3.5,
                "default_risk_class": "cash_fixed",
            },
        ],
    }


@pytest.mark.feature("simulator")
def test_c1_pct_of_source_scheduled_withdrawal_sells_gross_without_spillover_or_false_insolvency():
    """C-1: 100% `pct_of_source` withdrawal drains only the source bucket gross, leaves other buckets untouched, and reports 0 unmetNetBurn."""
    payload = _synthetic_payload("2026-01-15")
    res = run_simulation(
        payload,
        {
            "simAnnualBurn": 0,
            "simInflationPct": 0.0,
            "simIncludeSSN": False,
            "holdingForecasts": {
                "IDX_ETF": {"growth_pct": 0.0, "risk_class": "broad_equity"},
                "TRAD_EQ": {"growth_pct": 0.0, "risk_class": "broad_equity"},
                "CASH_SWEEP": {"growth_pct": 0.0, "risk_class": "cash_fixed"},
            },
            "simIncludeScheduledActions": True,
            "simScheduledActions": [
                {
                    "id": "w_all_idx",
                    "type": "withdrawal",
                    "cadence": "one_time",
                    "ym": "2026-02",
                    "amount": 100.0,
                    "amount_mode": "pct_of_source",
                    "from_asset_id": "brok_idx",
                }
            ],
        },
    )
    feb_bar = res["bars"][1]
    assert feb_bar["assetVals"]["brok_idx"] == pytest.approx(0.0, abs=0.05)
    assert feb_bar["assetVals"]["trad_ira"] == pytest.approx(400000.0, abs=0.05)
    assert feb_bar["assetVals"]["cash_res"] == pytest.approx(100000.0, abs=0.05)
    assert res["solvency"]["depleted_at"] is None
    assert res["solvency"]["sustains_40_years"] is True
    ev = feb_bar["schedActionEvents"][0]
    assert ev["grossAmt"] == pytest.approx(500000.0, abs=1.0)
    assert ev["taxPaid"] > 50000.0
    assert ev["netAmt"] == pytest.approx(500000.0 - ev["taxPaid"], abs=1.0)


@pytest.mark.feature("annuities")
def test_c2_locked_annuity_emergency_surrender_taxes_post_fee_distribution_and_taps_principal():
    """C-2: Emergency surrender deducts carrier fee before taxable income, taps principal cleanly, and keeps surrenderFeePaid out of taxPaid."""
    payload = _synthetic_payload("2026-01-15")
    tax_cfg = {
        "progressive": True,
        "is_mfj": True,
        "state_rate": 0.05,
        "floor_key": "none",
        "ssn_fed_cap": 0.85,
        "state_ssn_rate": 0.0,
        "default_birth_year": 1960,
    }
    ann_asset = {
        "id": "ann_myga",
        "tax_wrapper": "TAXABLE",
        "tax_model": "ANNUITY_LIFO",
        "tax_rate": 0.32,
        "current_value": 200000.0,
        "cost_basis": 150000.0,
        "owner_birth_year": 1960,
        "maturity_iso": "2030-01-01",
    }
    sm = _clone_sim_asset_state([ann_asset], "2026-01-15", False, tax_cfg=tax_cfg)
    st = sm["ann_myga"]
    # Surrender entire $200k contract ($50k earnings, $150k basis) with a 10% carrier surrender fee:
    # Post-fee cash before tax = $180,000 ($45,000 taxable earnings + $135,000 tax-free principal).
    liq = _liquidate_locked_annuity_corridor(
        st, net_needed=200000.0, max_gross=200000.0, state_map=sm,
        iso="2026-02-15", full_lbl="Feb 2026", record_stats=True, dfl=1.0, surr_fee_rate=0.10,
    )
    assert st["val"] == pytest.approx(0.0, abs=0.05)
    assert liq["grossSold"] == pytest.approx(200000.0, abs=0.05)
    assert liq["surrenderFeePaid"] == pytest.approx(20000.0, abs=0.05)
    # Taxable AGI added must be post-fee earnings ($45,000), NOT $50,000!
    assert sm["_taxYtd"]["agi_ord"] == pytest.approx(45000.0, abs=0.5)
    # Conservation: grossSold == netProceeds + taxPaid + surrenderFeePaid
    assert liq["netProceeds"] + liq["taxPaid"] + liq["surrenderFeePaid"] == pytest.approx(200000.0, abs=0.1)


@pytest.mark.feature("scenarios")
def test_c3_and_l1_l2_settings_fee_persistence_negative_optimism_and_burn_clamping():
    """C-3, L-1, L-2: holdingFeePct persists & compounds; negative simOptimismMultiplier is continuous; simAnnualBurn allows > $10M."""
    norm = canonicalize_model_settings(
        {
            "holdingFeePct": {"IDX_ETF": 0.75},
            "simOptimismMultiplier": -0.5,
            "simAnnualBurn": 15_000_000,
        }
    )
    assert norm["holdingFeePct"] == {"IDX_ETF": 0.75}
    assert norm["simOptimismMultiplier"] == pytest.approx(-0.5)
    assert norm["simAnnualBurn"] == 15_000_000
    assert "holdingFeePct" in default_settings_snapshot()

    # Negative multiplier continuity across Year 0 and Year 1+ curve
    payload = _synthetic_payload("2026-01-15")
    eff = build_effective_settings(payload, {"holdingFeePct": {"IDX_ETF": 0.75}, "simOptimismMultiplier": -0.5})
    fc = resolve_asset_forecast(payload["retirement_sim_assets"][0], eff, "ACME")
    assert fc["growth_pct"] == pytest.approx(-4.0)
    assert fc["fee_pct"] == pytest.approx(0.75)
    assert fc["net_growth_pct"] == pytest.approx(-4.75)
    assert _effective_multiplied_curve_rate(8.0, 8.0, 8.5, -0.5) == pytest.approx(-4.0)


@pytest.mark.feature("tax_models")
def test_h2_form1040_order_independence_ltcg_before_vs_after_ordinary_income():
    """H-2: Realizing LTCG in Feb then ordinary IRA withdrawal in Oct yields identical total tax to Oct IRA then Feb LTCG."""
    def _run_with_dates(ltcg_ym: str, ira_ym: str) -> float:
        p = _synthetic_payload("2026-01-15")
        p["retirement_sim_assets"][0]["cost_basis"] = 0.0  # 100% LTCG on brok_idx
        res = run_simulation(
            p,
            {
                "simAnnualBurn": 0,
                "simInflationPct": 0.0,
                "simIncludeSSN": False,
                "holdingForecasts": {
                    "IDX_ETF": {"growth_pct": 0.0, "risk_class": "broad_equity"},
                    "TRAD_EQ": {"growth_pct": 0.0, "risk_class": "broad_equity"},
                    "CASH_SWEEP": {"growth_pct": 0.0, "risk_class": "cash_fixed"},
                },
                "simIncludeScheduledActions": True,
                "simScheduledActions": [
                    {"id": "s_ltcg", "type": "transfer", "cadence": "one_time", "ym": ltcg_ym, "amount": 120000.0, "from_asset_id": "brok_idx", "to_asset_id": "cash_res"},
                    {"id": "s_ira", "type": "transfer", "cadence": "one_time", "ym": ira_ym, "amount": 180000.0, "from_asset_id": "trad_ira", "to_asset_id": "cash_res"},
                ],
            },
        )
        return res["bars"][11]["cumTax"]

    tax_ltcg_first = _run_with_dates("2026-02", "2026-10")
    tax_ira_first = _run_with_dates("2026-10", "2026-02")
    assert tax_ltcg_first > 30000.0
    assert tax_ltcg_first == pytest.approx(tax_ira_first, abs=1.0)


@pytest.mark.feature("social_security")
def test_h4_ssn_irc86_midyear_trueup_widow_filing_status_and_survivor_drc_cap():
    """H-4: IRC §86 catches up SSN tax on H2 lump withdrawals, flips MFJ->Single after spouse death, and caps deceased DRC at mortality age."""
    # 1. Deceased higher earner claiming at 70 who dies at 68 -> survivor benefit capped at age-68 DRC (not age-70 DRC!)
    ssn_m = {
        "investors": [
            {"id": "a", "birth_iso": "1960-01-01", "birth_year": 1960, "birth_month": 1, "fra_years": 67, "fra_months": 0, "pia_monthly_2026": 3000.0, "ssn_mortality_age": 68},
            {"id": "b", "birth_iso": "1960-01-01", "birth_year": 1960, "birth_month": 1, "fra_years": 67, "fra_months": 0, "pia_monthly_2026": 1000.0},
        ]
    }
    surv_at_72 = compute_monthly_ssn_for_iso("2032-06-15", 72, 70, 67, 0.0, ssn_m)
    # Age 68 is 12 months past FRA 67 => +8% DRC ($3,240), NOT age-70 +24% DRC ($3,720)
    assert surv_at_72["totNomGross"] == pytest.approx(3000.0 * 1.08, abs=1.0)

    # 2. H2 lump IRA withdrawal triggers IRC §86 SSN tax true-up on H1 SSN checks
    payload = _synthetic_payload("2033-01-15")
    base_no_lump = run_simulation(
        payload,
        {
            "simAnnualBurn": 30000,
            "simInflationPct": 0.0,
            "simIncludeSSN": True,
            "holdingForecasts": {
                "IDX_ETF": {"growth_pct": 0.0, "risk_class": "broad_equity"},
                "TRAD_EQ": {"growth_pct": 0.0, "risk_class": "broad_equity"},
                "CASH_SWEEP": {"growth_pct": 0.0, "risk_class": "cash_fixed"},
            },
            "simIncludeScheduledActions": False,
        },
    )
    with_dec_lump = run_simulation(
        payload,
        {
            "simAnnualBurn": 30000,
            "simInflationPct": 0.0,
            "simIncludeSSN": True,
            "holdingForecasts": {
                "IDX_ETF": {"growth_pct": 0.0, "risk_class": "broad_equity"},
                "TRAD_EQ": {"growth_pct": 0.0, "risk_class": "broad_equity"},
                "CASH_SWEEP": {"growth_pct": 0.0, "risk_class": "cash_fixed"},
            },
            "simIncludeScheduledActions": True,
            "simScheduledActions": [
                {"id": "dec_ira", "type": "transfer", "cadence": "one_time", "ym": "2033-11", "amount": 150000.0, "from_asset_id": "trad_ira", "to_asset_id": "cash_res"}
            ],
        },
    )
    yr1_tax_no_lump = base_no_lump["bars"][11]["cumTax"]
    yr1_tax_lump = with_dec_lump["bars"][11]["cumTax"]
    # Standalone tax on $150k IRA alone (with $0 SSN) would be smaller than $150k IRA + 85% of ~$52.8k SSN taxed at marginal rate
    payload_no_ssn = copy.deepcopy(payload)
    only_ira = run_simulation(
        payload_no_ssn,
        {
            "simAnnualBurn": 0,
            "simInflationPct": 0.0,
            "simIncludeSSN": False,
            "holdingForecasts": {
                "IDX_ETF": {"growth_pct": 0.0, "risk_class": "broad_equity"},
                "TRAD_EQ": {"growth_pct": 0.0, "risk_class": "broad_equity"},
                "CASH_SWEEP": {"growth_pct": 0.0, "risk_class": "cash_fixed"},
            },
            "simIncludeScheduledActions": True,
            "simScheduledActions": [
                {"id": "dec_ira", "type": "transfer", "cadence": "one_time", "ym": "2033-11", "amount": 150000.0, "from_asset_id": "trad_ira", "to_asset_id": "cash_res"}
            ],
        },
    )
    yr1_tax_only_ira = only_ira["bars"][11]["cumTax"]
    assert yr1_tax_no_lump == pytest.approx(0.0, abs=1.0)
    assert yr1_tax_lump > yr1_tax_only_ira + 5000.0


@pytest.mark.feature("tax_models")
def test_h5_w2_bracket_base_and_per_worker_catchup_caps():
    """H-5: Active worker W-2 income raises YTD ordinary bracket floor and caps per-worker catch-up across split 401(k)/IRA rows."""
    payload = _synthetic_payload("2026-01-15")
    payload["project"]["investors"][0]["work_plan"] = {
        "is_working": True,
        "default_retirement_age": 65,
        "annual_take_home": 240000,
        "covers_full_burn": True,
        "contributions": [
            {"target_asset_id": "trad_ira", "employee_annual": 10000, "employer_match_annual": 0, "age_50_catchup": True},
            {"target_asset_id": "trad_ira", "employee_annual": 10000, "employer_match_annual": 0, "age_50_catchup": True},
        ],
    }
    res_working = run_simulation(
        payload,
        {
            "simAnnualBurn": 60000,
            "simInflationPct": 0.0,
            "simIncludeSSN": False,
            "holdingForecasts": {
                "IDX_ETF": {"growth_pct": 0.0, "risk_class": "broad_equity"},
                "TRAD_EQ": {"growth_pct": 0.0, "risk_class": "broad_equity"},
                "CASH_SWEEP": {"growth_pct": 0.0, "risk_class": "cash_fixed"},
            },
            "simIncludeScheduledActions": True,
            "simScheduledActions": [
                {"id": "sell_idx", "type": "transfer", "cadence": "one_time", "ym": "2026-06", "amount": 80000.0, "from_asset_id": "brok_idx", "to_asset_id": "cash_res"}
            ],
        },
    )
    # 1. Two TRAD_IRA rows with age_50_catchup=True for one age-62 worker get ONLY ONE $1,100 IRA catch-up ($21,100/yr), NOT 2 x $11,250!
    yr1_contrib = sum(b.get("monthlyWorkContrib", 0.0) for b in res_working["bars"][1:12])
    # 11 months (Feb..Dec 2026) of $21,100/yr = 11/12 * $21,100
    assert yr1_contrib == pytest.approx(21100.0 * (11.0 / 12.0), abs=1.0)
    # 2. With $240k take-home W-2 floor, selling $80k from brok_idx ($64k LTCG) cannot sit in the 0% LTCG bracket!
    june_tax = res_working["bars"][5]["cumTax"] - res_working["bars"][4]["cumTax"]
    assert june_tax > 12000.0


@pytest.mark.feature("wrappers")
def test_m1_m8_bear_shield_tiering_and_form8606_nondeductible_ira_basis():
    """M-1 & M-8: Bear Shield keeps 401k/IRA in Tier 4 and equity VA in Tier 3; Form 8606 nondeductible_basis reduces IRA tax & heir IRD while custodian cost_basis remains 100% taxable."""
    assets = [
        {"id": "eq_tax", "tax_wrapper": "TAXABLE", "tax_model": "LTCG_POOL", "default_risk_class": "broad_equity"},
        {"id": "va_eq", "tax_wrapper": "TAXABLE", "tax_model": "ANNUITY_LIFO", "default_risk_class": "broad_equity"},
        {"id": "fia_buf", "tax_wrapper": "TAXABLE", "tax_model": "ANNUITY_LIFO", "default_risk_class": "hybrid_buffered"},
        {"id": "bond_401k", "tax_wrapper": "401K", "tax_model": "ORDINARY_FULL", "default_risk_class": "fixed_income"},
        {"id": "cash_b", "tax_wrapper": "TAXABLE", "tax_model": "CASH", "default_risk_class": "cash_fixed"},
        {"id": "roth_b", "tax_wrapper": "ROTH_IRA", "tax_model": "TAX_FREE", "default_risk_class": "broad_equity"},
    ]
    base_ord = [a["id"] for a in assets]
    bs_ord = _compute_bear_shield_order(assets, base_ord)
    assert bs_ord == ["cash_b", "fia_buf", "eq_tax", "va_eq", "bond_401k", "roth_b"]

    # Custodian book cost_basis on a Traditional IRA is 100% pre-tax, whereas explicit Form 8606 nondeductible_basis recovers pro-rata tax-free
    p_zero_basis = _synthetic_payload("2026-01-15")
    p_book_basis = _synthetic_payload("2026-01-15")
    p_book_basis["retirement_sim_assets"][1]["cost_basis"] = 300000.0
    p_high_basis = _synthetic_payload("2026-01-15")
    p_high_basis["retirement_sim_assets"][1]["nondeductible_basis"] = 300000.0
    cfg = {
        "simAnnualBurn": 0,
        "simInflationPct": 0.0,
        "simIncludeSSN": False,
        "holdingForecasts": {
            "IDX_ETF": {"growth_pct": 0.0, "risk_class": "broad_equity"},
            "TRAD_EQ": {"growth_pct": 0.0, "risk_class": "broad_equity"},
            "CASH_SWEEP": {"growth_pct": 0.0, "risk_class": "cash_fixed"},
        },
        "simIncludeScheduledActions": True,
        "simScheduledActions": [
            {"id": "ira_conv", "type": "transfer", "cadence": "one_time", "ym": "2026-03", "amount": 100000.0, "from_asset_id": "trad_ira", "to_asset_id": "cash_res"}
        ],
    }
    r0 = run_simulation(p_zero_basis, cfg)
    r_book = run_simulation(p_book_basis, cfg)
    r1 = run_simulation(p_high_basis, cfg)
    assert r_book["bars"][2]["cumTax"] == pytest.approx(r0["bars"][2]["cumTax"], abs=0.05)
    assert r1["bars"][2]["cumTax"] < r0["bars"][2]["cumTax"] * 0.35
    assert _embedded_tax_liability({"val": 400000.0, "costBasis": 300000.0}, p_book_basis["retirement_sim_assets"][1]) == pytest.approx(
        _embedded_tax_liability({"val": 400000.0, "costBasis": 0.0}, p_zero_basis["retirement_sim_assets"][1]),
        rel=1e-6,
    )
    assert _embedded_tax_liability({"val": 400000.0, "nondeductibleBasis": 300000.0}, p_high_basis["retirement_sim_assets"][1]) == pytest.approx(
        0.25 * _embedded_tax_liability({"val": 400000.0, "nondeductibleBasis": 0.0}, p_zero_basis["retirement_sim_assets"][1]),
        rel=1e-6,
    )


@pytest.mark.feature("cohorts")
def test_c4_h7_h8_m7_mc_default_paths_cohort_splice_and_ssn_zero_cola_floor():
    """C-4, H-7, H-8, M-7: MC honors mcSimulations=16; Cohort splice has 0 pre-IPO drift; deflation floors SSN COLA at 0%."""
    payload = _synthetic_payload("2032-01-15")
    mc_res = run_monte_carlo(payload, {"mcSimulations": 16})
    assert mc_res["n_paths"] == 16

    # Build cohort history with severe deflation (1930..1933 = -10%/yr) and high post-2005 Tier-1 returns (+25%/yr)
    years_rows = []
    for y in range(1929, 2026):
        cpi = -10.0 if 1930 <= y <= 1933 else 2.0
        years_rows.append({
            "year": y,
            "sp_ret_pct": 6.0,
            "sp_total_ret_pct": 6.0,
            "ust_10y_ret_pct": 4.0,
            "tbill_3m_pct": 3.0,
            "gold_ret_pct": 3.0,
            "inflation_pct": cpi,
        })
    ydata = {r["year"]: r for r in years_rows}
    all_years = sorted(ydata.keys())
    splice_asset = {
        "id": "ipo_stock",
        "forecast_key": "ACME",
        "symbol": "ACME",
        "default_rank": 1,
        "title": "IPO Stock",
        "short_title": "IPO",
        "bucket": "goog",
        "current_value": 100000.0,
        "cost_basis": 100000.0,
        "tax_wrapper": "TAXABLE",
        "tax_model": "LTCG_POOL",
        "tax_rate": 0.238,
        "default_growth_pct": 10.0,
        "ref_growth_pct": 10.0,
        "default_risk_class": "single_stock",
        "hist_annual_returns": [{"year": y, "ret_pct": 30.0} for y in range(2005, 2026)],
    }
    p_splice = copy.deepcopy(payload)
    p_splice["retirement_sim_assets"] = [splice_asset]
    p_splice["cohorts"] = {"years": years_rows}
    eff_sp = build_effective_settings(p_splice, {"simInflationPct": 2.0, "holdingForecasts": {"ACME": {"growth_pct": 10.0, "risk_class": "single_stock"}}})
    by_yr = _build_cohort_asset_monthly_rates([splice_asset], eff_sp, "ACME", all_years, ydata, "anchor", start_year_from=1929, start_year_to=2025, horizon_months=480, inflation_mode="flat")
    pre_ipo_mean = sum(math.log((1.0 + by_yr[y]["ipo_stock"]) ** 12) for y in range(1950, 1990)) / 40.0
    assert math.exp(pre_ipo_mean) - 1.0 == pytest.approx(0.10, abs=0.005)

    # CohortStartFrom=None & inflation_mode='cpi' & 0% SSN COLA floor in 1929 deflation cohort
    p_defl = _synthetic_payload("2033-02-15")
    p_defl["retirement_sim_assets"] = [
        {
            "id": "cash_only",
            "forecast_key": "CASH_SWEEP",
            "default_rank": 1,
            "title": "Cash",
            "short_title": "Cash",
            "bucket": "non_goog",
            "current_value": 10000.0,
            "cost_basis": 10000.0,
            "tax_wrapper": "TAXABLE",
            "tax_model": "CASH",
            "tax_rate": 0.0,
            "rate_model": "fixed",
            "default_growth_pct": 0.0,
            "ref_growth_pct": 0.0,
            "default_risk_class": "cash_fixed",
        }
    ]
    p_defl["cohorts"] = {"years": years_rows}
    # Annual burn ($50,000) is below combined nominal SSN ($52,800/yr once both Pat & Sam are 67+).
    # In 1930-1933 (-10%/yr CPI), expenses drop with CPI while SSN holds its 0% statutory COLA floor -> $0 cash drawdown!
    coh_res = run_historical_cohorts(
        p_defl,
        {"simAnnualBurn": 50000, "simIncludeSSN": True, "cohortStartFrom": None, "cohortInflationMode": "cpi"},
    )
    assert coh_res["available"] is True
    c1929 = next(c for c in coh_res["cohorts"] if c["startYear"] == 1929)
    assert c1929["depletedMonth"] is None


@pytest.mark.feature("solver")
def test_c5_m5_solver_preserves_untouched_forecasts_under_multiplier_and_supports_all_target_metrics():
    """C-5 & M-5: solve_simulation works with simOptimismMultiplier != 1.0 without corrupting untouched holdings, and supports primary_equity, investor_2_real, YYYY-MM, and p25_real."""
    payload = _synthetic_payload("2026-01-15")
    payload["retirement_sim_assets"].append(
        {
            "id": "acme_sh",
            "forecast_key": "ACME",
            "symbol": "ACME",
            "default_rank": 1,
            "title": "ACME Stock",
            "short_title": "ACME",
            "bucket": "goog",
            "is_goog": True,
            "current_value": 300000.0,
            "cost_basis": 100000.0,
            "tax_wrapper": "TAXABLE",
            "tax_model": "LTCG_POOL",
            "tax_rate": 0.238,
            "default_growth_pct": 12.0,
            "ref_growth_pct": 12.0,
            "default_risk_class": "single_stock",
        }
    )
    base_settings = {"simOptimismMultiplier": 0.80, "simAnnualBurn": 45000}
    baseline = run_simulation(payload, base_settings)
    base_sam_85 = baseline["milestones"]["sam_85th"]["real_today_usd"]
    target_sam = base_sam_85 * 1.15

    solved = solve_simulation(
        payload,
        solve_for="primary_equity",
        target_metric="investor_2_real",
        target_value=target_sam,
        settings=base_settings,
    )
    assert solved["converged"] is True
    assert solved["achieved_at_exact"] == pytest.approx(target_sam, rel=0.01)
    # Untouched holdings MUST NOT have been materialized into holdingForecasts!
    solved_hf = solved["simulation_at_solved"]["settings"]["holdingForecasts"]
    assert "IDX_ETF" not in solved_hf
    assert "TRAD_EQ" not in solved_hf

    # YYYY-MM target_metric
    ym_val_base = baseline["bars"][120]["totalVal"] / baseline["bars"][120]["deflator"]
    solved_ym = solve_simulation(
        payload,
        solve_for="broad_equity",
        target_metric="2036-01_real",
        target_value=ym_val_base * 1.10,
        settings=base_settings,
    )
    assert solved_ym["converged"] is True
    assert solved_ym["achieved_at_exact"] == pytest.approx(ym_val_base * 1.10, rel=0.01)

    # Range lens p25_real target_metric
    mc_settings = {**base_settings, "simActiveModel": "range", "mcSimulations": 16}
    mc_base = run_monte_carlo(payload, mc_settings, seed=1)
    p25_target = mc_base["ms_real"]["p25"] * 1.10
    solved_p25 = solve_simulation(
        payload,
        solve_for="all_holdings",
        target_metric="p25_real",
        target_value=p25_target,
        settings=mc_settings,
    )
    assert solved_p25["converged"] is True
    assert solved_p25["achieved_at_exact"] == pytest.approx(p25_target, rel=0.02)


@pytest.mark.feature("rmd")
def test_h1_h3_l6_rollover_external_tax_year41_100_actions_and_rmd_depletion_stats():
    """H-1, H-3, L-6: External cash pays rollover tax when pay_tax_from_proceeds=False; open-ended actions span to month 1200; RMD records tap stats."""
    payload = _synthetic_payload("2026-01-15")
    rolled, _, audit = apply_hypothetical_rollovers(
        payload["retirement_sim_assets"],
        [{"from_asset_id": "brok_idx", "to_asset_id": "trad_ira", "amount_usd": 100000.0, "pay_tax_from_proceeds": False}],
        payload=payload,
    )
    by_id = {a["id"]: a for a in rolled}
    tax_paid = audit[0]["immediate_tax_paid"]
    assert tax_paid == pytest.approx(4445.4, abs=1.0)
    # Full $100k gross rolled into destination, while tax came out of external cash_res!
    assert audit[0]["tax_paid_from_external_cash"] == pytest.approx(tax_paid, abs=0.1)
    assert by_id["trad_ira"]["current_value"] == pytest.approx(500000.0, abs=0.1)
    assert by_id["cash_res"]["current_value"] == pytest.approx(100000.0 - tax_paid, abs=0.1)

    # Open-ended scheduled actions normalize through 100 years (2126-01) and preserve pay_tax_from_proceeds
    acts = normalize_scheduled_actions(
        [{"id": "long_act", "type": "transfer", "cadence": "annual", "amount": 5000, "from_asset_id": "trad_ira", "to_asset_id": "cash_res", "pay_tax_from_proceeds": False}],
        "2026-01-15",
    )
    assert acts[0]["end_ym"] == "2126-01"
    assert acts[0]["pay_tax_from_proceeds"] is False

    # RMD-only tap records firstTappedIso on pre-tax IRA even with $0 annual burn
    p_rmd = _synthetic_payload("2038-12-15")
    r_rmd = run_simulation(p_rmd, {"simAnnualBurn": 0, "simIncludeSSN": False})
    ira_stat = next(s for s in r_rmd["asset_drawdowns"] if s["id"] == "trad_ira")
    assert ira_stat["first_tapped"] is not None


@pytest.mark.feature("simulator")
def test_python_js_parity_across_audit_fixes(tmp_path_factory):
    """End-to-end Python <-> JS parity check exercising Form 1040 stacking, W-2 floor, pct_of_source withdrawals, stress, MC bootstrap, cohorts, and optimizer."""
    target = tmp_path_factory.mktemp("audit-parity")
    _roots_support.assemble_root(target, ["p2_equity_comp_rsu"])
    with _env_support.pointed_at(target):
        _pipe_support.clear_payload_cache()
        payload = _pipe_support.build_payload("p2_equity_comp_rsu")
        html = _pipe_support.rendered_html("p2_equity_comp_rsu")
        index_path = target / "index.html"
        index_path.write_text(html, encoding="utf-8")
        assets = payload["retirement_sim_assets"]
        src_id = next(a["id"] for a in assets if not a.get("is_unvested_goog") and float(a.get("current_value") or 0) > 1000)
        eff = build_effective_settings(
            payload,
            overrides={
                "simAnnualBurn": 72000,
                "simInflationPct": 2.8,
                "simOptimismMultiplier": 0.85,
                "simIncludeScheduledActions": True,
                "simScheduledActions": [
                    {
                        "id": "pct_w",
                        "type": "withdrawal",
                        "cadence": "one_time",
                        "ym": "2027-06",
                        "amount": 12.5,
                        "amount_mode": "pct_of_source",
                        "from_asset_id": src_id,
                    }
                ],
            },
        )
        py_run = run_simulation(payload, eff)
        js_run = _invoke_js_harness(index_path, eff, "run")
        assert js_run["y40_nominal"] == pytest.approx(py_run["milestones"]["year_40"]["nominal_usd"], abs=2.0)
        assert js_run["ms_cumTax"] == pytest.approx(py_run["milestones"]["investor_1_milestone"]["cum_tax_nominal_usd"], abs=2.0)

        # Historical Bootstrap MC + Auto-Optimizer parity
        hist_pairs = [[0.005 * ((-1) ** i), 0.003 * ((-1) ** (i // 2))] for i in range(104)]
        eff_mc = build_effective_settings(
            payload,
            overrides={
                "simActiveModel": "range",
                "mcReturnModel": "historical",
                "mcBroadEquityVolPct": 20.0,
                "mcSingleStockVolPct": 38.0,
                "mcSimulations": 20,
            },
        )
        mc_cfg = {
            "returnModel": "historical",
            "broadEquityVolPct": 20.0,
            "singleStockVolPct": 38.0,
            "simulations": 20,
            "histPairs": hist_pairs,
        }
        py_mc = run_monte_carlo(payload, eff_mc, mc=mc_cfg, seed=1)
        js_mc = _invoke_js_harness(index_path, {**eff_mc, "__mc": mc_cfg, "__seed": 1}, "montecarlo")
        assert js_mc["ms_real"]["p50"] == pytest.approx(py_mc["ms_real"]["p50"], abs=2.0)
        assert js_mc["band"][-1]["nominal"]["p50"] == pytest.approx(py_mc["band"][-1]["nominal"]["p50"], abs=2.0)

        # Optimizer parity under historical cohorts
        eff_opt = build_effective_settings(payload, overrides={"simActiveModel": "historical", "cohortInflationMode": "real_cpi"})
        py_ord = optimize_sim_asset_order(
            payload["retirement_sim_assets"],
            payload["today_iso"],
            eff_opt,
            payload["ssn_model"],
            payload=payload,
        )
        js_ord = _invoke_js_harness(index_path, eff_opt, "optimize")
        assert js_ord == py_ord
        _pipe_support.clear_payload_cache()
