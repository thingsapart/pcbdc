# Specifying parts before choosing them

A search that returns a part number has not chosen a part. Write down what the part must be first, then search
for that, and reject anything that does not meet it. This is how a wire marker stops passing as a switch, and a
regulator with more dropout stops passing as a cheaper equivalent.

## 1. The spec card

Write one card per part, or per group of identical parts, into the spec before searching. Its numbers come from
the budgets ([budgets-and-ratings.md](budgets-and-ratings.md)).

```
SW1   function:    SPDT slide switch, SMD, side or top actuator reachable from the south edge
      category:    Slide Switches                    (the house's subcategory for this function)
      electrical:  switches >= 6 V DC at >= 50 mA    (gate drive only; derived: budget line 2.3)
      mechanical:  height <= 4 mm, footprint SW_SPDT_PCM12 or equal pad pattern
      must not:    a latching push switch, a part sold as a marker, label or accessory
      query:       pcbdc parts pick slide-switch "v>=6V" --assembly smd --footprint known
```

| Field | What it fixes |
|---|---|
| function | What the part does, in words a buyer could not get wrong |
| category | The supplier subcategory a correct part is listed in |
| electrical | Every rating the design relies on, as a condition at the operating point (not at the headline figure) |
| mechanical | Package, pitch, pin count, height, orientation, the mating part |
| must not | The plausible wrong parts: siblings, accessories, a different temperature grade, a wrong pin count |
| query | The `pcbdc parts pick` conditions that express the card |

Passives get short cards, but not empty ones:

```
C_OUT   22 uF effective >= 10 uF at 3.3 V bias; >= 10 V; X5R or X7R; 0805; ceramic
R_CS    10 mOhm 1 %; >= 0.25 W at 2 A (40 mW); 1206; current-sense (low TCR)
D1      red LED, 0603, Vf 1.8-2.2 V at 3 mA; cathode marked on the house's footprint
```

## 2. Searching and accepting

1. Express the card as a `pick` query: ratings with `>=`, values with `=`, packages with `package=`.
2. For each candidate, run `pcbdc parts show CODE` and check:
   - **the category and subcategory.** If they do not match the card's function, disqualify the part. This is the
     cheapest identity check there is.
   - **each card line against the record.** A missing attribute does not pass: read it in the datasheet.
   - **the package and pin count** against the footprint.
3. Read the ratings the design relies on in the datasheet, not only in the catalogue. Catalogue attributes are
   scraped and sometimes wrong.
4. If no part meets the card, change the card on purpose (a different topology, a FET switched by the switch, a
   bigger package) and record why. Never accept a "close" result.
5. An alternate part satisfies the same card. A cheaper alternate with a worse card line (more dropout, less
   current, smaller package that cannot dissipate) is not an alternate. Treat it as a design change.

### Price and stock sanity

Look into a candidate if:

- its unit price is more than about three times the cheapest in-stock part in its subcategory and package
  (`pcbdc parts alt CODE`), or
- one part that is not a core component (processor, regulator, connector) costs more than about a quarter of the
  BOM.

A $3.90 slide switch on a $5.55 board is usually the wrong part, not a premium one. Either find out why, or pick
another part.

## 3. Datasheets

Download into `data/` and read the datasheet of every part except resistors and indicator LEDs. That includes:

- capacitors in power paths, timing or filters: the DC-bias curve or the maker's characterisation for that exact
  part number;
- inductors, ferrites, fuses, crystals, switches and connectors.

Check that the document's title matches the exact part number and package, because makers reuse names across
families. Take each number you use from it, with page or section.

## 4. Recording the card in the board source

Keep the card next to the purchasing line, so the reason for the choice travels with the part. Declare it as a
`part_spec`: the `pcbdc parts pick` function, the package and the conditions the pick query used; the reason holds
the budget line and what only the datasheet can say:

```python
board.part_spec('SW1', 'circuit~SPDT', 'v>=6V', function='slide-switch',
                reason='switches the gate current only (50 mA); h <= 4 mm; side actuator (datasheet drawing)')
```

Write each condition in the catalogue's words. Read a candidate's attributes with `pcbdc parts show CODE` first:
mounting is `mount~Surface Mount`, not `SMD`. A condition on a field the record lacks comes out unverified. One
whose value is spelled differently fails.

A rating that depends on a test condition takes it after `@`, as the catalogue writes it: `rds<=100mOhm@4.5V` for
the gate drive the design gives, `dropout<=400mV@200mA` at the load current. The match is exact (0.5 %). When
datasheets list other points, bound it in the direction that is safe for that field: `rds<=100mOhm@<=4.5V` accepts
a figure at a lower gate drive, `dropout<=1.3V@>=300mA` one at a higher current. Several figures without one is
unverified when they disagree, because the first figure is often the flattering one (RDS(on) at 10 V).

The `CARDS` table in `example_board.py` shows the format. Then:

```sh
pcbdc parts verify BOARD     # every card against the part its refs are bought as; writes the receipt
pcbdc check BOARD            # prints the receipt: a failing card fails the board
```

`verify` judges the part the selection database assigns, else the source's LCSC code. A line is pass, fail or
unverified; unverified means the catalogue record lacks the field, so read it in the datasheet and say so in the
spec. A part of the wrong subcategory fails, whatever its numbers. A price note means the part costs over three
times what the cheapest parts meeting the same card cost, and lists them: take one, or say why not. Verify again after changing a part or a card,
or after `pcbdc parts update`. List the cards in the spec too, where the reviewer checks each against the
datasheet.
