#!/usr/bin/env python3
"""
Three-Tier AI Statement Triage Engine (`Tier 1: Clear`, `Tier 2: Upgrade`, `Tier 3: AI Chat`).

Runs only when pessimistic statement parsing/auditing flags an anomaly (`Unsupported`,
`Parse Error`, or `FLAG` diagnostics). Enforces defense-in-depth PII redaction
(`StatementRedactor` + `PrivacyTranslator` + `_assert_wire_leak_free`) before any LLM
call, and gates Tier 2 plugin upgrades behind a strict local regression check across all
previously ingested statements.
"""

from __future__ import annotations

import ast
import importlib.util
import inspect
import json
import logging
import re
import tempfile
from pathlib import Path
from typing import Any, Callable

import config
from db.database import PortfolioDB
from ingest.audit import compute_diagnostic_signature, serialize_diagnostics
from ingest.errors import IngestDiagnostic
from ingest.framework import IngestContext, PluginRegistry, StatementPlugin
from ingest.pdf_reader import extract_pdf_pages_batch
from ingest.plugins import build_default_registry
from ingest.redactor import StatementRedactor
from ingest.scanner import compute_sha256
from privacy import load_privacy_config

log = logging.getLogger(__name__)


def _extract_json_block(text: str) -> dict[str, Any] | None:
    raw = str(text or "").strip()
    if not raw:
        return None
    fence_m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", raw, flags=re.DOTALL)
    cand = fence_m.group(1) if fence_m else raw
    if not cand.startswith("{"):
        brace_m = re.search(r"(\{.*\})", cand, flags=re.DOTALL)
        cand = brace_m.group(1) if brace_m else cand
    try:
        parsed = json.loads(cand)
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        return None


def _sanitize_plugin_filename(raw_name: str, fallback_id: str) -> str:
    stem = Path(str(raw_name or fallback_id or "custom_statement_plugin")).stem
    clean = re.sub(r"[^a-zA-Z0-9_]+", "_", stem).strip("_").lower()
    if not clean or clean.startswith("_"):
        clean = "custom_statement_plugin"
    if not clean.endswith("_plugin"):
        clean = f"{clean}_plugin"
    return f"{clean}.py"


def build_fallback_ai_chat_prompt(
    *,
    rel_path: str,
    plugin_id: str | None,
    error_msg: str | None,
    diagnostics: list[dict[str, Any]] | list[IngestDiagnostic],
    redactor: StatementRedactor,
    pages: list[str] | None,
    full_text: str,
    regression_failure: str | None = None,
) -> str:
    """Builds a PII-redacted, ready-to-submit escalation prompt for the AI Chat drawer."""
    diag_dicts = (
        diagnostics
        if diagnostics and isinstance(diagnostics[0], dict)
        else serialize_diagnostics(list(diagnostics))  # type: ignore[arg-type]
    )
    diag_lines: list[str] = []
    for d in diag_dicts[:8]:
        pno = f" (page {d['page_number']})" if d.get("page_number") else ""
        msg = redactor.redact_text(str(d.get("message") or ""))
        ex = redactor.redact_text(str(d.get("excerpt") or ""))
        line = f"- [{d.get('severity')}/{d.get('code')}]{pno}: {msg}"
        if ex:
            line += f"\n  Excerpt: `{ex}`"
        diag_lines.append(line)

    if error_msg:
        diag_lines.insert(0, f"- Parser error: {redactor.redact_text(error_msg)}")
    if regression_failure:
        diag_lines.append(f"- Tier 2 auto-upgrade rejected: {redactor.redact_text(regression_failure)}")

    scoped_excerpt = redactor.build_scoped_excerpt(pages, full_text, diag_dicts)
    safe_rel = redactor.redact_text(rel_path)

    parts = [
        f"I dropped a statement `{safe_rel}` into my portfolio Statements folder and the ingestion audit flagged an issue that needs your help.",
        f"Matched parser: `{plugin_id or 'none (Unsupported)'}`.",
        "Diagnostics:",
        "\n".join(diag_lines) if diag_lines else "- No registered parser recognized this statement format.",
    ]
    if scoped_excerpt:
        parts.append(f"Redacted statement context:\n```text\n{scoped_excerpt}\n```")
    parts.append(
        "Please:\n"
        "1. Explain in plain English what is missing, unrecognized, or inconsistent in this statement.\n"
        "2. Propose concrete options to resolve it (e.g., mapping an account in `project.json`, writing or updating a custom `StatementPlugin` under `Plugins/`, or extending the portfolio schema/UI if this introduces a new product type).\n"
        "3. Ask which option I'd like to proceed with before modifying files."
    )
    prompt = "\n\n".join(parts)
    return redactor.redact_text(prompt)


def _load_candidate_plugin_from_code(plugin_code: str, filename: str) -> StatementPlugin:
    # Basic AST sanity check before importing staged plugin code
    ast.parse(plugin_code, filename=filename)
    with tempfile.TemporaryDirectory() as tmpdir:
        cand_path = Path(tmpdir) / filename
        cand_path.write_text(plugin_code, encoding="utf-8")
        mod_name = f"_triage_cand_{cand_path.stem}"
        spec = importlib.util.spec_from_file_location(mod_name, cand_path)
        if spec is None or spec.loader is None:
            raise ValueError("Unable to create module spec for candidate plugin")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        for _name, obj in inspect.getmembers(mod, inspect.isclass):
            if issubclass(obj, StatementPlugin) and obj is not StatementPlugin and obj.__module__ == mod_name:
                return obj()
    raise ValueError("Candidate plugin code did not define a StatementPlugin subclass")


def _verify_tier2_candidate_plugin(
    *,
    candidate_plugin: StatementPlugin,
    target_ctx: IngestContext,
    base_registry: PluginRegistry,
    replaced_plugin_id: str | None,
    db: PortfolioDB,
    sdir: Path,
    cfg: dict[str, Any],
) -> tuple[bool, str | None]:
    """
    Validates a candidate Tier 2 plugin against:
      1) The target flagged statement (`dry_run` + strict checksum + 0 ERROR/FLAG diagnostics), AND
      2) All previously `Ingested` statements in `Statements/` claimed by the candidate or
         matching `replaced_plugin_id`, asserting exact match with `portfolio.sqlite`.
    """
    # 1. Verify target file passes cleanly with zero ERROR/FLAG diagnostics
    test_ctx = IngestContext(
        file_path=target_ctx.file_path,
        rel_path=target_ctx.rel_path,
        sha256=target_ctx.sha256,
        pages=target_ctx.pages,
        cfg=cfg,
    )
    if not candidate_plugin.supports_extension(test_ctx.file_path):
        return False, f"Candidate plugin does not support extension {test_ctx.file_path.suffix}"
    if float(candidate_plugin.detect(test_ctx)) <= 0.0:
        return False, "Candidate plugin detect() scored 0.0 on target statement"
    passed, stmt, err = candidate_plugin.dry_run(test_ctx, db=db)
    if not passed or stmt is None:
        return False, f"Candidate plugin failed dry_run on target statement: {err}"
    remaining_flags = [d for d in test_ctx.diagnostics if d.severity in ("ERROR", "FLAG")]
    if remaining_flags:
        return False, f"Target statement still has diagnostic flags: {remaining_flags[0].code}"

    # 2. Backward-compatibility regression gate across ingested statements on disk
    ingested_by_hash = db.get_ingested_hashes()
    ingested_pdfs: list[Path] = []
    hist_records: list[tuple[Path, dict[str, Any]]] = []
    sdir_resolved = sdir.resolve()
    for rec in ingested_by_hash.values():
        fp = Path(str(rec.get("file_path") or ""))
        if not fp.exists() or not fp.is_file():
            continue
        try:
            if not fp.resolve().is_relative_to(sdir_resolved):
                continue
        except Exception:
            continue
        if fp.resolve() == target_ctx.file_path.resolve():
            continue
        hist_records.append((fp, rec))
        if fp.suffix.lower() == ".pdf":
            ingested_pdfs.append(fp)

    hist_pages = extract_pdf_pages_batch(ingested_pdfs) if ingested_pdfs else {}

    # Build a combined registry where candidate_plugin has custom priority
    test_reg = PluginRegistry()
    for p in base_registry.plugins:
        test_reg.register(p, is_custom=bool(getattr(p, "_is_custom_plugin", False)))
    test_reg.register(candidate_plugin, is_custom=True)

    for fp, rec in hist_records:
        rel_p = str(fp.resolve().relative_to(sdir_resolved))
        h_ctx = IngestContext(
            file_path=fp,
            rel_path=rel_p,
            sha256=str(rec.get("sha256_hash") or ""),
            pages=hist_pages.get(fp) if fp.suffix.lower() == ".pdf" else None,
            cfg=cfg,
        )
        wins_best, _best_score = test_reg.detect_plugin(h_ctx)
        cand_claims = (
            candidate_plugin.supports_extension(fp)
            and float(candidate_plugin.detect(h_ctx)) > 0.0
        )
        same_doc_type = bool(replaced_plugin_id and candidate_plugin.plugin_id == replaced_plugin_id)
        if not cand_claims and not same_doc_type and (wins_best is None or wins_best.plugin_id != candidate_plugin.plugin_id):
            continue

        h_passed, h_stmt, h_err = candidate_plugin.dry_run(h_ctx, db=db)
        if not h_passed or h_stmt is None:
            return False, f"Historical regression failed on {rel_p}: {h_err}"
        if h_stmt.as_of_date != rec.get("statement_as_of_date"):
            return False, f"Historical as_of_date mismatch on {rel_p}: {h_stmt.as_of_date} != {rec.get('statement_as_of_date')}"
        if rec.get("account_id") and h_stmt.account_id and h_stmt.account_id != rec.get("account_id"):
            return False, f"Historical account_id mismatch on {rel_p}: {h_stmt.account_id} != {rec.get('account_id')}"
        if rec.get("reported_total") is not None and h_stmt.reported_total is not None:
            if abs(float(h_stmt.reported_total) - float(rec["reported_total"])) > 0.05:
                return False, f"Historical reported_total mismatch on {rel_p}"

        # Compare open position quantities & market values against DB snapshot
        if rec.get("account_id") and rec.get("statement_as_of_date"):
            db_snaps = db.conn.execute(
                """
                SELECT security_id, quantity, stmt_market_value
                  FROM position_snapshots
                 WHERE account_id = ? AND as_of_date = ? AND status = 'OPEN'
                """,
                (rec["account_id"], rec["statement_as_of_date"]),
            ).fetchall()
            if db_snaps:
                want_pos = {
                    (str(r["security_id"]), round(float(r["quantity"]), 4), round(float(r["stmt_market_value"]), 2))
                    for r in db_snaps
                }
                got_pos = {
                    (str(p.security_id), round(float(p.quantity), 4), round(float(p.market_value), 2))
                    for p in h_stmt.positions
                }
                if want_pos != got_pos:
                    return False, f"Historical positions snapshot drifted on {rel_p}"

    return True, None


def _call_shielded_triage_llm(
    prompt: str,
    *,
    portfolio_id: str | None,
    redactor: StatementRedactor,
    model_id: str | None = None,
    llm_fn: Callable[[str], tuple[str | None, str | None]] | None = None,
) -> tuple[str | None, str | None, str | None]:
    """
    Executes the triage prompt behind Privacy Shield + StatementRedactor + `_assert_wire_leak_free`.
    Returns `(response_text, model_label, block_error)`.
    """
    import llm_tools

    redacted_prompt = redactor.redact_text(prompt)
    redactor_leaks = redactor.find_leaks(redacted_prompt)
    if redactor_leaks:
        return None, None, f"Blocked by statement redactor pre-egress check ({', '.join(redactor_leaks)})."

    if llm_fn is not None:
        # Even for injected test callables, enforce Privacy Shield & wire leak check when Shield is active.
        if redactor.active and redactor.translator is not None:
            leak_err = llm_tools._assert_wire_leak_free(redactor.translator, redacted_prompt, "statement_triage")
            if leak_err:
                return None, None, str(leak_err.get("error") or "Blocked by Privacy Shield leak gate")
        txt, lbl = llm_fn(redacted_prompt)
        return txt, (lbl or "test-llm"), None

    chosen = model_id or "gemini"
    txt, lbl = llm_tools.generate_text_with_model(
        redacted_prompt,
        model_id=chosen,
        portfolio_id=portfolio_id,
    )
    if not txt:
        return None, None, "No Direct API LLM returned a triage response (or request was blocked by Privacy Shield)."
    return txt, lbl, None


def has_available_triage_llm(portfolio_id: str | None = None) -> bool:
    """Returns True when at least one non-CLI Direct API LLM passes Privacy Shield for triage."""
    try:
        import llm_tools

        privacy_cfg = load_privacy_config(portfolio_id, auto_sync=True)
        if (privacy_cfg.get("demo_mode") or {}).get("enabled"):
            return False
        all_cfgs = llm_tools.load_all_llm_configs()
        for cfg in all_cfgs.values():
            if not cfg.get("has_key"):
                continue
            shield_err, _tr, _mode = llm_tools._resolve_inapp_privacy_shield(False, cfg, portfolio_id=portfolio_id)
            if not shield_err:
                return True
    except Exception:
        return False
    return False


def _opt_in_custom_plugin(cfg_path: Path, portfolio_id: str, plugin_filename: str) -> None:
    cfg = config.load_config(cfg_path, portfolio_id=portfolio_id)
    allowed = list(cfg.get("allowed_plugins") or [])
    if plugin_filename not in allowed:
        allowed.append(plugin_filename)
        cfg["allowed_plugins"] = allowed
        config.save_config(cfg, cfg_path, portfolio_id=portfolio_id)


def triage_portfolio_statements(
    portfolio_id: str | None = None,
    *,
    target_sha256s: set[str] | None = None,
    model_id: str | None = None,
    allow_tier2_upgrade: bool = True,
    llm_fn: Callable[[str], tuple[str | None, str | None]] | None = None,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """
    Runs AI triage over flagged/unsupported/parse-error statements in `Portfolios/<pid>/Statements/`.
    Persists Tier 1 (`CLEARED`), Tier 2 (`UPGRADED`), and Tier 3 (`AI_CHAT`) verdicts in
    `statement_triage_cache`.
    """
    pid = (portfolio_id or config.get_active_portfolio_id() or "").strip()
    if not pid:
        return {"ok": False, "error": "No portfolio specified"}

    pdir = config.get_portfolio_dir(pid)
    sdir = config.get_statements_dir(pid)
    db_path = config.get_default_db_path(pid)
    cfg_path = config.get_default_config_path(pid)
    if not pdir or not pdir.exists():
        return {"ok": False, "error": f"Portfolio directory for '{pid}' not found"}
    if not sdir.exists():
        return {"ok": True, "portfolio_id": pid, "triaged": []}

    privacy_cfg = load_privacy_config(pid, auto_sync=True)
    if (privacy_cfg.get("demo_mode") or {}).get("enabled"):
        return {"ok": False, "error": "Statement AI triage is disabled in Demo Mode."}

    cfg = config.load_config(cfg_path, portfolio_id=pid)
    plugins_dir = pdir / "Plugins"
    registry = build_default_registry(plugins_dir=plugins_dir if plugins_dir.exists() else None, cfg=cfg)
    redactor = StatementRedactor(privacy_cfg, portfolio_id=pid)

    sdir_resolved = sdir.resolve()
    all_files = sorted(
        p for p in sdir.rglob("*")
        if not p.is_symlink()
        and p.is_file()
        and p.resolve().is_relative_to(sdir_resolved)
        and not p.name.startswith(".")
    )

    with PortfolioDB(db_path) as db:
        known_by_hash = db.get_ingested_hashes()
        known_by_path = db.get_ingested_by_path()

        unprocessed: list[tuple[Path, str, str]] = []
        pdf_paths: list[Path] = []
        for p in all_files:
            sha = compute_sha256(p)
            if target_sha256s and sha not in target_sha256s:
                continue
            if sha in known_by_hash or str(p.resolve()) in known_by_path:
                continue
            rel_path = str(p.relative_to(sdir))
            unprocessed.append((p, rel_path, sha))
            if p.suffix.lower() == ".pdf":
                pdf_paths.append(p)

        pages_map = extract_pdf_pages_batch(pdf_paths) if pdf_paths else {}
        results: list[dict[str, Any]] = []

        for idx, (p, rel_path, sha) in enumerate(unprocessed):
            ctx = IngestContext(
                file_path=p,
                rel_path=rel_path,
                sha256=sha,
                pages=pages_map.get(p) if p.suffix.lower() == ".pdf" else None,
                cfg=cfg,
            )
            passed, plugin, stmt, err = registry.dry_run_file(ctx, db=db)
            flag_diags = [d for d in ctx.diagnostics if d.severity in ("ERROR", "FLAG")]
            if passed and stmt is not None and not flag_diags:
                continue

            plugin_id = plugin.plugin_id if plugin else None
            diag_for_sig = flag_diags or ([IngestDiagnostic("ERROR", "DRY_RUN_FAIL", err or "Unknown failure")] if not passed else [])
            diag_sig = compute_diagnostic_signature(plugin_id, diag_for_sig)

            cached = db.get_triage_verdict(sha, plugin_id, diag_sig)
            if cached:
                results.append({"rel_path": rel_path, "sha256": sha, **cached})
                continue

            if on_progress:
                on_progress({"current_sha256": sha, "rel_path": rel_path, "index": idx, "total": len(unprocessed)})

            diag_dicts = serialize_diagnostics(diag_for_sig)
            scoped_excerpt = redactor.build_scoped_excerpt(ctx.pages, ctx.full_text, diag_dicts)
            diag_json = json.dumps(diag_dicts, indent=2, ensure_ascii=False)

            triage_prompt = (
                "You are a financial statement ingestion triage agent.\n"
                "Analyze the flagged statement diagnostic(s) and redacted excerpt below, and decide ONE of:\n"
                "1) tier=1, verdict='CLEARED': ONLY if dry_run already parsed the statement cleanly (passed=True) AND the flag is definitely benign boilerplate/marketing text that does NOT mean missing holdings or missing data.\n"
                "2) tier=2, verdict='UPGRADED': ONLY if you can supply a complete, clean Python `StatementPlugin` subclass (in `plugin_code` and `plugin_filename`) that handles this format cleanly within the existing `ParsedStatement`/`ParsedPosition` schema AND stays backward-compatible with older statements.\n"
                "3) tier=3, verdict='AI_CHAT': When there is a real statement discrepancy, ambiguous corporate action/note, missing product requiring schema/app support, or uncertainty.\n\n"
                f"File: {redactor.redact_text(rel_path)}\n"
                f"Dry-run passed checksums: {bool(passed and stmt is not None)}\n"
                f"Matched plugin_id: {plugin_id or 'none'}\n"
                f"Dry-run error: {redactor.redact_text(err or '')}\n"
                f"Diagnostics:\n{redactor.redact_text(diag_json)}\n\n"
                f"Redacted Excerpt:\n{scoped_excerpt}\n\n"
                "Respond ONLY with a valid JSON object containing keys: "
                "`tier` (1|2|3), `verdict` ('CLEARED'|'UPGRADED'|'AI_CHAT'), `summary` (1 concise sentence), "
                "and optionally `plugin_filename`, `plugin_code`, `user_prompt_md`."
            )

            raw_resp, model_lbl, block_err = _call_shielded_triage_llm(
                triage_prompt,
                portfolio_id=pid,
                redactor=redactor,
                model_id=model_id,
                llm_fn=llm_fn,
            )
            parsed_resp = _extract_json_block(raw_resp or "") if raw_resp else None

            tier = int(parsed_resp.get("tier") or 3) if parsed_resp else 3
            verdict = str(parsed_resp.get("verdict") or "AI_CHAT").upper() if parsed_resp else "AI_CHAT"
            summary = str(parsed_resp.get("summary") or "").strip() if parsed_resp else ""
            reg_fail: str | None = None

            if tier == 1 and verdict == "CLEARED" and passed and stmt is not None:
                saved = db.save_triage_verdict(
                    sha256_hash=sha,
                    plugin_id=plugin_id,
                    diagnostic_sig=diag_sig,
                    tier=1,
                    verdict="CLEARED",
                    summary=summary or "AI confirmed flagged note is benign boilerplate.",
                    model_label=model_lbl,
                )
                results.append({"rel_path": rel_path, "sha256": sha, **saved})
                continue

            if tier == 2 and verdict == "UPGRADED" and allow_tier2_upgrade and parsed_resp:
                p_code = str(parsed_resp.get("plugin_code") or "").strip()
                p_file = _sanitize_plugin_filename(str(parsed_resp.get("plugin_filename") or ""), plugin_id or p.stem)
                if p_code:
                    try:
                        cand_plugin = _load_candidate_plugin_from_code(p_code, p_file)
                        ok_gate, reg_fail = _verify_tier2_candidate_plugin(
                            candidate_plugin=cand_plugin,
                            target_ctx=ctx,
                            base_registry=registry,
                            replaced_plugin_id=plugin_id,
                            db=db,
                            sdir=sdir,
                            cfg=cfg,
                        )
                    except Exception as exc:
                        ok_gate, reg_fail = False, f"Candidate plugin error: {exc}"
                else:
                    ok_gate, reg_fail = False, "Tier 2 response omitted plugin_code"

                if ok_gate:
                    plugins_dir.mkdir(parents=True, exist_ok=True)
                    dest = plugins_dir / p_file
                    dest.write_text(p_code, encoding="utf-8")
                    try:
                        dest.chmod(0o600)
                    except OSError:
                        pass
                    _opt_in_custom_plugin(cfg_path, pid, p_file)
                    cfg = config.load_config(cfg_path, portfolio_id=pid)
                    registry = build_default_registry(plugins_dir=plugins_dir, cfg=cfg)
                    saved = db.save_triage_verdict(
                        sha256_hash=sha,
                        plugin_id=plugin_id,
                        diagnostic_sig=diag_sig,
                        tier=2,
                        verdict="UPGRADED",
                        summary=summary or f"Upgraded custom plugin {p_file} (verified against historical statements).",
                        upgraded_plugin_path=f"Plugins/{p_file}",
                        model_label=model_lbl,
                    )
                    results.append({"rel_path": rel_path, "sha256": sha, **saved})
                    continue

            # Tier 3 (AI_CHAT fallback or explicit escalation)
            raw_user_prompt = str((parsed_resp or {}).get("user_prompt_md") or "").strip()
            if raw_user_prompt:
                prompt_md = redactor.redact_text(raw_user_prompt)
            else:
                prompt_md = build_fallback_ai_chat_prompt(
                    rel_path=rel_path,
                    plugin_id=plugin_id,
                    error_msg=err or block_err,
                    diagnostics=diag_dicts,
                    redactor=redactor,
                    pages=ctx.pages,
                    full_text=ctx.full_text,
                    regression_failure=reg_fail,
                )
            if redactor.find_leaks(prompt_md):
                prompt_md = build_fallback_ai_chat_prompt(
                    rel_path=rel_path,
                    plugin_id=plugin_id,
                    error_msg=err or block_err,
                    diagnostics=diag_dicts,
                    redactor=redactor,
                    pages=None,
                    full_text="",
                    regression_failure=reg_fail,
                )
            if reg_fail:
                esc_summary = f"{reg_fail} ({summary})" if summary else reg_fail
            else:
                esc_summary = summary or block_err or "Statement requires user review in AI Chat."
            saved = db.save_triage_verdict(
                sha256_hash=sha,
                plugin_id=plugin_id,
                diagnostic_sig=diag_sig,
                tier=3,
                verdict="AI_CHAT",
                summary=esc_summary,
                prompt_md=prompt_md,
                model_label=model_lbl,
            )
            results.append({"rel_path": rel_path, "sha256": sha, **saved})

    return {"ok": True, "portfolio_id": pid, "triaged": results}
