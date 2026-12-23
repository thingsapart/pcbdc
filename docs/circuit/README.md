# Circuit intent checks

`pcbdc.circuit` compares the netlist with the pad roles documented in device models and the behaviour
specified in circuit contracts. Checks cover operating modes, height limits and connections across
multiple boards. They run in Python before placement and routing, and can also use compiled or routed designs.

Each check reports a pass, a failure or an unverified result. Every hard requirement must pass for the
board check to succeed.

| File | Contents |
|---|---|
| [quick-start.md](quick-start.md) | a first board with one contract, a run and a wiring mistake |
| [guide.md](guide.md) | circuit checks in a board design |
| [datasheets.md](datasheets.md) | datasheet requirements for supporting components |
| [reference.md](reference.md) | every contract, kind, field and schema |
| [agents.md](agents.md) | module layout, invariants and recipes for extending the package |
| [internals.md](internals.md) | data model, how each part works and why, known limits |

The package's place in pcbdc is described in [../architecture.md](../architecture.md). The examples in these files
run in `tests/test_circuit_docs.py`, with code in `tests/project/designs/circuit_docs_fixture.py`.
