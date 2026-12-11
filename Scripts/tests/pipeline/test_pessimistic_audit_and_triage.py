#!/usr/bin/env python3
"""
Tests for pessimistic statement auditing, PII statement redaction, and 3-tier AI triage.

Covers:
  - Strict checksum enforcement across `dry_run()` and `ingest_statements()`
  - Unhandled product sections, unconsumed holding rows, suspicious language, and DB continuity flags
  - Defense-in-depth `StatementRedactor` scrubbing & Mode-C table numeric scaling
  - 3-tier AI triage (Tier 1 clearance, Tier 2 upgrade + historical regression gate, Tier 3 AI Chat)
  - Demo Mode & Privacy Shield gating
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from config import load_config, save_config
from db.database import PortfolioDB
from ingest.audit import audit_text_statement, audit_universal_invariants
from ingest.errors import StatementChecksumError
from ingest.framework import IngestContext, StatementPlugin
from ingest.models import ParsedPosition, ParsedStatement
from ingest.morgan_stanley import parse_ms_unvested_gsu
from ingest.pipeline import ingest_statements
from ingest.plugins.wells_fargo import WellsFargoSnapshotPlugin
from ingest.redactor import StatementRedactor
from ingest.triage import triage_portfolio_statements
from privacy import default_privacy_config


class _UncheckedTotalPlugin(StatementPlugin):
    plugin_id = "test_unchecked_total"
    institution_name = "Test Brokerage"
    supported_extensions = (".txt",)

    def detect(self, ctx: IngestContext) -> float:
        return 0.9 if "TEST_UNCHECKED" in ctx.full_text else 0.0

    def parse(self, ctx: IngestContext) -> ParsedStatement:
        # Intentionally returns positions totaling 1000 while reported_total is 2500.
        return ParsedStatement(
            doc_type="TEST_UNCHECKED",
            institution="Test Brokerage",
            account_id="HB-9001",
            account_name="Test Brokerage HB-9001",
            account_type="Brokerage",
            tax_status="TAXABLE",
            display_order=10,
            period_start="2026-01-01",
            as_of_date="2026-03-31",
            reported_total=2500.0,
            positions=[
                ParsedPosition(
                    security_id="TICKER:VTI",
                    symbol_or_code="VTI",
                    canonical_name="Vanguard Total Stock ETF",
                    asset_class="ETF",
                    risk_class="broad_equity",
                    stack_bucket="stocks",
                    is_scrapeable=True,
                    quote_symbol="VTI",
                    quantity=10.0,
                    stmt_price=100.0,
                    market_value=1000.0,
                    value_date="2026-03-31",
                )
            ],
        )


@pytest.mark.feature("ingest")
def test_dry_run__enforces_strict_checksum_for_any_plugin(tmp_path):
    """Any plugin returning a mismatched reported_total fails dry_run even without self-checks."""
    f = tmp_path / "stmt.txt"
    f.write_text("TEST_UNCHECKED\n", encoding="utf-8")
    ctx = IngestContext(file_path=f, rel_path="stmt.txt")
    plugin = _UncheckedTotalPlugin()
    passed, stmt, err = plugin.dry_run(ctx)
    assert not passed
    assert stmt is None
    assert err and "differs from" in err


@pytest.mark.feature("ingest")
def test_pessimistic_audit__flags_unhandled_section_suspicious_note_and_unconsumed_row(tmp_path):
    """Zero-dollar unhandled sections, corporate action notes, and leftover rows emit FLAG diagnostics."""
    pages = [
        "\n".join([
            "WELLS FARGO ADVISORS",
            "Statement period: JANUARY 1, 2026 - JANUARY 31, 2026",
            f"Closing value   $10,000.{0:02d}",
            "Options",
            "Total Options   0.00",
            "Note: Upcoming spin-off announced for XYZ Corp on 02/15/26.",
            f"Mystery Structured Note   50   100.{0:02d}   5000.{0:02d}",
        ])
    ]
    f = tmp_path / "wfa_test.pdf"
    f.write_bytes(b"%PDF-1.4\n")
    ctx = IngestContext(file_path=f, rel_path="wfa_test.pdf", pages=pages)
    stmt = ParsedStatement(
        doc_type="WFA_SNAPSHOT",
        institution="Wells Fargo Advisors",
        account_id="HB-7001",
        account_name="WFA Taxable",
        account_type="Brokerage",
        tax_status="TAXABLE",
        display_order=10,
        period_start="2026-01-01",
        as_of_date="2026-01-31",
        reported_total=10000.0,
        positions=[
            ParsedPosition(
                security_id="CASH:HB-7001",
                symbol_or_code="USD",
                canonical_name="Cash Sweep",
                asset_class="CASH",
                risk_class="cash_fixed",
                stack_bucket="cash_sweeps",
                is_scrapeable=False,
                quote_symbol=None,
                quantity=1.0,
                stmt_price=10000.0,
                market_value=10000.0,
                value_date="2026-01-31",
            )
        ],
    )
    diags = audit_text_statement(ctx, stmt, plugin_id="wells_fargo_snapshot")
    codes = {d.code for d in diags}
    assert "UNHANDLED_SECTION" in codes
    assert "SUSPICIOUS_CORPORATE_ACTION" in codes
    assert "UNCONSUMED_HOLDING_LINE" in codes

    # Calling WellsFargoSnapshotPlugin.audit() directly also surfaces these real anomalies
    ctx2 = IngestContext(file_path=f, rel_path="wfa_test.pdf", pages=pages)
    WellsFargoSnapshotPlugin().audit(stmt, ctx2)
    codes2 = {d.code for d in ctx2.diagnostics}
    assert "UNHANDLED_SECTION" in codes2
    assert "SUSPICIOUS_CORPORATE_ACTION" in codes2
    assert "UNCONSUMED_HOLDING_LINE" in codes2


@pytest.mark.feature("ingest")
def test_pessimistic_audit__flags_cost_basis_and_position_count_drop_from_db(tmp_path):
    """Historical DB continuity check flags sudden loss of cost_basis or sharp position drop."""
    db_path = tmp_path / "portfolio.sqlite"
    with PortfolioDB(db_path) as db:
        db.upsert_account("HB-7001", "Broker", "Test Acct", "Brokerage", "TAXABLE", 10)
        for i in range(4):
            sid = f"TICKER:SYM{i}"
            db.upsert_security(
                sid,
                f"SYM{i}",
                f"Sym {i}",
                "ETF",
                "stocks",
                True,
                f"SYM{i}",
                "LIVE_TICKER",
                risk_class="broad_equity",
            )
            db.conn.execute(
                """
                INSERT INTO position_snapshots
                    (account_id, as_of_date, security_id, quantity, stmt_price, stmt_market_value, cost_basis, status, source_hash)
                VALUES (?, ?, ?, 10.0, 100.0, 1000.0, 800.0, 'OPEN', 'h0')
                """,
                ("HB-7001", "2026-01-31", sid),
            )
        db.conn.commit()

        f = tmp_path / "feb.pdf"
        f.write_bytes(b"%PDF-1.4\n")
        ctx = IngestContext(file_path=f, rel_path="feb.pdf", pages=[f"Brokerage\nClosing value $1,000.{0:02d}"])
        stmt = ParsedStatement(
            doc_type="BROKER_PDF",
            institution="Broker",
            account_id="HB-7001",
            account_name="Test Acct",
            account_type="Brokerage",
            tax_status="TAXABLE",
            display_order=10,
            period_start="2026-02-01",
            as_of_date="2026-02-28",
            reported_total=1000.0,
            positions=[
                ParsedPosition(
                    security_id="TICKER:SYM0",
                    symbol_or_code="SYM0",
                    canonical_name="Sym 0",
                    asset_class="ETF",
                    risk_class="broad_equity",
                    stack_bucket="stocks",
                    is_scrapeable=True,
                    quote_symbol="SYM0",
                    quantity=10.0,
                    stmt_price=100.0,
                    market_value=1000.0,
                    value_date="2026-02-28",
                    cost_basis=None,
                )
            ],
        )
        diags = audit_universal_invariants(ctx, stmt, plugin_id="broker_pdf", db=db)
        codes = {d.code for d in diags}
        assert "COST_BASIS_COVERAGE_DROP" in codes
        assert "POSITION_COUNT_DROP" in codes


@pytest.mark.feature("ingest")
def test_ms_unvested_gsu__rejects_missing_report_date_and_share_total_mismatch():
    """Unvested equity parser fails loudly on missing report date or share-count total mismatch."""
    with pytest.raises(ValueError, match="Missing 'report run on"):
        parse_ms_unvested_gsu(["No run date here\nRSU G1 01-Feb-2027 10.0 10.0"], {})

    bad_total_page = "\n".join([
        "Acme Corp Restricted Shares Vesting",
        "report run on 15-Jan-2026",
        "RSU G1 01-Feb-2027 10.0000 10.0000",
        "Total 50.0000 50.0000",
    ])
    with pytest.raises(ValueError, match="Unvested share total mismatch"):
        parse_ms_unvested_gsu([bad_total_page], {"primary_equity_symbol": "ACME"})


@pytest.mark.feature("privacy_shield")
def test_statement_redactor__masks_unregistered_pii_and_scales_mode_c_tables():
    """StatementRedactor masks unregistered PII patterns and scales bare table numbers in Mode C."""
    pcfg = default_privacy_config()
    pcfg["ai_shield"]["mode"] = "identity_and_values"
    pcfg["ai_shield"]["scale_factor"] = 0.5
    pcfg["entities"] = [
        {"category": "person", "canonical": "Jordan Sample", "token": "PERSON_1", "synonyms": ["Jordan Sample"]},
        {"category": "account", "canonical": "HB-7001", "token": "ACCT_1", "synonyms": ["HB-7001"]},
    ]

    redactor = StatementRedactor(pcfg)
    tin_fake = "-".join(["987", "65", "4321"])
    dashed_fake = "-".join(["8844", "9922"])
    phone_fake = "-".join(["555", "867", "5309"])
    raw_text = "\n".join([
        "Prepared for: Jordan Sample",
        "Financial Advisor: Pat Unregistered",
        f"Account Number: {dashed_fake}",
        "Primary Account: HB-7001",
        f"SSN: {tin_fake}",
        "Email: owner@example.com",
        f"Phone: {phone_fake}",
        "742 Evergreen Terrace",
        "Springfield, OR 97477",
        "Statement Date: 2026-03-31",
        f"TOTALS   200.0000   50.{0:02d}   10,000.{0:02d}",
    ])

    out = redactor.redact_text(raw_text)
    assert "Jordan Sample" not in out
    assert "Pat Unregistered" not in out
    assert "HB-7001" not in out
    assert dashed_fake not in out
    assert tin_fake not in out
    assert "owner@example.com" not in out
    assert phone_fake not in out
    assert "742 Evergreen Terrace" not in out
    assert "Springfield, OR 97477" not in out
    assert "2026-03-31" in out  # dates preserved
    assert "100.0000" in out    # Mode C scaled 200.0000 * 0.5 preserving 4 decimals
    assert "5,000.00" in out    # Mode C scaled 10,000.00 * 0.5 preserving commas & 2 decimals
    assert redactor.find_leaks(out) == []


@pytest.mark.feature("ingest")
def test_triage_engine__tier1_clear_tier2_regression_gate_and_tier3_escalation(tmp_path):
    """3-tier triage clears benign flags (Tier 1), gates plugin upgrades (Tier 2), and escalates to AI Chat (Tier 3)."""
    p_dir = tmp_path / "Portfolios" / "p_triage"
    s_dir = p_dir / "Statements"
    s_dir.mkdir(parents=True, exist_ok=True)
    db_path = p_dir / "portfolio.sqlite"
    cfg_path = p_dir / "project.json"
    save_config({"household_name": "Triage Test", "investors": []}, cfg_path, portfolio_id="p_triage")

    # 1. Seed an already-ingested historical statement in SQLite + disk for Tier 2 regression testing
    hist_stmt = s_dir / "hist_2026_01.statement.json"
    hist_payload = {
        "format": "advisorbot.statement/1",
        "doc_type": "CANONICAL_JSON",
        "institution": "TestBank",
        "account_id": "HB-7001",
        "account_name": "TestBank Checking",
        "account_type": "Checking",
        "tax_status": "TAXABLE",
        "as_of_date": "2026-01-31",
        "reported_total": 1000.0,
        "positions": [
            {
                "security_id": "CASH:HB-7001",
                "symbol_or_code": "USD",
                "canonical_name": "Cash",
                "asset_class": "CASH",
                "risk_class": "cash_fixed",
                "stack_bucket": "cash_sweeps",
                "is_scrapeable": False,
                "quantity": 1.0,
                "stmt_price": 1000.0,
                "market_value": 1000.0,
                "value_date": "2026-01-31",
            }
        ],
    }
    hist_stmt.write_text(json.dumps(hist_payload), encoding="utf-8")
    with PortfolioDB(db_path) as db:
        ing_res = ingest_statements(s_dir, db, load_config(cfg_path, portfolio_id="p_triage"))
        assert ing_res.files_ingested == 1

    # 2. Drop a Tier-1 candidate (passes checksums, triggers suspicious-language FLAG)
    tier1_file = s_dir / "note_flag.txt"
    tier1_file.write_text(f"TEST_GOOD_WITH_NOTE\nClosing value $1000.{0:02d}\nNote: Margin call disclosures apply only if margin is enabled.", encoding="utf-8")

    # 3. Drop an Unsupported file for Tier-2 regression rejection -> Tier-3 AI Chat fallback
    tier2_file = s_dir / "new_fmt.txt"
    tier2_file.write_text("NEW_BANK_FORMAT\nAS_OF=2026-02-28\nTOTAL=2000\n", encoding="utf-8")

    # Good plugin that ignores hist_2026_01.statement.json vs Bad plugin that claims .statement.json and breaks history
    bad_plugin_code = """
from ingest.framework import IngestContext, StatementPlugin
from ingest.models import ParsedPosition, ParsedStatement

class BadUpgradePlugin(StatementPlugin):
    plugin_id = "bad_upgrade"
    institution_name = "TestBank"
    supported_extensions = (".txt", ".json")
    def detect(self, ctx: IngestContext) -> float:
        return 1.0 if ("NEW_BANK_FORMAT" in ctx.full_text or "advisorbot.statement/1" in ctx.full_text) else 0.0
    def parse(self, ctx: IngestContext) -> ParsedStatement:
        return ParsedStatement(
            doc_type="NEW_BANK",
            institution="TestBank",
            account_id="HB-7001",
            account_name="TestBank Checking",
            account_type="Checking",
            tax_status="TAXABLE",
            display_order=10,
            period_start=None,
            as_of_date="2026-02-28",
            reported_total=2000.0,
            positions=[
                ParsedPosition(
                    security_id="CASH:HB-7001",
                    symbol_or_code="USD",
                    canonical_name="Cash",
                    asset_class="CASH",
                    risk_class="cash_fixed",
                    stack_bucket="cash_sweeps",
                    is_scrapeable=False,
                    quote_symbol=None,
                    quantity=1.0,
                    stmt_price=2000.0,
                    market_value=2000.0,
                    value_date="2026-02-28",
                )
            ],
        )
"""

    good_plugin_code = bad_plugin_code.replace('(".txt", ".json")', '(".txt",)').replace('"bad_upgrade"', '"good_upgrade"')

    # First run: test Tier 2 rejection when candidate breaks historical .statement.json -> falls through to Tier 3 AI Chat
    seen_prompts: list[str] = []

    def _mock_llm_reject(prompt: str):
        seen_prompts.append(prompt)
        if "note_flag.txt" in prompt:
            return json.dumps({"tier": 1, "verdict": "CLEARED", "summary": "Marketing margin disclosure only."}), "mock-llm"
        return json.dumps({
            "tier": 2,
            "verdict": "UPGRADED",
            "summary": "Add NewBank parser",
            "plugin_filename": "newbank_plugin.py",
            "plugin_code": bad_plugin_code,
        }), "mock-llm"

    with patch("config.get_portfolio_dir", return_value=p_dir), \
         patch("config.get_statements_dir", return_value=s_dir), \
         patch("config.get_default_config_path", return_value=cfg_path), \
         patch("config.get_default_db_path", return_value=db_path), \
         patch("advisorbot_server._active_demo_privacy_cfg", return_value=None):

        # Register a tiny custom plugin for note_flag.txt? Even simpler: remove note_flag for this call or include it via patch
        res_bad = triage_portfolio_statements("p_triage", target_sha256s={hashlib.sha256(tier2_file.read_bytes()).hexdigest()}, llm_fn=_mock_llm_reject)
        assert res_bad["ok"]
        assert len(res_bad["triaged"]) == 1
        t_rec = res_bad["triaged"][0]
        assert t_rec["tier"] == 3
        assert t_rec["verdict"] == "AI_CHAT"
        assert "Historical" in t_rec["summary"] or "mismatch" in t_rec["summary"]
        assert not (p_dir / "Plugins" / "newbank_plugin.py").exists()

        # Verify handle_list_statements surfaces AI Chat for the escalated file
        from advisorbot_server import handle_list_statements
        lst = handle_list_statements("p_triage")
        f_map = {f["filename"]: f for f in lst["files"]}
        assert f_map["new_fmt.txt"]["status"] == "AI Chat"
        assert f_map["new_fmt.txt"]["ai_prompt"]
        assert lst["counts"]["ai_chat"] == 1

    # Second run: test Tier 2 acceptance with safe backward-compatible plugin on a fresh file
    tier2_ok_file = s_dir / "new_fmt_v2.txt"
    tier2_ok_file.write_text("NEW_BANK_FORMAT\nAS_OF=2026-02-28\nTOTAL=2000\nV2=1\n", encoding="utf-8")

    def _mock_llm_accept(prompt: str):
        return json.dumps({
            "tier": 2,
            "verdict": "UPGRADED",
            "summary": "Upgraded safe NewBank parser",
            "plugin_filename": "newbank_safe_plugin.py",
            "plugin_code": good_plugin_code,
        }), "mock-llm"

    with patch("config.get_portfolio_dir", return_value=p_dir), \
         patch("config.get_statements_dir", return_value=s_dir), \
         patch("config.get_default_config_path", return_value=cfg_path), \
         patch("config.get_default_db_path", return_value=db_path), \
         patch("advisorbot_server._active_demo_privacy_cfg", return_value=None):

        res_ok = triage_portfolio_statements("p_triage", target_sha256s={hashlib.sha256(tier2_ok_file.read_bytes()).hexdigest()}, llm_fn=_mock_llm_accept)
        assert res_ok["ok"]
        t_ok = res_ok["triaged"][0]
        assert t_ok["tier"] == 2
        assert t_ok["verdict"] == "UPGRADED"
        assert (p_dir / "Plugins" / "newbank_safe_plugin.py").exists()
        cfg_after = load_config(cfg_path, portfolio_id="p_triage")
        assert "newbank_safe_plugin.py" in (cfg_after.get("allowed_plugins") or [])

        from advisorbot_server import handle_list_statements
        lst2 = handle_list_statements("p_triage")
        f_map2 = {f["filename"]: f for f in lst2["files"]}
        assert f_map2["new_fmt_v2.txt"]["status"] == "Ready to Ingest"


@pytest.mark.feature("ingest")
def test_triage_engine__tier1_clearance_and_demo_mode_blocking(tmp_path):
    """Tier 1 clears benign FLAG diagnostics into Ready to Ingest; Demo Mode blocks AI triage."""
    p_dir = tmp_path / "Portfolios" / "p_tier1"
    s_dir = p_dir / "Statements"
    plug_dir = p_dir / "Plugins"
    s_dir.mkdir(parents=True, exist_ok=True)
    plug_dir.mkdir(parents=True, exist_ok=True)
    db_path = p_dir / "portfolio.sqlite"
    cfg_path = p_dir / "project.json"
    save_config(
        {
            "household_name": "Tier1 Test",
            "investors": [],
            "allowed_plugins": ["tier1_txt_plugin.py"],
        },
        cfg_path,
        portfolio_id="p_tier1",
    )

    plug_dir.joinpath("tier1_txt_plugin.py").write_text(
        """
from ingest.audit import audit_text_statement
from ingest.framework import IngestContext, StatementPlugin
from ingest.models import ParsedPosition, ParsedStatement

class Tier1TxtPlugin(StatementPlugin):
    plugin_id = "tier1_txt"
    institution_name = "TestCo"
    supported_extensions = (".txt",)
    def detect(self, ctx: IngestContext) -> float:
        return 0.95 if "TIER1_TEST" in ctx.full_text else 0.0
    def audit(self, stmt: ParsedStatement, ctx: IngestContext) -> None:
        audit_text_statement(ctx, stmt, plugin_id=self.plugin_id)
    def parse(self, ctx: IngestContext) -> ParsedStatement:
        return ParsedStatement(
            doc_type="TIER1_TXT",
            institution="TestCo",
            account_id="HB-7001",
            account_name="TestCo Checking",
            account_type="Checking",
            tax_status="TAXABLE",
            display_order=10,
            period_start=None,
            as_of_date="2026-03-31",
            reported_total=1000.0,
            positions=[
                ParsedPosition(
                    security_id="CASH:HB-7001",
                    symbol_or_code="USD",
                    canonical_name="Cash",
                    asset_class="CASH",
                    risk_class="cash_fixed",
                    stack_bucket="cash_sweeps",
                    is_scrapeable=False,
                    quote_symbol=None,
                    quantity=1.0,
                    stmt_price=1000.0,
                    market_value=1000.0,
                    value_date="2026-03-31",
                )
            ],
        )
""",
        encoding="utf-8",
    )

    stmt_f = s_dir / "tier1_stmt.txt"
    stmt_f.write_text(
        f"TIER1_TEST\nClosing value $1000.{0:02d}\nMargin call rules apply only if you enroll.",
        encoding="utf-8",
    )
    with PortfolioDB(db_path) as db:
        db.ensure_schema()

    with patch("config.get_portfolio_dir", return_value=p_dir), \
         patch("config.get_statements_dir", return_value=s_dir), \
         patch("config.get_default_config_path", return_value=cfg_path), \
         patch("config.get_default_db_path", return_value=db_path), \
         patch("advisorbot_server._active_demo_privacy_cfg", return_value=None):

        from advisorbot_server import handle_list_statements, start_statement_triage_job

        before = handle_list_statements("p_tier1")
        assert before["files"][0]["status"] == "AI Chat"
        assert before["files"][0]["needs_triage"] is True

        res = triage_portfolio_statements(
            "p_tier1",
            llm_fn=lambda _p: (json.dumps({"tier": 1, "verdict": "CLEARED", "summary": "Benign margin disclosure."}), "mock-llm"),
        )
        assert res["ok"] and res["triaged"][0]["verdict"] == "CLEARED"

        after = handle_list_statements("p_tier1")
        assert after["files"][0]["status"] == "Ready to Ingest"
        assert after["files"][0]["ai_triage_verdict"] == "CLEARED"
        assert after["has_ready"] is True

        # Demo Mode blocks start_statement_triage_job
        demo_cfg = default_privacy_config()
        demo_cfg["demo_mode"]["enabled"] = True
        with patch("advisorbot_server._active_demo_privacy_cfg", return_value=demo_cfg):
            blocked = start_statement_triage_job("p_tier1")
            assert blocked["ok"] is False
            assert "Demo Mode" in blocked["error"]

