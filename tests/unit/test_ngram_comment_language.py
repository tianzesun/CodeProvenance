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


_REWORDED_BODY = _BODY.replace(
    "// add this value to the running total", "// accumulate the next element"
)


def test_a_pseudocode_comment_does_not_keep_java_comments_in_fingerprint_or_winnowing() -> (
    None
):
    """The token fingerprint and winnowing features read Java comments as code too.

    An exact copy with a different header and reworded ``//`` comments lost about
    half its fingerprint and winnowing overlap.
    """
    extractor = FeatureExtractor()
    a = _PSEUDOCODE_HEADER + _BODY
    b = _PLAIN_HEADER + _REWORDED_BODY
    assert extractor._run_fingerprint(a, b, "alice.java", "bob.java") == 1.0
    assert extractor._run_winnowing(a, b, "alice.java", "bob.java") == 1.0
    features = extractor.extract(a, b, "alice.java", "bob.java")
    assert features.fingerprint == 1.0
    assert features.winnowing == 1.0


def test_the_token_cache_keeps_a_named_language_apart_from_a_guess() -> None:
    """The same text tokenised first unnamed must not answer for it named as Java."""
    from src.backend.engines.similarity.token_similarity import TokenSimilarity

    engine = TokenSimilarity()
    text = _PSEUDOCODE_HEADER + _BODY
    guessed = engine._extract_tokens({"raw": text})
    named = engine._extract_tokens({"raw": text, "language": "java"})
    assert "running" in guessed  # the guess keeps the // comment as code
    assert "running" not in named


_KOTLIN_BODY = """fun total(values: IntArray): Int {
    var sum = 0
    for (v in values) {
        sum += v // add this value to the running total
    }
    return sum
}
"""


def test_kotlin_swift_scala_and_php_files_are_read_as_slash_comment_files() -> None:
    """Uploadable ``//``-comment languages without a parser are named to the scanner.

    Only parser-backed extensions were named, so a Kotlin copy whose header comment
    read like Python kept its comments as code and lost n-gram, fingerprint and
    winnowing overlap with the original.
    """
    from src.backend.engines.features.feature_extractor import _ngram_input

    for name, language in (
        ("a.kt", "kotlin"),
        ("a.swift", "swift"),
        ("a.scala", "scala"),
        ("a.php", "php"),
    ):
        assert _ngram_input("x\n", name) == {"raw": "x\n", "language": language}

    extractor = FeatureExtractor()
    a = _PSEUDOCODE_HEADER + _KOTLIN_BODY
    b = _PLAIN_HEADER + _KOTLIN_BODY.replace(
        "// add this value to the running total", "// accumulate the next element"
    )
    assert extractor._run_ngram(a, b, "alice.kt", "bob.kt") == 1.0
    assert extractor._run_fingerprint(a, b, "alice.kt", "bob.kt") == 1.0
    assert extractor._run_winnowing(a, b, "alice.kt", "bob.kt") == 1.0


_DART_BODY = """int total(List<int> values) {
  var sum = 0;
  for (var v in values) {
    sum += v; // add this value to the running total
  }
  return sum;
}
"""


def test_dart_files_are_read_as_slash_comment_files() -> None:
    """Dart is uploadable and a ``//``-comment language, but had no parser to name it.

    A Dart copy whose header comment read like Python kept its comments as code and
    lost about half its fingerprint and winnowing overlap with the original.
    """
    from src.backend.engines.features.feature_extractor import _ngram_input

    assert _ngram_input("x\n", "a.dart") == {"raw": "x\n", "language": "dart"}

    extractor = FeatureExtractor()
    a = _PSEUDOCODE_HEADER + _DART_BODY
    b = _PLAIN_HEADER + _DART_BODY.replace(
        "// add this value to the running total", "// accumulate the next element"
    )
    assert extractor._run_ngram(a, b, "alice.dart", "bob.dart") == 1.0
    assert extractor._run_fingerprint(a, b, "alice.dart", "bob.dart") == 1.0
    assert extractor._run_winnowing(a, b, "alice.dart", "bob.dart") == 1.0
