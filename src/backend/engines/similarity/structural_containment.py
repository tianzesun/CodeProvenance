"""Structural containment: how much of one file's syntax structure appears in the other.

Each file becomes the pre-order sequence of its tree-sitter *named* node types, with a
closing marker after each node and comments dropped. Identifiers, literals, operators and
layout therefore carry no weight, which is what lets the score survive the renaming and
token-level rewriting that defeat the lexical engines. Winnowed k-gram fingerprints of
that sequence are compared, and the score is the share of the smaller file's fingerprints
found in the larger one, so a copied core wrapped in a personal template still scores high.

This is the Dolos-style token stream (structure-only tokens, winnowing) scored as
containment rather than overlap. Measured on ConPlag before it was wired in, the raw
signal reached AUC 0.907 against 0.815 for the shipped score; it is a learned-fusion
input and only changes a score once an artifact trained with it ships.
"""

from __future__ import annotations

import hashlib
import threading
from collections.abc import Sequence
from functools import lru_cache
from pathlib import PurePath
from typing import Any

#: k-gram length over structure tokens and winnowing window. Not tuned: chosen before the
#: ConPlag probe, where Dolos's own defaults (23 / 17) scored within 0.01 AUC of them.
KGRAM = 12
WINDOW = 8

#: Upper bound on structure tokens per file. Files above it (far beyond any class
#: submission) are compared on their leading part, which keeps the cost linear and bounded.
MAX_TOKENS = 200_000

#: Mersenne prime modulus and base for the k-gram rolling hash.
_MODULUS = (1 << 61) - 1
_BASE = 1_000_003

_CLOSE = ")"
_COMMENT_TYPES = frozenset({"comment", "line_comment", "block_comment", "doc_comment"})

#: File extension to the tree-sitter language names used by ``engines.ai.ast_features``.
_EXTENSION_LANGUAGE: dict[str, str] = {
    ".py": "python",
    ".java": "java",
    ".c": "c",
    ".h": "c",
    ".cc": "cpp",
    ".cpp": "cpp",
    ".cxx": "cpp",
    ".hh": "cpp",
    ".hpp": "cpp",
    ".cs": "csharp",
    ".js": "javascript",
    ".jsx": "javascript",
    ".mjs": "javascript",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".go": "go",
    ".rs": "rust",
}

_PARSERS = threading.local()


def language_for_filename(filename: str | None) -> str | None:
    """Return the tree-sitter language for a file name, or None when unknown."""
    if not filename:
        return None
    return _EXTENSION_LANGUAGE.get(PurePath(filename).suffix.lower())


def _parser_for(language: str) -> Any | None:
    """Return this thread's parser for ``language`` (tree-sitter parsers are not thread-safe)."""
    cache = getattr(_PARSERS, "by_language", None)
    if cache is None:
        cache = _PARSERS.by_language = {}
    if language in cache:
        return cache[language]

    from src.backend.engines.ai.ast_features import _load_language_object

    parser = None
    lang = _load_language_object(language)
    if lang is not None:
        from tree_sitter import Parser

        try:
            parser = Parser(lang)
        except TypeError:  # pragma: no cover - tree-sitter < 0.22
            parser = Parser()
            parser.set_language(lang)
    cache[language] = parser
    return parser


def structure_tokens(code: str, language: str | None) -> list[str] | None:
    """Pre-order named-node types with closing markers, or None when no parser is available."""
    if not language:
        return None
    parser = _parser_for(language)
    if parser is None:
        return None
    tree = parser.parse(code.encode("utf-8", errors="replace"))
    tokens: list[str] = []
    stack: list[tuple[Any, bool]] = [(tree.root_node, False)]
    while stack and len(tokens) < MAX_TOKENS:
        node, closing = stack.pop()
        if closing:
            tokens.append(_CLOSE)
            continue
        if node.is_named and node.type not in _COMMENT_TYPES:
            tokens.append(node.type)
            stack.append((node, True))
        elif node.type in _COMMENT_TYPES:
            continue
        stack.extend((child, False) for child in reversed(node.children))
    return tokens


@lru_cache(maxsize=4096)
def _token_id(token: str) -> int:
    """Stable integer for a token. Python's ``hash`` is salted per process, so it is not used."""
    return (
        int.from_bytes(hashlib.sha256(token.encode("utf-8")).digest()[:8], "big")
        % _MODULUS
    )


def fingerprints(
    tokens: Sequence[str], k: int = KGRAM, window: int = WINDOW
) -> set[int]:
    """Winnowed k-gram hashes of a token sequence (deterministic across processes)."""
    if not tokens:
        return set()
    ids = [_token_id(token) for token in tokens]
    if len(ids) < k:
        value = 0
        for item in ids:
            value = (value * _BASE + item) % _MODULUS
        return {value}

    top = pow(_BASE, k - 1, _MODULUS)
    hashes: list[int] = []
    value = 0
    for item in ids[:k]:
        value = (value * _BASE + item) % _MODULUS
    hashes.append(value)
    for index in range(k, len(ids)):
        value = ((value - ids[index - k] * top) * _BASE + ids[index]) % _MODULUS
        hashes.append(value)

    if len(hashes) <= window:
        return {min(hashes)}
    return {
        min(hashes[start : start + window]) for start in range(len(hashes) - window + 1)
    }


def containment(prints_a: set[int], prints_b: set[int]) -> float:
    """Share of the smaller fingerprint set found in the other; 0.0 when either is empty."""
    if not prints_a or not prints_b:
        return 0.0
    shared = len(prints_a & prints_b)
    return max(shared / len(prints_a), shared / len(prints_b))


def structural_containment(
    code_a: str, code_b: str, language: str | None
) -> float | None:
    """Structural containment of two files in one language, or None without a parser."""
    tokens_a = structure_tokens(code_a, language)
    if tokens_a is None:
        return None
    tokens_b = structure_tokens(code_b, language)
    if tokens_b is None:
        return None
    return containment(fingerprints(tokens_a), fingerprints(tokens_b))
