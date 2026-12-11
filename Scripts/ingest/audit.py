#!/usr/bin/env python3
"""
Pessimistic statement audit helpers & universal accounting/continuity invariants.

Universal invariants (`audit_universal_invariants`) apply to every plugin:
  - Non-zero `reported_total` with zero extracted positions/sources
  - Sharp drops in `cost_basis` coverage or position count vs. prior SQLite snapshots

Institution-specific text/layout/language checks live in each plugin's `audit(stmt, ctx)`
method, optionally delegating to `audit_text_statement(...)` with that institution's own
known section totals, boilerplate exclusions, and suspicious-language rules so clean
statements pass with zero false positives.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Sequence

from ingest.errors import IngestDiagnostic
from ingest.models import ParsedStatement

DEFAULT_SUSPICIOUS_LANGUAGE_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("CORPORATE_ACTION", re.compile(r"\b(?:spin[-\s]?off|spinoff|merger|tender\s+offer|reverse\s+split|stock\s+split|ticker\s+change|symbol\s+change|reorganization|delisted)\b", re.IGNORECASE)),
    ("ACCOUNT_STATUS_OR_TRANSFER", re.compile(r"\b(?:account\s+closed|frozen|restricted|rollover|in[-\s]?plan\s+conversion|direct\s+transfer|acat\s+transfer|liquidation|termination)\b", re.IGNORECASE)),
    ("MARGIN_OR_COLLATERAL", re.compile(r"\b(?:margin\s+call|collateral|pledged\s+asset|debit\s+balance|forced\s+sale)\b", re.IGNORECASE)),
    ("VALUATION_OR_FEE_CAVEAT", re.compile(r"\b(?:surrender\s+charge|market\s+value\s+adjustment|mva\s+applied|forfeited|unpriced|price\s+unavailable|estimated\s+value|manual\s+adjustment|held\s+outside)\b", re.IGNORECASE)),
)

DEFAULT_UNHANDLED_PRODUCT_RE = re.compile(
    r"\b("
    r"options?|certificates?\s+of\s+deposit|brokered\s+cds?|structured\s+notes?|"
    r"alternative\s+investments?|private\s+equity|hedge\s+funds?|crypto(?:currency)?|"
    r"digital\s+assets?|commodit(?:y|ies)|precious\s+metals?|margin\s+(?:balance|loan|debt)|"
    r"short\s+positions?|assets?\s+held\s+outside|espp|iso\s+options?|nso\s+options?|"
    r"warrants?|preferred\s+stocks?|foreign\s+currency|futures"
    r")\b",
    re.IGNORECASE,
)

DEFAULT_TOTAL_SECTION_LINE_RE = re.compile(
    r"^\s*(Total\s+[A-Za-z][A-Za-z0-9 &/,()'-]{2,48}?)(?:\s{2,}|\s+\$?[\d,]+(?:\.\d+)?|$)",
    re.IGNORECASE,
)

DEFAULT_HOLDING_ROW_LIKE_RE = re.compile(
    r"^[A-Z][A-Za-z0-9 .,&/'()-]{2,48}\s+\$?[\d,]+(?:\.\d{1,6})?\s+\$?[\d,]+\.\d{2,4}\s+\$?[\d,]+\.\d{2}\b"
)

DEFAULT_BOILERPLATE_SKIP_RE = re.compile(
    r"^\s*(?:Page\s+\d+|Opening\s+value|Closing\s+value|Total\s+|Subtotal|Net\s+|"
    r"DESCRIPTION\b|Account\s+Summary|Asset\s+Allocation|Activity\s+detail|Cash\s+flow|Statement\s+period|"
    r"Deposits\b|Withdrawals\b|Dividends\b|Interest\b|Market\s+appreciation|Change\s+in\s+value|"
    r"Beginning\s+value|Ending\s+value)",
    re.IGNORECASE,
)


def _norm_num_tokens(stmt: ParsedStatement) -> set[str]:
    tokens: set[str] = set()
    for p in stmt.positions:
        if p.symbol_or_code:
            tokens.add(p.symbol_or_code.strip().upper())
        for val in (p.market_value, p.quantity, p.stmt_price, p.cost_basis, p.surrender_value):
            if val is not None:
                tokens.add(f"{float(val):.2f}")
                tokens.add(f"{float(val):,.2f}")
                tokens.add(f"{float(val):.4f}")
                tokens.add(f"{float(val):,.4f}")
                if float(val).is_integer():
                    tokens.add(str(int(float(val))))
                    tokens.add(f"{int(float(val)):,}")
    for tr in stmt.gsu_tranches:
        if tr.grant_id:
            tokens.add(tr.grant_id.strip().upper())
        for val in (tr.total_qty, tr.orig_qty, tr.deus):
            tokens.add(f"{float(val):.2f}")
            tokens.add(f"{float(val):,.2f}")
    return tokens


def _line_is_already_explained(line: str, stmt: ParsedStatement, known_tokens: set[str]) -> bool:
    up = line.upper()
    for tok in known_tokens:
        if len(tok) >= 3 and tok in up:
            return True
    for adj in stmt.adjustments:
        if adj.adj_type and "SPLIT" in adj.adj_type.upper() and ("SPLIT" in up or "REV SPLIT" in up):
            return True
    return False


def add_diagnostic_unique(
    ctx: Any,
    *,
    severity: str,
    code: str,
    message: str,
    plugin_id: str | None,
    page_number: int | None = None,
    excerpt: str | None = None,
) -> None:
    if any(
        d.code == code and d.page_number == page_number and d.message == message
        for d in ctx.diagnostics
    ):
        return
    ctx.diagnostics.append(
        IngestDiagnostic(
            severity=severity,
            code=code,
            message=message,
            plugin_id=plugin_id,
            file_path=ctx.rel_path or str(ctx.file_path),
            page_number=page_number,
            excerpt=excerpt[:280] if excerpt else None,
        )
    )


def audit_universal_invariants(
    ctx: Any,
    stmt: ParsedStatement,
    *,
    plugin_id: str | None = None,
    db: Any | None = None,
) -> list[IngestDiagnostic]:
    """
    Runs universal, institution-agnostic audit invariants:
      1) `reported_total > 0` yet zero positions/tax_sources extracted
      2) Historical DB continuity checks (`cost_basis` coverage drop or sharp position drop)
    """
    if stmt.reported_total is not None and float(stmt.reported_total) > 0.01 and not stmt.positions and not stmt.tax_sources:
        add_diagnostic_unique(
            ctx,
            severity="FLAG",
            code="EMPTY_POSITIONS_NONZERO_TOTAL",
            message=(
                f"Statement reports total ${float(stmt.reported_total):,.2f} "
                f"but zero positions were extracted."
            ),
            plugin_id=plugin_id,
            page_number=1,
        )

    if db is not None and stmt.account_id and stmt.positions:
        try:
            prev_row = db.conn.execute(
                """
                SELECT MAX(as_of_date) AS prev_dt
                  FROM position_snapshots
                 WHERE account_id = ? AND as_of_date < ?
                """,
                (stmt.account_id, stmt.as_of_date),
            ).fetchone()
            prev_dt = prev_row["prev_dt"] if prev_row else None
            if prev_dt:
                prev_snaps = db.conn.execute(
                    """
                    SELECT ps.security_id, ps.stmt_market_value, ps.cost_basis, s.asset_class
                      FROM position_snapshots ps
                      JOIN securities s ON s.security_id = ps.security_id
                     WHERE ps.account_id = ? AND ps.as_of_date = ? AND ps.status = 'OPEN'
                    """,
                    (stmt.account_id, prev_dt),
                ).fetchall()
                if prev_snaps:
                    prev_eq = [r for r in prev_snaps if r["asset_class"] in ("EQUITY", "ETF", "MUTUAL_FUND")]
                    prev_cb_cnt = sum(1 for r in prev_eq if r["cost_basis"] is not None)
                    cur_eq = [p for p in stmt.positions if p.asset_class in ("EQUITY", "ETF", "MUTUAL_FUND")]
                    cur_cb_cnt = sum(1 for p in cur_eq if p.cost_basis is not None)
                    if prev_eq and prev_cb_cnt >= max(1, len(prev_eq) // 2) and cur_eq and cur_cb_cnt == 0:
                        add_diagnostic_unique(
                            ctx,
                            severity="FLAG",
                            code="COST_BASIS_COVERAGE_DROP",
                            message=(
                                f"Account {stmt.account_id} had cost basis on {prev_cb_cnt}/{len(prev_eq)} equity/fund "
                                f"holdings as of {prev_dt}, but 0/{len(cur_eq)} on {stmt.as_of_date}."
                            ),
                            plugin_id=plugin_id,
                        )

                    prev_cnt = len(prev_snaps)
                    cur_cnt = len(stmt.positions)
                    if prev_cnt >= 4 and cur_cnt <= max(1, prev_cnt // 2):
                        add_diagnostic_unique(
                            ctx,
                            severity="FLAG",
                            code="POSITION_COUNT_DROP",
                            message=(
                                f"Account {stmt.account_id} position count dropped sharply from {prev_cnt} "
                                f"({prev_dt}) to {cur_cnt} ({stmt.as_of_date})."
                            ),
                            plugin_id=plugin_id,
                        )
        except Exception:
            pass

    return list(ctx.diagnostics)


def audit_text_statement(
    ctx: Any,
    stmt: ParsedStatement,
    *,
    plugin_id: str | None,
    known_total_patterns: Sequence[re.Pattern[str]] = (),
    unhandled_product_pattern: re.Pattern[str] | None = DEFAULT_UNHANDLED_PRODUCT_RE,
    ignored_product_line_patterns: Sequence[re.Pattern[str]] = (),
    suspicious_rules: Sequence[tuple[str, re.Pattern[str]]] = DEFAULT_SUSPICIOUS_LANGUAGE_RULES,
    ignored_suspicious_line_patterns: Sequence[re.Pattern[str]] = (),
    holding_row_pattern: re.Pattern[str] | None = DEFAULT_HOLDING_ROW_LIKE_RE,
    ignored_holding_line_patterns: Sequence[re.Pattern[str]] = (),
    boilerplate_skip_patterns: Sequence[re.Pattern[str]] = (DEFAULT_BOILERPLATE_SKIP_RE,),
    skip_after_section_patterns: Sequence[re.Pattern[str]] = (),
) -> list[IngestDiagnostic]:
    """
    Reusable parameterized text/PDF audit helper called by individual plugins from `audit(stmt, ctx)`.
    Each plugin supplies its own known section totals and institution-specific benign line exclusions
    so only genuine anomalies or unrecognized sections emit `FLAG` diagnostics.
    """
    ext = ctx.file_path.suffix.lower() if ctx.file_path else ""
    is_text_doc = bool(ctx.pages is not None or ext in (".pdf", ".txt", ".csv", ".tsv"))
    pages = ctx.pages if ctx.pages is not None else ([ctx.full_text] if is_text_doc else [])
    if not is_text_doc or not pages:
        return list(ctx.diagnostics)

    known_tokens = _norm_num_tokens(stmt)
    seen_suspicious_codes: set[tuple[str, int]] = set()
    seen_sections: set[str] = set()
    unconsumed_samples: list[tuple[int, str]] = []

    for page_idx, page_txt in enumerate(pages, start=1):
        skip_holding_scan_for_page = False
        for raw_line in page_txt.splitlines():
            line = raw_line.strip()
            if not line:
                continue

            if skip_after_section_patterns and any(p.search(line) for p in skip_after_section_patterns):
                skip_holding_scan_for_page = True

            # 1. Unhandled `Total <Section>` lines
            tm = DEFAULT_TOTAL_SECTION_LINE_RE.match(line)
            if tm:
                sec_label = re.sub(r"\s+", " ", tm.group(1)).strip()
                if not any(p.match(sec_label) for p in known_total_patterns):
                    norm_sec = sec_label.lower()
                    if norm_sec not in seen_sections:
                        seen_sections.add(norm_sec)
                        add_diagnostic_unique(
                            ctx,
                            severity="FLAG",
                            code="UNHANDLED_SECTION",
                            message=f"Detected potentially unhandled statement section '{sec_label}' on page {page_idx}.",
                            plugin_id=plugin_id,
                            page_number=page_idx,
                            excerpt=line,
                        )

            # 2. Unhandled product category headings / summary rows
            if unhandled_product_pattern is not None:
                pm = unhandled_product_pattern.search(line)
                if (
                    pm
                    and not any(p.search(line) for p in ignored_product_line_patterns)
                    and not _line_is_already_explained(line, stmt, known_tokens)
                ):
                    if len(line) <= 90 or re.search(r"\$?[\d,]+\.\d{2}\b", line):
                        prod = pm.group(1).strip()
                        prod_key = f"prod:{prod.lower()}"
                        if prod_key not in seen_sections:
                            seen_sections.add(prod_key)
                            add_diagnostic_unique(
                                ctx,
                                severity="FLAG",
                                code="UNHANDLED_PRODUCT_CATEGORY",
                                message=f"Detected unrecognized product/category mention '{prod}' on page {page_idx}.",
                                plugin_id=plugin_id,
                                page_number=page_idx,
                                excerpt=line,
                            )

            # 3. Suspicious language / footnote scanner
            if not any(p.search(line) for p in ignored_suspicious_line_patterns):
                for rule_code, pat in suspicious_rules:
                    if pat.search(line) and not _line_is_already_explained(line, stmt, known_tokens):
                        key = (rule_code, page_idx)
                        if key not in seen_suspicious_codes:
                            seen_suspicious_codes.add(key)
                            add_diagnostic_unique(
                                ctx,
                                severity="FLAG",
                                code=f"SUSPICIOUS_{rule_code}",
                                message=f"Suspicious statement language ({rule_code.lower().replace('_', ' ')}) on page {page_idx}.",
                                plugin_id=plugin_id,
                                page_number=page_idx,
                                excerpt=line,
                            )

            # 4. Unconsumed holding-like numeric row
            if (
                not skip_holding_scan_for_page
                and holding_row_pattern is not None
                and not any(p.match(line) for p in boilerplate_skip_patterns)
                and not any(p.search(line) for p in ignored_holding_line_patterns)
                and holding_row_pattern.match(line)
                and not _line_is_already_explained(line, stmt, known_tokens)
            ):
                if len(unconsumed_samples) < 3:
                    unconsumed_samples.append((page_idx, line))

    for pno, sample_ln in unconsumed_samples:
        add_diagnostic_unique(
            ctx,
            severity="FLAG",
            code="UNCONSUMED_HOLDING_LINE",
            message=f"Holding-like numeric row on page {pno} was not claimed by any parsed position.",
            plugin_id=plugin_id,
            page_number=pno,
            excerpt=sample_ln,
        )

    return list(ctx.diagnostics)


def compute_diagnostic_signature(plugin_id: str | None, diagnostics: list[IngestDiagnostic] | list[dict[str, Any]]) -> str:
    """Computes a deterministic hash over plugin_id + diagnostic codes/messages/excerpts."""
    norm: list[dict[str, Any]] = []
    for d in diagnostics:
        if isinstance(d, dict):
            norm.append({
                "severity": str(d.get("severity") or ""),
                "code": str(d.get("code") or ""),
                "message": str(d.get("message") or ""),
                "page": d.get("page_number"),
                "excerpt": str(d.get("excerpt") or ""),
            })
        else:
            norm.append({
                "severity": str(d.severity),
                "code": str(d.code),
                "message": str(d.message),
                "page": d.page_number,
                "excerpt": str(d.excerpt or ""),
            })
    norm.sort(key=lambda x: (x["severity"], x["code"], x["page"] or 0, x["message"]))
    raw = json.dumps({"plugin_id": plugin_id or "", "diagnostics": norm}, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def serialize_diagnostics(diagnostics: list[IngestDiagnostic]) -> list[dict[str, Any]]:
    return [
        {
            "severity": d.severity,
            "code": d.code,
            "message": d.message,
            "plugin_id": d.plugin_id,
            "file_path": d.file_path,
            "page_number": d.page_number,
            "excerpt": d.excerpt,
        }
        for d in diagnostics
    ]
