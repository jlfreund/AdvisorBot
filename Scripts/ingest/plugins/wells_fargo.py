#!/usr/bin/env python3
"""Wells Fargo Advisors SNAPSHOT Statement Ingestion Plugin."""

from __future__ import annotations

import re

from ingest.audit import DEFAULT_SUSPICIOUS_LANGUAGE_RULES, audit_text_statement
from ingest.errors import StatementParseError
from ingest.framework import IngestContext, StatementPlugin
from ingest.models import ParsedStatement
from ingest.wells_fargo import parse_wfa_snapshot

_WFA_KNOWN_TOTAL_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^total\s+(?:cash\s+and\s+sweep\s+balances?|bank\s+deposits?|cash\s+alternatives?)\b", re.IGNORECASE),
    re.compile(r"^total\s+(?:stocks?(?:\s+and\s+etfs?)?|stocks,\s+options\s+&\s+etfs?|equit(?:y|ies))\b", re.IGNORECASE),
    re.compile(r"^total\s+(?:open\s+end\s+)?mutual\s+funds?\b", re.IGNORECASE),
    re.compile(r"^total\s+(?:municipal\s+bonds?|fixed\s+income)\b", re.IGNORECASE),
    re.compile(r"^total\s+(?:fixed\s+annuities|indexed\s+annuities|variable\s+annuities|annuities/insurance)\b", re.IGNORECASE),
    re.compile(r"^total\s+(?:income|taxable\s+income|federally\s+tax-exempt\s+income|premiums?(?:\(s\))?)\b", re.IGNORECASE),
    re.compile(r"^total\s+(?:account\s+value|portfolio(?:\s+value)?|value|cost(?:\s+basis)?|est\.?\s+annual\s+income)\b", re.IGNORECASE),
)

_WFA_IGNORED_PRODUCT_LINES: tuple[re.Pattern[str], ...] = (
    re.compile(r"^\s*(?:Total\s+)?Stocks,\s+options\s+&\s+ETFs\b", re.IGNORECASE),
    re.compile(r"^\s*Fixed\s+income\s+securities\b", re.IGNORECASE),
    re.compile(r"\bSweep\s+option:\s*BANK\s+DEPOSIT\s+SWEEP\b", re.IGNORECASE),
    re.compile(r"\bmobile\s+deposit\b", re.IGNORECASE),
    re.compile(r"\bA\s+margin\s+loan\s+is\s+a\s+variable\s+rate\s+loan\b", re.IGNORECASE),
    re.compile(r"^\s*Cost\s+basis\s+options\b", re.IGNORECASE),
)

_WFA_IGNORED_SUSPICIOUS_LINES: tuple[re.Pattern[str], ...] = (
    re.compile(r"^Pricing\s+of\s+securities:.*liquidation\s+value", re.IGNORECASE),
    re.compile(r"\binformation\s+and\s+its\s+judgment\.\s+Such\s+estimates\b", re.IGNORECASE),
    re.compile(r"\bmember\s+firm\s+liquidation\b", re.IGNORECASE),
    re.compile(r"^This\s+statement\s+presents\s+estimated\s+unrealized\s+or\s+realized\s+gains", re.IGNORECASE),
    re.compile(r"^Sub\s+Funds\b.*\bEstimated\s+Value\b", re.IGNORECASE),
    re.compile(r"\bBANK\s+DEPOSIT\s+SWEEP\b", re.IGNORECASE),
    re.compile(r"^(?:CASH\s+MERGER|\d{2}/\d{2}\s+.*CASH\s+MERGER)\b", re.IGNORECASE),
)

_WFA_IGNORED_HOLDING_LINES: tuple[re.Pattern[str], ...] = (
    re.compile(r"^\s*(?:Stocks,\s+options\s+&\s+ETFs|Fixed\s+income\s+securities|Mutual\s+funds)\b", re.IGNORECASE),
    re.compile(r"^\s*(?:Short\s+term|Long\s+term)\b", re.IGNORECASE),
    re.compile(r"^\s*(?:BANK\s+DEPOSIT\s+SWEEP|BROKERED\s+LIQUID\s+DEPOSIT)\b", re.IGNORECASE),
    re.compile(r"\b0\.00000\s+0\.00\s+0\.00\b"),
)


class WellsFargoSnapshotPlugin(StatementPlugin):
    plugin_id = "wells_fargo_snapshot"
    institution_name = "Wells Fargo Advisors"
    supported_extensions = (".pdf",)

    def detect(self, ctx: IngestContext) -> float:
        pages = ctx.pages or []
        if not pages:
            return 0.0
        head = "\n".join(pages[:3])
        if (
            "Wells Fargo Advisors" in head
            or "WELLS FARGO" in head
            or "WFCS CUSTODIAN" in head
        ) and "ACCOUNT NUMBER:" in head:
            return 0.98
        return 0.0

    def parse(self, ctx: IngestContext) -> ParsedStatement:
        pages = ctx.pages or []
        if not pages:
            raise StatementParseError(
                "Cannot parse empty PDF pages for Wells Fargo Advisors statement.",
                plugin_id=self.plugin_id,
                file_path=ctx.file_path,
            )
        try:
            return parse_wfa_snapshot(pages, ctx.cfg)
        except Exception as exc:
            raise StatementParseError(
                str(exc),
                plugin_id=self.plugin_id,
                file_path=ctx.file_path,
            ) from exc

    def audit(self, stmt: ParsedStatement, ctx: IngestContext) -> None:
        audit_text_statement(
            ctx,
            stmt,
            plugin_id=self.plugin_id,
            known_total_patterns=_WFA_KNOWN_TOTAL_PATTERNS,
            ignored_product_line_patterns=_WFA_IGNORED_PRODUCT_LINES,
            suspicious_rules=DEFAULT_SUSPICIOUS_LANGUAGE_RULES,
            ignored_suspicious_line_patterns=_WFA_IGNORED_SUSPICIOUS_LINES,
            ignored_holding_line_patterns=_WFA_IGNORED_HOLDING_LINES,
            skip_after_section_patterns=(re.compile(r"^\s*Activity\s+detail\b", re.IGNORECASE),),
        )
