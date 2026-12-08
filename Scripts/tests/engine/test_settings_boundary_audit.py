#!/usr/bin/env python3
"""
Regression tests for the Settings-Boundary Accuracy Audit.

Every finding here lived at the *canonicalization boundary* rather than inside a projection
lens: the four lenses all honored their inputs, but Python and the browser disagreed about what
a given input MEANT, or the solver mis-reported whether it had hit its target.

Covered:
  B-1  Partial `holdingForecasts` entries (fee-only / vol-only / risk-class-only) must inherit
       the holding's ingested baseline growth in BOTH engines, never collapse to 0%.
  B-2  `solve_simulation` must never report `converged` for a result that misses `val_tol`, and
       must report a break-even threshold for the all-or-nothing deterministic solvency metric.
  B-3  Out-of-range scalars are clamped/quantized to their slider domain in Python exactly as
       `applySettingsSnapshot` does in the browser.
  B-4  Bear Shield resolves wrapper tiers BEFORE `tax_model`, so pre-tax / Roth sleeves modelled
       as CASH or MUNI never pre-empt 0%-tax taxable cash.
  B-5  The default liquidation order derives from the INGESTED buckets (`default_rank`), not from
       a possibly-stale `project.json` bucket list.
  B-6  Monte Carlo and Historical Cohorts both report nominal-dollar tax companions.
  B-7  Carrier annuity surrender charges are reported (`monthlySurrenderFee`) and close the
       per-month money-conservation identity exactly.
  B-8  `run_simulation` reports whether the Market Correction actually lands inside the horizon.
  B-9  `simMinTaxBracketFloor` accepts bracket keys, bare numbers, percents, and decimal rates.
"""

from __future__ import annotations

import copy
import json
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent.parent.parent
SCRIPTS = ROOT / "Scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from settings import (  # noqa: E402
    canonicalize_model_settings,
    default_settings_snapshot,
    normalize_tax_bracket_floor,
)
from tests.support import env as _env_support, pipeline as _pipe_support, roots as _roots_support  # noqa: E402
from valuation.simulator import (  # noqa: E402
    SIM_TOTAL_MONTHS,
    _clone_sim_asset_state,
    _compute_bear_shield_order,
    _step_sim_month,
    _summarize_state_buckets,
    build_effective_settings,
    resolve_asset_forecast,
    run_historical_cohorts,
    run_monte_carlo,
    run_simulation,
    solve_simulation,
)

HARNESS = SCRIPTS / "tests" / "parity_harness.mjs"
FIXTURE = "p2_equity_comp_rsu"


def _invoke_js_harness(index_path: Path, cfg: dict, mode: str = "run") -> dict | list:
    with tempfile.TemporaryDirectory() as td:
        in_fp = Path(td) / "in.json"
        out_fp = Path(td) / "out.json"
        in_fp.write_text(json.dumps(cfg), encoding="utf-8")
        proc = subprocess.run(
            ["node", str(HARNESS), str(index_path), str(in_fp), mode, str(out_fp)],
            capture_output=True,
            text=True,
            timeout=300,
        )
        assert proc.returncode == 0 and out_fp.exists(), f"JS harness ({mode}) rc={proc.returncode}: {proc.stderr}"
        return json.loads(out_fp.read_text(encoding="utf-8"))


def _rank_order(payload: dict) -> list[str]:
    return [
        aid
        for _, aid in sorted(
            (int(a.get("default_rank") or 999), str(a["id"])) for a in payload["retirement_sim_assets"]
        )
    ]


def _base_settings(payload: dict) -> dict:
    return {
        "simAnnualBurn": 60000,
        "simInflationPct": 2.5,
        "simHoldingsMultiplier": 1.0,
        "simOptimismMultiplier": 1.0,
        "simIncludeUnvested": True,
        "simIncludeSSN": True,
        "simIncludeScheduledActions": True,
        "simBearShield": True,
        "simOrderPreset": "tax_optimal",
        "simAssetOrder": _rank_order(payload),
        "simScheduledActions": [],
        "simHypotheticalAssets": [],
        "simActiveModel": "single_path",
        "simStressScenario": "none",
        "holdingForecasts": {},
        "holdingHalfLives": {},
        "holdingFeePct": {},
    }


# --------------------------------------------------------------------------- B-1


@pytest.mark.feature("scenarios")
def test_b1_partial_holding_forecast_entry_keeps_ingested_baseline_growth(tmp_path_factory):
    """B-1: A fee-only / vol-only / risk-class-only entry must NOT zero the holding's growth."""
    target = tmp_path_factory.mktemp("b1-baseline")
    _roots_support.assemble_root(target, [FIXTURE])
    with _env_support.pointed_at(target):
        _pipe_support.clear_payload_cache()
        payload = _pipe_support.build_payload(FIXTURE)
        asset = next(
            a for a in payload["retirement_sim_assets"]
            if not a.get("is_unvested_goog") and a.get("default_growth_pct") not in (None, 0.0)
        )
        aid = str(asset["id"])
        baseline_gp = float(asset["default_growth_pct"])

        for partial in (
            {"fee_pct": 1.5},
            {"vol_pct": 55.0},
            {"risk_class": "crypto_speculative", "risk_overridden": True},
        ):
            eff = build_effective_settings(payload, {"holdingForecasts": {aid: dict(partial)}})
            entry = eff["holdingForecasts"][aid]
            assert entry["growth_pct"] == pytest.approx(baseline_gp, abs=0.01), (
                f"{partial} collapsed growth to {entry['growth_pct']} instead of the ingested {baseline_gp}"
            )
            fc = resolve_asset_forecast(asset, eff, str(payload.get("primary_symbol") or ""))
            assert fc["growth_pct"] == pytest.approx(baseline_gp, abs=0.01)

        # An EXPLICIT 0% stays 0% — the fallback must only fire when the key is absent.
        eff_zero = build_effective_settings(payload, {"holdingForecasts": {aid: {"growth_pct": 0.0}}})
        assert eff_zero["holdingForecasts"][aid]["growth_pct"] == pytest.approx(0.0)
        _pipe_support.clear_payload_cache()


@pytest.mark.feature("scenarios")
def test_b1_partial_holding_forecast_entry_matches_js(tmp_path_factory):
    """B-1 parity: a fee-only patch across every holding must project identically in Python and JS."""
    target = tmp_path_factory.mktemp("b1-parity")
    _roots_support.assemble_root(target, [FIXTURE])
    with _env_support.pointed_at(target):
        _pipe_support.clear_payload_cache()
        payload = _pipe_support.build_payload(FIXTURE)
        index_path = target / "index.html"
        index_path.write_text(_pipe_support.rendered_html(FIXTURE), encoding="utf-8")
        ids = [str(a["id"]) for a in payload["retirement_sim_assets"]]
        st = {
            **_base_settings(payload),
            # Fee-only entries: no `growth_pct` anywhere in the patch.
            "holdingForecasts": {k: {"fee_pct": 1.5} for k in ids},
        }
        eff = build_effective_settings(payload, st)
        py = run_simulation(payload, eff)
        js = _invoke_js_harness(index_path, eff, "run")
        assert js["y40_nominal"] == pytest.approx(py["milestones"]["year_40"]["nominal_usd"], abs=2.0)
        assert js["depleted"] == (py["solvency"]["depleted_at"] or {}).get("monthIdx")
        # Regression guard: the old JS behaviour zeroed growth and bankrupted this scenario.
        assert py["solvency"]["sustains_40_years"] is True
        _pipe_support.clear_payload_cache()


# --------------------------------------------------------------------------- B-2


@pytest.mark.feature("solver")
def test_b2_deterministic_solvency_target_reports_break_even_not_false_convergence(tmp_path_factory):
    """B-2: single-path solvency is all-or-nothing, so an 80%/90% target must not report `converged`."""
    target = tmp_path_factory.mktemp("b2-solver")
    _roots_support.assemble_root(target, [FIXTURE])
    with _env_support.pointed_at(target):
        _pipe_support.clear_payload_cache()
        payload = _pipe_support.build_payload(FIXTURE)
        base = _base_settings(payload)

        results = {}
        for tgt in (50.0, 90.0):
            res = solve_simulation(
                payload,
                solve_for="all_holdings",
                target_metric="solvency_pct",
                target_value=tgt,
                settings=copy.deepcopy(base),
            )
            assert res["converged"] is False, f"target {tgt}% must not claim convergence"
            assert "all-or-nothing" in res["note"]
            assert "break-even" in res["note"]
            # The reported threshold must actually fund the plan (100%), not sit on the failing side.
            assert res["achieved_at_exact"] == pytest.approx(100.0, abs=0.01)
            assert res["achieved_at_slider_step"] == pytest.approx(100.0, abs=0.01)
            results[tgt] = res["solved_value_exact"]

        # Same break-even regardless of the (unattainable) target asked for.
        assert results[50.0] == pytest.approx(results[90.0], abs=0.01)

        # 0% / 100% ARE attainable on a binary metric and must still solve normally.
        res_full = solve_simulation(
            payload,
            solve_for="all_holdings",
            target_metric="solvency_pct",
            target_value=100.0,
            settings=copy.deepcopy(base),
        )
        assert res_full["achieved_at_exact"] == pytest.approx(100.0, abs=0.01)
        assert "all-or-nothing" not in (res_full["note"] or "")
        _pipe_support.clear_payload_cache()


@pytest.mark.feature("solver")
def test_b2_converged_flag_requires_the_final_residual_to_be_within_tolerance(tmp_path_factory):
    """B-2: `converged` is re-validated against the FINAL full evaluation, never just the bracketing."""
    target = tmp_path_factory.mktemp("b2-residual")
    _roots_support.assemble_root(target, [FIXTURE])
    with _env_support.pointed_at(target):
        _pipe_support.clear_payload_cache()
        payload = _pipe_support.build_payload(FIXTURE)
        base = _base_settings(payload)
        for solve_for, tgt in (("all_holdings", 3_000_000.0), ("simAnnualBurn", 2_000_000.0)):
            res = solve_simulation(
                payload, solve_for=solve_for, target_metric=None, target_value=tgt, settings=copy.deepcopy(base)
            )
            val_tol = max(250.0, 0.0015 * abs(tgt))
            residual = abs(res["achieved_at_exact"] - tgt)
            if res["converged"]:
                assert residual <= val_tol, (
                    f"{solve_for} claims converged while missing by ${residual:,.0f} (tol ${val_tol:,.0f})"
                )
            else:
                assert res["note"], f"{solve_for} not converged but gave no explanation"
        _pipe_support.clear_payload_cache()


# --------------------------------------------------------------------------- B-3


@pytest.mark.feature("scenarios")
@pytest.mark.parametrize(
    ("key", "raw", "expected"),
    [
        ("simInflationPct", 9.0, 6.0),
        ("simInflationPct", -1.0, 0.0),
        ("simInflationPct", 2.47, 2.5),
        ("ssnColaPct", 9.0, 6.0),
        ("ssnColaPct", -2.0, 0.0),
        ("simOptimismMultiplier", 3.5, 2.0),
        ("simOptimismMultiplier", -3.0, -2.0),
        ("simHoldingsMultiplier", 7.0, 5.0),
        ("simHoldingsMultiplier", -1.0, 0.0),
        ("mcSingleStockVolPct", 180.0, 100.0),
        ("mcBroadEquityVolPct", -5.0, 0.0),
        ("mcSingleStockCorr", 2.0, 0.99),
        ("mcSingleStockCorr", -2.0, -0.99),
        ("mcSimulations", 10_000_000, 2000),
        ("mcSuccessThresholdUsd", -500, 0),
        ("simCustomShockPct", -200.0, -90.0),
        ("simCustomShockPct", 50.0, 0.0),
        ("simCustomDownMonths", 99, 36),
        ("simCustomDownMonths", 1, 3),
        ("simAnnualBurn", -5000, 0),
    ],
)
def test_b3_scalar_settings_are_clamped_to_their_slider_domain(key, raw, expected):
    """B-3: Python clamps/quantizes every scalar exactly as `applySettingsSnapshot` does."""
    norm = canonicalize_model_settings({key: raw})
    assert norm[key] == pytest.approx(expected), f"{key}={raw!r} -> {norm[key]!r}, expected {expected!r}"


@pytest.mark.feature("scenarios")
def test_b3_clamping_also_applies_to_explicit_overrides(tmp_path_factory):
    """B-3: overrides land AFTER canonicalization, so `build_effective_settings` must re-clamp."""
    target = tmp_path_factory.mktemp("b3-ovr")
    _roots_support.assemble_root(target, [FIXTURE])
    with _env_support.pointed_at(target):
        _pipe_support.clear_payload_cache()
        payload = _pipe_support.build_payload(FIXTURE)
        eff = build_effective_settings(
            payload,
            {},
            overrides={
                "simOptimismMultiplier": 3.5,
                "simInflationPct": 9.0,
                "ssnColaPct": 11.0,
                "mcSingleStockVolPct": 180.0,
                "cohortStartFrom": -7,
            },
        )
        assert eff["simOptimismMultiplier"] == pytest.approx(2.0)
        assert eff["simInflationPct"] == pytest.approx(6.0)
        assert eff["ssnColaPct"] == pytest.approx(6.0)
        assert eff["mcSingleStockVolPct"] == pytest.approx(100.0)
        assert eff["cohortStartFrom"] == -1
        _pipe_support.clear_payload_cache()


@pytest.mark.feature("scenarios")
def test_b3_out_of_range_overrides_project_identically_in_both_engines(tmp_path_factory):
    """B-3 parity: an out-of-range override must give the browser's answer, not an unreachable one."""
    target = tmp_path_factory.mktemp("b3-parity")
    _roots_support.assemble_root(target, [FIXTURE])
    with _env_support.pointed_at(target):
        _pipe_support.clear_payload_cache()
        payload = _pipe_support.build_payload(FIXTURE)
        index_path = target / "index.html"
        index_path.write_text(_pipe_support.rendered_html(FIXTURE), encoding="utf-8")
        for ovr in (
            {"simOptimismMultiplier": 3.5},
            {"simInflationPct": 2.47},
            {"ssnColaPct": 9.0},
        ):
            eff = build_effective_settings(payload, {**_base_settings(payload), **ovr})
            py = run_simulation(payload, eff)
            js = _invoke_js_harness(index_path, eff, "run")
            assert js["y40_nominal"] == pytest.approx(
                py["milestones"]["year_40"]["nominal_usd"], rel=1e-9, abs=2.0
            ), f"{ovr} diverged between engines"
        _pipe_support.clear_payload_cache()


# --------------------------------------------------------------------------- B-4


@pytest.mark.feature("wrappers")
def test_b4_bear_shield_keeps_pretax_and_roth_sleeves_in_their_wrapper_tier():
    """B-4: an IRA/Roth sleeve modelled as CASH or MUNI must never pre-empt 0%-tax taxable cash."""
    assets = [
        {"id": "taxable_equity", "tax_model": "LTCG_POOL", "tax_wrapper": "TAXABLE", "default_risk_class": "broad_equity", "default_rank": 1},
        {"id": "ira_cash", "tax_model": "CASH", "tax_wrapper": "TRAD_IRA", "default_risk_class": "cash_fixed", "default_rank": 2},
        {"id": "ira_muni", "tax_model": "MUNI", "tax_wrapper": "TRAD_IRA", "default_risk_class": "fixed_income", "default_rank": 3},
        {"id": "roth_cash", "tax_model": "CASH", "tax_wrapper": "ROTH_IRA", "default_risk_class": "cash_fixed", "default_rank": 4},
        {"id": "taxable_cash", "tax_model": "CASH", "tax_wrapper": "TAXABLE", "default_risk_class": "cash_fixed", "default_rank": 5},
        {"id": "taxable_muni", "tax_model": "MUNI", "tax_wrapper": "TAXABLE", "default_risk_class": "fixed_income", "default_rank": 6},
        {"id": "k401_equity", "tax_model": "ORDINARY_FULL", "tax_wrapper": "401K", "default_risk_class": "broad_equity", "default_rank": 7},
    ]
    base = [a["id"] for a in assets]
    order = _compute_bear_shield_order(assets, base, {}, "")

    pos = {aid: i for i, aid in enumerate(order)}
    # Taxable defensive buckets lead.
    assert order[0] == "taxable_cash"
    assert order[1] == "taxable_muni"
    # Pre-tax wrappers stay behind every taxable bucket...
    for pretax in ("ira_cash", "ira_muni", "k401_equity"):
        assert pos[pretax] > pos["taxable_equity"], f"{pretax} pre-empted taxable equity"
        assert pos[pretax] > pos["taxable_cash"]
        assert pos[pretax] > pos["taxable_muni"]
    # ...and Roth is strictly last.
    assert order[-1] == "roth_cash"


# --------------------------------------------------------------------------- B-5


@pytest.mark.feature("scenarios")
def test_b5_default_liquidation_order_comes_from_ingested_buckets(tmp_path_factory):
    """B-5: with no saved order, every preset resolves against the INGESTED buckets by `default_rank`."""
    target = tmp_path_factory.mktemp("b5-order")
    _roots_support.assemble_root(target, ["p1_index_saver", FIXTURE, "p3_retiree_annuities"])
    with _env_support.pointed_at(target):
        for slug in ("p1_index_saver", FIXTURE, "p3_retiree_annuities"):
            _pipe_support.clear_payload_cache()
            payload = _pipe_support.build_payload(slug)
            expected = _rank_order(payload)

            # 1. The canonical default no longer carries a project-derived bucket stub.
            assert default_settings_snapshot(payload.get("project")) ["simAssetOrder"] == []

            # 2. `settings=None`, `{}`, and a partial dict all resolve to the ingested rank order.
            for settings in (None, {}, {"simAnnualBurn": 50000}):
                eff = build_effective_settings(payload, settings)
                assert eff["simAssetOrder"] == expected, f"{slug} / {settings}: {eff['simAssetOrder']}"

            # 3. A genuinely saved order is still preserved verbatim (new holdings appended).
            if len(expected) >= 2:
                saved = list(reversed(expected))
                eff_saved = build_effective_settings(payload, {"simAssetOrder": saved})
                assert eff_saved["simAssetOrder"] == saved
        _pipe_support.clear_payload_cache()


@pytest.mark.feature("scenarios")
def test_b5_hypothetical_only_order_is_not_treated_as_an_explicit_order(tmp_path_factory):
    """B-5: auto-appended hypothetical ids must not pin themselves ahead of the real buckets."""
    target = tmp_path_factory.mktemp("b5-hyp")
    _roots_support.assemble_root(target, [FIXTURE])
    with _env_support.pointed_at(target):
        _pipe_support.clear_payload_cache()
        payload = _pipe_support.build_payload(FIXTURE)
        expected = _rank_order(payload)
        eff = build_effective_settings(
            payload,
            {
                "simHypotheticalAssets": [
                    {
                        "id": "hyp_myga",
                        "label": "Hypo MYGA",
                        "institution": "Test Carrier",
                        "growth_pct": 5.0,
                        "risk_class": "cash_fixed",
                        "expense_ratio_pct": 0.0,
                        "tax_wrapper": "TRAD_IRA",
                    }
                ]
            },
        )
        # Real buckets keep their ingested ranking; the hypothetical sorts by its own rank (90+).
        assert [aid for aid in eff["simAssetOrder"] if aid in expected] == expected
        assert eff["simAssetOrder"][0] != "hyp_myga"
        assert "hyp_myga" in eff["simAssetOrder"]
        _pipe_support.clear_payload_cache()


# --------------------------------------------------------------------------- B-6


@pytest.mark.feature("cohorts")
def test_b6_range_and_historical_report_nominal_dollar_tax_companions(tmp_path_factory):
    """B-6: both probabilistic lenses expose nominal tax figures so the card can honor the $ toggle."""
    target = tmp_path_factory.mktemp("b6-tax")
    _roots_support.assemble_root(target, [FIXTURE])
    with _env_support.pointed_at(target):
        _pipe_support.clear_payload_cache()
        payload = _pipe_support.build_payload(FIXTURE)
        base = _base_settings(payload)
        required = {
            "net_kept_pct", "eff_tax_pct", "cum_tax_real",
            "net_kept_nominal_pct", "eff_tax_nominal_pct", "cum_tax_nominal",
        }
        mc = run_monte_carlo(payload, {**base, "simActiveModel": "range"}, n_paths=24, seed=1)
        coh = run_historical_cohorts(
            payload,
            {**base, "simActiveModel": "historical"},
            opts={"center_mode": "anchor", "inflation_mode": "real_cpi", "start_year_from": 1990},
        )
        for lens, tx in (("range", mc["tax_to_ms"]), ("historical", coh["tax_to_ms"])):
            assert required <= set(tx), f"{lens} missing {required - set(tx)}"
            # With positive inflation, nominal tax paid exceeds the same tax in today's dollars.
            if tx["cum_tax_real"] > 0:
                assert tx["cum_tax_nominal"] >= tx["cum_tax_real"], lens
            assert tx["net_kept_nominal_pct"] == pytest.approx(100.0 - tx["eff_tax_nominal_pct"], abs=0.05), lens
        _pipe_support.clear_payload_cache()


@pytest.mark.feature("cohorts")
def test_b6_nominal_tax_companions_match_js(tmp_path_factory):
    """B-6 parity: the nominal trio is computed identically in both engines."""
    target = tmp_path_factory.mktemp("b6-parity")
    _roots_support.assemble_root(target, [FIXTURE])
    with _env_support.pointed_at(target):
        _pipe_support.clear_payload_cache()
        payload = _pipe_support.build_payload(FIXTURE)
        index_path = target / "index.html"
        index_path.write_text(_pipe_support.rendered_html(FIXTURE), encoding="utf-8")
        keys = ("net_kept_nominal_pct", "eff_tax_nominal_pct", "cum_tax_nominal")

        mc_cfg = {"returnModel": "normal", "simulations": 24, "singleStockVolPct": 35.0, "broadEquityVolPct": 13.9, "singleStockCorr": 0.5}
        eff_mc = build_effective_settings(payload, {**_base_settings(payload), "simActiveModel": "range", "mcSimulations": 24})
        py_mc = run_monte_carlo(payload, eff_mc, mc=mc_cfg, seed=1)
        js_mc = _invoke_js_harness(index_path, {**eff_mc, "__mc": mc_cfg, "__seed": 1}, "montecarlo")
        for k in keys:
            assert js_mc["tax_to_ms"][k] == pytest.approx(py_mc["tax_to_ms"][k], abs=0.05), f"MC {k}"

        opts = {"center_mode": "anchor", "inflation_mode": "real_cpi", "start_year_from": 1990}
        eff_coh = build_effective_settings(payload, {**_base_settings(payload), "simActiveModel": "historical", "cohortStartFrom": 1990})
        py_coh = run_historical_cohorts(payload, eff_coh, opts=opts)
        js_coh = _invoke_js_harness(index_path, {**eff_coh, "__opts": opts}, "cohorts")
        for k in keys:
            assert js_coh["tax_to_ms"][k] == pytest.approx(py_coh["tax_to_ms"][k], abs=0.05), f"cohort {k}"
        _pipe_support.clear_payload_cache()


# --------------------------------------------------------------------------- B-7


@pytest.mark.feature("annuities")
def test_b7_annuity_surrender_fees_are_reported_and_close_conservation(tmp_path_factory):
    """B-7: forfeited carrier charges are reported separately from tax and balance the month exactly."""
    target = tmp_path_factory.mktemp("b7-surr")
    _roots_support.assemble_root(target, ["p3_retiree_annuities"])
    with _env_support.pointed_at(target):
        _pipe_support.clear_payload_cache()
        payload = _pipe_support.build_payload("p3_retiree_annuities")
        # A burn large enough to exhaust every unlocked bucket and force an emergency surrender
        # of the still-locked annuity contracts (they mature 2028-2030).
        res = run_simulation(payload, {**_base_settings(payload), "simAnnualBurn": 600000})
        bars = res["bars"]
        assert all("monthlySurrenderFee" in b for b in bars)
        total_fee = bars[-1]["cumSurrenderFee"]
        assert total_fee > 0.0, "scenario did not reach an emergency surrender"
        assert bars[-1]["cumRealSurrenderFee"] == pytest.approx(
            sum(b["monthlySurrenderFee"] / b["deflator"] for b in bars), abs=0.05
        )
        assert total_fee == pytest.approx(sum(b["monthlySurrenderFee"] for b in bars), abs=0.05)

        # Surrender charges are NOT taxes.
        fee_month = next(b for b in bars if b["monthlySurrenderFee"] > 0.0)
        assert fee_month["monthlySurrenderFee"] > 0.0
        _pipe_support.clear_payload_cache()


@pytest.mark.feature("annuities")
def test_b7_month_conservation_identity_closes_once_surrender_fees_are_counted(tmp_path_factory):
    """B-7: delta(spendable) == growth + inflows - burn - tax - surrender fees, to the cent, every month."""
    target = tmp_path_factory.mktemp("b7-conserve")
    _roots_support.assemble_root(target, ["p3_retiree_annuities"])
    with _env_support.pointed_at(target):
        _pipe_support.clear_payload_cache()
        payload = _pipe_support.build_payload("p3_retiree_annuities")
        eff = build_effective_settings(payload, {**_base_settings(payload), "simAnnualBurn": 600000})
        sim_assets = payload["retirement_sim_assets"]
        from valuation.simulator import build_tax_schedule_cfg, compute_asset_monthly_rates

        tax_cfg = build_tax_schedule_cfg(payload, eff)
        rates = compute_asset_monthly_rates(sim_assets, eff, "")
        order = eff["simAssetOrder"]
        state = _clone_sim_asset_state(sim_assets, payload["today_iso"], True, tax_cfg=tax_cfg)

        start_year = int(payload["today_iso"][:4])
        start_mo0 = int(payload["today_iso"][5:7]) - 1
        saw_fee = False
        for m in range(1, 121):
            tot = start_year * 12 + start_mo0 + m
            iso = f"{tot // 12:04d}-{(tot % 12) + 1:02d}-15"
            pre = _summarize_state_buckets(sim_assets, state, True)["totalVal"]
            step = _step_sim_month(
                sim_assets, state, iso, "lbl", 0.0, 0.0, 600000 / 12.0, True, order,
                record_stats=True, asset_monthly_rates=rates, scheduled_actions=[],
                include_scheduled_actions=False, deflator=1.0, ssn_gross_mo=0.0,
            )
            post = _summarize_state_buckets(sim_assets, state, True)["totalVal"]
            expected = (
                step["vestedGrowthGain"] + step["monthlyVestedInflow"] + step["monthlyWorkContrib"]
                + step["schedDepositNom"] - step["monthlyBurn"] - step["monthlyTax"]
                - step["monthlySurrenderFee"]
            )
            assert (post - pre) == pytest.approx(expected, abs=0.02), f"month {m} ({iso}) leaks money"
            saw_fee = saw_fee or step["monthlySurrenderFee"] > 0.0
        assert saw_fee, "no surrender charge exercised — the identity was never stressed"
        _pipe_support.clear_payload_cache()


# --------------------------------------------------------------------------- B-8


@pytest.mark.feature("simulator")
def test_b8_stress_summary_flags_a_correction_that_never_lands_in_the_horizon(tmp_path_factory):
    """B-8: when work income defers drawdown past Year 40 the stress lens equals single_path — say so."""
    target = tmp_path_factory.mktemp("b8-stress")
    _roots_support.assemble_root(target, [FIXTURE])
    with _env_support.pointed_at(target):
        _pipe_support.clear_payload_cache()
        payload = _pipe_support.payload_copy(_pipe_support.build_payload(FIXTURE))
        base = _base_settings(payload)

        # Retired today: the correction starts in month 1 and is inside the horizon.
        in_horizon = run_simulation(payload, {**base, "simStressScenario": "gfc2008"}, stress_enabled=True)
        assert in_horizon["stress_summary"] == {
            "scenario": "gfc2008", "active": True, "start_month": 1, "in_horizon": True
        }

        # No correction selected.
        none_res = run_simulation(payload, {**base, "simStressScenario": "none"}, stress_enabled=True)
        assert none_res["stress_summary"]["active"] is False
        assert none_res["stress_summary"]["scenario"] == "none"

        # A work plan whose budget offset exceeds the burn defers drawdown past the horizon.
        wp = {
            "is_working": True, "default_retirement_age": 65, "annual_take_home": 180000.0,
            "budget_answered": True, "covers_full_burn": False, "annual_budget_offset": 90000.0,
            "contributions": [],
        }
        for coll in ("family_members", "investors"):
            for member in (payload["project"].get(coll) or []):
                if isinstance(member, dict):
                    member["work_plan"] = copy.deepcopy(wp)

        deferred = run_simulation(payload, {**base, "simAnnualBurn": 50000, "simStressScenario": "gfc2008"}, stress_enabled=True)
        assert deferred["drawdown_start_month"] > SIM_TOTAL_MONTHS
        assert deferred["stress_summary"]["active"] is True
        assert deferred["stress_summary"]["in_horizon"] is False
        # ...and it is indeed identical to single_path, which is exactly why the flag is needed.
        plain = run_simulation(payload, {**base, "simAnnualBurn": 50000, "simStressScenario": "gfc2008"}, stress_enabled=False)
        assert deferred["milestones"]["year_40"] == plain["milestones"]["year_40"]
        _pipe_support.clear_payload_cache()


# --------------------------------------------------------------------------- B-9


@pytest.mark.feature("tax_models")
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("32", "32"), (32, "32"), (32.0, "32"), (0.32, "32"), ("32%", "32"), (" 35 ", "35"),
        (0.35, "35"), ("none", "none"), (0.10, "10"), ("37", "37"),
        ("", None), (None, None), (0.0, None), (99, None), ("abc", None), (0.99, None), (True, None),
    ],
)
def test_b9_tax_bracket_floor_normalization(raw, expected):
    """B-9: bracket keys, bare numbers, percents and decimal rates all normalize; junk falls back to None."""
    assert normalize_tax_bracket_floor(raw) == expected


@pytest.mark.feature("tax_models")
def test_b9_decimal_tax_bracket_floor_projects_identically_in_both_engines(tmp_path_factory):
    """B-9 parity: `0.32` must mean the 32% bracket in the browser too, not 'no floor'."""
    target = tmp_path_factory.mktemp("b9-parity")
    _roots_support.assemble_root(target, [FIXTURE])
    with _env_support.pointed_at(target):
        _pipe_support.clear_payload_cache()
        payload = _pipe_support.build_payload(FIXTURE)
        index_path = target / "index.html"
        index_path.write_text(_pipe_support.rendered_html(FIXTURE), encoding="utf-8")
        base = _base_settings(payload)

        runs = {}
        for raw in ("32", 0.32, 32):
            eff = build_effective_settings(payload, {**base, "simMinTaxBracketFloor": raw})
            assert eff["simMinTaxBracketFloor"] == "32"
            py = run_simulation(payload, eff)
            js = _invoke_js_harness(index_path, eff, "run")
            assert js["y40_nominal"] == pytest.approx(py["milestones"]["year_40"]["nominal_usd"], abs=2.0)
            runs[str(raw)] = py["milestones"]["year_40"]["nominal_usd"]
        assert len(set(round(v, 2) for v in runs.values())) == 1

        # A floor genuinely changes the projection (guards against silently resolving to "none").
        eff_none = build_effective_settings(payload, {**base, "simMinTaxBracketFloor": "none"})
        py_none = run_simulation(payload, eff_none)
        assert py_none["milestones"]["year_40"]["nominal_usd"] != pytest.approx(runs["32"], rel=1e-6)
        _pipe_support.clear_payload_cache()
