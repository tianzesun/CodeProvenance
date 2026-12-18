# Benchmark Work (updated October 2026)

**Current Focus**: Benchmark Metric Integrity + Benchmark System Improvements

## Primary Objective

Ensure the benchmark system produces **statistically sound, reproducible, and trustworthy** results. Heavy emphasis on metric integrity testing.

## Key Active Files

- `tests/unit/test_benchmark_metric_integrity.py` — Core integrity tests for benchmark metrics
- `src/frontend/app/benchmark/page.tsx` — Frontend for the benchmark system
- `src/backend/benchmark/runners/class_evaluation_runner.py` — class-level evaluation (see below)
- `src/backend/benchmark/runners/learned_fusion_training_runner.py` — trains the production
  learned-fusion score (procedure in `docs/FUSION_TRAINING_WORKFLOW.md`)
- `docs/SCHEMA_OVERVIEW.md` — Needed when benchmark work touches data models

## Important Context

- Learned fusion is the production primary score; training and `engine-eval` runs belong on
  the GPU host (`docs/GPU_TRAINING_RUNBOOK.md`).
- Threshold and band changes are gated on a labelled student-code holdout
  (`docs/STUDENT_DATA_REQUEST_PACK.md`).
- Focus is on correctness, not just speed or features.
- Statistical rigor and false positive / false negative analysis are important.

## Things Codex Should Watch For

- Any changes that could affect metric calculation reproducibility
- Hidden assumptions in how submissions, jobs, or similarity results are structured
- Inconsistencies between backend models and what the benchmark tests expect
- Performance vs correctness trade-offs (flag them)

## Preferred Approach

- When exploring benchmark logic, start with the integrity test file.
- When schema questions arise during benchmark work, use `SCHEMA_OVERVIEW.md` first.
- Propose small, testable changes.
- Be explicit about what data/models the benchmark depends on.

## Current Risks / Watch Items

- Large schema file (`src/backend/models/database.py`) can easily pollute context.
- Frontend benchmark page may be out of sync with backend changes.

## Session Guidance

When the user is in a benchmark-focused session:
- Prioritize `test_benchmark_metric_integrity.py`
- Keep schema exploration lightweight using the overview file
- Flag any proposed change that would require deep changes to the schema

Update this file as the benchmark focus evolves.

## Class-level evaluation (October 2026)

`python -m src.backend.benchmark.runners.class_evaluation_runner [--datasets ...]` scores
**every pair in each class** through the production path (class-shared code removed, small files
held at review) and writes `reports/class_evaluation/`: a Markdown table at the default review
policy's bands (review ≥0.35, high ≥0.65), a JSON report that also keeps 0.75/0.95, and every
labelled pair with its engine features and score contributions (`*_labelled_pairs.jsonl`). Use it, not the pair-by-pair engine evaluation, for "how much
of a class does a professor see flagged". The engine evaluation's negatives are often hand-picked
look-alikes, so its false-positive rate is not a class flag rate.

Baseline (25 Oct 2026, threshold 0.75):

| Class | Pairs | AUC | Share of class flagged | Labelled copies caught | Labelled look-alikes flagged |
| --- | ---: | ---: | ---: | ---: | ---: |
| Kaggle student code (174 submissions) | 15,051 | 0.874 | 2.5% | 92.9% | 49.7% |
| IR-Plag, 7 cases (56–70 each) | 1,540–2,415 | 0.45–0.91 | 31–79% | 50–92% | 13–93% |

Findings:
- On a realistic class (Kaggle) scoring behaves well: few pairs flagged, most copies caught.
- IR-Plag cases are hello-world-sized exercises where independent solutions are genuinely
  near-identical; in three cases they outscore the copies. No threshold or class-relative rule
  separates them, so IR-Plag should not drive threshold or calibration decisions.
- Class-relative re-scoring (subtracting the class median) was considered and rejected: it does
  not help where look-alikes outscore copies, and Kaggle does not need it.
- **The Kaggle "look-alikes flagged" column is not a false-flag rate** (audited 10 Nov 2026 from
  the per-pair dump). Some innocent-labelled pairs are copies: `submission144`/`145` are
  identical, `37`/`39` differ only in identifier names. Flagged look-alikes share more identical
  lines than caught copies (median 44% vs 32%), and most are same-task variants no rule can call
  either way. Only 3 of 193 negatives are objectively wrong, so relabelling would not change
  training, but tuning on these labels would teach the product to pass renamed copies. Measure
  false flags on ConPlag (`--datasets conplag`, annotated verdicts) instead. The shipped
  learned-fusion artifact (2026-12-08, like the 2026-08-22 one before it) was trained on IR-Plag and ConPlag only (its metadata
  lists `datasets: ['IR-Plag-Dataset', 'conplag']`), so Kaggle metrics are out of sample and
  ConPlag labelled-pair metrics are in-sample. The training runner defaults to every supported
  corpus, Kaggle included: a retrain with the defaults would make Kaggle in-sample too.

## ConPlag class evaluation (November 2026)

Run `CLASS_EVAL_20261111_103016` on the GPU host: 21 contest problems as classes, 911
human-annotated pairs (251 copies, 660 innocent same-problem pairs). Unlike Kaggle, these labels
can be trusted, so this is the false-flag and recall measurement to use.

| Cut-off | Copies caught | Innocent pairs flagged |
| --- | ---: | ---: |
| 0.35 (default review band) | 64.1% | 17.3% |
| 0.45 (introductory review band) | 57.8% | 8.5% |
| 0.65 (default high band) | 44.6% | 2.3% |
| 0.75 (earlier class-eval cut-off) | 40.6% | 0.8% |

Findings:
- **False flags are low; missed copies are the limit.** At the high band 2.3% of innocent pairs
  are flagged, and 0.1–4.8% of each class's pairs reach 0.75, under 2% in 17 of 21 problems
  (problem 14 is the outlier, 13.3%, with a 23-line shared template). The innocent pairs are hand-picked same-problem solutions, so
  17% at the review band overstates what a real class would see there.
- **Parity with established tools.** On the same 911 pairs (`reports/engine_evaluation/
  ENGINE_EVAL_conplag_20261022_130311.md`): Dolos AUC 0.838, JPlag 0.821, IntegrityDesk 0.813.
- **Caught copies are near-verbatim; missed ones look innocent to every engine.** Copies scoring
  ≥0.75 have every lexical engine at 1.0. For copies under 0.4, no engine separates them from
  innocent pairs (AUC 0.36–0.60). Sampled misses rewrite the copied algorithm inside each
  author's own contest template (one pair: 259 vs 39 lines).
- **Rejected: containment** (share of the smaller file found in the larger, identifier-normalised
  8-gram tokens). AUC missed-vs-innocent 0.557 vs 0.568 for plain overlap: innocent pairs share
  templates too, and the copied cores are rewritten at token level.
- **Lowering the threshold is not a fix**: 76 of 251 copies score under 0.3. Band moves stay gated
  on the student holdout.
- ConPlag is in the shipped learned-fusion training set (Kaggle is not), so these labelled-pair
  metrics are in-sample; the per-class share of pairs flagged is mostly over unlabelled pairs.

## Reproducible baseline and structural containment (8 December 2026)

Branch `feat/accuracy-baseline`. Plan items 0.1–0.3 and 1.1. Bands and thresholds are unchanged.
**The non-negative 8-feature candidate below was promoted to the production artifact on 8 December
2026**, by decision, despite missing the Kaggle gate by 0.002 (see Gate status).

### 0.1 The shipped model is reproducible; today's feature code is not the August code

- Features re-extracted with the code that trained the shipped artifact (`3a6642b6`, in a
  worktree) and refitted with the shipped recipe give **the shipped coefficients exactly**
  (largest difference 0.0) and its recorded out-of-fold AUC (0.8650; IR-Plag 0.7021, ConPlag
  0.7950). The recipe is sound.
- The same recipe on today's feature code gives IR-Plag **0.5823** and ConPlag **0.8176** out of
  fold. Out-of-sample Kaggle at model level falls from 0.870 (shipped) to 0.823. The cause is
  feature drift, mainly `winnowing`: 1,329 of 1,371 training pairs changed value, and its AUC on
  them fell 0.838 → 0.788.
- The 4 October refactor (`2bd80776`) changed winnowing in two ways. Measured on the same pairs
  (univariate AUC, then a refit with the shipped recipe):

| Winnowing variant | IR-Plag | ConPlag | Kaggle | Refit OOF IR-Plag / ConPlag, Kaggle |
| --- | ---: | ---: | ---: | --- |
| Today | 0.608 | 0.760 | 0.886 | 0.582 / 0.818, 0.823 |
| Today without the 30% control-flow blend | 0.607 | 0.823 | 0.880 | 0.597 / 0.833, 0.856 |
| August tokeniser, no blend | 0.718 | 0.817 | 0.757 | 0.683 / 0.841, 0.757 |

  The control-flow blend (innocent solutions to one problem share control flow) costs ConPlag
  discrimination for nothing. The new tokeniser (comments dropped, CamelCase names normalised)
  is much better on Python and worse on Java. Removing the blend is the better winnowing, but it
  changes the shipped model's inputs, so it was not changed here. The candidate below gives
  winnowing zero weight either way.
- Training features are extracted from raw pairs, while production removes class-shared code
  first. At model level, on raw pairs, Kaggle reads 0.823 for the refit; through the full
  pipeline it is 0.881, level with shipped. Judge retrains with the class evaluation, not with
  model-level numbers on raw pairs.

### 0.2 Out-of-fold evaluation and a like-for-like gate

- `fusion-train-learned --fold-artifacts DIR` writes one model per held-out problem/case, and
  `class_evaluation_runner --fold-artifacts DIR --artifact <full model>` scores IR-Plag and
  ConPlag classes with the fold that never saw them (Kaggle with the full model). Each class
  records the model that scored it.
- `fusion-gate` now reports an out-of-fold candidate against the in-sample shipped bar as
  NOT COMPARABLE (it used to fail any retrain for the wrong reason). Use
  `--baseline-report <control retrain>`.
- Artifacts record `git_commit`, `feature_cache_recipe`, `seed` and `training_rows_sha256`.

### 0.3 Scoreboard

`python -m src.backend.benchmark scoreboard --class-eval <run> [--baseline <run>] --human-fp
src/backend/engines/ai/human_fp_baseline.json` prints one table with 95% intervals (bootstrap by
class; by pair, marked, for one-class Kaggle, which is too narrow) and paired differences. What
it shows on numbers already published:

- ConPlag AUC 0.815 has a 95% interval of 0.762–0.875, so the gap to Dolos (0.838) is noise.
- The published 2.9% AI false-flag rate on student code is 5 of 174 files: 1.2–6.5%.
- "0 of 7 IR-Plag originals flagged" is consistent with anything up to 35%.

### 1.1 Structural containment

New learned input `structural_containment` (`engines/similarity/structural_containment.py`):
tree-sitter named-node types, comments dropped, winnowed 12-grams, share of the smaller file's
fingerprints found in the other. It ignores names, literals and layout, so it survives the
token-level rewrites that defeated lexical containment (rejected in November). Languages without
a parser use the normalised lexical tokens instead of 0.0.

Full pipeline (class-shared code removed, post-model rules), all runs on today's code, same host.
IR-Plag and ConPlag are out of fold for the retrains and in-sample for shipped:

| Run | Model | ConPlag AUC | Recall / innocent ≥0.35 | Recall / innocent ≥0.65 | Kaggle AUC | Kaggle shown ≥0.35 |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| `CLASS_EVAL_20261208_112544` | shipped | 0.815 | 62.9% / 16.2% | 44.6% / 2.3% | 0.880 | 6.6% |
| `CLASS_EVAL_20261208_112532` | control, 7 features | 0.818 | 57.0% / 10.6% | 39.0% / 0.6% | 0.881 | 5.3% |
| `CLASS_EVAL_20261208_112513` | + structural | 0.873 | 66.1% / 9.5% | 41.8% / 0.9% | 0.866 | 5.3% |
| `CLASS_EVAL_20261208_113622` | + structural, weights ≥ 0 | **0.868** | **63.7% / 11.1%** | **43.8% / 1.5%** | 0.873 | 4.9% |

Non-negative candidate against shipped (paired, 95%): ConPlag AUC **+0.053 (+0.018 to
+0.079)**; innocent pairs at the review band −5.2 pts (−8.5 to −2.3) at unchanged recall
(+0.8 pts, −4.9 to +6.4); the professor sees 5.6% of ConPlag pairs at review instead of 9.3%.
Kaggle AUC −0.008 (−0.020 to +0.003, by pair, so too narrow). Against the control retrain (like
for like): ConPlag +0.050 (+0.013 to +0.077), recall at the review band +6.8 pts.

- Unconstrained, the fit gives winnowing −0.10 and loses Kaggle significantly (−0.015, −0.025 to
  −0.005). Bounding every weight at zero (`--non-negative`) keeps most of the Java gain and
  Kaggle level within noise. Its weights: structural 4.63, coverage 1.67, ngram 1.05,
  logic_flow 0.93, embedding 0.11, the rest 0.
- Of the 27 Kaggle labelled pairs that change band, the two copies that leave the review band
  are two-line `add(a, b)` functions. Shipped showed them only because the short-file hold caps
  them at 0.5; the candidate scores them 0.12. Pairs the 10 November audit found to be renamed
  copies labelled innocent (`submission36`/`37`/`39`) move up.
- **Gate status:** ConPlag ≥ 0.85 out of fold — pass (0.868). Innocent at the high band ≤ 2.5% —
  pass (1.5%). IR-Plag not lower — pass (0.643 vs 0.625 shipped). Kaggle ≥ 0.875 — **fail by
  0.002** (0.873), a difference from shipped that the interval does not separate from zero.
  Promoted on 8 December by decision: the ConPlag gain is large and its interval excludes zero,
  while the Kaggle loss is within noise and comes from two-line pairs. The score scale changed
  (IR-Plag classes, hello-world sized, go from 97% of pairs at review to 50%), so the README's
  figures were re-measured: they now quote the out-of-fold ConPlag numbers above, not the
  in-sample engine-eval AUC the previous artifact was quoted at.

Reproduce (GPU host):

```bash
B=reports/fusion_training/baseline_20261208
python -m src.backend.benchmark fusion-train-learned --datasets IR-Plag-Dataset conplag \
  --cache $B/features.jsonl --output $B/nonneg8 --artifact $B/nonneg8.json \
  --fold-artifacts $B/folds_nonneg8 --non-negative \
  --features ast fingerprint embedding ngram winnowing logic_flow coverage structural_containment
python -m src.backend.benchmark.runners.class_evaluation_runner \
  --datasets kaggle_student_code IR-Plag-Dataset conplag --output reports/class_evaluation/nonneg8 \
  --artifact $B/nonneg8.json --fold-artifacts $B/folds_nonneg8
python -m src.backend.benchmark scoreboard --class-eval reports/class_evaluation/nonneg8 \
  --baseline <shipped run>
```

The control is the same training command without `--non-negative` and with the default
features. The August comparison needs a worktree at `3a6642b6` with the corpora linked in.

### 1.3 Generated Python copies (pilot, 8 December): no effect, not promoted

Question: does labelled Python training data move Kaggle (the Python corpus), where the
model is weakest? Real labelled Python and C copies are scarce, so
`benchmark/generators/classroom_copies.py` builds them from PROGpedia (accepted submissions
to introductory assignments, University of Porto, 2003–2020, CC BY 4.0; Paiva, Leal &
Figueira, Data in Brief 2023, doi:10.1016/j.dib.2023.108887). Each class is one problem;
some students' latest accepted Python 3 solutions are copied with recorded disguises
(renaming to names other students used, statement reordering, dead code, loop conversion,
template wrapping, combinations), and the innocent pairs are independent solutions to the
same problem. Every file goes through the same normaliser, so formatting never marks a copy.
The `template` disguise is held out of training and kept for evaluation.

Pilot corpus `progpedia_copies_python`: 7 problems, 226 files, 75 copies, 112 innocent
pairs. Candidate `synth8` is the promoted recipe (8 features, weights ≥ 0) trained on IR-Plag
+ ConPlag + the generated corpus. Out of fold, against the production model, same pairs:

| Corpus | AUC change (95%) | Innocent ≥0.35 | Innocent ≥0.65 |
| --- | ---: | ---: | ---: |
| Kaggle (one class, by pair) | +0.001 (−0.001 to +0.003) | −0.5 pts | −1.0 pts |
| ConPlag | +0.002 (−0.001 to +0.005) | −0.8 pts | 0.0 pts |
| IR-Plag | −0.003 (−0.007 to +0.000) | −4.8 pts | 0.0 pts |
| Generated Python copies | +0.000 | −0.9 pts | −0.9 pts |

- **The disguises are too easy.** The production model already catches every generated copy
  at both bands, held-out `template` copies included (median score 0.93; AUC 0.999). With
  nothing left to learn, the refit barely moves (structural 4.63 → 5.07, ngram 1.05 → 1.58,
  embedding 0.11 → 0) and no corpus changes beyond noise.
- **What the corpus is good for:** the innocent side. Independent solutions to the same short
  problem reach the review band 12% of the time and the high band about 3% (0–9% by
  problem), against ConPlag's 1.5%. It is a usable false-positive check for short Python
  exercises.
- **Next for 1.3:** copies that are hard for the current model. The LLM rewrites tried on
  9 December are below. Rule-based disguises at a larger scale are not worth building.
- The pilot corpus was generated before a fix that made the name pool independent of
  `PYTHONHASHSEED`. The committed generator gives the same sample on every run, but not that
  exact sample.

Reproduce:

```bash
python -m src.backend.benchmark.generators.classroom_copies \
  --progpedia data/datasets/progpedia --out data/datasets/progpedia_copies_python
B=reports/fusion_training/baseline_20261208
python -m src.backend.benchmark fusion-train-learned \
  --datasets IR-Plag-Dataset conplag progpedia_copies_python \
  --cache $B/features.jsonl --output $B/synth8 --artifact $B/synth8.json \
  --fold-artifacts $B/folds_synth8 --non-negative \
  --features ast fingerprint embedding ngram winnowing logic_flow coverage structural_containment
python -m src.backend.benchmark.runners.class_evaluation_runner \
  --datasets kaggle_student_code IR-Plag-Dataset conplag progpedia_copies_python \
  --output reports/class_evaluation/synth8 --artifact $B/synth8.json --fold-artifacts $B/folds_synth8
python -m src.backend.benchmark scoreboard --class-eval reports/class_evaluation/synth8 \
  --baseline <production-model run>
```

A corpus the baseline run did not score is now reported on its own, with no difference row,
instead of being filtered to zero pairs.

#### LLM-disguised copies (9 December): no copy signal left to learn

`benchmark/generators/llm_disguises.py` asks a local model (Ollama on 127.0.0.1, so no code
leaves the machine) to disguise real PROGpedia solutions, either **light** (as a student
would) or **heavy** (restructure everything, but keep the algorithm). A rewrite is kept only if
it prints the same output as its original on every example in the problem statement. Programs
run in a container with no network, a read-only file system, no capabilities and a non-root
user. Every pair in a class is labelled, so for each rewrite we can ask whether its original
outranks all the other solutions to the same problem.

Model choice: `gpt-oss:20b` (light thinking) kept 6 of 6 trial rewrites. `qwen3.5:9b`, with
or without thinking, and `deepseek-coder:6.7b` kept 0 of 6: syntax errors or different
output.

The set was generated with `gpt-oss:20b`: 3 problems (the only ones with ≥ 16 Python
solutions that pass their own examples), 16 of 18 rewrites kept, 6 minutes. It is committed as a
test set in `tests/fixtures/llm_disguises_python`. It was scored with the
production model:

| Rewrite | n | ≥0.35 | ≥0.65 | Median | Original scores highest among same-problem solutions |
| --- | ---: | ---: | ---: | ---: | ---: |
| Light | 9 | 100% | 67% | 0.724 | 8/9 |
| Heavy | 7 | 14% | 0% | 0.086 | 0/7 |

- **Light rewrites are already caught**, like the rule-based ones.
- **Heavy rewrites leave nothing for similarity to find.** No single feature ranks the
  original first for more than 2 of the 7 (fingerprint 2, structural 1, ast 1, the rest 0). In
  one 10-line program, an index loop became `zip()`, which is what an independent student
  would write. On short exercises, a heavy rewrite is an independent-looking solution, so
  training on it would only teach the model to flag innocent look-alikes.
- **Conclusion for 1.3:** generated copies, whether rule-based or LLM-written, cannot improve the
  similarity model. What remains are disguises no similarity tool can see on short programs,
  which are a job for AI detection or per-student authorship checks. Only the real labelled
  holdout could still change the similarity picture.
- **Caveat:** 16 rewrites from 3 short problems. Heavy rewrites of longer assignments may keep
  more structure. That is not tested here.

Reproduce (GPU host, with Ollama and Docker; generation is seeded but not byte-identical
across model builds, so the committed set is the reference):

```bash
python -m src.backend.benchmark.runners.class_evaluation_runner \
  --student-holdout tests/fixtures/llm_disguises_python \
  --output reports/class_evaluation/llm_disguises
python -m src.backend.benchmark.generators.llm_disguises analyse reports/class_evaluation/llm_disguises \
  tests/fixtures/llm_disguises_python
# a fresh set:
python -m src.backend.benchmark.generators.llm_disguises build --out <dir>
```

### 1.4 Function alignment (11 December): promoted

New learned input `function_alignment` (`engines/similarity/function_alignment.py`). Each file
is split into functions with tree-sitter. Each function becomes a token sequence: names and
literal values become placeholders (small integers are kept), comments are dropped, and
keywords, operators and type names are kept. Every function on the smaller side is aligned with
its best counterpart on the other side (`SequenceMatcher` ratio, length-weighted mean).
Functions under 20 tokens are not compared alone. A script with no such function counts as one
unit. Languages without a parser fall back to `structural_containment`.

It targets the copy that whole-file measures dilute: the solution pasted into the copier's own
template (other reader class, other helpers, the algorithm moved from `main()` into `solve()`).

- **Class-shared code is masked, not deleted.** Production deletes shared lines before
  extracting features. Deleting a shared `public static void main(...) {` line dissolves the
  function it opened, which cost ConPlag 0.07 AUC at the signal level (0.869 vs 0.940 masked).
  `BatchDetectionService._without_shared_code` passes the original sources and the removed line
  numbers (`AlignmentSources`), and the signal drops those lines' tokens after parsing. Other
  features still see the stripped sources, as before.
- Signal alone, on labelled pairs, with shared code masked: ConPlag AUC 0.940 (structural
  containment 0.875), IR-Plag 0.710, Kaggle 0.863.
- **Caveat:** files over 10,000 lines go through the chunked path, which still uses stripped
  chunks without masking. No labelled corpus has files that large.

Full pipeline, out of fold for IR-Plag and ConPlag (`reports/class_evaluation/align_20261211/`):

| Run | Model | ConPlag AUC | Recall / innocent ≥0.35 | Recall / innocent ≥0.65 | Kaggle AUC | IR-Plag AUC |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| `CLASS_EVAL_20261211_175157` | shipped (`nonneg8`) | 0.868 | 63.7% / 11.1% | 43.8% / 1.5% | 0.873 | 0.643 |
| `CLASS_EVAL_20261211_175447` | `nonneg9`, shared lines deleted | 0.881 | 70.1% / 9.7% | 47.8% / 1.7% | 0.871 | 0.675 |
| `CLASS_EVAL_20261211_192759` | `nonneg9`, shared lines masked | **0.921** | **78.5% / 9.5%** | **50.6% / 1.5%** | 0.871 | 0.694 |

Masked candidate against shipped (paired, 95%, by class): ConPlag AUC **+0.053 (+0.039 to
+0.068)**; recall at the review band **+14.7 pts (+9.8 to +20.6)** with innocent pairs −1.5 pts
(−3.0 to +0.3); recall at the high band +6.8 pts (+3.5 to +11.1) with innocent pairs unchanged
(+0.0, −0.6 to +0.7). IR-Plag +0.051 (−0.021 to +0.132). Kaggle −0.002 (−0.015 to +0.011, by
pair, so too narrow). Share of ConPlag pairs shown at review: 5.4% vs 5.6%. Kaggle: 5.2% vs 4.9%.

- Weights (non-negative fit, cv AUC 0.9005): function_alignment 5.05, structural 2.45,
  coverage 1.48, ngram 1.08, logic_flow 0.51, the rest 0; intercept −6.50.
- By class: 19 of 28 improve by more than 0.01 AUC and 4 drop. The only ConPlag drop is
  `conplag/1` (0.950 → 0.930). The other three are IR-Plag classes: case-06 −0.060,
  case-02 −0.028, case-05 −0.011.
- IR-Plag pairs shown at review rise from 49.6% to 61.0%. These are hello-world-sized classes in
  which 355 of 460 labelled pairs are copies.
- **Gate status:** ConPlag ≥ 0.85 out of fold — pass (0.921). Innocent at the high band ≤ 2.5% —
  pass (1.5%). IR-Plag not lower — pass. Kaggle ≥ 0.875 — fail (0.871). Shipped fails it too
  (0.873), and the difference is within noise. Kaggle labels are noisy in both directions, so
  do not tune on them.
- **Promoted on 14 December** by decision: `nonneg9.json` is now
  `src/backend/engines/similarity/models/learned_fusion_model.json`. The README quotes the
  out-of-fold ConPlag figures above. The 63 Kaggle copies that scored 1.0 under the previous
  model all still score 1.0, so the clone-type claims stand. Rollback: restore the file from
  `9d7734f8`, which holds `baseline_20261208/nonneg8.json`.

Reproduce (GPU host):

```bash
B=reports/fusion_training/align_20261211
python -m src.backend.benchmark fusion-train-learned --datasets IR-Plag-Dataset conplag \
  --cache $B/features.jsonl --output $B/nonneg9 --artifact $B/nonneg9.json \
  --fold-artifacts $B/folds_nonneg9 --non-negative \
  --features ast fingerprint embedding ngram winnowing logic_flow coverage \
    structural_containment function_alignment
python -m src.backend.benchmark.runners.class_evaluation_runner \
  --datasets conplag IR-Plag-Dataset kaggle_student_code \
  --output reports/class_evaluation/align_20261211/nonneg9_masked \
  --artifact $B/nonneg9.json --fold-artifacts $B/folds_nonneg9
python -m src.backend.benchmark scoreboard \
  --class-eval reports/class_evaluation/align_20261211/nonneg9_masked \
  --baseline reports/class_evaluation/align_20261211/shipped
```

### 1.5 Reachable functions only (14 December): candidate, awaiting merge

Function alignment now compares only the functions a program can run. These are the
functions reachable by name from an entry point (`main`, or top-level code that calls a
function), plus those code outside the file can call under the language's own visibility
rules. A file with no entry point keeps every function. Calls are resolved by name, so overloads
and shadowed names keep every function that shares the name.

The rules for what outside code can call:
- Java: public or annotated methods.
- C#: public methods, or methods with attributes.
- C/C++: functions not declared `static`.
- Go: capitalized names.
- Rust: `pub` functions.
- JS/TS: exported functions and class methods.
- Python: names without a leading underscore, dunders and decorated functions.

The gap it closes: a contest template carries a library of unused helpers. On the smaller side
of a pair, those helpers dilute the copied core. In the test fixture, padding a copy with three
unused methods cut its score from 0.95 to 0.82.

- **Masked lines still count as calls.** Names on masked starter-code lines still count as
  calls, so masking a shared `main` does not make the student's functions unreachable.
- **Why the visibility roots:** they keep autograded code. A test harness calls public methods
  directly, and a demo `main` must not hide them. For C/C++ and Python, the rules make this
  almost a no-op. No labelled corpus in those languages has unused-code padding.
- **Offline (signal alone, masked):** ConPlag 0.950 (0.940 before), IR-Plag 0.710, Kaggle 0.863.
  Counting every public Java method as a root (rather than only non-static ones) cost 0.001.
- **Not adopted: dropping functions shared verbatim by several files in the class.** Offline it
  adds about +0.009 ConPlag. At ≥3 files it also lifts Kaggle to 0.89. It lowers IR-Plag, whose
  classes are copy rings. A function shared by a ring of colluding students is exactly the
  evidence it would discard. It needs a decision before any further work.

Full pipeline, out of fold (`reports/class_evaluation/reach_20261214/`):

| Run | Model | ConPlag AUC | Recall / innocent ≥0.35 | Recall / innocent ≥0.65 | Kaggle AUC | IR-Plag AUC |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| `CLASS_EVAL_20261211_192759` | promoted (§ 1.4) | 0.921 | 78.5% / 9.5% | 50.6% / 1.5% | 0.871 | 0.694 |
| `CLASS_EVAL_20261214_130334` | reachable, retrained | **0.931** | **79.7% / 9.2%** | **53.8% / 1.4%** | 0.870 | 0.696 |

Against the promoted model (paired, 95%, by class):
- **ConPlag:** AUC **+0.010 (+0.006 to +0.015)**.
  - At the review band, recall +1.2 pts (+0.0 to +2.1) and innocent pairs −0.3 pts (−1.5 to +0.5).
  - At the high band, recall **+3.2 pts (+1.0 to +5.2)** and innocent pairs −0.2 pts.
- **By class:** 7 of 28 classes improve by more than 0.01 and none drop. `conplag/1`, which fell
  in § 1.4, recovers (0.930 → 0.944).
- **Kaggle:** −0.001, within noise.
- **IR-Plag:** +0.002. Innocent pairs at the high band +2.9 pts, which is 3 of 105 pairs in
  hello-world-sized classes.

Weights: function_alignment 5.50, structural 2.27, coverage 1.42, ngram 1.10, logic_flow 0.43, the
rest 0; intercept −6.65. The artifact must ship with the code change, because the promoted
model was fitted to the old signal values.

Reproduce: as § 1.4, with `B=reports/fusion_training/reach_20261214` and output
`reports/class_evaluation/reach_20261214/nonneg9`. Use a fresh `--cache`, because the feature
cache does not notice a change inside a feature's code.

### 1.6 In-product rates re-measured for the shipped model (15 December)

`engines/similarity/similarity_fp_baseline.json`, the rates the results page shows beside the
High count, still described the 8 December model. Both of its figures were re-measured on the
shipped artifact (trained 2026-12-14):

- **ConPlag**, out of fold with the `reach_20261214` fold models (run `CLASS_EVAL_20261215_010210`):
  every one of the 911 labelled pairs scores exactly as in `CLASS_EVAL_20261214_130334`. Pooled
  over labelled pairs: copies 79.7% / innocent 9.2% at ≥0.35, and 53.8% / 1.4% at ≥0.65 (was
  63.7% / 11.1% and 43.8% / 1.5%). The JSON now carries these figures.
- **Generated Python copies** (§ 1.3 corpus, shipped model, run `CLASS_EVAL_20261215_004047`,
  same 187 labelled pairs as `copies_20261208/shipped`): copies 100% at both bands, as before.
  **More innocent pairs are flagged than under the 8 December model:** 21.4% at ≥0.35 (was
  12.5%) and 6.3% at ≥0.65 (was 3.6%; 0–22% by problem). On the 112 innocent pairs, 10
  crossed into the review band and none left it (+8.9 pts, by-pair 95% CI +3.6 to +14.3,
  too narrow because pairs within a problem are correlated). At the high band, 5 crossed up
  and 2 down (+2.7 pts, −1.8 to +7.1). The JSON caveat now says "about 6% (0–22% by problem)".
  The two runs differ by the whole 8 → 14 December change (function alignment, masking,
  reachability, retrain), so this does not single out one cause. Short Python exercises are
  the pilot's likely input, so this is worth checking on the labelled holdout before bands
  move.

Reproduce: `python -m src.backend.benchmark.runners.class_evaluation_runner --datasets conplag
--fold-artifacts reports/fusion_training/reach_20261214/folds_nonneg9`, and
`--datasets progpedia_copies_python` with the shipped model. The ConPlag run tonight scored the
classes in five processes by calling the runner's own `score_class` / `evaluate_class` per class.
Scores are per-class and independent, and they match the single-process 14 December run
exactly.

### 1.7 Python false flags bisected (18 December): function alignment

The § 1.6 rise in innocent Python pairs flagged comes from the **first promotion**
(function alignment, `nonneg9`, merge `e7c8106c`). The nightly fixes and the reachability
promotion do not cause it. Every point scored the same § 1.3 corpus (seed 17; 112 innocent
pairs, 75 copies) with the model committed at that point:

| Point | Commit | Innocent ≥0.35 | Innocent ≥0.65 |
| --- | --- | ---: | ---: |
| 8 December model | `76f7f9d3` | 14 (12.5%) | 4 (3.6%) |
| Before promotion 1, every nightly fix to 13 December | `9d7734f8` | 14 (12.5%) | 4 (3.6%) |
| Promotion 1: function alignment, `nonneg9` | `e7c8106c` | **23 (20.5%)** | **7 (6.2%)** |
| Promotion 2: reachable functions | `4a1da3de` | 24 (21.4%) | 7 (6.2%) |
| `main`, 18 December | `6fd5c258` | 24 (21.4%) | 7 (6.2%) |

Copies were caught 100% at both bands at every point. The first and last rows match
`copies_20261208/shipped` and `CLASS_EVAL_20261215_004047`.

- **Step 1 → 2 changed nothing.** Not one innocent pair changed score.
- **At promotion 1, 14 innocent pairs crossed a band:** 9 into review and 5 into high.
  None moved the other way into review, and 2 dropped out of high.
  - On every pair, the other features have the same values before and after, so the change
    is the new input and the refit.
  - On the 14 pairs, `function_alignment` adds +4.13 to the logit on average.
    `structural_containment` (−0.81, weight 4.63 → 2.45) and the lower intercept offset part
    of it.
- **The flagged pairs are tiny independent solutions.** They are 10–29 lines, mostly one
  function, with alignment 0.74–0.91. Placeholders erase the names and values, so two short
  solutions to the same task align almost token for token.
  - Alignment medians: copies 1.00, innocent pairs 0.51. 12 of the 112 innocent pairs score
    ≥0.8.
  - 9 of the 14 pairs are from problem `00000016`, where the median file is 13 lines.
- **Promotion 2** moved one pair across 0.35, by 0.008.

Caveats: the corpus is generated from PROGpedia, not U of T students. It is 7 clustered
problems, so intervals are wide. Confirm on the labelled pilot holdout before a band or model
decision.

**Tried and reverted: blending small pairs toward structural containment (18 December).**
Below `SIZE_BLEND_TOKENS` compared tokens on the smaller side, alignment was blended toward the
pair's structural containment, with weight `tokens / SIZE_BLEND_TOKENS` on alignment. PR #98
merged it without a retrain. The merge was reverted because it fails the "IR-Plag not lower"
gate (§ 1.4). The code is in `b618e472`.

Full pipeline, shipped model (not retrained). The baseline is `a86b8266`, the commit just before
the merge. Scored in-sample, because the fold models are not on this host. ConPlag and Kaggle
were scored at 150 only.

| Threshold | IR-Plag recall ≥0.35 (paired change, 95% CI by class) | IR-Plag AUC change | Python innocent ≥0.35 / ≥0.65 |
| --- | --- | ---: | --- |
| none | 82.8% | | 21.4% / 6.2% |
| 60 | −5.4 pts (−15.4 to +0.0) | −0.023 | 20.5% / 6.2% |
| 100 | **−9.3 pts (−18.9 to −1.9)** | −0.029 | 13.4% / 5.4% |
| 150 | **−17.5 pts (−25.0 to −9.8)** | −0.035 | 12.5% / 0.9% |

- **ConPlag at 150 is identical** on all 911 labelled pairs. Even with masking, no ConPlag pair
  falls under the threshold.
- **Kaggle at 150:** AUC −0.002 (−0.014 to +0.012). Innocent pairs at ≥0.65 −2.6 pts. Recall
  at ≥0.35 −2.0 pts.
- **Copies were caught 100% on the Python corpus at every threshold.**
- **The trade-off is built in.** IR-Plag's Java classes are hello-world-sized (median 100
  tokens on the smaller side), so nearly every pair is blended. In files this small, a renamed
  copy and an independent solution look the same to alignment. Whatever lowers the Python false
  flags also lowers IR-Plag recall. IR-Plag innocent pairs fall too (−14.3 pts at ≥0.35 at
  150).
- **Next:**
  1. Retrain with the blend, because the refit may rebalance the weights. Gate it on IR-Plag
     out of fold.
  2. Otherwise, find a signal that separates tiny copies from tiny independent solutions.
     The pilot holdout would show which matters more in real classes: short-Python false flags
     or tiny-file recall.

Reproduce: generate the corpus (`benchmark.generators.classroom_copies`, defaults), then run
`class_evaluation_runner --datasets progpedia_copies_python` in a worktree at each commit, with
the corpus linked into its `data/datasets`.

### AI-authorship training data generator (step 3, started 9 December)

`benchmark/generators/ai_solutions.py` builds labelled AI-vs-human Python for the AI
classifier from PROGpedia: the human side is each student's latest accepted solution (as
submitted, pre-LLM), the AI side is generated locally by open instruct models from the
problem statement with four prompt styles (plain, student, beginner, code-only) and three
temperatures, with generator, prompt, temperature and seed recorded per file. Lightly
edited copies (comments stripped, identifiers renamed, reformatted) are a separate,
labelled `variant`. Only parseable files of 15+ lines are kept; `problem_id` lets
`train_classifier` split by problem. Output goes outside the repo.

Limits found on the first night: only 16 PROGpedia problems have statements and 7 have
human Python solutions, so a problem-grouped split is coarse; the shared T4 only fits
1.3–1.5B instruct models (Qwen2.5-Coder-1.5B-Instruct, deepseek-coder-1.3b-instruct).
The same light edits can be applied to the human files (`--human-variants`, default
`nocomments`; `--human-only` writes the human side without loading a model), so an edit is
not by itself a sign of AI.

**Retrain result (9–10 December): small CoDet-M4 gain, fails the student false-positive
gate, not promoted.** Trained on the AIGCodeSet grouped training fold plus this data, the
classifier lifts CoDet-M4 AUC on files of 15+ lines from 0.588 to 0.625 (+0.037, 95% CI
+0.022 to +0.053, mostly LeetCode and 15–40 lines) and holds the AIGCodeSet holdout (0.605),
but flags 6.9% of Kaggle students at 0.40 (limit 6.0%; production 5.2%). Full tables and
commands: `docs/AI_DETECTOR_VS_TURNITIN.md` § Assignment-style training data.

```bash
python -m src.backend.benchmark.generators.ai_solutions --progpedia data/datasets/progpedia \
  --out <artifacts>/ai_solutions \
  --models Qwen/Qwen2.5-Coder-1.5B-Instruct deepseek-ai/deepseek-coder-1.3b-instruct
```
