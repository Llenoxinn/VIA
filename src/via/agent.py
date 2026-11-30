"""M2 Gemini Flash tool-calling agent loop for missense variant classification."""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any, Callable

import httpx
from pydantic import ValidationError

from via.cache import DiskCache
from via.http import make_client, request_with_retry
from via.schema import EvidenceItem, Report, ToolResult, Variant
from via.tools import (
    EvalModeLeakageError,
    alphafold_plddt,
    alphamissense_score,
    clinvar_lookup,
    get_tool_names,
    gnomad_frequency,
    uniprot_features,
    vep_consequence,
)

GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta/models"
DEFAULT_MODEL = "gemini-2.5-flash"
KEY_TOOLS = frozenset({"vep_consequence", "gnomad_frequency", "alphamissense_score"})
VALID_LABELS = frozenset({"likely_pathogenic", "likely_benign", "uncertain"})


class GeminiAPIError(RuntimeError):
    """Raised when the Gemini API cannot be called or returns a terminal error."""


def normalize_model_id(model_id: str) -> str:
    """Normalize model IDs like 'models/gemini-2.5-flash' to 'gemini-2.5-flash'."""
    cleaned = model_id.strip()
    if cleaned.startswith("models/"):
        cleaned = cleaned[len("models/") :]
    if not cleaned:
        raise ValueError("model_id must be a non-empty string")
    return cleaned


def load_env_setting(name: str, env_path: Path | None = None) -> str | None:
    """Read a setting from os.environ first, falling back to a local .env file."""
    env_val = os.environ.get(name)
    if env_val and env_val.strip():
        return env_val.strip()

    candidates: list[Path] = []
    if env_path is not None:
        candidates.append(env_path)
    else:
        candidates.append(Path.cwd() / ".env")
        repo_root_env = Path(__file__).resolve().parents[2] / ".env"
        if repo_root_env not in candidates:
            candidates.append(repo_root_env)

    prefix = f"{name}="
    for path in candidates:
        if not path.is_file():
            continue
        for raw_line in path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or not line.startswith(prefix):
                continue
            value = line.split("=", 1)[1].strip().strip('"').strip("'")
            if value:
                return value
    return None


def get_tool_declarations(eval_mode: bool = False) -> list[dict[str, Any]]:
    """Return Gemini functionDeclarations for registered tools; omits ClinVar in eval_mode (P1)."""
    declarations: list[dict[str, Any]] = [
        {
            "name": "vep_consequence",
            "description": (
                "Look up Ensembl VEP consequence, canonical gene/transcript, protein change, "
                "UniProt accession, residue number, and SIFT/PolyPhen annotations for a GRCh38 SNV."
            ),
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "variant": {
                        "type": "STRING",
                        "description": "GRCh38 SNV in 'chr:pos:ref:alt' format (e.g. '17:43094464:T:C').",
                    }
                },
                "required": ["variant"],
            },
        },
        {
            "name": "gnomad_frequency",
            "description": (
                "Look up gnomAD v4 population allele frequencies (exome, genome, combined AF, "
                "and popmax AF) for a GRCh38 SNV."
            ),
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "variant": {
                        "type": "STRING",
                        "description": "GRCh38 SNV in 'chr:pos:ref:alt' format.",
                    }
                },
                "required": ["variant"],
            },
        },
        {
            "name": "alphamissense_score",
            "description": (
                "Look up the AlphaMissense 0-1 pathogenicity score and class for a GRCh38 missense SNV."
            ),
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "variant": {
                        "type": "STRING",
                        "description": "GRCh38 SNV in 'chr:pos:ref:alt' format.",
                    }
                },
                "required": ["variant"],
            },
        },
        {
            "name": "uniprot_features",
            "description": (
                "Look up UniProtKB protein domains and functional sites overlapping a specific residue."
            ),
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "accession": {
                        "type": "STRING",
                        "description": "UniProtKB accession (e.g. 'P38398'), typically returned by vep_consequence.",
                    },
                    "residue": {
                        "type": "INTEGER",
                        "description": "1-based protein residue position (from vep_consequence protein_start).",
                    },
                },
                "required": ["accession", "residue"],
            },
        },
        {
            "name": "alphafold_plddt",
            "description": (
                "Look up AlphaFold DB per-residue pLDDT structural confidence score (0-100) at a protein residue."
            ),
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "accession": {
                        "type": "STRING",
                        "description": "UniProtKB accession (e.g. 'P38398').",
                    },
                    "residue": {
                        "type": "INTEGER",
                        "description": "1-based protein residue position.",
                    },
                },
                "required": ["accession", "residue"],
            },
        },
    ]

    if not eval_mode:
        declarations.append(
            {
                "name": "clinvar_lookup",
                "description": (
                    "Look up NCBI ClinVar germline classification, review stars, and conditions "
                    "for a GRCh38 SNV."
                ),
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "variant": {
                            "type": "STRING",
                            "description": "GRCh38 SNV in 'chr:pos:ref:alt' format.",
                        }
                    },
                    "required": ["variant"],
                },
            }
        )

    return declarations


def _build_system_prompt(eval_mode: bool) -> str:
    extra = (
        "Use only the tools declared in this session to gather evidence before deciding."
        if eval_mode
        else "Use the declared tools to gather evidence before deciding."
    )
    return (
        "You are VIA, a research assistant that interprets single human GRCh38 missense SNVs "
        "(not a clinical tool; no medical advice).\n"
        f"{extra}\n"
        "Workflow:\n"
        "1. Call vep_consequence, gnomad_frequency, and alphamissense_score for the target variant.\n"
        "2. If vep_consequence returns a uniprot_accession and protein_start residue, also call "
        "uniprot_features and alphafold_plddt for structural/functional context.\n"
        "3. Weigh the retrieved evidence honestly:\n"
        "   - High population allele frequency (e.g. gnomAD AF > 5% / BA1, or > 1% for rare Mendelian genes) "
        "strongly supports likely_benign; absence from gnomAD is weak-to-moderate supporting evidence, not proof alone.\n"
        "   - AlphaMissense published cutoffs: < 0.34 benign, > 0.564 pathogenic, 0.34-0.564 ambiguous.\n"
        "   - Overlap with critical domains/active/binding sites and high AlphaFold pLDDT (>= 70) add context.\n"
        "   - If evidence is conflicting, sparse, non-missense, or a key tool returned status='error', choose 'uncertain'.\n"
        "4. When you have finished calling tools, reply with ONLY a JSON object matching this exact schema:\n"
        "{\n"
        '  "label": "likely_pathogenic" | "likely_benign" | "uncertain",\n'
        '  "summary": "Concise 2-4 sentence synthesis of the evidence.",\n'
        '  "evidence": [\n'
        "    {\n"
        '      "tool_call_id": "<exact call_id returned by a tool response>",\n'
        '      "claim": "<one factual claim supported by that tool result>",\n'
        '      "direction": "pathogenic" | "benign" | "neutral" | "uncertain"\n'
        "    }\n"
        "  ]\n"
        "}\n"
        "Strict rules:\n"
        "- Every evidence item MUST cite an exact call_id from the tool responses in this conversation.\n"
        "- Never invent a call_id or state values not present in the tool outputs.\n"
        "- Non-'uncertain' labels MUST include at least one grounded evidence item.\n"
        "- Output raw JSON only with no extra text outside the JSON object."
    )


def _coerce_positive_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 1 else None
    if isinstance(value, float) and value.is_integer() and value >= 1:
        return int(value)
    if isinstance(value, str) and value.strip().isdigit():
        parsed = int(value.strip())
        return parsed if parsed >= 1 else None
    return None


def _resolve_variant_arg(args: dict[str, Any], target_variant: Variant) -> Variant:
    raw = args.get("variant")
    if isinstance(raw, str) and raw.strip():
        return Variant.parse(raw)
    return target_variant


def dispatch_tool(
    name: str,
    args: dict[str, Any],
    *,
    target_variant: Variant,
    eval_mode: bool,
    call_id: str,
    cache: DiskCache | None = None,
    client: httpx.Client | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> ToolResult:
    """Execute one registered evidence tool with strict eval-mode protection (P1)."""
    if name == "clinvar_lookup":
        if eval_mode:
            raise EvalModeLeakageError("clinvar_lookup cannot be dispatched in eval_mode (P1)")
        try:
            variant = _resolve_variant_arg(args, target_variant)
        except ValueError as exc:
            return ToolResult(call_id=call_id, tool=name, status="error", error=f"Invalid arguments: {exc}")
        return clinvar_lookup(
            variant,
            eval_mode=False,
            call_id=call_id,
            cache=cache,
            client=client,
            sleep_fn=sleep_fn,
        )

    if name in ("vep_consequence", "gnomad_frequency", "alphamissense_score"):
        try:
            variant = _resolve_variant_arg(args, target_variant)
        except ValueError as exc:
            return ToolResult(call_id=call_id, tool=name, status="error", error=f"Invalid arguments: {exc}")
        fn = {
            "vep_consequence": vep_consequence,
            "gnomad_frequency": gnomad_frequency,
            "alphamissense_score": alphamissense_score,
        }[name]
        return fn(variant, call_id=call_id, cache=cache, client=client, sleep_fn=sleep_fn)

    if name in ("uniprot_features", "alphafold_plddt"):
        accession = args.get("accession")
        residue = _coerce_positive_int(args.get("residue"))
        if not isinstance(accession, str) or not accession.strip() or residue is None:
            return ToolResult(
                call_id=call_id,
                tool=name,
                status="error",
                error="Invalid arguments: expected non-empty string 'accession' and positive integer 'residue'.",
            )
        fn = uniprot_features if name == "uniprot_features" else alphafold_plddt
        return fn(accession, residue, call_id=call_id, cache=cache, client=client, sleep_fn=sleep_fn)

    raise ValueError(f"Unknown tool: {name!r}")


def _extract_json_object(text: str) -> dict[str, Any]:
    cleaned = text.strip()
    fence = re.match(r"^```(?:json)?\s*(.*?)\s*```$", cleaned, flags=re.DOTALL | re.IGNORECASE)
    if fence:
        cleaned = fence.group(1).strip()

    try:
        parsed = json.loads(cleaned)
    except ValueError:
        start = cleaned.find("{")
        if start == -1:
            raise ValueError("Response did not contain a JSON object.") from None
        decoder = json.JSONDecoder()
        try:
            parsed, _ = decoder.raw_decode(cleaned[start:])
        except ValueError as exc:
            raise ValueError(f"Could not parse JSON object from response: {exc}") from None

    if not isinstance(parsed, dict):
        raise ValueError("Expected a top-level JSON object.")
    return parsed


def _call_gemini(
    *,
    model_id: str,
    request_body: dict[str, Any],
    api_key: str | None,
    eval_mode: bool,
    cache: DiskCache | None,
    client: httpx.Client,
    sleep_fn: Callable[[float], None],
) -> dict[str, Any]:
    cache_ns = "gemini_eval" if eval_mode else "gemini_std"
    cache_key = json.dumps(
        {"model": model_id, "eval_mode": eval_mode, "request": request_body},
        sort_keys=True,
        ensure_ascii=False,
    )
    if cache is not None:
        hit, status, cached_payload = cache.get(cache_ns, cache_key)
        if hit and status == "found" and isinstance(cached_payload, dict):
            return cached_payload

    if not api_key or not api_key.strip():
        raise GeminiAPIError(
            "GEMINI_API_KEY is not set. Add GEMINI_API_KEY=... to .env or set the environment variable."
        )

    url = f"{GEMINI_API_BASE}/{model_id}:generateContent"
    try:
        resp = request_with_retry(
            client,
            "POST",
            url,
            sleep_fn=sleep_fn,
            headers={"Content-Type": "application/json", "x-goog-api-key": api_key.strip()},
            json=request_body,
        )
    except httpx.HTTPError as exc:
        raise GeminiAPIError(f"Gemini request failed: {type(exc).__name__}: {exc}") from exc

    if resp.status_code < 200 or resp.status_code >= 300:
        detail = ""
        try:
            err_json = resp.json()
            msg = (err_json.get("error") or {}).get("message")
            if isinstance(msg, str) and msg.strip():
                detail = f": {msg.strip()}"
        except ValueError:
            pass
        raise GeminiAPIError(f"Gemini API returned HTTP {resp.status_code}{detail}")

    try:
        payload = resp.json()
    except ValueError as exc:
        raise GeminiAPIError(f"Gemini API returned invalid JSON: {exc}") from exc

    if not isinstance(payload, dict) or not payload.get("candidates"):
        raise GeminiAPIError("Gemini API response missing 'candidates'.")

    if cache is not None:
        cache.set(cache_ns, cache_key, "found", payload)
    return payload


def _failed_key_tools(tool_calls: list[ToolResult]) -> list[str]:
    failed: set[str] = set()
    succeeded: set[str] = set()
    for tc in tool_calls:
        if tc.tool not in KEY_TOOLS:
            continue
        if tc.status == "error":
            failed.add(tc.tool)
        else:
            succeeded.add(tc.tool)
    return sorted(failed - succeeded)


def _validate_candidate_report(
    *,
    raw_text: str,
    variant: Variant,
    eval_mode: bool,
    model_id: str,
    grounding_failures: int,
    tool_calls: list[ToolResult],
) -> Report:
    parsed = _extract_json_object(raw_text)
    label = parsed.get("label")
    summary = parsed.get("summary")
    raw_evidence = parsed.get("evidence")

    if label not in VALID_LABELS:
        raise ValueError(f"invalid label {label!r}; expected one of {sorted(VALID_LABELS)}")
    if not isinstance(summary, str) or not summary.strip():
        raise ValueError("summary must be a non-empty string")
    if not isinstance(raw_evidence, list):
        raise ValueError("evidence must be a JSON array")

    evidence_items = [EvidenceItem.model_validate(item) for item in raw_evidence]
    if label != "uncertain" and not evidence_items:
        raise ValueError(
            "non-'uncertain' classification must cite at least one grounded evidence item (P2)"
        )

    flagged_tool_error = any(tc.status == "error" for tc in tool_calls)
    report = Report(
        variant=variant,
        label=label,
        summary=summary.strip(),
        eval_mode=eval_mode,
        flagged_tool_error=flagged_tool_error,
        model_id=model_id,
        grounding_failures=grounding_failures,
        evidence=evidence_items,
        tool_calls=tool_calls,
    )
    return report


def classify_variant(
    variant_str: str,
    *,
    eval_mode: bool = False,
    model_id: str | None = None,
    api_key: str | None = None,
    cache: DiskCache | None = None,
    client: httpx.Client | None = None,
    max_steps: int = 10,
    max_grounding_retries: int = 2,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Report:
    """Run the Gemini Flash tool-calling agent on one GRCh38 missense SNV."""
    if max_steps < 1:
        raise ValueError("max_steps must be >= 1")
    if max_grounding_retries < 0:
        raise ValueError("max_grounding_retries must be >= 0")

    variant = Variant.parse(variant_str)
    resolved_model = normalize_model_id(
        model_id or load_env_setting("VIA_MODEL") or DEFAULT_MODEL
    )
    resolved_key = api_key if api_key is not None else load_env_setting("GEMINI_API_KEY")

    allowed_tools = set(get_tool_names(eval_mode=eval_mode))
    tool_declarations = get_tool_declarations(eval_mode=eval_mode)
    system_prompt = _build_system_prompt(eval_mode=eval_mode)

    contents: list[dict[str, Any]] = [
        {
            "role": "user",
            "parts": [
                {
                    "text": (
                        f"Classify the GRCh38 missense SNV {variant.canonical_id} "
                        "using the available evidence tools, then output the grounded JSON report."
                    )
                }
            ],
        }
    ]

    tool_calls: list[ToolResult] = []
    call_counter = 0
    grounding_failures = 0

    owns_client = client is None
    active_client = make_client(timeout=45.0) if owns_client else client

    try:
        for step in range(max_steps):
            request_body: dict[str, Any] = {
                "systemInstruction": {"parts": [{"text": system_prompt}]},
                "contents": contents,
                "tools": [{"functionDeclarations": tool_declarations}],
                "generationConfig": {"temperature": 0.0},
            }
            response = _call_gemini(
                model_id=resolved_model,
                request_body=request_body,
                api_key=resolved_key,
                eval_mode=eval_mode,
                cache=cache,
                client=active_client,
                sleep_fn=sleep_fn,
            )

            candidates = response.get("candidates") or []
            first = candidates[0] if isinstance(candidates[0], dict) else {}
            model_content = first.get("content")
            if not isinstance(model_content, dict):
                finish_reason = first.get("finishReason", "UNKNOWN")
                return Report(
                    variant=variant,
                    label="uncertain",
                    summary=f"Abstained: model returned no content (finishReason={finish_reason}).",
                    eval_mode=eval_mode,
                    flagged_tool_error=any(tc.status == "error" for tc in tool_calls),
                    model_id=resolved_model,
                    grounding_failures=grounding_failures,
                    evidence=[],
                    tool_calls=tool_calls,
                )

            contents.append(model_content)
            parts = [p for p in (model_content.get("parts") or []) if isinstance(p, dict)]
            function_calls = [p["functionCall"] for p in parts if isinstance(p.get("functionCall"), dict)]

            if function_calls:
                response_parts: list[dict[str, Any]] = []
                for fc in function_calls:
                    name = str(fc.get("name") or "")
                    args = fc.get("args") if isinstance(fc.get("args"), dict) else {}

                    if name not in allowed_tools:
                        response_parts.append(
                            {
                                "functionResponse": {
                                    "name": name or "unknown_tool",
                                    "response": {
                                        "status": "error",
                                        "error": f"Tool '{name}' is not available in this session.",
                                    },
                                }
                            }
                        )
                        continue

                    call_counter += 1
                    call_id = f"call_{call_counter:03d}_{name}"
                    result = dispatch_tool(
                        name,
                        args,
                        target_variant=variant,
                        eval_mode=eval_mode,
                        call_id=call_id,
                        cache=cache,
                        client=active_client,
                        sleep_fn=sleep_fn,
                    )
                    tool_calls.append(result)
                    response_parts.append(
                        {
                            "functionResponse": {
                                "name": name,
                                "response": {
                                    "call_id": result.call_id,
                                    "tool": result.tool,
                                    "status": result.status,
                                    "data": result.data,
                                    "error": result.error,
                                },
                            }
                        }
                    )

                contents.append({"role": "user", "parts": response_parts})
                continue

            text_chunks = [
                str(p["text"])
                for p in parts
                if isinstance(p.get("text"), str) and not p.get("thought")
            ]
            raw_text = "\n".join(text_chunks).strip()

            try:
                report = _validate_candidate_report(
                    raw_text=raw_text,
                    variant=variant,
                    eval_mode=eval_mode,
                    model_id=resolved_model,
                    grounding_failures=grounding_failures,
                    tool_calls=tool_calls,
                )
            except (ValueError, ValidationError) as exc:
                grounding_failures += 1
                if grounding_failures <= max_grounding_retries and step < max_steps - 1:
                    valid_ids = [tc.call_id for tc in tool_calls]
                    correction = (
                        f"Your JSON report failed validation: {exc}\n"
                        f"Valid tool_call_id values from this session are: {valid_ids}.\n"
                        "Return ONLY a corrected JSON object with valid tool_call_id citations."
                    )
                    contents.append({"role": "user", "parts": [{"text": correction}]})
                    continue

                return Report(
                    variant=variant,
                    label="uncertain",
                    summary=(
                        f"Abstained: report failed grounding/schema validation after "
                        f"{grounding_failures} attempt(s): {exc}"
                    ),
                    eval_mode=eval_mode,
                    flagged_tool_error=any(tc.status == "error" for tc in tool_calls),
                    model_id=resolved_model,
                    grounding_failures=grounding_failures,
                    evidence=[],
                    tool_calls=tool_calls,
                )

            # D7: if any key tool errored without a successful call, force uncertain and flag the run.
            key_errors = _failed_key_tools(tool_calls)
            if key_errors:
                summary = report.summary
                if report.label != "uncertain":
                    summary = (
                        f"Forced to uncertain due to key tool error(s): {', '.join(key_errors)} (D7). "
                        f"{summary}"
                    )
                return report.model_copy(
                    update={
                        "label": "uncertain",
                        "summary": summary,
                        "flagged_tool_error": True,
                    }
                )

            return report

        return Report(
            variant=variant,
            label="uncertain",
            summary=f"Abstained: agent reached max_steps ({max_steps}) without a validated report.",
            eval_mode=eval_mode,
            flagged_tool_error=any(tc.status == "error" for tc in tool_calls),
            model_id=resolved_model,
            grounding_failures=grounding_failures,
            evidence=[],
            tool_calls=tool_calls,
        )
    finally:
        if owns_client:
            active_client.close()
