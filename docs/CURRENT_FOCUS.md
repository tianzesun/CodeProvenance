# Current Focus (updated 10 December 2026)

**CURRENT MODE: Detection Honesty & Pilot Readiness** (post-case-loop phase)

> **Reminder:** Update this file when your main focus shifts. Codex relies on it being accurate.

**Working Mode** (update this when switching):
- **Current Mode**: Detection honesty + getting ready for the pilot (`docs/PILOT_RUNBOOK.md`)
- Alternative modes: Benchmark Mode, Schema Work Mode (dormant — schema is stable)

> **Session Start Ritual (Mandatory for Codex)**
> At the beginning of every session, read these files **in this exact order**:
> 1. `docs/CURRENT_FOCUS.md` (this file)
> 2. `docs/AI_DETECTOR_VS_TURNITIN.md` (capability matrix + honest gaps)
> 3. `git log --oneline -15` (actual state; docs can lag)
>
> Only after the above should you continue with the rest of the session.

**Primary Goal**: ship a credible, honestly-calibrated academic-integrity product.
The professor case loop is complete (detect → dossier → viva questions → PDF →
outcome recording); the current phase is making the detector's *numbers* as honest
as its UI.

## What is done (don't re-plan these)

- **Case loop end-to-end**: similarity + AI detection + web provenance → unified
  dossier with viva questions → printable PDF → `viva_outcomes` recording
  (migration `e2f4a6b8c0d1`, rollback verified)
- **Learned fusion** is the production primary score (LOGO AUC 0.865 on 1371 pairs,
  artifact retrained 2026-08-22); training runner lives at
  `src/backend/benchmark/runners/learned_fusion_training_runner.py`
- **Human-code FP baseline measured & published in-product**: after the
  2026-09-21 recalibration, **2.3%** of real novice student Python flags at the
  0.70 high band (9.8% at 0.40 medium; was 21%/47% pre-fix); 0% on
  community/expert code. See `docs/HUMAN_FP_BASELINE.md` — surfaced on the
  accuracy page, results banner, and dossier evidence details.
- **E2E verified on a from-scratch stack** (fresh Postgres → full alembic chain →
  integration 30/30 → live upload/dossier/viva/PDF). Alembic runs clean from
  zero (head `e2f4a6b8c0d1` at the time; now `u4v5w6x7y8z9`, and CI checks
  that migrations create every table and column the models use).
- **FP deep-dive** (2026-08-22, `docs/HUMAN_FP_BASELINE.md` § Per-file deep-dive):
  style, not length, drives student flags, so a length-based "short submission"
  annotation was rejected.
- **Plagiarism-side false matches (October)**: code most of the class shares is
  left out and professors are told; tiny, empty, starter-code and reordered pairs
  are held at review with a stated reason.
- **Class-level evaluation** (2026-10-25): runner and October baseline in
  `docs/BENCHMARK_WORK.md`.
- **Sharing and workspace settings** (PR #9, 2026-10-25): courses, analyses and
  cases are private unless shared; per-workspace settings, encrypted credentials
  and notifications. Rollout notes in `docs/ROLLOUT_SHARING_AND_SETTINGS.md`.
- **Results page → case**: a flagged pair can open a case directly (2026-10-26).
- **First external AI holdout** (2026-11-06, CoDet-M4 Python, source-balanced):
  live blend AUC 0.523 vs 0.591 in-domain; the ML classifier transfers (0.667),
  the heuristic does not (0.458). Offline fusion sweeps gain ≤0.03 within the
  student-FP contract, so the blend was left unchanged. Details in
  `docs/AI_DETECTOR_VS_TURNITIN.md` § External holdout.
- **Similarity explanations are the score's own terms** (PR #25, 2026-11-10):
  each pair's `contributions` are the learned model's coefficient × feature, so
  the results page leads with the engines that raised the score (mostly
  winnowing), not embedding, which the model barely weights. Chunked pairs use
  the strongest chunk's terms.
- **Similarity accuracy measured on trusted labels** (2026-11-11, ConPlag class
  evaluation; `docs/BENCHMARK_WORK.md` § ConPlag): on par with JPlag/Dolos
  (AUC 0.813 vs 0.821/0.838); 2.3% of innocent pairs reach the high band and
  64% of copies reach the review band. Misses are copies rewritten inside a
  personal template, which no engine (or tool) separates from innocent work;
  containment scoring was tried and rejected. **Do not chase false flags from
  the Kaggle labels**: some of its "innocent" pairs are copies (§ Class-level
  evaluation).
- **Honest product copy** (PRs #36–#41, 2026-11-12): the README, upload panel,
  assignment types, Integrity Assessment Report and settings say only what the
  product does. **AI authorship checks are off by default** (#41), because the
  detector ranks near chance out of domain.
- **Organization membership** (PRs #43–#47, 2026-11-13;
  `docs/ORGANIZATION_MEMBERSHIP_DESIGN.md`): existing users join the
  institution's organization (migration `u4v5w6x7y8z9`, with a dry-run script),
  new accounts join it, admins add and remove members, and cases require
  membership plus access to the analysis. `/api/v1` applies per-person job
  access (#42). Admin user listing is deployment-wide by design (#53).
- **Auth hardening** (PR #48): Argon2id passwords, and sessions end on password
  change (7-day cap). UTORid / Entra ID sign-in is planned for **after** the
  pilot (`docs/SSO_PLAN.md`, not started).
- **Pilot runbook** (PR #50): approvals, deploy freeze, configuration, backup,
  deploy and rollback, smoke tests, go/no-go — `docs/PILOT_RUNBOOK.md`.
- **Overnight fixes** (PR #52, 2026-11-23; `docs/OVERNIGHT_REPORT.md`): added
  `#` / `//` comments no longer hide matched code; a UTF-8 BOM no longer
  changes AI or similarity scores or blocks starter-code removal; the dossier
  PDF is the dossier; the cases list shows priority, not an invented "Risk %".
- **Case page lists its linked pairs** (PR #55), showing only analyses the
  viewer can open; three orphaned dashboard pages were removed (PR #54).
- **Integration tests sign in** (PR #57): `test_professor_journey` and
  `test_benchmark_tool_errors` use a signed-in client fixture.
- **Security review fixes** (PRs #58–#59, 2026-11-24): detector calibrate and
  retrain are admin-only; every model file loads through the restricted
  unpickler (`src/backend/utils/safe_pickle.py`); the stale
  `engines/ai_detection/ai_detection.py` fork is gone; MD5/SHA-1 replaced by
  SHA-256 (the learned-fusion feature cache rebuilds once on the next retrain).
- **Tests stay off the shared database** (2026-11-24): `tests/conftest.py`
  switches a remote `DATABASE_URL` to a local test database unless
  `ALLOW_REMOTE_TEST_DB=1`; `pytest.ini` no longer stops at the first failure.
  Setup in the README § Testing & CI.

- **Reproducible baseline + structural containment** (2026-12-08, branch
  `feat/accuracy-baseline`; `docs/BENCHMARK_WORK.md` § Reproducible baseline):
  - The shipped similarity model reproduces exactly from its August code. Retrains lose
    ground because the 4 October winnowing change altered the features.
  - New tooling: fold artifacts for out-of-fold class evaluation, a like-for-like
    `fusion-gate`, and a `scoreboard` command with 95% intervals.
  - New learned input `structural_containment`. A non-negative 8-feature candidate
    lifts ConPlag AUC 0.815 → 0.868 out of fold (+0.053, CI +0.018 to +0.079), with
    fewer innocent pairs at both bands.
  - **Promoted to production on 8 December** by decision. It misses the Kaggle
    ≥0.875 gate by 0.002 (0.873 vs 0.880), a difference the interval doesn't separate
    from zero. Rollback: `git checkout <previous commit> --
    src/backend/engines/similarity/models/learned_fusion_model.json`.
- **Function alignment** (2026-12-11, branch `feat/function-alignment`;
  `docs/BENCHMARK_WORK.md` § 1.4):
  - New learned input `function_alignment`: per-function, order-aware token alignment,
    ignoring names, values and comments.
  - Class-shared lines are masked for it rather than deleted, so shared headers don't
    dissolve functions.
  - A 9-feature non-negative candidate lifts ConPlag AUC 0.868 → 0.921 out of fold (+0.053, CI
    +0.039 to +0.068). Recall at review goes up 14.7 pts with fewer innocent pairs.
  - Kaggle is 0.871 vs 0.873, within noise.
  - **Promoted to production on 14 December** by decision. Rollback: `git checkout 9d7734f8 --
    src/backend/engines/similarity/models/learned_fusion_model.json`.
- **Reachable function alignment** (2026-12-14, branch `feat/reachable-function-alignment`;
  `docs/BENCHMARK_WORK.md` § 1.5):
  - Function alignment now ignores functions the program never calls, so unused template
    libraries no longer dilute a copy.
  - Retrained model: ConPlag AUC 0.921 → 0.931 out of fold (+0.010, CI +0.006 to +0.015).
    Recall at the high band +3.2 pts, no more innocent pairs.
  - The code and the artifact ship together.
  - Open decision: dropping functions that several files share verbatim adds a little more,
    but would hide collusion rings.
- **Generated Python copies pilot** (2026-12-08; `docs/BENCHMARK_WORK.md` § 1.3): a
  PROGpedia-based generator of labelled Python copies. Training on them changes no corpus
  beyond noise (Kaggle AUC +0.001, CI −0.001 to +0.003), because the production model
  already catches every rule-based disguise. Not promoted. A follow-up on 9 December
  with local LLM rewrites found that light rewrites are caught (9/9 at review), while heavy
  rewrites of short programs keep no copy signal (no feature ranks the original first in more
  than 2 of 7). Generated copies cannot improve similarity. Item closed.
- **AI detector abstains on short files** (2026-12-08, branch
  `feat/ai-short-code-abstain`): files under 15 lines (`min_scoring_lines` in
  `ai_ensemble_config.yaml`) are shown as "Too short to assess" and not scored,
  because under 15 lines the score ranked AI below human on CoDet-M4 (AUC 0.436).
  Re-measured live: CoDet-M4 AUC on scored files is 0.588 (49% of AI and 34% of
  human files skipped); Kaggle student FP is unchanged (2.9% / 3.5% / 5.2% at
  0.70 / 0.50 / 0.40) with 21 of 174 files skipped. AI caught at 0.70 drops from
  2.2% to 1.6%. This is an honesty fix, not an accuracy fix; LeetCode-style
  code is still inverted above 15 lines.
- **Binoculars with small code-model pairs: not shipped** (2026-12-09, offline;
  `docs/AI_DETECTOR_VS_TURNITIN.md` § Binoculars with small code-model pairs).
  deepseek-coder-1.3b and Qwen2.5-Coder-1.5B pairs rank AI far better than
  production on CoDet-M4 files of 15+ lines (0.84 vs 0.588, gain CI about +0.19
  to +0.31, on every source) but flag 51–62% of Kaggle students at 0.70.
  Pre-LLM PROGpedia student code looks human to it, so the labelled classroom
  holdout decides whether a high-precision flag is worth building.
- **Assignment-style AI training data: not shipped** (2026-12-10, offline;
  `docs/AI_DETECTOR_VS_TURNITIN.md` § Assignment-style training data). Retraining the
  classifier with locally generated solutions to 16 PROGpedia problems plus their human
  solutions lifts CoDet-M4 AUC on 15+ line files from 0.588 to 0.625 (CI +0.022 to +0.053)
  and holds AIGCodeSet, but flags 6.9% of Kaggle students at 0.40 (limit 6.0%). The
  generator is kept for a larger problem set or the classroom holdout.
- **Pilot reviews become labels** (2026-12-09): `scripts/export_review_holdout.py` read
  only `pair_reviews`, which the results page never writes, so pilot reviews would have
  exported nothing. It now also reads the results-page statuses (Confirmed = copy,
  Dismissed = clean), checked against the vivas. An integration test covers the path from
  upload to export. No schema change was needed.
- **Spot checks** (2026-12-09): each analysis marks 5 random pairs from just below the flag
  threshold (the 0.20 under it) for review, so pilot reviews can show what the threshold misses.
  They are chosen from the job id and its scores (`engines/scoring/spot_checks.py`), so nothing
  is stored. They show on the results page with a badge and a status filter, and the export tags
  each one with its inclusion probability.

- **Accuracy audit follow-ups** (PR #79, merged 2026-12-10;
  `docs/ACCURACY_AUDIT_2026-12-02.md` § 6.1). No score, band or model change:
  - A pair that fails during a parallel comparison is listed (`failed_pairs`, with an
    error ID that matches the server log) instead of disappearing from the results.
  - Uploaded files that aren't compared (nested zips, unsupported types such as `.mjs` and
    `.ipynb`) are named on the job and the results page (`skipped_files`).
  - The benchmark turns embeddings off for its own run only (`embedding_runtime_override`),
    so a live analysis running at the same time keeps its embedding score.
  - Docs: Kaggle is out of sample for the shipped similarity model (trained on IR-Plag and
    ConPlag only).

## Current Active Areas

1. **Student-code holdout (the #1 ceiling-raiser)** — tooling is DONE
   (ingestion round-trips exactly, grouped benchmark runs). Blocker is labelled
   institutional data; the ask is packaged in `docs/STUDENT_DATA_REQUEST_PACK.md`
   (pilot scope: 60–100 ground-truth samples). **This is a user-side data
   acquisition task, not a coding task.**
2. **Threshold/banding review** — deliberately GATED on the real holdout; do not
   move bands on the unlabelled corpus alone. ConPlag shows lowering bands is not
   a cheap recall win (76 of 251 copies score under 0.3).
3. **Disguised similarity copies (optional research)** — catching copies rewritten
   inside a template would need per-function or template-stripped comparison.
   Multi-day, uncertain payoff, since JPlag and Dolos stop at the same place; only
   start it on request.
4. **Pilot go/no-go** (`docs/PILOT_RUNBOOK.md` § 1 and § 7): Information Risk
   Assessment and data-steward sign-off, load test at the largest pilot class,
   restore test. Approvals are user-side. Two decisions from PRs #73/#74 are also
   open: whether ~5 spot checks per analysis is an acceptable instructor workload,
   and whether the IRA covers exporting reviewed student work. Don't run the
   review export on real data, or re-brief instructors, until both are settled.
5. **Coverage feature fix: rejected** (`docs/OVERNIGHT_REPORT.md` § Held back):
   `#` comments still zero the `coverage` feature, but the patch was retrained and
   measured on 2026-11-23 against an unpatched control retrain and lost on both
   corpora (Kaggle 0.872 vs 0.884, ConPlag 0.738 vs 0.741). That test used the old
   7-feature equal-weight recipe, not the 8-feature model promoted on 2026-12-08,
   so it was never measured on the current model. Only the display fix
   (PR #52) stands; don't re-propose the patch. The remaining harm is the legacy
   fusion hard gate vetoing at coverage 0, which could be fixed separately.
6. **Production calibrator file** (follow-up to PR #58): if the pilot host has
   `src/backend/.calibrator.pkl`, it was written before retraining became
   admin-only, so any signed-in user could have made it. Delete it unless its
   origin is known. This is an operations step, not a code change.

7. **Open audit items** (`docs/ACCURACY_AUDIT_2026-12-02.md` § 6.2). Most change scores,
   so each waits for the step named in its recommendation, not a standalone fix:
   - Next AI classifier retrain: the perplexity tail chunk (3 trailing blank lines can drop
     a file out of the high band). Next AI-heuristic change: triple-quoted strings counted
     as docstrings.
   - Next learned-fusion retrain: impute a missing embedding instead of using 0.0 or the
     token score.
   - Product decisions: whether workspace settings may change the embedding runtime;
     deleting the `shared_code` hold, which never fires; the exact-match override firing
     on non-exact pairs; small classes (up to 10 pairs, run sequentially) still failing
     the whole job on one bad pair.
   - Gated on the holdout: the structure floor (0.82 / 0.88) and `risk_level` starting
     Medium at 0.45 instead of 0.40.
   - No decision needed: map highlighted lines back to the original source after
     shared-code removal. (The unused `engines/scoring/feature_extractor.py` copy was
     deleted on 2026-12-10.)
   - Unmeasured: the chunked path for files over 10k lines needs its own evaluation set.
     Unsourced docs figures: the CoDet-M4 script isn't committed, and the 25 Oct Kaggle row
     matches no local report.

## Must-Read Files

- `docs/AI_DETECTOR_VS_TURNITIN.md` — capability matrix, honest gaps, ordering
- `docs/HUMAN_FP_BASELINE.md` — the measured FP numbers and caveats
- `docs/AI_HOLDOUT_COLLECTION.md` — data-acquisition checklist
- `docs/SCHEMA_OVERVIEW.md` — schema reference (avoid full database.py)

## Files to Avoid Reading Unless Explicitly Asked

- `src/backend/models/database.py` — use `SCHEMA_OVERVIEW.md`
- `src/backend/api/server.py` (19k+ lines) — grep, don't read whole
- Large migration files unless schema debugging is the explicit task

## Session Rules for Codex

- Same as before: prefer small focused files, grep server.py, be token-aware.
- High-risk areas (auth, migrations, background jobs) per AGENTS.md.
- Validate changes: `pytest tests/unit/` first; `tsc --noEmit` for frontend.

## Current Mindset

- Measure, then claim. Every accuracy statement in the product should trace to
  a reproducible script or benchmark report.
- The viva-question framing is the product's safety mechanism — keep copy
  discipline ("decision support, never proof") intact in every surface.
