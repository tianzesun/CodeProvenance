"""Structural containment: syntax-structure overlap that survives renaming and templates."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from src.backend.engines.similarity import structural_containment as sc

ORIGINAL = """\
import java.util.*;

public class Main {
    static long solve(int[] values, int target) {
        Map<Integer, Integer> seen = new HashMap<>();
        long pairs = 0;
        for (int value : values) {
            pairs += seen.getOrDefault(target - value, 0);
            seen.merge(value, 1, Integer::sum);
        }
        return pairs;
    }

    public static void main(String[] args) {
        Scanner in = new Scanner(System.in);
        int n = in.nextInt();
        int target = in.nextInt();
        int[] values = new int[n];
        for (int i = 0; i < n; i++) {
            values[i] = in.nextInt();
        }
        System.out.println(solve(values, target));
    }
}
"""

# Same program: every identifier renamed, a comment added, literals and layout changed.
RENAMED = """\
import java.util.*;

public class Solution {
    // count matching pairs
    static long count(int[] arr, int goal) {
        Map<Integer, Integer> freq = new HashMap<>();
        long answer = 0;
        for (int x : arr) { answer += freq.getOrDefault(goal - x, 0); freq.merge(x, 1, Integer::sum); }
        return answer;
    }

    public static void main(String[] argv) {
        Scanner sc = new Scanner(System.in);
        int len = sc.nextInt();
        int goal = sc.nextInt();
        int[] arr = new int[len];
        for (int k = 0; k < len; k++) {
            arr[k] = sc.nextInt();
        }
        System.out.println(count(arr, goal));
    }
}
"""

TEMPLATE_HELPERS = """\
    static int gcd(int a, int b) { return b == 0 ? a : gcd(b, a % b); }
    static int lcm(int a, int b) { return a / gcd(a, b) * b; }
    static boolean isPrime(int n) {
        if (n < 2) return false;
        for (int d = 2; (long) d * d <= n; d++) if (n % d == 0) return false;
        return true;
    }
    static void sortDescending(Integer[] items) { Arrays.sort(items, Collections.reverseOrder()); }
"""

# The copied program wrapped in a personal contest template.
TEMPLATED = RENAMED.replace(
    "public class Solution {\n", "public class Solution {\n" + TEMPLATE_HELPERS
)

UNRELATED = """\
public class Main {
    public static void main(String[] args) {
        StringBuilder out = new StringBuilder();
        String text = "hello world";
        for (char c : text.toCharArray()) {
            if (Character.isLetter(c)) {
                out.append(Character.toUpperCase(c));
            } else {
                out.append('_');
            }
        }
        System.out.println(out.reverse());
    }
}
"""


def _score(a: str, b: str) -> float:
    value = sc.structural_containment(a, b, "java")
    assert value is not None
    return value


def test_identical_files_contain_each_other() -> None:
    assert _score(ORIGINAL, ORIGINAL) == 1.0


def test_renaming_comments_and_layout_do_not_lower_the_score() -> None:
    assert _score(ORIGINAL, RENAMED) == 1.0


def test_a_copy_wrapped_in_a_template_still_scores_high() -> None:
    wrapped = _score(ORIGINAL, TEMPLATED)
    assert wrapped >= 0.9
    assert wrapped > _score(ORIGINAL, UNRELATED) + 0.5


def test_unrelated_programs_score_low() -> None:
    assert _score(ORIGINAL, UNRELATED) < 0.3


def test_the_score_does_not_depend_on_argument_order() -> None:
    assert _score(ORIGINAL, TEMPLATED) == _score(TEMPLATED, ORIGINAL)


def test_comments_are_not_structure() -> None:
    commented = ORIGINAL.replace(
        "long pairs = 0;", "long pairs = 0; /* running total */"
    )
    assert sc.structure_tokens(ORIGINAL, "java") == sc.structure_tokens(
        commented, "java"
    )


def test_python_is_parsed_too() -> None:
    a = "def f(xs):\n    total = 0\n    for x in xs:\n        total += x\n    return total\n"
    b = "def g(items):\n    s = 0\n    for it in items:\n        s += it\n    return s\n"
    assert sc.structural_containment(a, b, "python") == 1.0


def test_no_parser_means_no_score() -> None:
    assert sc.structural_containment("x", "y", None) is None
    assert sc.structural_containment("x", "y", "cobol") is None


@pytest.mark.parametrize(
    ("name", "language"),
    [
        ("a.py", "python"),
        ("Main.JAVA", "java"),
        ("x.cc", "cpp"),
        ("lib.h", "c"),
        ("a.kt", None),
    ],
)
def test_language_comes_from_the_extension(name: str, language: str | None) -> None:
    assert sc.language_for_filename(name) == language


def test_empty_input_scores_zero() -> None:
    assert sc.containment(set(), {1, 2}) == 0.0
    assert sc.fingerprints([]) == set()


def test_fingerprints_are_the_same_in_every_process() -> None:
    """Python's ``hash`` is salted per process; the score must not move between runs."""
    repo = Path(__file__).resolve().parents[2]
    script = (
        "from src.backend.engines.similarity import structural_containment as sc;"
        "print(sorted(sc.fingerprints(['a', 'b', 'c'] * 10, k=4, window=3)))"
    )
    outputs = set()
    for seed in ("1", "2"):
        env = {**os.environ, "PYTHONHASHSEED": seed, "PYTHONPATH": str(repo)}
        completed = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            text=True,
            env=env,
            cwd=repo,
            check=True,
            timeout=60,
        )
        outputs.add(completed.stdout.strip())
    assert len(outputs) == 1
