"""Function alignment: a copied function scores high even inside someone else's program."""

from __future__ import annotations

import pytest

from src.backend.engines.similarity import function_alignment as fa

# The copied algorithm: two passes taking a running minimum (ConPlag's "air conditioners").
SOLVE = """\
    static void solve(int n, int k, int[] pos, int[] temp) {
        long[] left = new long[n + 1];
        long[] right = new long[n + 1];
        int[] ac = new int[n + 1];
        Arrays.fill(ac, Integer.MAX_VALUE);
        for (int i = 1; i <= k; i++) {
            ac[pos[i]] = temp[i];
        }
        long best = Integer.MAX_VALUE;
        for (int i = 1; i <= n; i++) {
            best = Math.min(best + 1, ac[i]);
            left[i] = best;
        }
        best = Integer.MAX_VALUE;
        for (int i = n; i > 0; i--) {
            best = Math.min(best + 1, ac[i]);
            right[i] = best;
        }
        for (int i = 1; i <= n; i++) {
            System.out.print(Math.min(left[i], right[i]) + " ");
        }
    }
"""

ORIGINAL = (
    "import java.util.*;\n\npublic class Main {\n"
    + SOLVE
    + """\
    public static void main(String[] args) {
        Scanner in = new Scanner(System.in);
        int n = in.nextInt();
        int k = in.nextInt();
        int[] pos = new int[k + 1];
        int[] temp = new int[k + 1];
        for (int i = 1; i <= k; i++) pos[i] = in.nextInt();
        for (int i = 1; i <= k; i++) temp[i] = in.nextInt();
        solve(n, k, pos, temp);
    }
}
"""
)

# Same function, renamed and commented, inside a different contest template.
TEMPLATED = """\
import java.io.*;
import java.util.*;

public class Solution {
    static class FastReader {
        BufferedReader br = new BufferedReader(new InputStreamReader(System.in));
        StringTokenizer st;
        String next() {
            while (st == null || !st.hasMoreElements()) {
                try { st = new StringTokenizer(br.readLine()); }
                catch (IOException e) { e.printStackTrace(); }
            }
            return st.nextToken();
        }
        int nextInt() { return Integer.parseInt(next()); }
        long nextLong() { return Long.parseLong(next()); }
    }

    static int gcd(int a, int b) { return b == 0 ? a : gcd(b, a % b); }

    static boolean isPrime(long v) {
        if (v < 2) return false;
        for (long d = 2; d * d <= v; d++) if (v % d == 0) return false;
        return true;
    }

    // two sweeps
    static void go(int len, int cnt, int[] where, int[] heat) {
        long[] pre = new long[len + 1];
        long[] suf = new long[len + 1];
        int[] cell = new int[len + 1];
        Arrays.fill(cell, Integer.MAX_VALUE);
        for (int j = 1; j <= cnt; j++) {
            cell[where[j]] = heat[j];
        }
        long cur = Integer.MAX_VALUE;
        for (int j = 1; j <= len; j++) {
            cur = Math.min(cur + 1, cell[j]);
            pre[j] = cur;
        }
        cur = Integer.MAX_VALUE;
        for (int j = len; j > 0; j--) {
            cur = Math.min(cur + 1, cell[j]);
            suf[j] = cur;
        }
        for (int j = 1; j <= len; j++) {
            System.out.print(Math.min(pre[j], suf[j]) + " ");
        }
    }

    public static void main(String[] args) {
        FastReader fr = new FastReader();
        int t = fr.nextInt();
        while (t-- > 0) {
            int len = fr.nextInt(), cnt = fr.nextInt();
            int[] where = new int[cnt + 1], heat = new int[cnt + 1];
            for (int j = 1; j <= cnt; j++) where[j] = fr.nextInt();
            for (int j = 1; j <= cnt; j++) heat[j] = fr.nextInt();
            go(len, cnt, where, heat);
            System.out.println();
        }
    }
}
"""

# An independent solution to the same problem: one breadth-first search from every unit.
INDEPENDENT = """\
import java.util.*;

public class Main {
    public static void main(String[] args) {
        Scanner sc = new Scanner(System.in);
        int n = sc.nextInt(), k = sc.nextInt();
        int[] a = new int[k];
        int[] t = new int[k];
        for (int i = 0; i < k; i++) a[i] = sc.nextInt() - 1;
        for (int i = 0; i < k; i++) t[i] = sc.nextInt();
        long[] dist = new long[n];
        Arrays.fill(dist, Long.MAX_VALUE);
        PriorityQueue<long[]> pq = new PriorityQueue<>((x, y) -> Long.compare(x[0], y[0]));
        for (int i = 0; i < k; i++) {
            dist[a[i]] = Math.min(dist[a[i]], t[i]);
            pq.add(new long[] {t[i], a[i]});
        }
        while (!pq.isEmpty()) {
            long[] top = pq.poll();
            int v = (int) top[1];
            if (top[0] > dist[v]) continue;
            for (int u : new int[] {v - 1, v + 1}) {
                if (u >= 0 && u < n && dist[u] > top[0] + 1) {
                    dist[u] = top[0] + 1;
                    pq.add(new long[] {dist[u], u});
                }
            }
        }
        StringBuilder out = new StringBuilder();
        for (long d : dist) out.append(d).append(' ');
        System.out.println(out);
    }
}
"""


def _score(a: str, b: str, language: str = "java") -> float:
    value = fa.function_alignment(a, b, language)
    assert value is not None
    return value


def test_identical_files_align_fully() -> None:
    assert _score(ORIGINAL, ORIGINAL) == 1.0


def test_a_copied_function_in_a_different_template_scores_high() -> None:
    copied = _score(ORIGINAL, TEMPLATED)
    assert copied >= 0.8
    assert copied > _score(ORIGINAL, INDEPENDENT) + 0.3


def test_the_score_does_not_depend_on_argument_order() -> None:
    assert _score(ORIGINAL, TEMPLATED) == _score(TEMPLATED, ORIGINAL)


def test_names_values_and_comments_are_ignored() -> None:
    renamed = (
        ORIGINAL.replace("left", "lo")
        .replace("right", "hi")
        .replace("best", "running")
        .replace("solve(", "work(")
        .replace('" "', '","')
        .replace("long best", "// sweep\n        long best")
    )
    assert _score(ORIGINAL, renamed) == 1.0


def test_small_integers_are_kept() -> None:
    """Loop bounds and offsets are part of an algorithm's shape."""
    shifted = ORIGINAL.replace("best + 1", "best + 2")
    assert _score(ORIGINAL, shifted) < 1.0


def test_tiny_functions_are_not_compared_on_their_own() -> None:
    getters = (
        "class A {\n"
        + "".join(f"    int get{i}() {{ return v{i}; }}\n" for i in range(5))
        + "}\n"
    )
    units = fa.comparable_units(getters, "java")
    assert units is not None
    # No function reaches MIN_FUNCTION_TOKENS, so the file is one unit.
    assert len(units) == 1


def test_a_script_without_functions_is_one_unit() -> None:
    a = "total = 0\nfor x in range(10):\n    if x % 2 == 0:\n        total += x * x\nprint(total)\n"
    b = "s = 0\nfor v in range(10):\n    if v % 2 == 0:\n        s += v * v\nprint(s)\n"
    assert _score(a, b, "python") == 1.0


def test_python_functions_are_split() -> None:
    code = (
        "def read():\n    data = input().split()\n    return [int(x) for x in data if x]\n\n"
        "def solve(xs):\n    best = 0\n    for i in range(len(xs)):\n"
        "        for j in range(i + 1, len(xs)):\n            best = max(best, xs[i] * xs[j])\n"
        "    return best\n"
    )
    units = fa.comparable_units(code, "python")
    assert units is not None and len(units) == 2


def test_no_parser_means_no_score() -> None:
    assert fa.function_alignment("x", "y", None) is None
    assert fa.function_alignment("x", "y", "cobol") is None


def test_empty_input_scores_zero() -> None:
    assert fa.align_units([], [("a",)]) == 0.0
    assert _score("", ORIGINAL) == 0.0


def test_pruning_returns_the_exhaustive_best() -> None:
    """The quick upper bounds may skip candidates but never change the result."""
    from difflib import SequenceMatcher

    unit = (
        "for",
        "(",
        "int",
        "ID",
        "=",
        "0",
        ";",
        "ID",
        "<",
        "ID",
        ";",
        "ID",
        "++",
        ")",
    )
    others = [
        unit[:5],
        unit[::-1],
        unit[:-2] + ("ID", ")"),
        ("while", "(", "ID", ")") * 3,
    ]
    exhaustive = max(
        SequenceMatcher(None, o, unit, autojunk=False).ratio() for o in others
    )
    assert fa._best_ratio(unit, others) == exhaustive


def test_long_functions_are_bounded() -> None:
    body = "        x = x + 1;\n" * (fa.MAX_FUNCTION_TOKENS // 2)
    code = "class A {\n    void f() {\n        int x = 0;\n" + body + "    }\n}\n"
    units = fa.comparable_units(code, "java")
    assert units is not None
    assert all(len(u) <= fa.MAX_FUNCTION_TOKENS for u in units)


def _deleted(code: str, lines: frozenset[int]) -> str:
    return "\n".join(
        line for number, line in enumerate(code.splitlines(), 1) if number not in lines
    )


def test_masking_a_shared_header_keeps_the_function() -> None:
    """Deleting ``static void solve(...) {`` dissolves the function; masking it does not."""
    header = next(
        number
        for number, line in enumerate(ORIGINAL.splitlines(), 1)
        if "static void solve" in line
    )
    removed = frozenset({header})
    masked = fa.comparable_units(ORIGINAL, "java", removed)
    whole = fa.comparable_units(ORIGINAL, "java")
    assert masked is not None and whole is not None
    assert len(masked) == len(whole)
    assert fa.comparable_units(_deleted(ORIGINAL, removed), "java") != masked


def test_masked_lines_contribute_no_tokens() -> None:
    lines = ORIGINAL.splitlines()
    loop = frozenset(
        number for number, line in enumerate(lines, 1) if "Math.min(best + 1" in line
    )
    masked = fa.comparable_units(ORIGINAL, "java", loop)
    whole = fa.comparable_units(ORIGINAL, "java")
    assert masked is not None and whole is not None
    assert sum(map(len, masked)) < sum(map(len, whole))


def test_starter_functions_masked_on_both_sides_do_not_count() -> None:
    """A function given to the whole class is masked, so it cannot make a pair look copied."""
    starter = (
        "def read_grid():\n"
        "    rows, cols = map(int, input().split())\n"
        "    return [list(map(int, input().split())) for _ in range(rows)]\n"
    )
    a = (
        starter
        + "\ndef solve(g):\n    return sum(sum(r) for r in g if r and r[0] > 0)\n"
    )
    b = (
        starter
        + "\ndef solve(g):\n    best = 0\n    for r in g:\n"
        + "        for v in r:\n            best = max(best, v * v - 1)\n    return best\n"
    )
    shared = frozenset({1, 2, 3})
    with_starter = fa.function_alignment(a, b, "python")
    masked = fa.function_alignment(a, b, "python", shared, shared)
    assert with_starter is not None and masked is not None
    assert masked < with_starter


# An unused library pasted around the copy: nothing calls these methods.
UNUSED_LIBRARY = """\
    static long power(long base, long exp, long mod) {
        long result = 1;
        base %= mod;
        while (exp > 0) {
            if ((exp & 1) == 1) result = result * base % mod;
            base = base * base % mod;
            exp >>= 1;
        }
        return result;
    }

    static void sieve(boolean[] composite, int n) {
        for (int i = 2; i <= n; i++) {
            if (composite[i]) continue;
            for (int j = 2 * i; j <= n; j += i) composite[j] = true;
        }
    }

    static int find(int[] parent, int x) {
        while (parent[x] != x) {
            parent[x] = parent[parent[x]];
            x = parent[x];
        }
        return x;
    }
"""


def _with_unused_library(code: str) -> str:
    head, _, tail = code.rpartition("    public static void main")
    return head + UNUSED_LIBRARY + "\n    public static void main" + tail


def test_functions_nothing_calls_do_not_dilute_a_copy() -> None:
    """Comparing every function, the padding cut this pair from 0.95 to 0.82."""
    padded = _with_unused_library(ORIGINAL)
    assert _score(padded, TEMPLATED) == _score(ORIGINAL, TEMPLATED)


def test_unreachable_functions_are_left_out() -> None:
    padded = _with_unused_library(ORIGINAL)
    assert fa.function_tokens(padded, "java") == fa.function_tokens(ORIGINAL, "java")


def test_public_methods_count_although_main_never_calls_them() -> None:
    """An autograder calls public methods directly; a demo ``main`` must not hide them."""
    code = (
        "public class Grades {\n"
        "    public int best(int[] marks) {\n"
        "        int top = 0;\n"
        "        for (int m : marks) if (m > top) top = m;\n"
        "        return top;\n"
        "    }\n"
        "    @Override\n"
        '    public String toString() { return "Grades" + 1; }\n'
        "    static int unused(int x) { return x * x + 1; }\n"
        "    public static void main(String[] args) { System.out.println(1); }\n"
        "}\n"
    )
    units = fa.function_tokens(code, "java")
    assert units is not None
    assert len(units) == 3  # best, toString, main; not unused


def test_a_file_without_an_entry_point_keeps_every_function() -> None:
    code = "public class Lib {\n" + UNUSED_LIBRARY + "}\n"
    units = fa.function_tokens(code, "java")
    assert units is not None and len(units) == 3


def test_calls_on_masked_lines_still_reach_their_functions() -> None:
    """Masking a shared ``main`` must not make the student's functions unreachable."""
    call = frozenset(
        number
        for number, line in enumerate(ORIGINAL.splitlines(), 1)
        if "solve(n, k, pos, temp);" in line
    )
    assert fa.function_tokens(ORIGINAL, "java", call) is not None
    masked = fa.comparable_units(ORIGINAL, "java", call)
    assert masked is not None
    assert any(len(u) > 100 for u in masked)  # solve is still compared


def test_functions_callable_from_other_files_are_kept() -> None:
    """C functions without ``static`` and public Python functions may be called by a harness."""
    c_code = (
        "int add(int a, int b) { return a + b; }\n"
        "static int hidden(int a) { return a * 2; }\n"
        "int main(void) { return 0; }\n"
    )
    assert len(fa.function_tokens(c_code, "c") or []) == 2
    py_code = (
        "def area(w, h):\n    return w * h\n\n"
        "def _helper(x):\n    return x + 1\n\n"
        "if __name__ == '__main__':\n    print(area(2, 3))\n"
    )
    assert len(fa.function_tokens(py_code, "python") or []) == 1


def test_small_pairs_are_blended_toward_the_fallback() -> None:
    """Two short scripts that align fully lean on the fallback in proportion to their size."""
    a = "total = 0\nfor x in range(10):\n    if x % 2 == 0:\n        total += x * x\nprint(total)\n"
    b = "s = 0\nfor v in range(10):\n    if v % 2 == 0:\n        s += v * v\nprint(s)\n"
    units = fa.comparable_units(a, "python")
    assert units is not None
    size = sum(len(u) for u in units)
    assert size < fa.SIZE_BLEND_TOKENS
    blended = fa.function_alignment(a, b, "python", fallback=0.2)
    weight = size / fa.SIZE_BLEND_TOKENS
    assert blended == pytest.approx(weight * 1.0 + (1 - weight) * 0.2)


def test_large_pairs_and_calls_without_a_fallback_are_not_blended() -> None:
    assert fa.function_alignment(ORIGINAL, ORIGINAL, "java", fallback=0.0) == 1.0
    a = "total = 0\nfor x in range(10):\n    total += x\nprint(total)\n"
    assert fa.function_alignment(a, a, "python") == 1.0


def test_blend_weight_reaches_the_score_at_the_threshold() -> None:
    assert fa.blend_small(0.9, fa.SIZE_BLEND_TOKENS, 0.1) == 0.9
    assert fa.blend_small(0.9, 0, 0.1) == pytest.approx(0.1)
    assert fa.blend_small(0.9, fa.SIZE_BLEND_TOKENS // 2, None) == 0.9
