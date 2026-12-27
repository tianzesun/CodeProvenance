"""Regression tests for starter-code handling in the upload/detection flow.

Covers two previously broken behaviors:
1. Instructor starter files stored under a reserved ``starter/`` directory must
   not be read back as student submissions.
2. ``BatchDetectionService`` must apply starter-line removal during comparison
   so shared template code does not inflate similarity scores.
"""

from src.backend.application.services.batch_detection_service import (
    BatchDetectionService,
)
from src.backend.api import server
from src.backend.engines.features.feature_extractor import FeatureExtractor


def _no_embedding(self, a, b):
    """Disable the embedding feature so tests never hit HuggingFace/network."""
    return None


def _install_no_embedding(monkeypatch):
    """Monkeypatch the embedding runtime off for hermetic test runs."""
    monkeypatch.setattr(FeatureExtractor, "_run_embedding", _no_embedding)


def test_read_files_from_dir_excludes_reserved_starter_dir(tmp_path):
    """Starter/template files under ``starter/`` are never treated as submissions."""
    root = tmp_path / "job"
    root.mkdir()
    (root / "alice.py").write_text("x = 1\nprint(x)\n", encoding="utf-8")
    (root / "bob.py").write_text("x = 2\nprint(x)\n", encoding="utf-8")
    starter_dir = root / "starter"
    starter_dir.mkdir()
    (starter_dir / "template.py").write_text(
        "# starter\ndef base():\n    pass\n", encoding="utf-8"
    )

    submissions = server._read_files_from_dir(root)

    assert set(submissions) == {"alice.py", "bob.py"}
    assert not any("starter" in name for name in submissions)


#: Two import lines are below ``min_run_lines`` (3) on purpose in the unit tests
#: that check short matches survive; the removal tests need a template the
#: remover will actually treat as starter code.
TEMPLATE = "import numpy as np\nimport pandas as pd\nimport scipy as sp\n\n"


def test_starter_removal_applied_in_compare_all_pairs(monkeypatch):
    """Shared starter lines must be stripped before scoring so they do not
    inflate similarity between otherwise-independent submissions."""
    _install_no_embedding(monkeypatch)
    starter = TEMPLATE
    submissions = {
        "A.py": starter + "def solve_a(x):\n    return x + 1\n",
        "B.py": starter + "def solve_b(x):\n    return x * 2\n",
    }

    without = BatchDetectionService(threshold=0.5).compare_all_pairs(submissions)
    with_removal = BatchDetectionService(
        threshold=0.5, starter_sources=[starter]
    ).compare_all_pairs(submissions)

    assert without[0].features["fingerprint"] > with_removal[0].features["fingerprint"]
    assert without[0].score >= with_removal[0].score


def test_starter_removal_applied_in_compare_pairs(monkeypatch):
    """Explicit benchmark pairs also strip starter lines."""
    _install_no_embedding(monkeypatch)
    starter = TEMPLATE
    submissions = {
        "A.py": starter + "def solve_a(x):\n    return x + 1\n",
        "B.py": starter + "def solve_b(x):\n    return x * 2\n",
    }
    pairs = [{"file_a": "A.py", "file_b": "B.py"}]

    without = BatchDetectionService(threshold=0.5).compare_pairs(submissions, pairs)
    with_removal = BatchDetectionService(
        threshold=0.5, starter_sources=[starter]
    ).compare_pairs(submissions, pairs)

    assert without[0].features["fingerprint"] > with_removal[0].features["fingerprint"]
    assert without[0].score >= with_removal[0].score
    assert "solve_a" in with_removal[0].code_a
    assert "import numpy" not in with_removal[0].code_a


def test_ingest_folder_applies_starter_removal_filtered_source(tmp_path):
    """ingest_folder returns starter-stripped content via filtered_source."""
    starter = (
        "print('template header')\nprint('template banner')\nprint('template setup')\n"
    )
    folder = tmp_path / "subs"
    folder.mkdir()
    (folder / "A.py").write_text(starter + "x = 1\n", encoding="utf-8")

    service = BatchDetectionService(threshold=0.5, starter_sources=[starter])
    submissions = service.ingest_folder(folder)

    assert submissions["A.py"] == "x = 1"
    assert "template" not in submissions["A.py"]


JAVA_STARTER = (
    "import java.util.Scanner;\n"
    "public class Main {\n"
    "    public static void main(String[] args) {\n"
    "        Scanner sc = new Scanner(System.in); // read from standard input\n"
    "        int n = sc.nextInt(); // number of items\n"
    "        int[] values = new int[n]; // the items\n"
    "        for (int i = 0; i < n; i++) values[i] = sc.nextInt(); // fill them\n"
)
JAVA_HANDOUT = "".join(
    line.split(" //")[0] + "\n" for line in JAVA_STARTER.splitlines()
)


def test_java_starter_with_comments_is_removed(monkeypatch):
    """A Java handout with ``//`` comments is removed from copies that drop them."""
    _install_no_embedding(monkeypatch)
    submissions = {
        "alice.java": JAVA_HANDOUT
        + "        long total = 0;\n        for (int v : values) total += v;\n"
        + "        System.out.println(total);\n    }\n}\n",
        "bob.java": JAVA_HANDOUT
        + "        int best = values[0];\n        for (int v : values) best = Math.max(best, v);\n"
        + "        System.out.println(best);\n    }\n}\n",
    }

    for infer in (False, True):
        result = BatchDetectionService(
            threshold=0.5, starter_sources=[JAVA_STARTER], infer_common_code=infer
        ).compare_all_pairs(submissions)[0]

        # The pair keeps the uploaded files; the handout's lines are not matched.
        handout_lines = len(JAVA_HANDOUT.splitlines())
        for block in result.matching_blocks:
            for key in ("lines_a", "lines_b"):
                assert int(block[key].split("-")[0]) > handout_lines, (infer, block)


def test_class_language_follows_the_most_common_extension():
    """C-family classes read ``//`` comments; anything else stays Python."""
    from src.backend.application.services.batch_detection_service import _class_language

    assert _class_language(["a.java", "b.java", "notes.py"]) == "java"
    assert _class_language(["a.CPP", "b.cc"]) == "cpp"
    assert _class_language(["a.py", "b.py"]) == "python"
    assert _class_language(["a.rb", "b.rb"]) == "python"
    assert _class_language([]) == "python"
