#!/usr/bin/env python3
"""Morgan Stanley at Work Unvested GSU Schedule Statement Ingestion Plugin."""

from __future__ import annotations

import re

from ingest.audit import audit_text_statement
from ingest.errors import StatementParseError
from ingest.framework import IngestContext, StatementPlugin
from ingest.models import ParsedStatement
from ingest.morgan_stanley import parse_ms_unvested_gsu

_MS_UNV_KNOWN_TOTALS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^total\b", re.IGNORECASE),
)

_MS_UNV_IGNORED_SUSPICIOUS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bRestricted\s+Shares\s+Vesting\b", re.IGNORECASE),
    re.compile(r"\bRestricted\s+(?:Stock|Shares)\b", re.IGNORECASE),
)


class MorganStanleyUnvestedPlugin(StatementPlugin):
    plugin_id = "morgan_stanley_unvested"
    institution_name = "Morgan Stanley"
    supported_extensions = (".pdf",)

    def detect(self, ctx: IngestContext) -> float:
        pages = ctx.pages or []
        if not pages:
            return 0.0
        head = "\n".join(pages[:3])
        if "Restricted Shares Vesting" in head and "Employee Grant" in head:
            return 0.99
        return 0.0

    def parse(self, ctx: IngestContext) -> ParsedStatement:
        pages = ctx.pages or []
        if not pages:
            raise StatementParseError(
                "Cannot parse empty PDF pages for Morgan Stanley unvested GSU statement.",
                plugin_id=self.plugin_id,
                file_path=ctx.file_path,
            )
        try:
            return parse_ms_unvested_gsu(pages, ctx.cfg)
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
            known_total_patterns=_MS_UNV_KNOWN_TOTALS,
            ignored_suspicious_line_patterns=_MS_UNV_IGNORED_SUSPICIOUS,
            holding_row_pattern=None,
        )
