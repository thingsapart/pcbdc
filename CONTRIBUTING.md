# Contributing to pcbdc

[AGENTS.md](AGENTS.md) lists the requirements for changes. The [architecture guide](docs/architecture.md)
maps each stage of the design process to its source files.

## Build and test

Requirements: Python 3.11+, Pillow, CMake 3.24+, a C++20 compiler, FlatBuffers (`flatc` and headers), OpenSSL
development files, and KiCad with its own Python for the independent checks.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -e .
.venv/bin/pcbdc build                                   # the native library, into pcbdc's build directory
PYTHONPATH=python .venv/bin/python -m unittest discover -s tests
```

The pure-Python parts (authoring, compiler, circuit checks, docs) are tested without the native library or
KiCad; run the whole suite before sending a change that touches the engine, the export or the check.
`tests/test_golden_compile.py` must pass unchanged unless the change is meant to alter compiled output, and then
the commit says which fixture boards changed and why.

## Code style

- Group related code in one file. Files of 500 to 1,500 lines are fine. Avoid new subpackages and files
  under about 100 lines.
- Open each file with a docstring covering its purpose, key names, a short example and a “Parts” outline.
  Start with the public API and mark each section with a banner such as `# ---- Part 2: ... ----`.
- Split long functions into named steps. If the order matters, list the steps near the top of the file,
  as in `pcbdc.compiler.passes`.
- Explain behaviour and design decisions in comments and docstrings. Leave project history and planning
  labels out of the code.
- Add type hints to new public functions. Use `ruff format` with the settings in `pyproject.toml`
  (120 columns and single quotes).

## Documentation and diagrams

Update references in the same change as a move or rename. Run both documentation tests.

- `tests/test_docs.py` checks source paths, relative links and pcbdc names in the guides and diagrams.
- `tests/test_circuit_docs.py` runs the circuit examples. Its `--update` option regenerates the reference tables.

Use plain language and verify examples against the code. Write diagrams as SVG with editable `<text>`
elements and follow the [diagram conventions](docs/README.md).

## Commits

One line, under 20 words, explaining the changes. Attributions come from git identity.

## Licence

pcbdc is licensed under the Mozilla Public License 2.0 ([LICENSE](LICENSE)). It is a per-file licence: changes to
pcbdc's files stay under MPL-2.0, while the board sources and tools of a project that uses pcbdc may carry any
licence. By contributing you agree that your contribution is licensed the same way.
