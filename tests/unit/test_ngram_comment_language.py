"""The n-gram feature drops a Java file's comments even when one reads like Python."""

from __future__ import annotations

from src.backend.engines.features.feature_extractor import FeatureExtractor

_BODY = """public class Main {
    public static int total(int[] values) {
        int sum = 0;
        for (int v : values) {
            sum += v; // add this value to the running total
        }
        return sum;
    }
}
"""

# A block comment written as pseudocode: its last line looks like a Python ``for``.
_PSEUDOCODE_HEADER = """/*
 Assignment 2, part B
 for each value in the array:
*/
"""

_PLAIN_HEADER = """/* Assignment 2, part B. Adds up the values. */
"""


def test_a_pseudocode_comment_does_not_keep_java_comments_in_the_ngrams() -> None:
    """The same code under two header comments is an exact copy for the n-gram feature."""
    extractor = FeatureExtractor()
    score = extractor._run_ngram(
        _PSEUDOCODE_HEADER + _BODY, _PLAIN_HEADER + _BODY, "alice.java", "bob.java"
    )
    assert score == 1.0


def test_python_files_keep_the_guessed_comment_style() -> None:
    """Python is not named to the scanner, so its scores are unchanged."""
    from src.backend.engines.features.feature_extractor import _ngram_input

    assert _ngram_input("x = 7 // 2\n", "a.py") == {"raw": "x = 7 // 2\n"}
    assert _ngram_input("x = 1;\n", None) == {"raw": "x = 1;\n"}
    assert _ngram_input("int x;\n", "a.cpp") == {"raw": "int x;\n", "language": "cpp"}
