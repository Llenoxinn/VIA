# Devlog

## 2026-11-24
- Done: wrote AGENTS.md, CLAUDE.md, PLAN.md, ARCHITECTURE.md, README.md, .gitignore, .env.example.
- W5 review (Haiku): fixed fixtures gitignore, abstention definition, ClinVar star wording, eval-mode cache, layout gaps. Rejected: licence rows, which stay 'verify at M1' by plan.
- Stopped at: M0 — git not yet initialised, no code.
- Next: user reviews docs (optionally grill the plan, W6); then `git init`, first commit, set up venv, smoke-test APIs.
- User decisions: ClinVar ≥ 3-star only (R7); add post-cutoff subset (R2); UniProt is first cut if M1 runs long (R8).
- Grilled the plan; decisions D1–D8 recorded in PLAN.md §3–4 (3-star main + 2-star + post-cutoff sets, merged labels, missense only, published baseline cut-offs, Gemini Flash free tier, balanced accuracy headline, found/not_found/error states, no deadline).
- W5 review 2: fixed set overlap, post-cutoff definition, metric formula, baseline not_found handling, Groq wording, placeholder model ID. Rejected: mojibake (display artefact, file is valid UTF-8) and G5 (push was user-requested).
- Next: then M0 env setup, check Gemini limits and training cutoff, smoke script.
- M0 (partial): pushed bb0c8ad. Added scripts/smoke_apis.py (stdlib only, LIVE). All 6 data sources OK. Gemini skipped (no key yet).
- W5 review: smoke script now fails on missing fields and checks the ref itself; .env quotes stripped. Rejected: "results unverified" (script was run, output seen).
- Mistake: example variant 17:43094464:C:T had the wrong ref (it is T). Fix: P7 in AGENTS.md (check ref before using a variant ID).
- Installed Python 3.13.17 (winget, user scope); created .venv with py -3.13; smoke test passes in it.
- Next: user adds GEMINI_API_KEY to .env; rerun smoke test; pin Flash model, note limits + training cutoff.
- Data prep: downloaded data/variant_summary.txt.gz (458.6 MB) and data/AlphaMissense_hg38.tsv.gz (643.0 MB) into git-ignored data/; verified gzip headers (note: AlphaMissense header specifies CC BY-NC-SA 4.0 for P6 check).
- M1 complete (Gemini API key deferred until M2): scaffolded `pyproject.toml` (pinned deps), `via.schema` (Variant/ToolResult/Report with `P2` grounding validation), `via.cache` (atomic disk cache, never caches errors, sanitizes on write and read), `via.http` (retries), and all 6 tools (`vep_consequence`, `gnomad_frequency`, `alphamissense_score` via Ensembl VEP `?AlphaMissense=1`, `uniprot_features`, `alphafold_plddt`, and `clinvar_lookup` disabled in eval mode).
- Leakage guard (`P1`, `R1`): `vep_consequence` and `alphamissense_score` strip `colocated_variants`/ClinVar/HGMD/COSMIC/pubmed on write and read; `uniprot_features` requests structural/functional fields only; `clinvar_lookup` raises `EvalModeLeakageError` in eval mode.
- UI & CLI: added `via inspect <variant> [--eval-mode]` and interactive local Web UI (`via ui` serving `src/via/static/index.html` with evidence bento cards, tool trace, raw JSON, eval-mode toggle, and 3 `P7`-verified sample variants).
- Verification: `pytest -v` passes offline (29/29) with trimmed real fixtures (<97 KB total); live `via inspect 17:43094464:T:C` returned `found` across all 6 tools (standard) and 5 tools (eval mode, `flagged_tool_error: false`).
- W5 review (`flash_lite`): 1 finding — added `trust_env=False` to `httpx.Client` in `tests/test_web.py` so proxied environments do not intercept `127.0.0.1`; also removed redundant `server.shutdown()` in `cli.py` and updated `PLAN.md`, `ARCHITECTURE.md` (verified licences), and `README.md`.
- Next: add `GEMINI_API_KEY` to `.env`, rerun `scripts/smoke_apis.py` to pin Flash model + cutoff + quota, then build M2 agent loop (`src/via/agent.py`).
- R7 & P6 check: verified AlphaMissense licence in TSV header as CC BY-NC-SA 4.0 and updated ARCHITECTURE.md. Counted GRCh38 missense SNVs in data/variant_summary.txt.gz (9,356,209 rows; strict merged ClinSig): 3+ star pathogenic=3,536 (133 genes; definite=1,637 across 120 genes), benign=1,557 (115 genes; definite=903 across 106 genes), 137 unique genes; 2-star pathogenic=22,459 (2,277 genes; definite=4,518 across 1,136 genes), benign=40,014 (7,130 genes; definite=12,739 across 5,148 genes), 7,499 unique genes; combined 2+ star LastEvaluated by year: 2024=7,265 (4,517 path / 2,748 ben), 2025=18,405 (9,471 path / 8,934 ben), 2026=27,556 (6,803 path / 20,753 ben) — sufficient for M3 sets.
- W5 review (flash_lite): reviewed ARCHITECTURE.md and devlog diff — no concrete problems found.

## 2026-11-30
- Done: implemented M2 agent loop (`src/via/agent.py`) using Gemini Flash REST API via `httpx` (zero new deps), `via classify` CLI (`src/via/cli.py`), `model_id`/`grounding_failures` tracking on `Report` (`src/via/schema.py`), offline test suite (`tests/test_agent.py`, 37/37 total passing), and updated `ARCHITECTURE.md`, `PLAN.md`, and `README.md`.
- Safeguards verified offline: eval-mode omits `clinvar_lookup` from tool declarations, blocks hallucinated ClinVar calls without hitting NCBI, and isolates LLM disk caches (`gemini_eval` vs `gemini_std`) (P1, R1, R5); grounding validation retries up to 2x and abstains on failure while recording `grounding_failures` (P2, R10); key-tool errors (`vep_consequence`, `gnomad_frequency`, `alphamissense_score`) force `uncertain` + `flagged_tool_error` (D7).
- W5 review (`flash_lite`): reviewed all changed/new M2 files and docs — no concrete problems found.
- Stopped at: M2 code & offline tests complete; live `via classify 17:43094464:T:C` smoke run and Flash model/cutoff pin still await `GEMINI_API_KEY` in `.env`.
- Next: add `GEMINI_API_KEY` to `.env`, run `scripts/smoke_apis.py` to pin Flash model + training cutoff, run live `via classify 17:43094464:T:C`, then start M3 (eval dataset builder).
- Done (M3): implemented `eval/dataset.py` (`python -m eval.dataset`) with strict GRCh38 germline missense SNV filtering, conflict deduplication, round-robin gene-diverse 50/50 balanced sampling, strict mutual disjointness, and blinded `load_blinded_variants` / `EvalRecord.to_agent_input()` leakage protection (P1, P4, R2, R6, R7).
- Built pinned M3 splits in `eval/datasets/` from `data/variant_summary.txt.gz` (`seed=42`, `cutoff>2025-01-31`): pools `star_3plus=5,014` (3,458 path / 1,556 ben, 130 genes), `star_2=61,609` (21,759 path / 39,850 ben, 7,334 genes), `post_cutoff_2plus=44,625` (15,336 path / 29,289 ben, 4,343 genes); sampled `main=200` (100/100, 124 genes), `secondary=200` (100/100, 200 genes), `post_cutoff=100` (50/50, 100 genes), `definite_main=109` (53/56, 87 genes), `dev=20` (10/10, 20 genes).
- Tests & review: added 29.5 KB real ClinVar sample fixture (`tests/fixtures/clinvar_variant_summary_sample.tsv`) and `tests/test_eval_dataset.py` (42/42 offline tests passing); updated `ARCHITECTURE.md` and `README.md`; W5 review (`flash_lite`) found no concrete problems.
- Stopped at: M3 complete; M4 baselines + evaluation runner next (live Gemini runs still await `GEMINI_API_KEY` in `.env`).
- Next: build M4 baselines & metrics (`eval/baselines.py`, `eval/run.py`), verify DOI citations in `PLAN.md` §3.4, and add `GEMINI_API_KEY` to `.env` for live Gemini runs.
