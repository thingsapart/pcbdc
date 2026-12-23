# pcbdc: notes for AI coding agents

pcbdc describes a printed circuit board in Python, compiles it into a bundle, and places and routes it with a
native C++ engine. KiCad then checks the exact exported board, independently of the engine. Hardware projects
(their boards, part choices and reports) live in their own repositories and use pcbdc as a library.

## Reading order

1. [docs/architecture.md](docs/architecture.md): the pipeline, the layers, one paragraph per source file (10 min).
2. [docs/internals.md](docs/internals.md): each stage in turn, with its code (1 hour).
3. [docs/extending.md](docs/extending.md) for recipes, [docs/formats.md](docs/formats.md) and
   [docs/glossary.md](docs/glossary.md) for lookup, [native/README.md](native/README.md) before touching C++,
   [docs/circuit/agents.md](docs/circuit/agents.md) before touching `python/pcbdc/circuit/`.
4. Read each Python file’s opening docstring first. It explains the file’s purpose and lists its sections.
5. After a run, read `summary.md` in its directory (`pcbdc summary RUN_DIR` for an older run), not the log: it
   names each open's pads and blockers, the stage that left it, what stopped each stage and the next actions.

## Requirements for changes

- Preserve behaviour and compiled output unless the task is to change them: report keys, hashes, constants,
  search effort and error semantics included. `tests/test_golden_compile.py` pins the compiled output of every
  fixture board; never regenerate `tests/golden_compile.json` to make a test pass. A bug you find is reported,
  not silently fixed.
- The independent KiCad check is the acceptance gate. Native connectivity, plans and the engine's own counts
  are claims; a result counts only through `pcbdc.check.check_kicad`. Zero opens is not production readiness.
- No silent passes. A hard requirement that nothing can decide is reported as unsupported or unverified and
  blocks; missing facts are a diagnostic with a remedy, never a guess. Nothing is inferred from reference
  designators, values or footprint names. Circuit coverage is reported and never changes compiled output, counts
  or verdicts.
- Manufacturing export is gated: `pcbdc export` refuses unless the stored KiCad check is for exactly that board
  file and nothing blocks. `--quote-only` is the only override and marks the package. `selections.json` and
  `orientations.json` are never initialised or replaced silently, and a stale assignment or footprint mismatch is
  an error, not a guess.
- `pcbdc clean` deletes only generated directories that nothing current uses and that pcbdc wrote; it never
  deletes sources, assets or selections.
- No hardware-project material here: no product boards, part selections, routed outputs or reports. Generic
  fixtures go under `tests/project`.
- One conceptual group per file, opening with a lead-in docstring and a "Parts" outline, code in parts behind
  banner comments. Do not create files under about 100 lines or new subpackages; break long functions into named
  steps.
- Imports go one way, from higher layers to lower ones (diagram in docs/architecture.md). Do not add an
  import that goes against it.
- Simulators are outside checkers, like KiCad: `pcbdc sim` runs ngspice in a child process; compiling, the
  checks, the placer and the router never call it. A missing or unreviewed SPICE model gives unverified, never pass.
- Do not lower search effort or budgets to make something look faster, and keep cache keys and their
  invalidation correct.

## Running the tests

```sh
PYTHONPATH=python python3 -m unittest discover -s tests          # everything
PYTHONPATH=python python3 -m unittest tests.test_docs tests.test_golden_compile   # docs and compiled output
```

Without the native library (`pcbdc build`), `flatc` or KiCad, the tests that need them fail or skip; the
compiler, circuit, docs and search tests still run. With them, run the whole suite.

## Commits

One line, under 20 words, saying what changed; no attribution lines.
