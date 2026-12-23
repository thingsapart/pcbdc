# Circuit intent checks: quick start

This guide uses a transistor with its drain and source swapped to show how a contract catches wiring
errors. Swapping the connections changes the netlist, while the device model and contract still specify
the original pad roles and intended behaviour.

The [circuit guide](guide.md) covers a larger board.

## A board with one contract

A part carries its device model and the evidence for it (`pcbdc.circuit`):

<!-- example: qs-part -->
```python
from pathlib import Path

from pcbdc.board import Board
from pcbdc.circuit import Evidence, nmos
from pcbdc.functions import Part
from pcbdc.board import At
from pcbdc.physical import Fabrication, Outline, Stackup

EV_NFET = Evidence('Maker', 'NFET-1', 'SOT-23', source='NFET-1 datasheet rev B: p.1 pinning, p.2 characteristics',
                   reviewed='A. Reviewer 2026-11-23', checked=('pads', 'electrical'))
NFET = Part('NFET-1', 'Interop:Bus3', (1, 2, 3), untyped=(1, 2, 3),
            device=nmos(g=1, s=2, d=3, vgs_th=(1.0, 2.0), vgs_on=2.5, rds_on=3.0, coss=25e-12, evidence=EV_NFET))


def R(value):
    return Part(value, 'Interop:Quad', (1, 2), kind='resistor', untyped=(1, 2))
```

The `sourcing` argument identifies the part fitted at Q1. The contract requires Q1 to pull `LOAD_EN` to
`GND` while `EN_N` is high. Setting `mistake=True` swaps the drain and source.

<!-- example: qs-board -->
```python
def build(mistake=False):
    board = Board('circuit_docs_fixture', outline=Outline(((0, 0), (40, 0), (40, 30), (0, 30))), stackup=Stackup(2),
                  fabrication=Fabrication(), root=Path(__file__).parent)
    board.footprints_from('assets/fixture/footprints')
    n = {name: board.net(name) for name in ('3V3', 'GND', 'EN_N', 'LOAD_EN')}
    board.rail(n['3V3'])
    gate, source, drain = ('1', '3', '2') if mistake else ('1', '2', '3')     # mistake: drain and source exchanged
    board.add(NFET, 'Q1', At(10, 10), 'main').pins(**{gate: n['EN_N'], source: n['GND'], drain: n['LOAD_EN']})
    board.add(R('10k'), 'R1', At(20, 10), 'main').pins(**{'1': n['3V3'], '2': n['LOAD_EN']})
    board.sourcing('Q1', manufacturer='Maker', mpn='NFET-1')

    board.expect.open_drain_pulldown(device='Q1', control=n['EN_N'], output=n['LOAD_EN'], return_net=n['GND'],
                                     active_when='high', reason='EN_N high holds the load switch off')
    return board
```

The example is `tests/project/designs/circuit_docs_fixture.py`.

## Running the check

`board.circuit_report()` returns the rows for the source netlist within seconds, without placement or KiCad:

<!-- example: qs-show -->
```python
def show(board):
    for row in board.circuit_report():
        print(f"{row['status']:10} {row['id']}  {row['reason']}")
```

`show(build())`:

<!-- output: qs-pass -->
```text
pass       circuit:open-drain-pulldown:Q1  6 checks hold
pass       circuit:part-evidence  No circuit check rests on unverified part data
```

The first declaration also adds `circuit:part-evidence`, which lists every gap in part data with the rows it
affects. From the project root, the same rows are written as a report, `reports/<board>-circuit.md` and `.json`.
The exit status is 1 when a hard row does not pass:

<!-- command: qs-cli -->
```sh
python -m pcbdc.circuit circuit_docs_fixture -o reports
```

<!-- output: qs-cli -->
```text
{"pass": 2, "fail": 0, "unverified": 0, "blocking": []}
```

Compilation records the same rows as `annotation_findings`; the board check after routing blocks on them.

## A wiring mistake

`show(build(mistake=True))`:

<!-- output: qs-fail -->
```text
fail       circuit:open-drain-pulldown:Q1  Q1 drain (pad 3) is on GND, expected LOAD_EN; source (pad 2) is on LOAD_EN, expected GND: drain and source are exchanged. With Q1 off, LOAD_EN still conducts to GND through the body diode (Q1 pad 2 -> pad 3).
```

## Pass, fail, unverified

| Status | Meaning | Action |
|---|---|---|
| `pass` | Wiring matches the contract and the evidence covers the fitted part | Nothing |
| `fail` | A pad is on the wrong net, a path exists that must not or is missing, or a value is out of range | Fix the board, or the contract if the intent was wrong. Evidence never turns a fail into a pass |
| `unverified` | The wiring may be right, but the check rests on something that was not stated or reviewed: no device model, no fitted part, evidence that is unreviewed or for another part, or an unstated limit | Follow the reason, which names the part, the claim or property, and where to state it |

Requirements are hard by default. Both `fail` and `unverified` block acceptance for a hard requirement.

The report’s Coverage table and the summary from `pcbdc check` identify gaps in device models, reviewed
evidence, supplies and modes. An area with no checks is marked `unchecked`. The option
`pcbdc check --fail-unchecked` makes such gaps block the check. See section 11 of the [reference](reference.md).

A board set up by hand after assembly, with solder bridges or a part soldered to a land, declares its build options
with `board.circuit.option(...)`; every row is then evaluated in each option ([guide.md](guide.md), section 11).
