"""Class-level evaluation runner: loading, metrics and reporting."""

from src.backend.benchmark.runners import class_evaluation_runner as runner


def _class():
    return runner.ClassSet(
        name="toy",
        files={"a.py": "x", "b.py": "y", "c.py": "z", "d.py": "w"},
        labels={("a.py", "b.py"): 1, ("a.py", "c.py"): 0},
    )


def test_flag_rate_counts_every_pair_but_recall_only_labelled_ones() -> None:
    scores = {
        ("a.py", "b.py"): 0.96,  # labelled copy
        ("a.py", "c.py"): 0.80,  # labelled innocent look-alike
        ("a.py", "d.py"): 0.10,
        ("b.py", "c.py"): 0.20,
        ("b.py", "d.py"): 0.30,
        ("c.py", "d.py"): 0.40,
    }

    result = runner.evaluate_class(_class(), scores, common_code_lines=2)

    mid = result.at_threshold["0.75"]
    assert mid["flagged"] == 2 and mid["flag_rate"] == round(2 / 6, 4)
    assert mid["recall"] == 1.0 and mid["hard_negative_rate"] == 1.0
    assert result.at_threshold["0.95"]["hard_negative_rate"] == 0.0
    assert result.auc == 1.0
    assert result.common_code_lines == 2


def test_auc_needs_both_labels() -> None:
    assert runner._auc([(1, 0.9)]) is None
    assert runner._auc([(1, 0.5), (0, 0.5)]) == 0.5


def test_loaders_read_the_bundled_datasets(tmp_path) -> None:
    kaggle = tmp_path / "kaggle_student_code"
    kaggle.mkdir()
    for name in ("submission1.py", "submission2.py", "submission3.py"):
        (kaggle / name).write_text("print(1)\n")
    (kaggle / "cheating_dataset.csv").write_text(
        "File_1,File_2,Label\nsubmission2.py,submission1.py,1\nsubmission1.py,missing.py,0\n"
    )
    case = tmp_path / "IR-Plag-Dataset" / "case-01"
    for folder in ("original", "plagiarized/L1/01", "non-plagiarized/01"):
        (case / folder).mkdir(parents=True)
        (case / folder / "A.java").write_text("class A {}\n")

    (kaggle_set,) = list(runner.load_kaggle(tmp_path))
    (ir_set,) = list(runner.load_irplag(tmp_path))

    assert kaggle_set.labels == {("submission1.py", "submission2.py"): 1}
    assert len(kaggle_set.files) == 3
    assert sorted(ir_set.labels.values()) == [0, 1]


def test_the_report_renders_a_row_per_class() -> None:
    result = runner.evaluate_class(
        _class(), {("a.py", "b.py"): 0.9, ("a.py", "c.py"): 0.1}
    )
    from dataclasses import asdict

    text = runner.render_markdown(
        {"run_id": "CLASS_EVAL_x", "runtime_seconds": 1, "classes": [asdict(result)]}
    )

    assert "| toy | 4 | 2 |" in text
    assert f"Recall @{runner.REVIEW_MIN:.2f}" in text
    assert f"Recall @{runner.HIGH_MIN:.2f}" in text


def test_reports_at_the_review_policy_bands_and_earlier_cut_offs() -> None:
    from src.backend.engines.scoring.review_policy import BAND_THRESHOLDS

    default = BAND_THRESHOLDS["default"]
    result = runner.evaluate_class(_class(), {("a.py", "b.py"): 0.9})

    for cut_off in (default["review_min"], default["high_min"], 0.75, 0.95):
        assert f"{cut_off:.2f}" in result.at_threshold


def test_labelled_pair_rows_keep_the_engine_breakdown() -> None:
    scores = {("a.py", "b.py"): 0.9, ("b.py", "c.py"): 0.2}
    details = {
        ("a.py", "b.py"): {
            "features": {"ast": 0.8},
            "contributions": {"ast": 0.4},
            "review_hold": None,
        }
    }

    rows = runner.labelled_pair_rows(_class(), scores, details)

    # ("a.py", "c.py") is labelled but unscored; ("b.py", "c.py") is unlabelled.
    assert rows == [
        {
            "class": "toy",
            "file_a": "a.py",
            "file_b": "b.py",
            "label": 1,
            "score": 0.9,
            "features": {"ast": 0.8},
            "contributions": {"ast": 0.4},
            "review_hold": None,
        }
    ]


def test_conplag_groups_submissions_by_problem(tmp_path) -> None:
    versions = tmp_path / "conplag" / "versions"
    for sub1, sub2 in (("aaa", "bbb"), ("aaa", "ccc"), ("ddd", "eee"), ("fff", "ggg")):
        pair_dir = versions / "version_1" / f"{sub1}_{sub2}"
        pair_dir.mkdir(parents=True)
        (pair_dir / f"{sub1}.java").write_text(f"class {sub1.upper()} {{}}\n")
        if sub2 != "ggg":  # one pair is missing a file and is skipped
            (pair_dir / f"{sub2}.java").write_text(f"class {sub2.upper()} {{}}\n")
    (versions / "labels.csv").write_text(
        "sub1,sub2,problem,verdict\n"
        "aaa,bbb,p1,1\n"
        "aaa,ccc,p1,0\n"
        "ddd,eee,p2,0\n"
        "fff,ggg,p2,1\n"
    )

    p1, p2 = list(runner.load_conplag(tmp_path))

    assert p1.name == "conplag/p1"
    assert sorted(p1.files) == ["aaa.java", "bbb.java", "ccc.java"]
    assert p1.labels == {("aaa.java", "bbb.java"): 1, ("aaa.java", "ccc.java"): 0}
    assert p1.files["aaa.java"] == "class AAA {}\n"
    assert sorted(p2.files) == ["ddd.java", "eee.java"]
    assert p2.labels == {("ddd.java", "eee.java"): 0}


def test_student_holdout_scores_each_assignment_as_a_class(tmp_path) -> None:
    hw1 = tmp_path / "hw1"
    (hw1 / "submissions").mkdir(parents=True)
    for name in ("s1.py", "s2.py", "s3.py", "s4.py"):
        (hw1 / "submissions" / name).write_text(f"# {name}\n")
    (hw1 / "problem.txt").write_text("hw1-data-structures\n")
    (hw1 / "pairs.csv").write_text(
        "file_a,file_b,label,notes\n"
        "s2.py,s1.py,1,viva-confirmed\n"
        "s1.py,s3.py,0,independent\n"
        "s1.py,missing.py,1,typo\n"
        "s3.py,s4.py,maybe,borderline\n"
    )
    (tmp_path / "notes").mkdir()  # an assignment folder without the layout

    (hw1_set,) = list(runner.load_student_holdout(tmp_path))

    assert hw1_set.name == "student/hw1-data-structures"
    assert sorted(hw1_set.files) == ["s1.py", "s2.py", "s3.py", "s4.py"]
    assert hw1_set.labels == {("s1.py", "s2.py"): 1, ("s1.py", "s3.py"): 0}


def test_training_classes_map_to_the_runners_group_keys():
    assert runner.training_group("conplag/12") == "conplag::12"
    assert runner.training_group("IR-Plag/case-03") == "IR-Plag-Dataset::case-03"
    assert runner.training_group("kaggle_student_code") is None


def test_training_classes_are_scored_by_their_fold_model(tmp_path):
    (tmp_path / "folds.json").write_text('{"conplag::12": "fold_conplag__12.json"}')
    candidate = tmp_path / "candidate.json"

    chosen = runner.artifact_for_class("conplag/12", candidate, tmp_path)
    assert chosen == tmp_path / "fold_conplag__12.json"
    # Not a training corpus: the candidate (or shipped, when None) scores it.
    assert (
        runner.artifact_for_class("kaggle_student_code", candidate, tmp_path)
        == candidate
    )
    assert runner.artifact_for_class("kaggle_student_code", None, None) is None


def test_a_training_class_without_a_fold_model_is_an_error(tmp_path):
    """Falling back to the full model would report an in-sample score as out of fold."""
    (tmp_path / "folds.json").write_text('{"conplag::11": "fold_conplag__11.json"}')
    import pytest

    with pytest.raises(KeyError):
        runner.artifact_for_class("conplag/12", None, tmp_path)


def test_a_corpus_the_folds_never_saw_is_scored_by_the_full_model(tmp_path):
    (tmp_path / "folds.json").write_text('{"conplag::11": "fold_conplag__11.json"}')
    candidate = tmp_path / "candidate.json"
    chosen = runner.artifact_for_class(
        "progpedia_copies_python/00000006", candidate, tmp_path
    )
    assert chosen == candidate
    assert runner.training_group("progpedia_copies_python/00000006") == (
        "progpedia_copies_python::00000006"
    )
