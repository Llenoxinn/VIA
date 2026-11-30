"""Offline tests for M3 ClinVar eval dataset builder and end-to-end eval leakage guard (P1, P3, P4, R2, R6, R7)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from eval.dataset import (
    EvalRecord,
    build_datasets,
    extract_missense_change,
    load_blinded_variants,
    load_clinvar_missense_pool,
    load_eval_records,
    parse_clinvar_date,
    parse_merged_label,
    parse_review_stars,
)
from tests.test_agent import _gemini_turn, _make_combined_transport
from tests.test_leakage import LEAK_MARKERS
from tests.test_tools import NO_SLEEP
from via.agent import classify_variant
from via.cache import DiskCache

FIXTURE_TSV = Path(__file__).parent / "fixtures" / "clinvar_variant_summary_sample.tsv"


def test_parsers_cover_missense_labels_stars_and_dates() -> None:
    assert parse_review_stars("practice guideline") == 4
    assert parse_review_stars("reviewed by expert panel") == 3
    assert parse_review_stars("criteria provided, multiple submitters, no conflicts") == 2
    assert parse_review_stars("criteria provided, single submitter") == 1
    assert parse_review_stars("no assertion criteria provided") == 0

    assert parse_merged_label("Pathogenic") == ("pathogenic", True)
    assert parse_merged_label("Likely pathogenic") == ("pathogenic", False)
    assert parse_merged_label("Pathogenic/Likely pathogenic") == ("pathogenic", False)
    assert parse_merged_label("Benign") == ("benign", True)
    assert parse_merged_label("Likely benign") == ("benign", False)
    assert parse_merged_label("Benign/Likely benign") == ("benign", False)
    for excluded in (
        "Uncertain significance",
        "Conflicting classifications of pathogenicity",
        "Pathogenic; drug response",
        "Benign; other",
    ):
        assert parse_merged_label(excluded) is None

    assert extract_missense_change("NM_000552.5(VWF):c.4883T>C (p.Ile1628Thr)") == "p.Ile1628Thr"
    assert extract_missense_change("NM_000552.5(VWF):c.4883T>C (p.Ile1628=)") is None
    assert extract_missense_change("NM_000552.5(VWF):c.4883T>C (p.Arg100Ter)") is None
    assert extract_missense_change("NM_000552.5(VWF):c.1A>G (p.Met1Val)") is None
    assert extract_missense_change("NM_000552.5(VWF):c.100_101del (p.Ala34fs)") is None
    assert extract_missense_change("NM_000552.5(VWF):c.100+1G>A") is None

    assert parse_clinvar_date("Aug 13, 2024") == "2024-08-13"
    assert parse_clinvar_date("2025-04-01") == "2025-04-01"
    assert parse_clinvar_date("-") is None


def test_load_pool_filters_non_missense_non_grch38_somatic_and_low_star() -> None:
    pool = load_clinvar_missense_pool(FIXTURE_TSV)
    # Fixture has 38 rows: 32 valid (16 3-star + 16 2-star) and 6 excluded (syn, nonsense, VUS, 1-star, GRCh37, somatic).
    assert len(pool) == 32
    assert all(rec.stars >= 2 for rec in pool)
    assert sum(1 for rec in pool if rec.stars >= 3) == 16
    assert sum(1 for rec in pool if rec.stars == 2) == 16
    assert sum(1 for rec in pool if rec.label == "pathogenic") == 16
    assert sum(1 for rec in pool if rec.label == "benign") == 16


def test_build_datasets_deterministic_disjoint_balanced_and_r7_shrink(tmp_path: Path) -> None:
    out1 = tmp_path / "run1"
    out2 = tmp_path / "run2"

    m1 = build_datasets(
        FIXTURE_TSV,
        out1,
        seed=42,
        cutoff_date="2024-12-31",
        main_size=8,
        secondary_size=6,
        post_cutoff_size=6,
        dev_size=4,
    )
    m2 = build_datasets(
        FIXTURE_TSV,
        out2,
        seed=42,
        cutoff_date="2024-12-31",
        main_size=8,
        secondary_size=6,
        post_cutoff_size=6,
        dev_size=4,
    )

    # Byte-identical reproducibility across runs with the same seed (P4).
    assert m1 == m2
    for fname in ("main.jsonl", "secondary.jsonl", "post_cutoff.jsonl", "definite_main.jsonl", "dev.jsonl", "manifest.json"):
        assert (out1 / fname).read_text(encoding="utf-8") == (out2 / fname).read_text(encoding="utf-8")

    main = load_eval_records(out1 / "main.jsonl")
    secondary = load_eval_records(out1 / "secondary.jsonl")
    post_cutoff = load_eval_records(out1 / "post_cutoff.jsonl")
    definite_main = load_eval_records(out1 / "definite_main.jsonl")
    dev = load_eval_records(out1 / "dev.jsonl")

    # Exact target sizes and 50/50 class balance.
    assert len(main) == 8 and sum(r.label == "pathogenic" for r in main) == 4
    assert len(secondary) == 6 and sum(r.label == "pathogenic" for r in secondary) == 3
    assert len(post_cutoff) == 6 and sum(r.label == "pathogenic" for r in post_cutoff) == 3
    assert len(dev) == 4 and sum(r.label == "pathogenic" for r in dev) == 2

    # Star and date constraints hold strictly.
    assert all(r.stars >= 3 for r in main)
    assert all(r.stars == 2 for r in secondary)
    assert all(r.stars >= 2 and r.last_evaluated is not None and r.last_evaluated > "2024-12-31" for r in post_cutoff)

    # Definite sub-score is strictly a subset of Main with definite labels.
    main_ids = {r.variant_id for r in main}
    assert {r.variant_id for r in definite_main} <= main_ids
    assert all(r.is_definite and r.clinvar_sig in ("Pathogenic", "Benign") for r in definite_main)

    # Mutual disjointness across Main, Secondary, Post-cutoff, and Dev.
    independent_sets = [
        {r.variant_id for r in main},
        {r.variant_id for r in secondary},
        {r.variant_id for r in post_cutoff},
        {r.variant_id for r in dev},
    ]
    assert sum(len(s) for s in independent_sets) == len(set().union(*independent_sets))

    # R7 shrink check: requesting more than available shrinks cleanly while staying balanced.
    out_big = tmp_path / "big"
    m_big = build_datasets(
        FIXTURE_TSV,
        out_big,
        seed=42,
        cutoff_date="2024-12-31",
        main_size=200,
        secondary_size=200,
        post_cutoff_size=100,
        dev_size=20,
    )
    assert m_big.splits["main"].total == 16
    assert m_big.splits["main"].pathogenic == m_big.splits["main"].benign == 8


def test_duplicate_conflicting_rows_are_dropped(tmp_path: Path) -> None:
    lines = FIXTURE_TSV.read_text(encoding="utf-8").splitlines()
    header = lines[0]
    first_data = lines[1].split("\t")
    cols = header.split("\t")
    cs_idx = cols.index("ClinicalSignificance")

    conflict_row = list(first_data)
    conflict_row[cs_idx] = "Benign" if first_data[cs_idx] == "Pathogenic" else "Pathogenic"

    dup_tsv = tmp_path / "conflict.tsv"
    dup_tsv.write_text("\n".join([header, lines[1], "\t".join(conflict_row)]) + "\n", encoding="utf-8")

    assert load_clinvar_missense_pool(dup_tsv) == []


def test_eval_dataset_blinded_loader_zero_leakage_into_agent_p1(tmp_path: Path) -> None:
    # Write a single EvalRecord containing sensitive ClinVar ground truth for BRCA1 Q356R (P7 verified).
    record = EvalRecord(
        variant_id="17:43094464:T:C",
        gene="BRCA1",
        protein_change="p.Gln356Arg",
        label="benign",
        clinvar_sig="Benign",
        is_definite=True,
        stars=3,
        last_evaluated="2025-06-01",
        variation_id="41803",
        split="main",
    )
    split_file = tmp_path / "main.jsonl"
    split_file.write_text(record.model_dump_json() + "\n", encoding="utf-8")

    blinded = load_blinded_variants(split_file)
    assert blinded == ["17:43094464:T:C"]

    recorded_requests: list[dict[str, Any]] = []
    gemini_turns = [
        _gemini_turn(
            [
                {"functionCall": {"name": "vep_consequence", "args": {"variant": blinded[0]}}},
                {"functionCall": {"name": "gnomad_frequency", "args": {"variant": blinded[0]}}},
                {"functionCall": {"name": "alphamissense_score", "args": {"variant": blinded[0]}}},
            ]
        ),
        _gemini_turn(
            [
                {
                    "text": json.dumps(
                        {
                            "label": "likely_benign",
                            "summary": "Common in gnomAD and low AlphaMissense score.",
                            "evidence": [
                                {
                                    "tool_call_id": "call_002_gnomad_frequency",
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
        gemini_turns,
        recorded_gemini_requests=recorded_requests,
        fail_on_clinvar=True,
    )
    with httpx.Client(transport=transport) as client:
        report = classify_variant(
            blinded[0],
            eval_mode=True,
            api_key="test-key",
            cache=DiskCache(tmp_path / "cache"),
            client=client,
            sleep_fn=NO_SLEEP,
        )

    assert report.eval_mode is True
    assert report.label == "likely_benign"

    # Ground-truth ClinVar fields and VEP colocated leak markers must NEVER appear in any LLM request or trace.
    all_gemini_payloads = json.dumps(recorded_requests)
    for marker in LEAK_MARKERS + ("clinvar", "ClinVar", "41803", "2025-06-01"):
        assert marker not in all_gemini_payloads
    for marker in LEAK_MARKERS + ("clinvar_lookup", "VCV000041803"):
        assert marker not in report.model_dump_json()
