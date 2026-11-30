"""Offline tests for the M2 Gemini Flash agent loop and `via classify` CLI (P1, P2, P3, D7, R5, R10)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.test_leakage import LEAK_MARKERS
from tests.test_tools import NO_SLEEP, make_fixture_transport
from via.agent import (
    GeminiAPIError,
    classify_variant,
    dispatch_tool,
    get_tool_declarations,
    normalize_model_id,
)
from via.cache import DiskCache
from via.cli import main as cli_main
from via.schema import EvidenceItem, Report, ToolResult, Variant
from via.tools import EvalModeLeakageError

VARIANT = "17:43094464:T:C"


def _gemini_turn(parts: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "candidates": [
            {
                "content": {"role": "model", "parts": parts},
                "finishReason": "STOP",
            }
        ]
    }


def _make_combined_transport(
    gemini_responses: list[httpx.Response | dict[str, Any]],
    *,
    tool_overrides: dict[str, httpx.Response | Exception] | None = None,
    recorded_gemini_requests: list[dict[str, Any]] | None = None,
    fail_on_clinvar: bool = False,
) -> httpx.MockTransport:
    base_transport = make_fixture_transport(tool_overrides)
    gemini_iter = iter(gemini_responses)

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if fail_on_clinvar and "eutils.ncbi.nlm.nih.gov" in url:
            raise AssertionError("ClinVar endpoint must never be called in eval_mode")
        if "generativelanguage.googleapis.com" in url:
            body = json.loads(request.content.decode("utf-8"))
            if recorded_gemini_requests is not None:
                recorded_gemini_requests.append(
                    {
                        "url": url,
                        "headers": dict(request.headers),
                        "body": body,
                    }
                )
            try:
                nxt = next(gemini_iter)
            except StopIteration as exc:
                raise AssertionError("Unexpected extra Gemini request") from exc
            if isinstance(nxt, httpx.Response):
                return nxt
            return httpx.Response(200, json=nxt)
        return base_transport.handle_request(request)

    return httpx.MockTransport(handler)


def test_classify_variant_end_to_end_multi_step_and_thought_signature(tmp_path: Path) -> None:
    recorded: list[dict[str, Any]] = []
    final_payload = {
        "label": "likely_benign",
        "summary": "BRCA1 Q356R is common in gnomAD (>5% AF) and predicted benign by AlphaMissense.",
        "evidence": [
            {
                "tool_call_id": "call_001_vep_consequence",
                "claim": "Canonical BRCA1 missense change at residue 356 (UniProt P38398).",
                "direction": "neutral",
            },
            {
                "tool_call_id": "call_002_gnomad_frequency",
                "claim": "Combined gnomAD v4 allele frequency exceeds 5% (BA1).",
                "direction": "benign",
            },
            {
                "tool_call_id": "call_003_alphamissense_score",
                "claim": "AlphaMissense score is 0.1088 (likely_benign, < 0.34).",
                "direction": "benign",
            },
            {
                "tool_call_id": "call_005_alphafold_plddt",
                "claim": "AlphaFold residue 356 pLDDT retrieved from AF-P38398-F1.",
                "direction": "neutral",
            },
        ],
    }

    gemini_turns = [
        # Turn 1: parallel calls + thoughtSignature that must be echoed back verbatim.
        _gemini_turn(
            [
                {
                    "functionCall": {"name": "vep_consequence", "args": {"variant": VARIANT}},
                    "thoughtSignature": "sig-abc-123",
                },
                {"functionCall": {"name": "gnomad_frequency", "args": {"variant": VARIANT}}},
                {"functionCall": {"name": "alphamissense_score", "args": {"variant": VARIANT}}},
            ]
        ),
        # Turn 2: follow-up structural tools using UniProt accession/residue from VEP.
        _gemini_turn(
            [
                {"functionCall": {"name": "uniprot_features", "args": {"accession": "P38398", "residue": 356.0}}},
                {"functionCall": {"name": "alphafold_plddt", "args": {"accession": "P38398", "residue": 356}}},
            ]
        ),
        # Turn 3: final report wrapped in markdown code fences + an internal thought part.
        _gemini_turn(
            [
                {"text": "internal reasoning", "thought": True},
                {"text": f"```json\n{json.dumps(final_payload)}\n```"},
            ]
        ),
    ]

    transport = _make_combined_transport(
        gemini_turns,
        recorded_gemini_requests=recorded,
        fail_on_clinvar=True,
    )
    with httpx.Client(transport=transport) as client:
        report = classify_variant(
            VARIANT,
            eval_mode=True,
            model_id="models/gemini-2.5-flash",
            api_key="test-key",
            cache=DiskCache(tmp_path),
            client=client,
            sleep_fn=NO_SLEEP,
        )

    assert report.label == "likely_benign"
    assert report.eval_mode is True
    assert report.flagged_tool_error is False
    assert report.model_id == "gemini-2.5-flash"
    assert report.grounding_failures == 0
    assert [tc.call_id for tc in report.tool_calls] == [
        "call_001_vep_consequence",
        "call_002_gnomad_frequency",
        "call_003_alphamissense_score",
        "call_004_uniprot_features",
        "call_005_alphafold_plddt",
    ]
    assert len(report.evidence) == 4
    assert len(recorded) == 3

    # API key passed via header, not URL.
    assert "test-key" not in recorded[0]["url"]
    assert recorded[0]["headers"]["x-goog-api-key"] == "test-key"

    # thoughtSignature preserved in turn 2 contents.
    turn2_model_parts = recorded[1]["body"]["contents"][1]["parts"]
    assert turn2_model_parts[0]["thoughtSignature"] == "sig-abc-123"


def test_eval_mode_leakage_guard_declarations_hallucinated_call_and_cache_isolation(
    tmp_path: Path,
) -> None:
    std_names = [d["name"] for d in get_tool_declarations(eval_mode=False)]
    eval_names = [d["name"] for d in get_tool_declarations(eval_mode=True)]
    assert "clinvar_lookup" in std_names
    assert "clinvar_lookup" not in eval_names

    # Direct dispatch_tool must fail loudly in eval_mode.
    with pytest.raises(EvalModeLeakageError):
        dispatch_tool(
            "clinvar_lookup",
            {"variant": VARIANT},
            target_variant=Variant.parse(VARIANT),
            eval_mode=True,
            call_id="call_001_clinvar_lookup",
            sleep_fn=NO_SLEEP,
        )

    # Even if a model hallucinates a clinvar_lookup call in eval_mode, it must be blocked without touching NCBI.
    recorded: list[dict[str, Any]] = []
    gemini_turns = [
        _gemini_turn(
            [
                {"functionCall": {"name": "clinvar_lookup", "args": {"variant": VARIANT}}},
                {"functionCall": {"name": "gnomad_frequency", "args": {"variant": VARIANT}}},
            ]
        ),
        _gemini_turn(
            [
                {
                    "text": json.dumps(
                        {
                            "label": "likely_benign",
                            "summary": "High gnomAD allele frequency supports benign.",
                            "evidence": [
                                {
                                    "tool_call_id": "call_001_gnomad_frequency",
                                    "claim": "Combined AF > 5% in gnomAD v4.",
                                    "direction": "benign",
                                }
                            ],
                        }
                    )
                }
            ]
        ),
    ]
    cache = DiskCache(tmp_path)
    transport = _make_combined_transport(
        gemini_turns,
        recorded_gemini_requests=recorded,
        fail_on_clinvar=True,
    )
    with httpx.Client(transport=transport) as client:
        report = classify_variant(
            VARIANT,
            eval_mode=True,
            api_key="test-key",
            cache=cache,
            client=client,
            sleep_fn=NO_SLEEP,
        )

    assert report.label == "likely_benign"
    assert [tc.tool for tc in report.tool_calls] == ["gnomad_frequency"]

    # First Gemini request (system prompt + declarations + user prompt) must contain zero ClinVar/leak markers.
    req0_json = json.dumps(recorded[0]["body"])
    for marker in LEAK_MARKERS + ("clinvar", "ClinVar"):
        assert marker not in req0_json

    # Final serialized report must contain zero ClinVar/leak markers.
    report_json = report.model_dump_json()
    for marker in LEAK_MARKERS + ("clinvar_lookup", "VCV000041803"):
        assert marker not in report_json

    # Standard-mode run uses separate LLM cache namespace and cannot leak into eval_mode.
    std_turns = [
        _gemini_turn([{"functionCall": {"name": "clinvar_lookup", "args": {"variant": VARIANT}}}]),
        _gemini_turn(
            [
                {
                    "text": json.dumps(
                        {
                            "label": "likely_benign",
                            "summary": "ClinVar 3-star Benign.",
                            "evidence": [
                                {
                                    "tool_call_id": "call_001_clinvar_lookup",
                                    "claim": "ClinVar VCV000041803 Benign (3 stars).",
                                    "direction": "benign",
                                }
                            ],
                        }
                    )
                }
            ]
        ),
    ]
    with httpx.Client(transport=_make_combined_transport(std_turns)) as std_client:
        std_report = classify_variant(
            VARIANT,
            eval_mode=False,
            api_key="test-key",
            cache=cache,
            client=std_client,
            sleep_fn=NO_SLEEP,
        )
    assert std_report.tool_calls[0].tool == "clinvar_lookup"
    assert (tmp_path / "gemini_std").is_dir()
    assert (tmp_path / "gemini_eval").is_dir()


def test_grounding_retry_succeeds_and_exhaustion_abstains_p2_r10(tmp_path: Path) -> None:
    # Case 1: first final JSON has invented call_id, second attempt fixes it.
    retry_turns = [
        _gemini_turn([{"functionCall": {"name": "gnomad_frequency", "args": {"variant": VARIANT}}}]),
        _gemini_turn(
            [
                {
                    "text": json.dumps(
                        {
                            "label": "likely_benign",
                            "summary": "Common variant.",
                            "evidence": [
                                {
                                    "tool_call_id": "call_999_invented",
                                    "claim": "AF > 5%",
                                    "direction": "benign",
                                }
                            ],
                        }
                    )
                }
            ]
        ),
        _gemini_turn(
            [
                {
                    "text": json.dumps(
                        {
                            "label": "likely_benign",
                            "summary": "Common variant in gnomAD.",
                            "evidence": [
                                {
                                    "tool_call_id": "call_001_gnomad_frequency",
                                    "claim": "Combined AF > 5% in gnomAD v4.",
                                    "direction": "benign",
                                }
                            ],
                        }
                    )
                }
            ]
        ),
    ]
    with httpx.Client(transport=_make_combined_transport(retry_turns)) as client:
        repaired = classify_variant(
            VARIANT,
            eval_mode=True,
            api_key="test-key",
            cache=DiskCache(tmp_path / "c1"),
            client=client,
            sleep_fn=NO_SLEEP,
        )
    assert repaired.label == "likely_benign"
    assert repaired.grounding_failures == 1

    # Case 2: non-uncertain with empty evidence fails repeatedly -> abstains as uncertain.
    bad_empty = json.dumps({"label": "likely_pathogenic", "summary": "No citations.", "evidence": []})
    exhaust_turns = [
        _gemini_turn([{"text": bad_empty}]),
        _gemini_turn([{"text": bad_empty}]),
    ]
    with httpx.Client(transport=_make_combined_transport(exhaust_turns)) as client:
        abstained = classify_variant(
            VARIANT,
            eval_mode=True,
            api_key="test-key",
            cache=DiskCache(tmp_path / "c2"),
            client=client,
            max_grounding_retries=1,
            sleep_fn=NO_SLEEP,
        )
    assert abstained.label == "uncertain"
    assert abstained.grounding_failures == 2
    assert abstained.evidence == []
    assert "failed grounding/schema validation" in abstained.summary


def test_key_tool_error_forces_uncertain_and_flags_run_d7(tmp_path: Path) -> None:
    turns = [
        _gemini_turn(
            [
                {"functionCall": {"name": "gnomad_frequency", "args": {"variant": VARIANT}}},
                {"functionCall": {"name": "alphamissense_score", "args": {"variant": VARIANT}}},
            ]
        ),
        _gemini_turn(
            [
                {
                    "text": json.dumps(
                        {
                            "label": "likely_benign",
                            "summary": "AlphaMissense score is 0.1088.",
                            "evidence": [
                                {
                                    "tool_call_id": "call_002_alphamissense_score",
                                    "claim": "AlphaMissense score 0.1088 (< 0.34).",
                                    "direction": "benign",
                                }
                            ],
                        }
                    )
                }
            ]
        ),
    ]
    transport = _make_combined_transport(
        turns,
        tool_overrides={"gnomad.broadinstitute.org": httpx.Response(503)},
    )
    with httpx.Client(transport=transport) as client:
        report = classify_variant(
            VARIANT,
            eval_mode=True,
            api_key="test-key",
            cache=DiskCache(tmp_path),
            client=client,
            sleep_fn=NO_SLEEP,
        )

    assert report.label == "uncertain"
    assert report.flagged_tool_error is True
    assert "gnomad_frequency" in report.summary


def test_non_key_tool_error_flags_without_overriding_label(tmp_path: Path) -> None:
    turns = [
        _gemini_turn(
            [
                {"functionCall": {"name": "gnomad_frequency", "args": {"variant": VARIANT}}},
                {"functionCall": {"name": "alphafold_plddt", "args": {"accession": "P38398", "residue": 356}}},
            ]
        ),
        _gemini_turn(
            [
                {
                    "text": json.dumps(
                        {
                            "label": "likely_benign",
                            "summary": "Common variant in gnomAD; AlphaFold unavailable.",
                            "evidence": [
                                {
                                    "tool_call_id": "call_001_gnomad_frequency",
                                    "claim": "Combined AF > 5% in gnomAD v4.",
                                    "direction": "benign",
                                }
                            ],
                        }
                    )
                }
            ]
        ),
    ]
    transport = _make_combined_transport(
        turns,
        tool_overrides={"alphafold.ebi.ac.uk": httpx.Response(503)},
    )
    with httpx.Client(transport=transport) as client:
        report = classify_variant(
            VARIANT,
            eval_mode=True,
            api_key="test-key",
            cache=DiskCache(tmp_path),
            client=client,
            sleep_fn=NO_SLEEP,
        )

    assert report.label == "likely_benign"
    assert report.flagged_tool_error is True


def test_step_limit_abstains_cleanly(tmp_path: Path) -> None:
    turns = [
        _gemini_turn([{"functionCall": {"name": "vep_consequence", "args": {"variant": VARIANT}}}]),
        _gemini_turn([{"functionCall": {"name": "gnomad_frequency", "args": {"variant": VARIANT}}}]),
    ]
    with httpx.Client(transport=_make_combined_transport(turns)) as client:
        report = classify_variant(
            VARIANT,
            eval_mode=True,
            api_key="test-key",
            cache=DiskCache(tmp_path),
            client=client,
            max_steps=2,
            sleep_fn=NO_SLEEP,
        )

    assert report.label == "uncertain"
    assert "max_steps (2)" in report.summary
    assert len(report.tool_calls) == 2


def test_llm_response_cache_replays_offline_and_never_caches_errors_r5(tmp_path: Path) -> None:
    cache = DiskCache(tmp_path)
    turns = [
        _gemini_turn([{"functionCall": {"name": "gnomad_frequency", "args": {"variant": VARIANT}}}]),
        _gemini_turn(
            [
                {
                    "text": json.dumps(
                        {
                            "label": "likely_benign",
                            "summary": "Common variant in gnomAD.",
                            "evidence": [
                                {
                                    "tool_call_id": "call_001_gnomad_frequency",
                                    "claim": "Combined AF > 5%.",
                                    "direction": "benign",
                                }
                            ],
                        }
                    )
                }
            ]
        ),
    ]
    with httpx.Client(transport=_make_combined_transport(turns)) as client:
        r1 = classify_variant(VARIANT, eval_mode=True, api_key="test-key", cache=cache, client=client, sleep_fn=NO_SLEEP)

    # Replay with a transport that fails on any HTTP call -> both tools and Gemini hit cache.
    dead = httpx.MockTransport(lambda req: (_ for _ in ()).throw(AssertionError(f"Unexpected network call: {req.url}")))
    with httpx.Client(transport=dead) as dead_client:
        r2 = classify_variant(VARIANT, eval_mode=True, api_key=None, cache=cache, client=dead_client, sleep_fn=NO_SLEEP)

    assert r2.label == r1.label == "likely_benign"
    assert r2.evidence == r1.evidence

    # HTTP 500 from Gemini raises GeminiAPIError and is never cached.
    err_cache = DiskCache(tmp_path / "err")
    err_transport = _make_combined_transport([httpx.Response(500, json={"error": {"message": "server boom"}})] * 3)
    with httpx.Client(transport=err_transport) as err_client:
        with pytest.raises(GeminiAPIError, match="HTTP 500: server boom"):
            classify_variant(VARIANT, eval_mode=True, api_key="test-key", cache=err_cache, client=err_client, sleep_fn=NO_SLEEP)
    assert not (tmp_path / "err" / "gemini_eval").exists()

    # Missing API key raises GeminiAPIError before hitting network.
    with httpx.Client(transport=dead) as dead_client:
        with pytest.raises(GeminiAPIError, match="GEMINI_API_KEY"):
            classify_variant(VARIANT, eval_mode=True, api_key="", cache=None, client=dead_client, sleep_fn=NO_SLEEP)


def test_normalize_model_id_and_cli_classify(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    assert normalize_model_id("models/gemini-2.5-flash") == "gemini-2.5-flash"
    with pytest.raises(ValueError):
        normalize_model_id("   ")

    fake_report = Report(
        variant=Variant.parse(VARIANT),
        label="likely_benign",
        summary="Stubbed CLI report.",
        eval_mode=True,
        model_id="gemini-2.5-flash",
        evidence=[
            EvidenceItem(tool_call_id="call_001_gnomad_frequency", claim="AF > 5%", direction="benign")
        ],
        tool_calls=[
            ToolResult(call_id="call_001_gnomad_frequency", tool="gnomad_frequency", status="found", data={"combined_af": 0.06})
        ],
    )
    monkeypatch.setattr("via.cli.classify_variant", lambda *args, **kwargs: fake_report)

    rc = cli_main(["classify", VARIANT, "--eval-mode", "--no-cache"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["label"] == "likely_benign"
    assert out["eval_mode"] is True

    def _fail(*args: Any, **kwargs: Any) -> Report:
        raise GeminiAPIError("GEMINI_API_KEY is not set.")

    monkeypatch.setattr("via.cli.classify_variant", _fail)
    rc_err = cli_main(["classify", VARIANT])
    assert rc_err == 2
    assert "GEMINI_API_KEY" in capsys.readouterr().err
