# Accuracy audit: 2 December 2026

Branch `fix/accuracy-audit` (from `main` at `ea9f8b9a`). Scope: everything between an upload and
a number a professor sees, for both similarity and AI detection, plus the accuracy figures the
product publishes. Thresholds, bands and both model artifacts are unchanged, as
`docs/CURRENT_FOCUS.md` asks. Every fix below has a test that fails on `main`.

## Summary

- **Similarity scores depended on file names.** The `ast` feature (learned weight about −2.9
  logits) described only the alphabetically first file, so swapping two names moved a pair by up
  to 0.21 and changed the band of 4% of labelled pairs. It is now symmetric. Full-pipeline AUC
  is flat to slightly up, and fewer pairs reach the review band (Kaggle 7.3% → 6.6%). High-band
  recall is unchanged. At the review cut, 3 of 251 ConPlag copies that sat just above 0.35 drop
  just below it (§ 1, § 1a).
- **Uploads could drop or merge students before scoring.** A loose file beside `A1/<student>/`
  merged the whole class into one submission. A `starter/` folder anywhere deleted that
  student's code, and UTF-16 files became noise (§ 2).
- **Published false-positive figures were two re-measures old**: the high band was understated
  (2.3% shown, 2.9% measured) and the medium band overstated (9.8% vs 5.2%). The report text was
  hard-coded, so it would have stayed stale (§ 3).
- **AI scores for non-Python files are heuristic-only** (the classifier is dropped), and nothing
  said so. They now carry a note. A `#define` fingerprint bug inflating C/C++ scores is fixed
  (§ 4).
- Smaller fixes: a failed benchmark could leave embeddings off server-wide, and tied pairs
  ranked differently on every run (§ 5). § 6 lists what was found but deliberately not changed.

## 1. Similarity: the `ast` feature was one-sided

`compute_ast_layer_scores` turns AST *evidence counts* into a score (functions / 10, calls and
operators / 20, …) × (1 − 0.5 × divergence). It used only file A's evidence (`evidence_a,
_evidence_b = ...`). So the feature mostly describes whichever file sorts first, not the pair:
two identical Kaggle files score `ast` 0.0375, and across a file's pairs it stays constant
whenever divergence is 0. The shipped learned model weights it at −2.94.

Measured on the labelled pairs, recomputed through the class-evaluation preprocessing. The
recomputation reproduced all 1,203 dumped `ast` and `coverage` values exactly.

| | Kaggle (292, out of sample) | ConPlag (911) |
| --- | ---: | ---: |
| Univariate AUC of `ast` | 0.47 | 0.59 |
| Score change when the two names are swapped: median / max | 0.008 / 0.207 | 0.013 / 0.135 |
| Labelled pairs whose band (0.35 / 0.65) changes on swap | 13 (4.5%) | 36 (4.0%) |

**Fix:** each file's evidence is scored separately and the two scores are averaged (divergence
was already symmetric). The value equals the mean of the two orders on all 1,203 pairs, and no
pair is order-dependent any more. With the shipped coefficients, no retrain:

| | AUC | Copies ≥0.65 | Innocent ≥0.65 | Innocent ≥0.35 |
| --- | ---: | ---: | ---: | ---: |
| Kaggle: `main` → symmetric | 0.8672 → 0.8688 | 98.0% → 98.0% | 59.6% → 59.6% | 77.2% → 75.6% |
| ConPlag: `main` → symmetric | 0.8134 → 0.8148 | 44.6% → 44.6% | 2.3% → 2.3% | 17.3% → 16.2% |

These are model scores before the post-model rules. Full-pipeline class evaluation, `main` vs
this branch, same host, same session: see § 1a.

**Tried and rejected: a better structural feature.** Using the trainer's own LOGO procedure on
the 1,664-row feature cache (`reports/fusion_training/.cache/features.jsonl`; the refit control
gives LOGO 0.861 vs the artifact's recorded 0.865):

| Variant (retrained) | LOGO AUC | ConPlag LOGO | Kaggle (external) |
| --- | ---: | ---: | ---: |
| Control, 7 features | 0.861 | 0.818 | 0.822 |
| `ast` symmetrised | 0.860 | 0.818 | 0.822 |
| `ast` dropped | 0.856 | 0.811 | 0.811 |
| `ast` → real AST similarity (JPlag-style subtree hashes) | 0.855 | 0.809 | 0.813 |
| `ast` → token size ratio | 0.863 | 0.828 | 0.812 |

No variant clearly beats the control, so none justifies a retrain. Also, the shipped artifact
scores 0.867 on Kaggle against 0.822 for a like-for-like refit, so retraining with the current
recipe would itself lose Python accuracy. Coverage has a smaller asymmetry (from
`SequenceMatcher`); symmetrising it as well added nothing and is not changed.

### 1a. Full-pipeline class evaluation

`class_evaluation_runner` scores every pair in each class through the production path, with
shared-code removal and the post-model rules. `main` (worktree at `ea9f8b9a`) and this branch
ran at the same time on the same host, one GPU each.

| Kaggle, 174 subs, 15,051 pairs | AUC | Shown ≥0.35 | Recall ≥0.35 | Innocent ≥0.35 | Shown ≥0.65 | Recall ≥0.65 | Innocent ≥0.65 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `main` (`CLASS_EVAL_20261202_160748`) | 0.8801 | 7.3% | 98.0% | 77.2% | 3.3% | 95.0% | 57.0% |
| branch (`CLASS_EVAL_20261202_160732`) | 0.8804 | 6.6% | 98.0% | 75.6% | 3.3% | 95.0% | 57.0% |

| ConPlag, 21 classes, 31,766 pairs (911 labelled, 251 copies) | AUC | Shown ≥0.35 | Recall ≥0.35 | Innocent ≥0.35 | Shown ≥0.65 | Recall ≥0.65 | Innocent ≥0.65 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `main` (`CLASS_EVAL_20261202_170343`) | 0.8134 | 9.37% (2,976) | 64.1% | 17.3% | 1.11% (354) | 44.6% | 2.3% |
| branch (`CLASS_EVAL_20261202_170336`) | 0.8148 | 9.26% (2,940) | 62.9% | 16.2% | 1.10% (349) | 44.6% | 2.3% |

ConPlag AUC and recall are pooled over the labelled pairs. Shown counts all pairs.

- **The professor sees fewer pairs** at the review band: about 105 fewer in the Kaggle class
  and 36 fewer across ConPlag. 14 of 21 ConPlag classes go down and 3 go up.
- **The high band and its recall are unchanged** on both datasets.
- **The trade-off is 3 ConPlag copies at the review cut.** 14 labelled pairs change band, all
  within 0.035 of a cut-off:
  - At 0.35, 3 copies drop out (0.354–0.366 → 0.325–0.348). 10 innocent pairs drop out and 1
    enters.
  - At 0.65, one innocent pair enters and one leaves.

  On `main`, those 3 copies were above 0.35 only because of which file name sorted first. With
  the names swapped, `main` could equally have dropped other copies. The symmetric score is the
  one that doesn't depend on that luck.
- Per-class ConPlag AUC goes up in 9 classes, down in 6, and is unchanged in 6. The largest
  moves are +0.056 (class 5) and −0.021 (class 14).

## 2. Uploads: students merged, dropped or garbled before scoring

All in `server.py` `_read_files_from_dir`, the classroom upload path (`/api/upload-zip` →
`_extract_zip` → `_read_files_from_dir` → `compare_all_pairs`).

1. **One loose file merged the class.** The wrapper folder was found with `commonpath` over
   every file, so `solution.py` beside `A1/alice/`, `A1/bob/`, … gave depth 0, and `A1` became
   one "student" holding everyone's code. The wrapper now comes from the files inside folders,
   when student subfolders sit below it. `alice/a.py` beside `alice.py` (where `alice/` is one
   student) behaves as before.
2. **`starter` at any depth dropped a student.** `"starter" in relative.parts` matched
   `alice/starter/main.py`, removing Alice with no warning. Only the job's own top-level
   `starter/` (where the handout is stored) is reserved now.
3. **UTF-16 files became noise.** Files were read as UTF-8 with `errors="ignore"`, so a UTF-16
   copy (Visual Studio, PowerShell `>`) scored 0.084 against its UTF-8 original. Decoding now
   honours a UTF-16 BOM, removes a UTF-8 BOM (one on a student's second file used to survive the
   folder join and move the AI score 0.176 → 0.136), and falls back to Windows-1252 instead of
   dropping bytes.

## 3. Published false-positive figures

`src/backend/engines/ai/human_fp_baseline.json` feeds the accuracy page, the results banner and
the dossier caveats. It still served the 2026-09-21 run, from before the classifier and code LM
were enabled. Regenerated from `scripts/measure_human_fp.py` today; the 6 November re-measure
agreed. Details in `docs/HUMAN_FP_BASELINE.md` § Re-measurement (2026-12-02).

| Student corpus, n=174 | Shown before | Measured now |
| --- | ---: | ---: |
| ≥0.70 | 2.3% | **2.9%** |
| ≥0.50 | 3.4% | 3.5% |
| ≥0.40 | 9.8% | **5.2%** |

- The HTML AI report typed these figures in. It now reads them from the artifact.
- The ≥0.40 figure includes the high band, but the copy said "in the medium band". It now says
  "at or above".

## 4. AI detection

1. **Non-Python files never use the classifier.** The code LM scores Python only. For other
   languages the perplexity comes from the statistical model, which does not match the
   classifier's training features, so the ensemble drops the classifier (`feature_mismatch`).
   Java, C++ and JS scores rest on heuristics alone, and every published accuracy and FP figure
   is Python. Such results now carry the note "Classifier not applied to this language — …".
   Scores are unchanged.
2. **`#define` matched an LLM-comment fingerprint.** `#\s*(…|Define|…)` is case-insensitive, so
   a human C file using macros scored 0.388 against 0.099 with `enum`. The pattern now skips
   `#define` in both copies (`engines/ai/signals.py`, `engines/similarity/ai_detection.py`). The
   Python FP corpora contain no `#define`, so their figures are unaffected. An indented
   `#  define` still matches; it is rare in student code.

## 5. Smaller fixes

- **A failed benchmark could switch embeddings off for the server.** `_run_benchmark_background`
  set `EMBEDDING_RUNTIME=none` on CPU hosts and restored it only on success. The
  `routes/benchmark.py` copy was fixed earlier; this one now uses the same guard. The guard
  still changes a process-wide variable while a benchmark runs (§ 6).
- **Tied pairs ranked differently on every run.** Parallel results arrive in completion order
  and were sorted by score alone. Ties are common (every held pair is exactly 0.5), so the
  results page's top-N could show a different set for the same upload. They are now ordered by
  score, then file names.

## 6. Found, not changed (decision needed or retrain required)

| Finding | Why not fixed here |
| --- | --- |
| **AI perplexity tail chunk.** Files are cut into 25-line windows (step 20) and chunk perplexities are averaged unweighted, so 3 trailing blank lines moved an AI file 0.827 → 0.624 (out of the high band); 22 of 174 Kaggle files change chunk count. | `perplexity`, `burstiness` and `avg_log_prob` are classifier features: needs a classifier retrain. Fix: strip trailing blank lines, fold a short last chunk, token-weight the mean. |
| **Missing embedding is silently replaced.** If UniXcoder can't load, `embedding` becomes the token-similarity score; with runtime `none` or a failed remote call it is 0.0. With a negative coefficient, both raise innocent pairs (up to +0.045, 2 of 16 probe pairs changed band). | Scoring-policy choice: impute the training mean (~0.90) and show "embedding unavailable" on the job. |
| **Benchmarks still change a process-wide variable** while they run, so a concurrent live analysis can get `embedding = 0`. | Needs the runtime passed explicitly instead of through `os.environ`. |
| **Highlighted lines can point at the wrong code after shared-code removal.** `matching_blocks` are computed on the stripped source, while reloaded jobs and the HTML report show the original. `review_hold` is not saved in `report.json`. | Needs a line map from `StarterCodeRemover`; touches the report format. |
| **`shared_code` hold never fires.** `starter_code_overlap` / `boilerplate_overlap` are never set on the live feature vector. | Wire it from `StarterCodeRemover`, or delete the rule. |
| **Exact-match override fires on non-exact pairs.** `fused.final_score >= 0.999` includes strong rule-engine verdicts (an innocent Kaggle pair with fingerprint 0.76 went to 1.0). | Changes scores of already-HIGH pairs; check the verdict, not the value. |
| **Structure floor (0.82 / 0.88) never exercised** in any evaluation; its precision is unknown. | Gate behind the student holdout. |
| **Chunked path (>10k lines)** takes the max of up to 400 chunk scores and was never evaluated. | Needs its own evaluation. |
| **Canvas-style exports:** nested zips, `.cc`/`.cxx`/`.hh`/`.mjs`/`.ipynb` are dropped without a notice. | Product decision on supported formats; a "skipped files" list on the job is the minimum. |
| **Failed pairs vanish** from parallel results (the summary shows 14 of 15 pairs). | Add `failed_pairs` to the report and UI. |
| Triple-quoted strings count as docstrings (6 of 174 Kaggle files; up to −0.059, no band flips). The low-confidence damper can lift 0.375 to 0.40. | Small; heuristic changes need their own FP re-measure. |
| `AIDetectionResult.risk_level` starts Medium at 0.45, while the FP baseline, dossier and pages use 0.40. | Band change: gated on the holdout. |
| Docs: the CoDet-M4 bootstrap / length-ramp figures have no committed script. The 25 Oct Kaggle table matches no local report (local runs give 0.880 / 2.58% / 93.9%). `BENCHMARK_WORK.md` says Kaggle is in the learned-fusion training set, but the shipped artifact was trained on IR-Plag + ConPlag only (so Kaggle is out of sample). | Doc corrections; left for review. |

## Reproduce

Scratch scripts are in the session scratchpad. The key steps:

- **Order asymmetry:** run each labelled pair through `_without_bom` →
  `StarterCodeRemover.from_cohort` (the class-evaluation preprocessing) → `compute_ast_layer_scores`
  in both orders, then score with `LearnedFusionScorer`.
- **Retrain variants:** rebuild the training pairs with
  `LearnedFusionTrainingRunner.load_pairs` and join them to the October feature cache. Its keys
  are SHA-1 from before PR #59, using the same recipe as `_cache_key`. Then fit with the
  trainer's `LogisticRegression(class_weight="balanced")` and LOGO groups.
- **FP figures:** `python scripts/measure_human_fp.py --dump-scores`.
