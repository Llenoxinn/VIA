"""M3 ClinVar evaluation dataset builder and leakage-safe loader (PLAN §3.3, P1, P4, R2, R6, R7).

Streams NCBI ClinVar `variant_summary.txt.gz` (or plain TSV for offline tests) and builds
deterministic, balanced, mutually disjoint GRCh38 missense SNV evaluation splits:
  - main:        ClinVar >= 3-star (expert panel / practice guideline), ~200 balanced
  - secondary:   ClinVar 2-star (multiple submitters, no conflicts), ~200 balanced
  - post_cutoff: ClinVar >= 2-star with LastEvaluated strictly after model training cutoff, ~100 balanced
  - definite_main: subset of `main` with definite Pathogenic / Benign labels (sub-analysis)
  - dev:         20 balanced variants, disjoint from all evaluation splits

Usage:
    python -m eval.dataset --input data/variant_summary.txt.gz --output eval/datasets --seed 42
"""

from __future__ import annotations

import argparse
import csv
import gzip
import json
import random
import re
from collections import defaultdict
from datetime import date, datetime
from pathlib import Path
from typing import Any, Literal, TextIO

from pydantic import BaseModel, Field

from via.schema import VALID_BASES, VALID_CHROMS, Variant

EvalLabel = Literal["pathogenic", "benign"]
SplitName = Literal["main", "secondary", "post_cutoff", "definite_main", "dev"]

DEFAULT_INPUT = Path("data/variant_summary.txt.gz")
DEFAULT_OUTPUT = Path("eval/datasets")
DEFAULT_SEED = 42
DEFAULT_CUTOFF_DATE = "2025-01-31"  # Matches gemini-2.5-flash knowledge cutoff; rebuild if model changes.

# Canonical 20 amino acid 3-letter codes (excludes Ter, Sec, '=', '?', 'fs', 'ext').
_AA3 = frozenset(
    {
        "Ala",
        "Arg",
        "Asn",
        "Asp",
        "Cys",
        "Gln",
        "Glu",
        "Gly",
        "His",
        "Ile",
        "Leu",
        "Lys",
        "Met",
        "Phe",
        "Pro",
        "Ser",
        "Thr",
        "Trp",
        "Tyr",
        "Val",
    }
)
_MISSENSE_RE = re.compile(r"\(p\.([A-Z][a-z]{2})(\d+)([A-Z][a-z]{2})\)")

_PATHOGENIC_SIGS = frozenset({"Pathogenic", "Likely pathogenic", "Pathogenic/Likely pathogenic"})
_BENIGN_SIGS = frozenset({"Benign", "Likely benign", "Benign/Likely benign"})
_DEFINITE_SIGS = frozenset({"Pathogenic", "Benign"})


class EvalRecord(BaseModel):
    """One ground-truth ClinVar evaluation record (ground truth NEVER sent to agent in eval_mode)."""

    variant_id: str
    gene: str
    protein_change: str
    label: EvalLabel
    clinvar_sig: str
    is_definite: bool
    stars: int
    last_evaluated: str | None = None
    variation_id: str
    split: SplitName

    def to_agent_input(self) -> str:
        """Return ONLY the canonical GRCh38 variant ID, stripping all ClinVar ground truth (P1)."""
        return self.variant_id


class SplitSummary(BaseModel):
    """Summary statistics for one evaluation split (supports R7 and per-gene reporting)."""

    total: int
    pathogenic: int
    benign: int
    definite_total: int
    definite_pathogenic: int
    definite_benign: int
    unique_genes: int
    per_gene: dict[str, dict[str, int]] = Field(default_factory=dict)


class DatasetManifest(BaseModel):
    """Reproducible build metadata and counts for all M3 evaluation splits."""

    seed: int
    cutoff_date: str
    source_file: str
    pool_counts: dict[str, dict[str, int]]
    splits: dict[str, SplitSummary]


def parse_review_stars(review_status: str) -> int:
    """Map ClinVar ReviewStatus string to 0–4 gold stars."""
    rs = review_status.strip().lower()
    if rs == "practice guideline":
        return 4
    if rs == "reviewed by expert panel":
        return 3
    if rs == "criteria provided, multiple submitters, no conflicts":
        return 2
    if "single submitter" in rs or "conflicting" in rs:
        return 1
    return 0


def parse_merged_label(clinvar_sig: str) -> tuple[EvalLabel, bool] | None:
    """Map strict ClinVar ClinicalSignificance to (merged_label, is_definite), or None if excluded."""
    sig = clinvar_sig.strip()
    if sig in _PATHOGENIC_SIGS:
        return "pathogenic", sig in _DEFINITE_SIGS
    if sig in _BENIGN_SIGS:
        return "benign", sig in _DEFINITE_SIGS
    return None


def extract_missense_change(name: str) -> str | None:
    """Extract HGVS missense protein change (e.g. 'p.Ile1628Thr'), excluding syn/nonsense/start-loss."""
    match = _MISSENSE_RE.search(name)
    if not match:
        return None
    ref_aa, pos_str, alt_aa = match.group(1), match.group(2), match.group(3)
    if ref_aa not in _AA3 or alt_aa not in _AA3:
        return None
    if ref_aa == alt_aa:
        return None
    pos = int(pos_str)
    if pos < 1 or (pos == 1 and ref_aa == "Met"):
        return None
    return f"p.{ref_aa}{pos}{alt_aa}"


def parse_clinvar_date(raw: str) -> str | None:
    """Parse ClinVar LastEvaluated ('Aug 13, 2024' or 'YYYY-MM-DD') to ISO 'YYYY-MM-DD'."""
    cleaned = raw.strip()
    if not cleaned or cleaned == "-":
        return None
    for fmt in ("%b %d, %Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(cleaned, fmt).date().isoformat()
        except ValueError:
            continue
    return None


def _open_tsv(path: Path) -> TextIO:
    if path.suffix.lower() == ".gz":
        return gzip.open(path, "rt", encoding="utf-8", errors="replace")
    return path.open("rt", encoding="utf-8", errors="replace")


def _better_candidate(new: EvalRecord, existing: EvalRecord) -> bool:
    new_key = (new.stars, new.last_evaluated or "", int(new.variation_id) if new.variation_id.isdigit() else 0)
    old_key = (
        existing.stars,
        existing.last_evaluated or "",
        int(existing.variation_id) if existing.variation_id.isdigit() else 0,
    )
    return new_key > old_key


def load_clinvar_missense_pool(source_path: Path) -> list[EvalRecord]:
    """Stream ClinVar TSV/TSV.GZ and return deduplicated GRCh38 germline missense SNVs (>= 2-star)."""
    csv.field_size_limit(10_000_000)
    by_variant: dict[str, EvalRecord] = {}
    conflicting: set[str] = set()

    with _open_tsv(source_path) as fh:
        reader = csv.DictReader(fh, delimiter="\t")
        for row in reader:
            if row.get("Assembly") != "GRCh38":
                continue
            if row.get("Type") != "single nucleotide variant":
                continue

            origin = (row.get("OriginSimple") or "").strip().lower()
            if "germline" not in origin:
                continue

            stars = parse_review_stars(row.get("ReviewStatus") or "")
            if stars < 2:
                continue

            sig_raw = (row.get("ClinicalSignificance") or "").strip()
            label_info = parse_merged_label(sig_raw)
            if label_info is None:
                continue
            label, is_definite = label_info

            protein_change = extract_missense_change(row.get("Name") or "")
            if protein_change is None:
                continue

            gene = (row.get("GeneSymbol") or "").strip()
            if not gene or gene == "-" or ";" in gene:
                continue

            chrom = (row.get("Chromosome") or "").strip().upper()
            pos_str = (row.get("PositionVCF") or "").strip()
            ref = (row.get("ReferenceAlleleVCF") or "").strip().upper()
            alt = (row.get("AlternateAlleleVCF") or "").strip().upper()
            if (
                chrom not in VALID_CHROMS
                or not pos_str.isdigit()
                or int(pos_str) < 1
                or ref not in VALID_BASES
                or alt not in VALID_BASES
                or ref == alt
            ):
                continue

            variant = Variant(chrom=chrom, pos=int(pos_str), ref=ref, alt=alt)
            cid = variant.canonical_id
            if cid in conflicting:
                continue

            record = EvalRecord(
                variant_id=cid,
                gene=gene,
                protein_change=protein_change,
                label=label,
                clinvar_sig=sig_raw,
                is_definite=is_definite,
                stars=stars,
                last_evaluated=parse_clinvar_date(row.get("LastEvaluated") or ""),
                variation_id=(row.get("VariationID") or "").strip(),
                split="main",  # placeholder until assigned by sampler
            )

            prev = by_variant.get(cid)
            if prev is None:
                by_variant[cid] = record
            elif prev.label != record.label:
                conflicting.add(cid)
                del by_variant[cid]
            elif _better_candidate(record, prev):
                by_variant[cid] = record

    return [by_variant[k] for k in sorted(by_variant)]


def _round_robin_sample(
    candidates: list[EvalRecord],
    count: int,
    rng: random.Random,
) -> list[EvalRecord]:
    """Sample up to `count` records maximizing gene diversity via deterministic round-robin."""
    if count <= 0 or not candidates:
        return []

    by_gene: dict[str, list[EvalRecord]] = defaultdict(list)
    for rec in candidates:
        by_gene[rec.gene].append(rec)

    genes = sorted(by_gene)
    for gene in genes:
        by_gene[gene].sort(key=lambda r: r.variant_id)
        rng.shuffle(by_gene[gene])
    rng.shuffle(genes)

    picked: list[EvalRecord] = []
    active_genes = list(genes)
    while len(picked) < count and active_genes:
        next_active: list[str] = []
        for gene in active_genes:
            if len(picked) >= count:
                break
            bucket = by_gene[gene]
            if bucket:
                picked.append(bucket.pop())
                if bucket:
                    next_active.append(gene)
        active_genes = next_active

    return picked


def _sample_balanced(
    candidates: list[EvalRecord],
    target_total: int,
    split: SplitName,
    rng: random.Random,
) -> list[EvalRecord]:
    """Sample a 50/50 balanced split, shrinking equally if either class is short (R6, R7)."""
    if target_total < 0 or target_total % 2 != 0:
        raise ValueError(f"target_total for {split!r} must be a non-negative even integer")
    per_class_target = target_total // 2
    path_pool = [r for r in candidates if r.label == "pathogenic"]
    ben_pool = [r for r in candidates if r.label == "benign"]
    per_class = min(per_class_target, len(path_pool), len(ben_pool))

    chosen = _round_robin_sample(path_pool, per_class, rng) + _round_robin_sample(ben_pool, per_class, rng)
    chosen.sort(key=lambda r: r.variant_id)
    return [r.model_copy(update={"split": split}) for r in chosen]


def summarize_split(records: list[EvalRecord]) -> SplitSummary:
    """Compute class, definite, and per-gene counts for one split."""
    per_gene: dict[str, dict[str, int]] = {}
    path_n = 0
    ben_n = 0
    def_path = 0
    def_ben = 0

    for rec in records:
        counts = per_gene.setdefault(rec.gene, {"pathogenic": 0, "benign": 0})
        counts[rec.label] += 1
        if rec.label == "pathogenic":
            path_n += 1
            if rec.is_definite:
                def_path += 1
        else:
            ben_n += 1
            if rec.is_definite:
                def_ben += 1

    sorted_per_gene = {gene: per_gene[gene] for gene in sorted(per_gene)}
    return SplitSummary(
        total=len(records),
        pathogenic=path_n,
        benign=ben_n,
        definite_total=def_path + def_ben,
        definite_pathogenic=def_path,
        definite_benign=def_ben,
        unique_genes=len(sorted_per_gene),
        per_gene=sorted_per_gene,
    )


def _pool_stats(records: list[EvalRecord]) -> dict[str, int]:
    path_n = sum(1 for r in records if r.label == "pathogenic")
    ben_n = sum(1 for r in records if r.label == "benign")
    return {
        "total": len(records),
        "pathogenic": path_n,
        "benign": ben_n,
        "unique_genes": len({r.gene for r in records}),
    }


def _validate_cutoff_date(cutoff_date: str) -> str:
    try:
        parsed = date.fromisoformat(cutoff_date.strip())
    except ValueError as exc:
        raise ValueError(f"cutoff_date must be ISO YYYY-MM-DD (got {cutoff_date!r})") from exc
    return parsed.isoformat()


def build_datasets_from_pool(
    pool: list[EvalRecord],
    *,
    seed: int = DEFAULT_SEED,
    cutoff_date: str = DEFAULT_CUTOFF_DATE,
    main_size: int = 200,
    secondary_size: int = 200,
    post_cutoff_size: int = 100,
    dev_size: int = 20,
    source_file: str = str(DEFAULT_INPUT),
) -> tuple[dict[SplitName, list[EvalRecord]], DatasetManifest]:
    """Deterministically build all mutually disjoint M3 evaluation splits from a ClinVar pool."""
    cutoff_iso = _validate_cutoff_date(cutoff_date)
    rng = random.Random(seed)

    pool_3plus = [r for r in pool if r.stars >= 3]
    pool_2star = [r for r in pool if r.stars == 2]
    pool_post = [r for r in pool if r.stars >= 2 and r.last_evaluated is not None and r.last_evaluated > cutoff_iso]

    pool_counts = {
        "star_3plus": _pool_stats(pool_3plus),
        "star_2": _pool_stats(pool_2star),
        "post_cutoff_2plus": _pool_stats(pool_post),
    }

    used_ids: set[str] = set()

    # 1. Main (headline >= 3-star set)
    main_records = _sample_balanced(pool_3plus, main_size, "main", rng)
    used_ids.update(r.variant_id for r in main_records)

    # 2. Dev (disjoint from Main, drawn from remaining >= 3-star first, falling back to >= 2-star if needed)
    rem_3plus = [r for r in pool_3plus if r.variant_id not in used_ids]
    dev_source = (
        rem_3plus
        if min(
            sum(1 for r in rem_3plus if r.label == "pathogenic"),
            sum(1 for r in rem_3plus if r.label == "benign"),
        )
        >= dev_size // 2
        else [r for r in pool if r.variant_id not in used_ids]
    )
    dev_records = _sample_balanced(dev_source, dev_size, "dev", rng)
    used_ids.update(r.variant_id for r in dev_records)

    # 3. Post-cutoff (>= 2-star, LastEvaluated > cutoff_date, disjoint from Main and Dev)
    rem_post = [r for r in pool_post if r.variant_id not in used_ids]
    post_records = _sample_balanced(rem_post, post_cutoff_size, "post_cutoff", rng)
    used_ids.update(r.variant_id for r in post_records)

    # 4. Secondary (2-star, disjoint from Main, Dev, and Post-cutoff)
    rem_2star = [r for r in pool_2star if r.variant_id not in used_ids]
    secondary_records = _sample_balanced(rem_2star, secondary_size, "secondary", rng)
    used_ids.update(r.variant_id for r in secondary_records)

    # 5. Definite sub-score (subset of Main restricted to definite Pathogenic / Benign)
    definite_main_records = [
        r.model_copy(update={"split": "definite_main"}) for r in main_records if r.is_definite
    ]

    # Assert strict mutual disjointness across the 4 independent splits.
    disjoint_splits = {
        "main": {r.variant_id for r in main_records},
        "secondary": {r.variant_id for r in secondary_records},
        "post_cutoff": {r.variant_id for r in post_records},
        "dev": {r.variant_id for r in dev_records},
    }
    seen_union: set[str] = set()
    for name, ids in disjoint_splits.items():
        overlap = seen_union & ids
        if overlap:
            raise AssertionError(f"Split {name!r} overlaps previous splits: {sorted(overlap)[:5]}")
        seen_union |= ids

    splits: dict[SplitName, list[EvalRecord]] = {
        "main": main_records,
        "secondary": secondary_records,
        "post_cutoff": post_records,
        "definite_main": definite_main_records,
        "dev": dev_records,
    }

    manifest = DatasetManifest(
        seed=seed,
        cutoff_date=cutoff_iso,
        source_file=source_file,
        pool_counts=pool_counts,
        splits={name: summarize_split(recs) for name, recs in splits.items()},
    )
    return splits, manifest


def write_datasets(
    splits: dict[SplitName, list[EvalRecord]],
    manifest: DatasetManifest,
    output_dir: Path,
) -> Path:
    """Write deterministic JSONL split files and manifest.json to output_dir."""
    output_dir.mkdir(parents=True, exist_ok=True)
    for name, records in splits.items():
        path = output_dir / f"{name}.jsonl"
        lines = [rec.model_dump_json() for rec in records]
        path.write_text(("\n".join(lines) + "\n") if lines else "", encoding="utf-8", newline="\n")

    manifest_path = output_dir / "manifest.json"
    manifest_path.write_text(
        json.dumps(manifest.model_dump(), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    return manifest_path


def load_eval_records(path: Path) -> list[EvalRecord]:
    """Load ground-truth EvalRecord objects from a JSONL split file (for scoring only)."""
    records: list[EvalRecord] = []
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if line:
            records.append(EvalRecord.model_validate_json(line))
    return records


def load_blinded_variants(path: Path) -> list[str]:
    """Load ONLY canonical GRCh38 variant IDs for agent evaluation, stripping all ground truth (P1)."""
    return [rec.to_agent_input() for rec in load_eval_records(path)]


def build_datasets(
    input_path: Path = DEFAULT_INPUT,
    output_dir: Path = DEFAULT_OUTPUT,
    *,
    seed: int = DEFAULT_SEED,
    cutoff_date: str = DEFAULT_CUTOFF_DATE,
    main_size: int = 200,
    secondary_size: int = 200,
    post_cutoff_size: int = 100,
    dev_size: int = 20,
) -> DatasetManifest:
    """End-to-end builder: stream ClinVar input, build splits, write JSONL + manifest."""
    if not input_path.is_file():
        raise FileNotFoundError(f"ClinVar source file not found: {input_path}")
    pool = load_clinvar_missense_pool(input_path)
    splits, manifest = build_datasets_from_pool(
        pool,
        seed=seed,
        cutoff_date=cutoff_date,
        main_size=main_size,
        secondary_size=secondary_size,
        post_cutoff_size=post_cutoff_size,
        dev_size=dev_size,
        source_file=input_path.as_posix(),
    )
    write_datasets(splits, manifest, output_dir)
    return manifest


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Build M3 ClinVar evaluation datasets for VIA")
    parser.add_argument("--input", type=Path, default=DEFAULT_INPUT, help="ClinVar variant_summary TSV or TSV.GZ")
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT, help="Output directory for JSONL splits")
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED, help="Random seed (default: 42)")
    parser.add_argument(
        "--cutoff-date",
        default=DEFAULT_CUTOFF_DATE,
        help="ISO YYYY-MM-DD model training cutoff for post_cutoff split (default: 2025-01-31)",
    )
    parser.add_argument("--main-size", type=int, default=200, help="Target size for main 3+ star set")
    parser.add_argument("--secondary-size", type=int, default=200, help="Target size for secondary 2-star set")
    parser.add_argument("--post-cutoff-size", type=int, default=100, help="Target size for post-cutoff set")
    parser.add_argument("--dev-size", type=int, default=20, help="Target size for dev set")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    manifest = build_datasets(
        args.input,
        args.output,
        seed=args.seed,
        cutoff_date=args.cutoff_date,
        main_size=args.main_size,
        secondary_size=args.secondary_size,
        post_cutoff_size=args.post_cutoff_size,
        dev_size=args.dev_size,
    )
    print(f"Built VIA eval datasets in {args.output.as_posix()} (seed={manifest.seed}, cutoff>{manifest.cutoff_date})")
    print("Eligible pools (GRCh38 germline missense SNVs):")
    for pool_name, stats in manifest.pool_counts.items():
        print(
            f"  {pool_name:18s}: total={stats['total']:,} "
            f"(path={stats['pathogenic']:,}, ben={stats['benign']:,}, genes={stats['unique_genes']:,})"
        )
    print("Sampled splits:")
    for split_name, summary in manifest.splits.items():
        print(
            f"  {split_name:14s}: n={summary.total:3d} "
            f"(path={summary.pathogenic:3d}, ben={summary.benign:3d}, "
            f"definite={summary.definite_total:3d}, genes={summary.unique_genes:3d})"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
