# Human-Code False-Positive Baseline

**Date:** 2026-08-22 · **Detector:** `AIDetectionOrchestrator` (production
safe-blend, the exact object the background AI-detection job runs) ·
**Method:** `scripts/measure_human_fp.py` · **Raw report:**
`reports/human_fp/human_fp_report_*.json`

## The number that matters

Measured on the **Kaggle student corpus** — 174 real, novice-style student
Python submissions (sqlite CRUD exercises, two-line functions, awkward
docstrings — the product's actual input distribution):

| Threshold | False-positive rate |
| --- | ---: |
| ≥ 0.40 (medium band) | **47.1%** |
| ≥ 0.50 (neutral cut) | **39.1%** |
| ≥ 0.70 (high band) | **21.3%** |

Score distribution: mean 0.439, median 0.373, p90 0.761, max 0.812.

**At the current high band, roughly one in five innocent students writing
novice-style Python gets a high-concern AI flag.** In the dossier UX that
means a red "High concern" chip on a student who may well be innocent — the
viva-question framing is doing the real safety work, not the score.

## Control corpora (same run)

| Corpus | n | mean | FP@0.40 | FP@0.50 | FP@0.70 |
| --- | ---: | ---: | ---: | ---: | ---: |
| IR-Plag originals (student Java) | 7 | 0.190 | 0% | 0% | 0% |
| PoolC sample (community Python) | 100 | 0.217 | 0% | 0% | 0% (max 0.386) |

Experienced/community human code sails through. **The false positives are
concentrated exactly where production traffic lives: short, terse, novice
student Python.** This is the first direct confirmation, on external human
code, of what `AI_HOLDOUT_COLLECTION.md` predicted from the AIGCodeSet
precision regressions.

## Honest caveats

- The Kaggle corpus is treated as human **by dataset construction**, not by
  per-file ground truth; if any late-era samples were AI-assisted they would
  inflate these rates. The style evidence (novice idioms, inconsistencies)
  reads human throughout, but the labelled institutional holdout remains the
  decisive measurement.
- n=174 single-corpus, Python-only; IR-Plag originals are Java and few.
- Binoculars layer absent (falls back to heuristics, same as default
  deployment).

## What this changes

1. **The ML-enablement gate is now backed by a live number.** Enabling the
   classifier (or keeping thresholds where they are) is a decision about a
   measured 21–47% student-Python FP rate, not a theoretical one.
2. **Threshold/banding review is warranted** once the real holdout lands:
   either the high band rises for short submissions, or the dossier must
   render novice-code uncertainty more loudly than a severity chip.
3. **Reproduce on institutional data** with the request pack
   (`docs/STUDENT_DATA_REQUEST_PACK.md`); the pipeline is proven end-to-end
   (ingestion round-trips exactly, grouped benchmark runs on custom dataset
   dirs).

## Per-file deep-dive (2026-08-22, kaggle corpus, 174 files)

`scripts/measure_human_fp.py --dump-scores` persisted per-file probabilities;
findings from the rerun:

| Length bucket | n | mean | FP@0.40 | FP@0.50 | FP@0.70 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 1–20 lines | 43 | 0.434 | 37.2% | 37.2% | **37.2%** |
| 21–50 | 106 | 0.450 | 50.0% | 45.3% | 19.8% |
| 51–100 | 25 | 0.401 | 52.0% | 16.0% | **0.0%** |

- **Raw length is not the driver** (correlation lines↔score = 0.095). The
  high-band flags concentrate in short files, but the mechanism is style.
- **The ≥0.75 cluster is 24 files (14% of the corpus), all 13–37 lines, and
  several score an identical 0.81** — same-assignment solutions producing the
  same signal profile. Spot-checks show textbook tutorial-style code: sklearn
  pipelines, psutil utilities, uniformly commented, consistently structured.
  This is human code that is *stylistically indistinguishable* from AI output
  — the exact boundary where a detector based on style regularity must fail.
- **51–100-line files flag 0% at the high band** despite 52% at the medium
  band: longer student work degrades gracefully (medium concern, review) —
  short template-style work gets confidently wrong.

**Consequence for mitigation:** a length-based "short submission" uncertainty
annotation was considered and **rejected on this evidence** — length is a
crude proxy for the actual driver (template-style regularity), and moving
bands or annotations on an unlabelled corpus would repeat the calibration
guesswork this baseline exists to end. The band-relative caveats already
shipped in-product carry the honest message; the labelled institutional
holdout decides any band change.

## Recalibration (2026-09-21): FP@0.70 21.3% → 2.3%

A per-file signal dump of this corpus (same 174 files) isolated the
mechanism behind the false positives, and four targeted fixes were shipped:

1. **Single-pattern root cause.** All 37 high-band false positives shared one
   fingerprint: the comment regex matching ANY 3+ word English sentence
   (`#\s*[A-Z]...`). It measures "well-commented code" — taught as good
   style — and saturated `pattern_library` to 1.0 on 15–21-line tutorial
   files. The pattern was removed; only phrase-level LLM fingerprints remain.
2. **Single-family saturation cap.** `_signal_pattern_library` now caps each
   fingerprint family's contribution at 0.45; only independent families
   firing together can push the signal higher.
3. **Finite-sample entropy correction.** Raw-entropy "perplexity" is biased
   low on short files (Miller–Madow `+(K-1)/(2N)` added), which previously
   pushed short human code toward "low-entropy = AI-like".
4. **Uncertainty beats confidence.** Low-confidence calls (adjusted < 0.2)
   with probability ≥ 0.70 are now capped at 0.66 instead of damped to
   ~0.75+ — flagged-innocent files carried mean confidence 0.06 yet still
   displayed red. Heuristic fingerprint boosts additionally require an
   independent corroborating signal.

Measured result (same corpus, same pipeline):

| Threshold | Before | After |
| --- | ---: | ---: |
| FP@0.40 | 44.3% | **9.8%** |
| FP@0.50 | 39.1% | **3.4%** |
| FP@0.70 | 21.3% | **2.3%** |

Score distribution moved from mean 0.425 / max 0.812 to mean 0.277 / max
0.762; no file's score increased. Control corpora are unaffected (only
comment-style fingerprints were removed). Recall cost, measured on a 60-file
AIGCodeSet sample through the full production pipeline: fused recall@0.40
dropped 8/60 → 4/60. Diagnosis of that cost: the raw classifier itself is
**worse than chance on this distribution (AUC 0.382, AI vs Kaggle novice
human)** — it was trained on polished AIGCodeSet human code, so novice
student code scores *more* AI-like than AI. Relaxing the classifier length
gate is therefore measurably not a path to recall. The honest conclusion:
heuristic-only detection of AIGCodeSet-style AI was always near-chance
(mean fused score 0.277 post-fix, 0.277 raw-ML pre-fix), and recovering
recall requires retraining the classifier on mixed novice-human corpora —
the labelled institutional holdout remains the decisive measurement.

## Re-measurement (2026-10-18): classifier live on student code

Same 174-file Kaggle corpus, but on the **deployment host** (GPU server)
with the shipped configuration, after the uncalibrated-Binoculars layer was
made to abstain. One methodological point dominates everything below: **the
two hosts do not measure the same detector**. The laptop has
`microsoft/CodeGPT-small-py` in its HF cache (transformer perplexity);
the server cannot reach HuggingFace, so it falls back to the statistical
perplexity model. The classifier records the perplexity model it was trained
with (`metadata.perplexity_model`), and the ensemble *ignores* a classifier
trained under a different one — so only same-host comparisons are valid.

Dataset was materialised cleanly from `raw/` (7140 samples: 2599 AI + 4541
human, with `samples.jsonl`) and the classifier retrained with a **grouped**
problem split. A previous run had stacked two materialisations in one output
directory (14460 samples, no `samples.jsonl`, random split), which inflated
its reported AUC to 0.7576 — the grouped number is the honest one.

A/B on the same host, same features, 174 files (`--dump-scores`):

| Student corpus (n=174) | classifier off | classifier on | + classifier-only guard |
| --- | ---: | ---: | ---: |
| mean | 0.2099 | 0.2956 | 0.2878 |
| flagged @0.40 | 9.2% | **20.1%** | **11.5%** |
| flagged @0.50 | 4.0% | 5.2% | 4.6% |
| flagged @0.70 | 2.87% | 2.87% | 2.87% |

172 of 174 files moved when the classifier was enabled (e.g. 0.191 → 0.453):
the increase is entirely the classifier calling novice code AI-like while
every explainable signal reads human. The classifier-only guard
(`corroboration_floor` 0.30 / `classifier_only_cap` 0.35 in the
`orchestrator:` config) contains exactly those files — 28 of them — and is
now enabled by default.

AI side, 400 AIGCodeSet files through the same pipeline: recall@0.40
6.25% → 6.0% with the guard, AUC 0.6067, AI mean 0.199 / human mean 0.169.
So the guard traded **one** AI detection for ~15 student false positives.
The high band never moved: at 0.70 the detector is driven by explainable
fingerprints, not by the classifier.

Two conclusions this measurement forces:

1. **The classifier's medium-band contribution on student code is mostly
   noise.** With statistical perplexity on the server the fused AUC (0.6067)
   is below the classifier's own grouped holdout AUC (~0.66) because the
   heuristic side drags the ranking down.
2. **The next lever is the perplexity model, not the blend.** Shipping
   `microsoft/CodeGPT-small-py` to the deployment host and retraining would
   put the classifier's `avg_log_prob`/perplexity features on a real code LM
   scale instead of the statistical fallback — the same "retrain after
   changing the perplexity model" flow, and the only measured path left to
   raise recall without touching the student false-positive rate. Runbook:
   [`docs/AI_DETECTOR_SERVER_RETRAIN.md`](AI_DETECTOR_SERVER_RETRAIN.md).

### Outcome (same day): the code LM shipped — and it moved the FP side, not recall

The lever above was executed on the deployment host: a 488 MB slim cache of
`microsoft/CodeGPT-small-py`, then a grouped retrain on the same 7140 samples
(classifier's own grouped holdout AUC 0.6862, vs ~0.66 on statistical features).
Same guard, same corpora:

| | statistical perplexity | code LM |
| --- | ---: | ---: |
| student flagged @0.40 (n=174) | 11.5% | **6.3%** |
| student flagged @0.50 | 4.6% | 4.0% |
| student flagged @0.70 | 2.87% | 2.87% |
| student mean | 0.2878 | 0.2731 |
| AIGCodeSet AI recall@0.40 (n=400) | 6.0% | 6.5% |
| fused AUC (AI vs AIGCodeSet human, n=400+400) | 0.6067 | 0.5902 (within noise) |

The code LM roughly **halved the medium-band false-positive rate at flat
recall** — a straight win for institutional trust — but did not raise detection.
Two measured reasons:

1. **The benchmark is dominated by files the length gate deliberately mutes.**
   75.5% of AIGCodeSet AI samples are ≤25 lines (median 15, many 3), where the
   classifier weight is 0.10; 44% of the Kaggle student files are also ≤25
   lines. Only assignment-sized code (≥60 lines) gives the classifier its 0.50
   weight — so the fused AUC understates behaviour on real submissions.
2. **The fused score ranks real student code above AI code.** AIGCodeSet AI
   mean 0.197 vs Kaggle student mean 0.273 — the same inversion the 2026-08-22
   section measured as a raw-classifier AUC of 0.382. Better perplexity features
   did not fix a *distribution* problem.

Re-tuning the blend is not the fix either. `scripts/sweep_ml_blend.py` replays
the shipped `blend_ml_heuristic` over the dumps (`--fp-dump` / `--ai-dump`, and
it refuses to print when the replay disagrees with the dumped caps), and it
shows the shipped 0.50 is already the best operating point: raising it to 1.00
bought +0.015 AUC while more than doubling student flags at 0.40 (5.7% → 12.1%)
and moving AI recall only 6.5% → 7.5%.

The remaining lever is the one the 2026-08-22 section already named: **train and
evaluate on labelled student submissions** (≥300 AI + ≥300 human,
`docs/AI_HOLDOUT_COLLECTION.md`), so the decision boundary is fitted to the
product's real input distribution instead of competitive-programming snippets.

Product consequence (same day): the gate is a *product* behaviour, not just a
tuning knob, so a file at or below `ml_min_lines` now carries an explicit
reviewer-facing indicator from the orchestrator fusion path —

> Short file (N lines) — limited signal: the classifier is down-weighted, so
> this score rests mainly on style heuristics

`AIDetectionPanel` already renders `indicators`, so no frontend change was
needed. A 20% reading on a 12-line snippet is not a verdict from the trained
model, and the product no longer presents it as one.



## Re-measurement (2026-12-02): the in-product figures, refreshed

The artifact the product reads (`src/backend/engines/ai/human_fp_baseline.json`) still served
the 2026-09-21 run, from before the classifier and the code LM were enabled. It is now
regenerated from `python scripts/measure_human_fp.py --dump-scores` on the current `main`
detector (GPU host, `microsoft/CodeGPT-small-py` cached, `HF_HUB_OFFLINE=1`, 65 s):

| Student corpus (n=174) | 2026-09-21 (was shown) | 2026-11-06 | **2026-12-02 (now shown)** |
| --- | ---: | ---: | ---: |
| flagged @0.40 | 9.8% (17) | 5.2% | **5.2% (9)** |
| flagged @0.50 | 3.4% | 3.4% | **3.5% (6)** |
| flagged @0.70 | 2.3% (4) | 2.9% | **2.9% (5)** |

Controls (IR-Plag originals n=7, PoolC n=100) stay at 0% in every band. So the product
**understated** the high-band rate (2.3% vs 2.9%; Wilson 95% interval now 1.2%–6.6%) and
overstated the medium one. The ≥0.40 figure includes the high band; the product copy now says
"at or above" rather than "in" the medium band (in-band [0.40, 0.70) is 4 of 174, 2.3%).

The HTML AI report used to type these figures in; it now reads them from the artifact, so the
next re-measure only needs the JSON regenerated.

Non-Python files never reach the classifier: the code LM only scores Python, the statistical
fallback does not match the classifier's training perplexity, and the ensemble then drops the
classifier (`ensemble.py`, `feature_mismatch`). These figures, all from Python, therefore say
nothing about Java or C-family files, which are scored by the heuristic path alone.
