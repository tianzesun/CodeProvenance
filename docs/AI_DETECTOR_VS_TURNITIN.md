# AI Detector vs Turnitin — Capability Matrix & Gap Analysis

**Date:** 2026-08-14
**Author:** engineering
**Scope:** `src/backend/engines/ai/` (AI-generated code detection) compared with
Turnitin's AI writing detection product. Honest assessment — this is not a
claim of parity.

## Executive summary

The product ships a polished, explainable AI-detection workflow (per-submission
scorecards, signal breakdown, PDF export, flagged regions) but the underlying
detection science is **not world-class**. The live engine was a tuned heuristic
ensemble (8 signals) with grouped-holdout AUC **~0.52–0.55**; a trained ML
classifier reaches AUC **~0.66** but could not ship outright because it raises
false positives on short student code.

**Update (2026-08-21):** the classifier now ships **enabled** via the
orchestrator's safe-blend fusion — its weight is gated by code length and its
influence is capped when it disagrees with the explainable signals. Measured on
the leakage-free grouped fold: heuristic-only AUC 0.531 → safe blend **0.591**
(recall 0.824), with the precision regression suite green. The ML classifier
alone (AUC 0.664) remains unshippable standalone. See
`data/datasets/aigcodeset/BENCHMARK_REPORT.md` § "Safe-blend fusion evaluation".

Turnitin, by contrast, ships a validated detector with published language
coverage, sentence-level highlights, a non-native-English limitation, and
published false-positive targets (its own docs claim <1% FP on papers ≥20% AI;
independent studies put real-world FP at 5–20%). It is treated as a screening
signal, not an accusation.

## Verification pass (2026-09-28): double-checked against Turnitin's public facts

Re-verified against public sources before repeating any comparison claim:

1. **Score bands and the "*%" convention are Turnitin's, and we match them.**
   Turnitin reports AI writing as 0% / 1–19% (displayed as `*%`, exact value
   withheld) / 20–49% / 50–79% / 80–100%. Our report's bands follow the same
   ranges; our colors are a green→red severity ramp rather than Turnitin's
   palette. Contract pinned in `tests/unit/test_ai_report_score_bands.py`.
2. **Turnitin's AI detector explicitly does not cover our task.** Turnitin's
   AI Writing Report file requirements: minimum 300 words *prose*, languages
   English/Spanish/Japanese, and "AI detection is currently most reliable for
   English prose. Non-prose formats (e.g., poetry, code, lists, tables) may
   not be accurately analyzed." (Turnitin requirements as published by
   institutions — e.g. UTRGV KB "Similarity Report & AI Report File
   Requirements", Sep 2025.) **On AI-generated *code* Turnitin disclaims
   accuracy; IntegrityDesk is code-native** (tree-sitter AST, token statistics,
   phrase-level LLM fingerprints, line-level evidence, case loop).
3. **Turnitin's own false-positive record is contested.** Launch claim: <1%
   document-level FP (Chechitelli, May 2023). By June 2023 Turnitin declined
   to disclose the revised document-level FP rate after early scrutiny (Inside
   Higher Ed, 2023-06-01). Vanderbilt disabled Turnitin AI detection outright
   in Aug 2023 over FP risk and non-native-English bias (at 1% FP, ~750 of its
   75,000 papers/yr would be misflagged). ESL bias in AI detectors documented
   by Stanford HAI (2023).
4. **Where Turnitin still leads — do not claim otherwise:** prose coverage,
   scale (16,000+ institutions), and years of published validation. We do not
   do prose detection at all, and our code-side accuracy (safe-blend AUC 0.591
   grouped holdout) is honest, modest, and in-domain only. Out of domain it
   falls to 0.523 (CoDet-M4, 2026-11-06) — see the gaps below. The defensible claims are **domain coverage (code, where Turnitin
   says it is unreliable), per-signal explainability, and measured,
   published false-positive rates** — not raw detection accuracy parity.

## External holdout (2026-11-06): CoDet-M4

First measurement on data the shipped classifier never saw. **On out-of-domain
code the live detector ranks at chance.**

- **Data:** CoDet-M4 (Orel, Azizov & Nakov, ACL Findings 2025; MIT;
  `DaniilOr/CoDET-M4`), Python, its own *test* split. Raw AI vs human is
  confounded by source (AI is mostly LeetCode, human mostly GitHub/Codeforces),
  so the sample is balanced per source: 150 AI + 150 human from each of
  LeetCode, Codeforces and GitHub (899 after ingest), seed 17. Generators:
  CodeLlama, GPT, Llama 3.1, NxCode, Qwen 1.5.
- **Result (production orchestrator, shipped artifact):**

  | Score | All | Codeforces | GitHub | LeetCode |
  | --- | ---: | ---: | ---: | ---: |
  | Final (safe blend) | **0.523** | 0.848 | 0.482 | 0.346 |
  | ML classifier alone | 0.667 | 0.936 | 0.477 | 0.636 |
  | Heuristic alone | 0.458 | 0.68 | 0.50 | 0.255 |

  At the 0.70 band: 2.2% of AI caught, 2.4% of human flagged. By length:
  0.436 under 15 lines, 0.718 over 40. Per generator 0.48–0.58.
- **Reading it:** the classifier transfers (0.664 in-domain, 0.667 here); the
  heuristic does not, and is *inverted* on short LeetCode-style solutions.
  The blend leans on the heuristic for short code, so it inherits that.
  Codeforces human solutions are about twice the length of the AI ones (median
  54 vs 27 lines), so part of its 0.848 is length.
- **Fusion cannot fix it within the FP contract.** Replaying the blend offline
  (`scripts/sweep_ml_blend.py`, self-check ok): `ml_base_weight` 0.5→1.0 moves
  AUC 0.520→0.539 with student FP@0.70 unchanged at 2.9%. Also loosening the
  length ramp reaches 0.550 (+0.030, bootstrap 95% CI +0.018 to +0.042) but
  raises student FP@0.40 from 5.2% to 8.1%. Variants above that break the
  contract (the best, 0.589, flags 35% of Kaggle students at 0.70). The
  classifier alone flags **49.7%** of Kaggle students at 0.70, so the safe
  blend is doing its job. **No fusion change recommended.**
- **Student FP re-measured the same day** (`measure_human_fp.py`, 174 Kaggle
  files): 2.9% at ≥0.70, 3.4% at ≥0.50, 5.2% at ≥0.40, against the published
  2.3% / 3.4% / 9.8%. The in-product artifact was not changed.
- **Short files are no longer scored (2026-12-08).** Below 15 lines the
  detector abstains ("Too short to assess"), as Turnitin does below 300 words.
  Live re-run: AUC 0.588 on the scored files (219 of 449 AI and 155 of 450
  human skipped); at the 0.70 band, 1.6% of AI caught and 1.1% of human
  flagged; Kaggle student FP unchanged at 2.9%, with 21 of 174 files skipped.
  The script's all-files `roc_auc` (0.458) counts skipped files as 0.0, and
  more AI files are short, so use `roc_auc_scored`. LeetCode stays inverted
  above 15 lines (0.237 offline), so the heuristic is still the weak link.
- **Reproduce:** download `dataset_without_comments.parquet` into
  `data/datasets/codet_m4/raw/`, build the balanced JSONL (python, `split ==
  test`, 150 per source × label, seed 17, ids `codet_<source>_<label>_<n>`),
  then
  `python -m src.backend.engines.ai.build_student_dataset --input <jsonl> --output data/datasets/codet_m4`
  and
  `python scripts/measure_ai_accuracy.py --corpus codet_m4 --limit 0 --dump-scores <out>`.
- **Caveats:** not student code; GitHub samples are often functions pulled
  from larger files; ±~0.05 per source at n=150.

## Binoculars with small code-model pairs (2026-12-09): ranks well, fails student FP

Offline probe of the roadmap's step 2: does Binoculars become useful with a
*code* model pair? Nothing in production changed; the layer stays off.

- **Pairs:** deepseek-coder-1.3b base/instruct and Qwen2.5-Coder-1.5B
  base/instruct (fp16 on the shared T4, one model on the GPU at a time,
  ≤512 tokens; median 0.29 s and 0.67 s per file). The 6.7B deepseek pair was
  not run: the shared GPU had 2–6 GB free all night.
- **Method:** `scripts/probe_binoculars_pairs.py` computes the reference score
  (performer log-perplexity ÷ observer→performer cross-entropy) on files of
  15+ lines and compares it with the production orchestrator (shipped
  classifier) dumped the same night with `measure_ai_accuracy.py`. The
  CoDet-M4 baseline reproduces 0.588 exactly. Thresholds and the stacked
  blend are fitted on 800 files from the AIGCodeSet grouped *training* fold,
  never on the files reported. Intervals: paired bootstrap, 2,000 rounds.
- **Ranking (AUC, files of 15+ lines; gain over production with 95% CI):**

  | Corpus / slice | Production | deepseek 1.3B alone | Qwen-Coder 1.5B alone | deepseek, orchestrator fuse | deepseek, stacked |
  | --- | ---: | ---: | ---: | ---: | ---: |
  | CoDet-M4 all (230 AI / 295 human) | 0.588 | 0.843 (+0.255, +0.194 to +0.310) | 0.839 (+0.251, +0.188 to +0.310) | 0.764 | 0.816 |
  | · Codeforces | 0.865 | 0.840 (−0.025, −0.090 to +0.038) | 0.876 | 0.896 | 0.911 |
  | · GitHub | 0.593 | 0.895 (+0.302) | 0.829 | 0.718 | 0.832 |
  | · LeetCode | 0.237 | 0.816 (+0.578) | 0.831 | 0.697 | 0.733 |
  | · 15–40 lines | 0.502 | 0.815 (+0.313) | 0.827 | 0.693 | 0.764 |
  | · 40+ lines | 0.726 | 0.866 (+0.139) | 0.885 | 0.848 | 0.891 |
  | AIGCodeSet grouped holdout (314 / 556) | 0.638 | 0.717 (+0.080, +0.027 to +0.133) | 0.685 (+0.048, −0.000 to +0.096) | 0.680 | 0.734 |

  The gain is not Codeforces length: it comes from GitHub and LeetCode, where
  the heuristic is inverted, and holds in both length bands. (The AIGCodeSet
  baseline, 0.638, is above the published 0.591 because the shipped classifier
  was trained on all of AIGCodeSet, holdout problems included.)
- **Kaggle student false positives (174 files, short files not flagged):**

  | Score | ≥0.40 | ≥0.50 | ≥0.70 |
  | --- | ---: | ---: | ---: |
  | Production | 5.2% | 3.4% | 2.9% |
  | deepseek, orchestrator fuse | 77.6% | 73.6% | 51.1% |
  | deepseek, stacked | 87.9% | 87.4% | 62.1% |
  | Qwen-Coder, orchestrator fuse | 79.3% | 75.9% | 56.9% |

- **Why** (deepseek pair; the Qwen pair looks the same on Kaggle, median raw 0.647):
  Binoculars rates the Kaggle student files as *more* machine-like
  than CoDet-M4's AI files (median raw 0.675 vs 0.805; AUC of CoDet AI against
  Kaggle 0.209). 66% of them fall under the cut that lets through 1% of
  AIGCodeSet human files. This is not novice code in general: pre-LLM
  PROGpedia student solutions (345 files, 2003–2020) look human (median 1.037,
  0% under that cut, AUC against CoDet AI 0.946). The Kaggle files do not
  share a template (ad-hoc check: median 6% of a file's lines shared with ≥10% of the
  class, as in PROGpedia). Whether they are tutorial-like or partly
  AI-assisted can't be told from here; their human label is by construction.
- **Verdict:** fails gate 2 by a wide margin, so no production PR. Binoculars
  is the strongest *ranking* signal measured so far, on every source, so the
  decisive test is the labelled classroom holdout
  (`docs/STUDENT_DATA_REQUEST_PACK.md`): if real course submissions behave
  like PROGpedia rather than Kaggle, a high-precision Binoculars flag becomes
  worth building.
- **Reproduce** (artifacts outside the repo; copy
  `src/backend/engines/ai/models/` into a fresh worktree first, or the
  baseline runs heuristic-only):

  ```bash
  A=<artifacts>
  python scripts/probe_binoculars_pairs.py corpora --out $A/corpora
  python scripts/measure_ai_accuracy.py --corpus codet_m4 --limit 0 --dump-scores $A/baseline/codet_m4_baseline.json
  for c in aigc_holdout aigc_train; do python scripts/measure_ai_accuracy.py --datasets $A/corpora \
      --corpus $c --limit 0 --dump-scores $A/baseline/${c}_baseline.json; done
  python scripts/probe_binoculars_pairs.py score --manifest $A/corpora/manifest.jsonl \
      --observer deepseek-ai/deepseek-coder-1.3b-base --performer deepseek-ai/deepseek-coder-1.3b-instruct \
      --cache $A/bino/deepseek-coder-1.3b.jsonl
  python scripts/probe_binoculars_pairs.py report --manifest $A/corpora/manifest.jsonl \
      --bino $A/bino/deepseek-coder-1.3b.jsonl --baseline-dir $A/baseline
  ```

## Assignment-style training data for the classifier (2026-12-09/10): small gain, fails student FP

Offline test of the roadmap's step 3: does the ML classifier transfer better if it is
also trained on assignment-style AI solutions and human solutions to the same problems?
Nothing in production changed; the shipped classifier stays.

- **Data** (`benchmark/generators/ai_solutions.py`, `docs/BENCHMARK_WORK.md`): 16 PROGpedia
  problems with statements; AI solutions generated locally by Qwen2.5-Coder-1.5B-Instruct
  (345 kept) and deepseek-coder-1.3b-instruct (266 kept) with four prompt styles (plain,
  student, beginner, code-only) at three temperatures; 307 comment-stripped AI copies; 345
  pre-LLM PROGpedia student solutions (7 problems have human Python). Files of 15+ lines that
  parse. Renamed and reformatted copies were generated but not used.
- **Models**, all trained with `train_classifier --refit-all` (grouped by problem) and
  scored live through the orchestrator with `measure_ai_accuracy.py --classifier-dir`:
  - *control*: the AIGCodeSet grouped training fold alone (5,694 files), so the effect of the
    new data is measured without AIGCodeSet holdout leakage;
  - *cand_v2*: control + the generated AI files, their comment-stripped copies and the
    PROGpedia human files;
  - *cand_v3*: cand_v2 + comment-stripped copies of the 140 human files that had comments, so
    "no comments" is not an AI-only cue. This was written down as the final candidate before
    it was measured.
  Nothing was fitted on CoDet-M4 or Kaggle; thresholds and fusion are production's.
- **CoDet-M4 Python test sample, files of 15+ lines** (production re-run 2026-12-10,
  reproduces 0.588 exactly; gain over production with paired 95% bootstrap interval):

  | Slice (AI / human) | Production | Control | cand_v2 | cand_v3 | cand_v3 − production |
  | --- | ---: | ---: | ---: | ---: | ---: |
  | All (230 / 295) | 0.588 | 0.572 | 0.617 | **0.625** | +0.037 (+0.022 to +0.053) |
  | · Codeforces (122 / 135) | 0.865 | 0.833 | 0.870 | 0.887 | +0.022 (−0.003 to +0.047) |
  | · GitHub (71 / 91) | 0.593 | 0.587 | 0.578 | 0.579 | −0.014 (−0.042 to +0.012) |
  | · LeetCode (37 / 69) | 0.237 | 0.231 | 0.304 | 0.309 | +0.071 (+0.019 to +0.124) |
  | · 15–40 lines (189 / 164) | 0.502 | 0.501 | 0.528 | 0.535 | +0.033 (+0.020 to +0.046) |
  | · 40+ lines (41 / 131) | 0.726 | 0.708 | 0.773 | 0.767 | +0.040 (+0.000 to +0.084) |

  The gain is real but small, and it is not Codeforces length: it comes from LeetCode and the
  15–40 line band. GitHub does not move. Over the control, the new data adds +0.053
  (+0.038 to +0.068); LeetCode, the slice production ranks upside down, is still below chance.
- **Kaggle student false positives** (173 files scored, 20 too short; same runs):

  | Model | ≥0.40 | ≥0.50 | ≥0.70 |
  | --- | ---: | ---: | ---: |
  | Production | 5.2% | 3.5% | 2.9% |
  | Control | 5.8% | 4.0% | 2.9% |
  | cand_v2 | 6.9% | 4.6% | 2.9% |
  | cand_v3 | 6.9% | 4.6% | 2.9% |

  Three files cross 0.40 under both candidates (none crosses 0.70); two of them are
  identical submissions. One of the three already crosses under the control, so retraining
  on the fold alone accounts for part of the rise. Stripping comments from human files too
  (cand_v3) changed none of them.
- **AIGCodeSet grouped holdout, 15+ lines** (314 AI / 556 human): control 0.600, cand_v2
  0.610, cand_v3 **0.605** (vs control +0.005, −0.012 to +0.022). Production's 0.638 here is
  not comparable: the shipped classifier was trained on all of AIGCodeSet, holdout included.
- **Verdict against the roadmap gate:** gate 1 passes (CoDet-M4 +0.037, interval above zero),
  gate 3 passes (0.605 ≥ 0.591), **gate 2 fails** at the 0.40 band (6.9% against a 6.0%
  limit; 12 of 173 files, 11 of 172 with the duplicate removed is still 6.4%). Not promoted.
  More candidates were not tried, because choosing among them by their Kaggle numbers would
  be tuning on the report.
- **What it says:** a few hundred generated solutions to 16 problems move the classifier a
  little on unseen generators and sources, at a small cost on novice code. The data is thin
  (7 problems with human Python, 1.3–1.5B generators on the shared T4); a larger
  problem set and stronger local generators are the obvious next try, and the labelled
  classroom holdout remains the measurement that decides.
- **Reproduce** (artifacts outside the repo; copy `src/backend/engines/ai/models/` into a
  fresh worktree first):

  ```bash
  A=<artifacts>
  python -m src.backend.benchmark.generators.ai_solutions --progpedia data/datasets/progpedia \
      --out $A/ai_solutions --models Qwen/Qwen2.5-Coder-1.5B-Instruct deepseek-ai/deepseek-coder-1.3b-instruct
  # training dir = AIGCodeSet grouped train fold (GroupShuffleSplit test_size=0.2, seed 42,
  # as benchmark_classifier) + ai_solutions files with variant original or nocomments
  python -m src.backend.engines.ai.train_classifier $A/cand_v3 --model-dir $A/models/cand_v3 --refit-all
  python scripts/measure_ai_accuracy.py --corpus codet_m4 --limit 0 --dump-scores $A/production_codet.json
  python scripts/measure_ai_accuracy.py --corpus codet_m4 --limit 0 \
      --classifier-dir $A/models/cand_v3 --dump-scores $A/cand_v3_codet.json
  python scripts/compare_ai_dumps.py $A/production_codet.json $A/cand_v3_codet.json --label cand_v3
  ```

## Capability matrix

Legend: **LIVE** = on in default production config · **DISABLED** = built but
off by default (`ai_ensemble_config.yaml`) · **PARTIAL** = works but limited ·
**MISSING** = not implemented.

| # | Capability | IntegrityDesk (ours) | Turnitin | Industry / par | Notes |
|---|-----------|---------------------|----------|----------------|-------|
| 1 | Core detection on prose/essays | **MISSING** | **LIVE** (98%-accuracy claim at ≥20% AI text; hides 1–19% band) | LIVE | Turnitin is a prose detector; ours is code-only. No essay input path. |
| 2 | Core detection on code | **LIVE** (heuristic) | PARTIAL (not Turnitin's focus) | LIVE | Ours: 8 signals + tree-sitter AST + statistical perplexity/burstiness. |
| 3 | ML classifier | **LIVE** (safe-blend fusion, 2026-08-21) | **LIVE** (validated) | LIVE | Ours: blended with heuristics behind a length gate + disagreement cap; blend AUC 0.591 vs heuristic 0.531, ML alone 0.664. |
| 4 | Transformer (causal code-LM) perplexity | **LIVE** (default-on, 2026-08-21) | n/a | LIVE | `PerplexityScorer` uses CodeGPT-small-py (AUC 0.63 vs 0.545 statistical), loaded once per process and shared across jobs; falls back to the statistical model when the checkpoint is not cached locally. Enabled by making AI detection a background job. |
| 5 | Sentence/region-level highlights | **LIVE** (flagged code regions) | **LIVE** (sentence-level) | LIVE | Ours: annotated code + per-signal evidence. |
| 6 | % AI score per submission | **LIVE** | **LIVE** (0–100, hides <20%) | LIVE | Ours shows raw 0–100; Turnitin hides 1–19% to cut false positives. |
| 7 | Scorecard / evidence detail | **LIVE** | PARTIAL | BEST | Ours shows per-signal signal values (entropy, burstiness, stylometry…) — more explainable than Turnitin. |
| 8 | Calibration confidence / trust indicator | **LIVE** | PARTIAL | BEST | Ours: `ScoreCalibrator` (learned legacy calibrator) + `highest_signal` + `calibration_confidence`. |
| 9 | Batch / multi-file upload | **LIVE** | **LIVE** | **LIVE** | Ours: zip + multi-file, per-file scorecards. |
| 10 | PDF / report export | **LIVE** | **LIVE** | **LIVE** | Ours: per-submission scorecards + PDF export. |
| 11 | History / institutional review trail | **LIVE** | **LIVE** | **LIVE** | Ours: jobs + `/ai-detector/results/[id]`. |
| 12 | Language coverage (detection) | **PARTIAL** | prose: English + others | — | Frontend advertises `.kt`/`.swift`; signals are Python-weighted (AST extractor tuned for Python; other languages fall back to generic signals). **2026-08-14:** tree-sitter AST now parses all advertised languages (Python/Java/C/C++/C#/JS/TS/Go/Rust); fixed TypeScript loader resolving `language_typescript` (was silently falling back to lexical). Kotlin/Swift remain lexical-only (bindings not installed). |
| 13 | Non-native-English / L2 caveat handling | MISSING (n/a, code) | **LIVE** (documented L2 limitation) | BEST | For code the analogue is "non-expert student style"; not modeled. |
| 14 | Adversarial / obfuscation resistance testing | **PARTIAL** (tested 2026-08-14) | partial | par | `tests/unit/test_ai_detector_adversarial.py` freezes the heuristic path's response to comment-stripping, whitespace regularization, identifier paraphrase and their combination. It records which signals each attack defeats; it does not show resistance. |
| 15 | Published false-positive-rate targets | **LIVE** (measured + in-product) | **LIVE** (<1% claimed at ≥20% AI at launch; revised rate later withheld; independent estimates 5–20%) | par | Human-code FP measured and surfaced in-product (accuracy page, results banner, dossier) since the 2026-09-21 recalibration: **2.3%** of novice student Python flags at the 0.70 high band (9.8% at 0.40), 0% on community code — `docs/HUMAN_FP_BASELINE.md`. |
| 16 | External holdout beyond one dataset | **PARTIAL** (measured 2026-11-06) | **LIVE** | par | CoDet-M4 Python, source-balanced: final AUC **0.523** (ML alone 0.667, heuristic 0.458) — see "External holdout" above. Accuracy numbers still come from AIGCodeSet; no student-code holdout yet. FPR validation UI exists (`/tools/fpr-validation`). |
| 17 | Score-as-signal framing (not proof) | **LIVE** | **LIVE** | BEST | Both explicitly tell users not to treat scores as sole basis for action. |
| 18 | Binoculars / open detection SOTA | **DISABLED** (measured 2026-12-09) | n/a | optional | Small code-model pairs rank AI far better than production on CoDet-M4 (0.84 vs 0.588) but flag 51–62% of Kaggle students at 0.70; see "Binoculars with small code-model pairs" above. |
| 19 | Per-generator calibration (GEMINI/LLAMA/CODESTRAL) | **DISABLED** (measured, not surfaced) | n/a | par | Measured: CODESTRAL AUC 0.72 > LLAMA 0.68 > GEMINI 0.60 on grouped holdout. |
| 20 | Model versioning & retrainability | **LIVE** | closed | — | `AICodeClassifier` content-derived version hash; `save`/`load`; `/api/ai-detect/retrain` exists. |

## Honest gaps that block "world-class"

1. **No prose/essay detection.** The biggest scope gap vs Turnitin. Admissible
   only because this is a code-integrity product.
2. **Live engine is still the weakest path, but improved.** The default config
   now runs the safe-blend fusion (AUC ~0.59 on the grouped fold, up from
   ~0.52 heuristic-only). The full ML classifier (0.66) and causal code-LM
   (0.63) remain stronger individually but cannot ship standalone: the
   classifier fails the short-code false-positive contract, and the code-LM
   costs ~6s/score on CPU against a synchronous endpoint.
3. **False-positive safety is why ML only ships blended.** On short terse
   student code, the trained classifier broke 3 precision regression tests
   (`test_ai_detector_orchestrator_precision.py`). The safe-blend fusion
   (length gate + disagreement cap, 2026-08-21) resolves this for the blended
   path; standalone enablement still requires a student-code distribution
   dataset + threshold tuning.
4. **Single-dataset validation.** All published accuracy numbers come from
   AIGCodeSet (competitive-programming style). Not representative of the
   product's real input (short assignment submissions). Needs an external
   student-code holdout. **2026-11-06:** the first out-of-domain check
   (CoDet-M4) put the live blend at AUC 0.523, so the AIGCodeSet 0.591 does
   not transfer. The ML classifier does transfer (0.667); the heuristic
   path is the weak link on short code.
5. **Weak adversarial resistance.** A credulous humanizer still defeats the
   heuristic path. **2026-08-14:** `tests/unit/test_ai_detector_adversarial.py`
   now records, as regression tests, which signals comment-stripping,
   whitespace regularization and identifier paraphrase defeat; it documents
   the weakness rather than fixing it.
6. **Language overclaim.** `.kt`/`.swift` advertised in the upload UI while the
   feature kit is Python-weighted — a correctness-of-claims issue. **Addressed
   (2026-08-14):** the upload page now qualifies that Kotlin/Swift get lexical +
   statistical signals only (no AST-structure signal) and treats those results
   as review indicators.
7. **Measured student-code FP was high, now largely fixed (2026-09-21).**
   The first baseline (2026-08-22) ran the live safe-blend over 174 real
   novice student Python submissions and flagged **21% at the 0.70 high band
   and 47% at the 0.40 medium band**, while community/expert human code
   scored 0% FP. Four targeted fixes (removing the "well-commented code"
   fingerprint, per-family saturation caps, finite-sample entropy
   correction, low-confidence capping) cut this to **2.3% at ≥0.70, 3.4% at
   ≥0.50, 9.8% at ≥0.40** on the same corpus, controls unchanged —
   `docs/HUMAN_FP_BASELINE.md` § Recalibration. The in-product artifact
   (`human_fp_baseline.json`) now serves the recalibrated numbers. The
   labelled institutional holdout remains the decisive measurement.

## What we did about this (this work item)

- Wrote this honest matrix instead of a marketing claim.
- Built an **accuracy-benchmark page** that surfaces the real numbers
  (grouped-holdout, per-generator, heuristic-vs-ML) directly in the product,
  with methodology disclosures — the same evidence Turnitin-style vendors
  publish, so reviewers can judge the detector on data rather than UI.
- Built the **student-code holdout ingestion pipeline** (folder/CSV/JSONL →
  benchmark format + `--dataset-dir`) so the single biggest blocker for
  enabling ML — a validated student-code dataset — becomes a data-acquisition
  problem, not a tooling problem.

## Suggested ordering to close the gap

1. Enable ML classifier after validating on a student-code holdout (seed
   precision regression tests). **Partially done (2026-08-21):** the
   safe-blend fusion (length gate + disagreement cap) lets the classifier ship
   enabled with the precision suite green and blend AUC 0.591 on AIGCodeSet.
   Full standalone validation on a real student-code holdout is still the
   ceiling-raiser — the ingestion pipeline (`build_student_dataset.py`) is
   ready; the blocker is data, not tooling.
2. Wire causal code-LM perplexity (`huggingface_model`) for a default-on
   transformer signal. **Done (2026-08-21):** AI detection now runs as a
   background job (`/api/ai-detect` returns a job id immediately; the upload
   flow offloads scoring off the event loop), loaded models are cached
   process-wide, and `huggingface_model` defaults to CodeGPT-small-py with a
   graceful statistical fallback when the checkpoint is not cached.
3. Build adversarial-resistance tests (paraphrase, comment-strip, refactor).
   **Done (2026-08-14):** `tests/unit/test_ai_detector_adversarial.py`.
4. Document per-language support honestly (drop/qualify `.kt`/`.swift` claims).
   **Done (2026-08-14):** upload page qualifies Kotlin/Swift as lexical-only.
5. Only then consider prose/essay detection and Binoculars.