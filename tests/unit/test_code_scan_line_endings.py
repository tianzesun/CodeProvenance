"""Windows line endings must not change how a file's comments are read."""

from src.backend.engines.similarity.code_scan import comment_style, tokenize

# JavaScript without semicolons: its only C-style hint is a line ending in ``{``.
JS = """function total(items) {
  let sum = 0
  for (const item of items) {
    sum += item.price // running total
  }
  return sum
}
"""

# Python whose only hints are block headers ending in ``:``.
PY = """for i in range(10):
    if i % 2:
        print(i // 2)
"""


def test_crlf_copy_gets_the_same_comment_style() -> None:
    for source in (JS, PY):
        crlf = source.replace("\n", "\r\n")
        assert comment_style(crlf) == comment_style(source)


def test_crlf_copy_tokenizes_like_the_original() -> None:
    assert comment_style(JS) == "slash"
    assert tokenize(JS.replace("\n", "\r\n")) == tokenize(JS)
