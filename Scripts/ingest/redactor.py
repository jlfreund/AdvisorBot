#!/usr/bin/env python3
"""
Defense-in-depth PII obfuscation & structural redactor for statement AI triage.

Layers statement-specific unregistered-PII scrubbing and Mode-C table numeric
scaling on top of `PrivacyTranslator` (`Scripts/privacy/translator.py`) so that
raw brokerage/annuity/grant statements never leak account numbers, TINs,
addresses, advisor/owner names, or unscaled balances to external LLMs or UI
escalation prompts.
"""

from __future__ import annotations

import re
from typing import Any

from privacy import load_privacy_config
from privacy.translator import PrivacyTranslator, build_translator

_SSN_TIN_RE = re.compile(r"\b(?:\d{3}-\d{2}-\d{4}|[Xx*]{3}-[Xx*]{2}-\d{4})\b")
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_PHONE_RE = re.compile(r"(?<!\d)(?:\+?1[-.\s]?)?\(?\d{3}\)?[-.\s]\d{3}[-.\s]\d{4}(?!\d)")
_URL_QUERY_RE = re.compile(r"(https?://[^\s?]+)\?[^\s]+")
_CITY_STATE_ZIP_RE = re.compile(r"\b[A-Z][A-Za-z .'-]{1,28},\s*[A-Z]{2}\s+\d{5}(?:-\d{4})?\b")
_STREET_ADDR_RE = re.compile(
    r"(?im)^\s*\d{1,6}\s+[A-Za-z0-9 .'-]{2,40}\s+"
    r"(?:ST|STREET|AVE|AVENUE|RD|ROAD|DR|DRIVE|LN|LANE|BLVD|BOULEVARD|CT|COURT|WAY|PL|PLACE|CIR|CIRCLE|PKWY|TER|TERRACE)\.?(?:\s+(?:APT|STE|UNIT|#)\s*[A-Za-z0-9-]+)?\s*$"
)
_PARTY_HEADER_RE = re.compile(
    r"(?im)^(\s*(?:Prepared\s+for|Account\s+Owner(?:\(s\))?|Primary\s+Owner|Joint\s+Owner|"
    r"Beneficiary|Client\s+Name|Participant|Employee\s+Name|Financial\s+Advisor|Advisor|Registered\s+Rep)\s*[:\-]\s*)(.+)$"
)
_ACCT_LABEL_ID_RE = re.compile(
    r"(?i)((?:(?:Primary|Joint|Retirement|Brokerage|Checking|Savings)?\s*Account(?:\s*(?:Number|No\.?|#|ID))?|Contract(?:\s*(?:Number|No\.?|#))?|CONTR#|Policy(?:\s*(?:Number|No\.?|#))?|Order(?:\s*(?:Number|No\.?|#))?|Plan\s*ID)\s*[:#]\s*)([A-Za-z0-9][A-Za-z0-9-]{3,})"
)
_DASHED_ACCT_RE = re.compile(r"\b\d{4}-\d{4}\b")
_LONG_DIGIT_ID_RE = re.compile(r"\b\d{7,16}\b")

# Dates / percentages / years that MUST NOT be scaled in Mode C.
_DATE_TOKEN_RE = re.compile(
    r"(?:\b\d{4}-\d{2}-\d{2}\b|\b\d{1,2}/\d{1,2}/\d{2,4}\b|\b\d{2}-[A-Za-z]{3}-\d{4}\b)"
)
_BARE_TABLE_NUM_RE = re.compile(
    r"(?<![A-Za-z0-9./-])(-?\$?\s*(?:\d{1,3}(?:,\d{3})+|\d+)\.\d{2,6})(?!\s*%)(?![A-Za-z0-9./-])"
)
_DOLLAR_INT_RE = re.compile(r"(-?\$\s*(?:\d{1,3}(?:,\d{3})+|\d+))(?!\.\d)(?![A-Za-z0-9])")


_ALREADY_ALIASED_RE = re.compile(
    r"^(?:ACCT_\d+|CONTRACT_\d+|PERSON_\d+|CO_\d+|PRIMARY_TICKER|SYNTH_[A-Z0-9_]+|\[REDACTED_[A-Z0-9_]+\])$"
)


class StatementRedactor:
    """
    Combines shape-preserving PII redaction, Mode-C numeric scaling across
    unstructured table columns, and registered `PrivacyTranslator` aliasing.
    """

    def __init__(
        self,
        privacy_cfg: dict[str, Any] | None = None,
        *,
        portfolio_id: str | None = None,
        translator: PrivacyTranslator | None = None,
    ) -> None:
        self.privacy_cfg = privacy_cfg if privacy_cfg is not None else load_privacy_config(portfolio_id, auto_sync=True)
        shield = self.privacy_cfg.get("ai_shield") or {}
        demo_cfg = self.privacy_cfg.get("demo_mode") or {}
        self.demo_enabled = bool(demo_cfg.get("enabled"))
        raw_mode = str(shield.get("mode") or "identity_aliased")
        self.mode = "identity_and_values" if self.demo_enabled else raw_mode
        self.active = self.demo_enabled or self.mode != "off"
        self.scale_values = self.mode == "identity_and_values"
        raw_k = demo_cfg.get("scale_factor") if self.demo_enabled else shield.get("scale_factor")
        try:
            k_val = float(raw_k if raw_k is not None else 0.42)
        except Exception:
            k_val = 0.42
        self.scale_factor = k_val if 0.01 <= k_val <= 100.0 else 0.42

        if translator is not None:
            self.translator: PrivacyTranslator | None = translator
        elif self.active:
            eff_cfg = dict(self.privacy_cfg)
            if self.demo_enabled:
                eff_shield = dict(eff_cfg.get("ai_shield") or {})
                eff_shield["mode"] = "identity_and_values"
                eff_shield["scale_factor"] = self.scale_factor
                eff_cfg["ai_shield"] = eff_shield
            self.translator = build_translator(eff_cfg, portfolio_id=portfolio_id)
        else:
            self.translator = None

        self._synth_id_map: dict[str, str] = {}
        self._synth_counter = 0

    def _synth_token(self, raw_id: str, prefix: str = "SYNTH_ID") -> str:
        key = raw_id.strip()
        if key in self._synth_id_map:
            return self._synth_id_map[key]
        self._synth_counter += 1
        idx = self._synth_counter
        if _DASHED_ACCT_RE.fullmatch(key):
            tok = f"9000-{idx:04d}"
        elif key.isdigit() and len(key) >= 7:
            tok = f"9{idx:0{len(key) - 1}d}"
        else:
            tok = f"{prefix}_{idx}"
        self._synth_id_map[key] = tok
        return tok

    def _scale_unstructured_numbers(self, text: str) -> str:
        if not self.scale_values or abs(self.scale_factor - 1.0) < 1e-9:
            return text

        # Protect date substrings from numeric matching by tokenizing them temporarily.
        protected_dates: list[str] = []

        def _hold_date(m: re.Match[str]) -> str:
            protected_dates.append(m.group(0))
            return f"__DATE_TOK_{len(protected_dates) - 1}__"

        work = _DATE_TOKEN_RE.sub(_hold_date, text)

        def _scale_dec(m: re.Match[str]) -> str:
            raw = m.group(1)
            neg = raw.startswith("-")
            body = raw[1:] if neg else raw
            has_dollar = "$" in body
            num_str = body.replace("$", "").replace(",", "").strip()
            try:
                val = float(num_str)
            except ValueError:
                return raw
            if "." in num_str:
                dec_places = len(num_str.split(".", 1)[1])
            else:
                dec_places = 2
            scaled = val * self.scale_factor
            if "," in body:
                formatted = f"{scaled:,.{dec_places}f}"
            else:
                formatted = f"{scaled:.{dec_places}f}"
            prefix = "-" if neg else ""
            if has_dollar:
                prefix += "$"
            return f"{prefix}{formatted}"

        work = _BARE_TABLE_NUM_RE.sub(_scale_dec, work)

        def _scale_int_dollar(m: re.Match[str]) -> str:
            raw = m.group(1)
            neg = raw.startswith("-")
            body = raw[1:] if neg else raw
            num_str = body.replace("$", "").replace(",", "").strip()
            try:
                val = float(num_str)
            except ValueError:
                return raw
            scaled = int(round(val * self.scale_factor))
            formatted = f"{scaled:,}" if "," in body else str(scaled)
            return f"{'-' if neg else ''}${formatted}"

        work = _DOLLAR_INT_RE.sub(_scale_int_dollar, work)

        for idx, dt_str in enumerate(protected_dates):
            work = work.replace(f"__DATE_TOK_{idx}__", dt_str)
        return work

    def redact_text(self, text: str) -> str:
        """
        Applies unregistered-PII scrubbing, registered `PrivacyTranslator` aliasing,
        and Mode-C table numeric scaling. Returns `text` unchanged when Shield is off.
        """
        if not text or not self.active:
            return text

        out = text
        # 1. Alias registered household/account/symbol entities first (before ID synthesis alters them)
        if self.translator is not None:
            out = self.translator.to_alias_text(out, scale_prose=False)

        # 2. Scrub unregistered PII patterns with shape-preserving placeholders
        out = _SSN_TIN_RE.sub("[REDACTED_TIN]", out)
        out = _EMAIL_RE.sub("[REDACTED_EMAIL]", out)
        out = _PHONE_RE.sub("[REDACTED_PHONE]", out)
        out = _URL_QUERY_RE.sub(r"\1?[REDACTED_QUERY]", out)
        out = _PARTY_HEADER_RE.sub(lambda m: f"{m.group(1)}[REDACTED_PARTY]", out)
        out = _STREET_ADDR_RE.sub("[REDACTED_ADDRESS]", out)
        out = _CITY_STATE_ZIP_RE.sub("[REDACTED_CITY_STATE_ZIP]", out)

        out = _ACCT_LABEL_ID_RE.sub(
            lambda m: (
                m.group(0)
                if _ALREADY_ALIASED_RE.match(m.group(2).strip())
                else f"{m.group(1)}{self._synth_token(m.group(2), prefix='SYNTH_ACCT')}"
            ),
            out,
        )
        out = _DASHED_ACCT_RE.sub(lambda m: self._synth_token(m.group(0), prefix="9000"), out)
        out = _LONG_DIGIT_ID_RE.sub(lambda m: self._synth_token(m.group(0), prefix="SYNTH_NUM"), out)

        # 3. Mode-C scaling over unstructured numeric table cells & dollar amounts
        if self.scale_values:
            out = self._scale_unstructured_numbers(out)

        return out

    def find_leaks(self, text: str) -> list[str]:
        if not self.active:
            return []
        leaks: list[str] = []
        if self.translator is not None:
            leaks.extend(self.translator.find_leaked_terms(text))
        if _SSN_TIN_RE.search(text):
            leaks.append("RAW_TIN_SSN")
        if _EMAIL_RE.search(text):
            leaks.append("RAW_EMAIL")
        return sorted(set(leaks))

    def build_scoped_excerpt(
        self,
        pages: list[str] | None,
        full_text: str,
        diagnostics: list[dict[str, Any]] | list[Any],
        *,
        context_lines: int = 8,
        max_chars: int = 8000,
    ) -> str:
        """
        Extracts minimal page-1 structural headers plus `±context_lines` around each flagged
        diagnostic, then runs `redact_text()` so full multi-page PDFs are not sent unnecessarily.
        """
        doc_pages = pages if pages else ([full_text] if full_text else [])
        chunks: list[str] = []

        if doc_pages:
            p1_lines = [ln for ln in doc_pages[0].splitlines() if ln.strip()][:25]
            if p1_lines:
                chunks.append("=== Page 1 Header Sample ===\n" + "\n".join(p1_lines))

        for diag in diagnostics[:8]:
            if isinstance(diag, dict):
                pno = diag.get("page_number")
                excerpt = str(diag.get("excerpt") or "").strip()
                code = str(diag.get("code") or "FLAG")
                msg = str(diag.get("message") or "")
            else:
                pno = getattr(diag, "page_number", None)
                excerpt = str(getattr(diag, "excerpt", "") or "").strip()
                code = str(getattr(diag, "code", "FLAG"))
                msg = str(getattr(diag, "message", ""))

            snippet_lines: list[str] = []
            target_page = doc_pages[pno - 1] if (pno and 1 <= pno <= len(doc_pages)) else (doc_pages[0] if doc_pages else "")
            if target_page and excerpt:
                lines = target_page.splitlines()
                match_idx = next((i for i, ln in enumerate(lines) if excerpt in ln), None)
                if match_idx is not None:
                    lo = max(0, match_idx - context_lines)
                    hi = min(len(lines), match_idx + context_lines + 1)
                    snippet_lines = lines[lo:hi]
            if not snippet_lines and excerpt:
                snippet_lines = [excerpt]
            header = f"=== Diagnostic [{code}] (page {pno or '?'}) ===\n{msg}"
            body = "\n".join(snippet_lines)
            chunks.append(f"{header}\n{body}".strip())

        combined = "\n\n".join(chunks)[:max_chars]
        return self.redact_text(combined)
