# Severity of findings and open items

Every finding, failing row, unverified row and open requirement gets one severity. The severity decides what
may happen next. "Open item" is a state, not a severity: an open Critical item is still Critical.

| Severity | Meaning | Action |
|---|---|---|
| **Critical** | Can damage the board, what it connects to or a person; unsafe operation; a part that cannot do its job (wrong function, rating below the operating point, wrong pinout) | Stop and redesign. Do not route it as a candidate for release. |
| **Major** | Likely functional failure, or an essential requirement of the request with no support | Resolve before acceptance. |
| **Moderate** | A credible concern for reliability or performance (thin margin, noise, a layout rule missed with a small consequence) | Quantify it, then fix it or justify it in the spec in numbers. |
| **Minor** | Usability, optimisation, documentation | Fix it or record it. |
| **Unverified** | Not enough evidence to decide | Takes the severity of its consequence if the unknown turns out badly. |

## Unverified inherits from the consequence

Ask: "if this is wrong, what happens?", and grade that.

| Unverified | If wrong | Severity |
|---|---|---|
| Regulator pinout against its footprint | Input on the output pin, part destroyed | Critical |
| TVS clamping voltage at the expected pulse | The protected IC fails on the first hot-plug | Major |
| MLCC effective capacitance at DC bias | Regulator oscillates, or the rail droops under load steps | Major |
| Breadboard header spacing | The board does not plug in | Major |
| Crystal load capacitance (stray estimate) | Frequency off by tens of ppm, USB may fail | Moderate |
| LED colour | A different colour | Minor |

## Rules

- **Exploring is allowed. Claiming is not.** You may place and route a design with open Critical or Major items
  to test a floorplan. You may not pass the review gate, export for anything but a quote, or describe the design as
  complete while one is open.
- **A known fault is a `board.risk`, an unknown is a `board.requirement`.** "USB feeds VBAT through U5's body diode" is
  known: `board.risk('power:usb-into-vbat', 'major', text, basis=, alternatives=[...])`. Critical, and major while no
  person has accepted it, fails the check, so the design has to change. A moderate one needs its `basis` in numbers;
  it stays listed as unverified, never as passed. "Does the header fit the breadboard" is unknown:
  `board.requirement('fit:breadboard', Unknown, '[Major] ...')`, its text starting with the severity.
- **Only a person accepts a Major fault** (`accepted_by='name, date'`, with the basis and the alternatives that were
  considered). An agent does not, in PLAN or in DIRECT mode. In DIRECT mode, take the alternative that removes it.
- A Hard row that fails is at least Major unless the spec quantifies why it is less.
- **Unknown behaviour of what is connected is not a reason to downgrade.** "The ESC probably ignores 4 V on its battery
  lead" is an unverified Major until that ESC's behaviour is known.
- **Downgrading needs numbers.** Moving a finding from Major to Moderate needs a calculation or a datasheet line in
  the spec, not an opinion. In PLAN mode, downgrading a finding against a requirement the user stated needs the
  user's agreement.
- **The final report lists findings by severity**, Critical first, with who can close each one. Its status line says
  `Complete (quote)` only when no Critical or Major finding is open, and `Incomplete` otherwise.
