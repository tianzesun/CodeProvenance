# LLM-disguised Python copies (test set)

There are 16 disguised copies of real student solutions across 3 problems. Each class
folder holds the originals (`s*.py`), independent solutions to the same problem
(`s*.py`), and rewrites of some originals (`r<index>_<original>`). Every pair is labelled
in `pairs.csv`. The generator, run details and results are described in
`docs/BENCHMARK_WORK.md` § 1.3.

- **Source:** PROGpedia, accepted Python 3 submissions to introductory programming
  assignments at the University of Porto, 2003–2020. Paiva, Leal and Figueira,
  *Data in Brief* 2023, doi:10.1016/j.dib.2023.108887, https://zenodo.org/records/7449056.
  Licence: CC BY 4.0.
- **Changes:** solutions are reformatted with `ast.unparse`, and files are renamed
  `s<k>.py` rather than keeping their PROGpedia submission IDs. The rewrites were
  generated locally by `gpt-oss:20b`, and each one prints the same output as its original
  on the statement's example inputs. `metadata.json` records every attempt, including
  the rejected ones.
- **Rebuild:** run `python -m src.backend.benchmark.generators.llm_disguises build --out <dir>`
  (this needs Ollama and Docker). The rebuild is seeded, but it isn't byte-identical across
  model builds or GPUs, so this folder is the reference copy.
