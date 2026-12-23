# Parts index and assembly cost

`pcbdc parts` searches the JLCPCB catalogue. Once parts are selected, `pcbdc cost` estimates assembly
costs for a set of boards. Both commands use the optional `pcbdc.jlc` module, which runs on Python 3.11
or newer without KiCad or the routing engine.

| Command | Same as | What it does |
|---|---|---|
| `pcbdc parts …` | `python -m pcbdc.jlc parts …` | local JLCPCB parts index: class, stock, price breaks and attributes; parts by function with their assembly method and known footprint, search, alternatives, comparison, BOM costing and the class of every part of a board |
| `pcbdc cost …` | `python -m pcbdc.jlc cost …` | JLCPCB assembly cost of board sets, grouped by function (the module paths in the board sources) |

A typical first session:

```sh
pcbdc parts update                                  # first download or refresh (2-3 minutes, ~250 MB transfer)
pcbdc parts pick ldo vout=3.3V "iout>=800mA" --class econ --footprint known   # parts by function
pcbdc parts show C25105 RB521S-30                   # one part by LCSC code or exact MPN: class, stock, prices
pcbdc parts alt C8523 --class econ                  # alternatives in the same subcategory and package
pcbdc parts classes controller --alternatives       # class of every assembled part of a board in the project
pcbdc parts verify controller                       # each part card (Board.part_spec) against its selected part
pcbdc cost --order A=controller,panel --orders 5    # assembly cost of a board set, grouped by function
```

`pcbdc parts orient` belongs to the same command but measures the house orientation of assembled parts for the
placement file; [manufacturing.md](manufacturing.md), "House orientation", describes it.

## Data sources

pcbdc bundles no parts data. `pcbdc parts update` downloads two public sources and distils them into the index:

| Source | What it provides | Refresh |
|---|---|---|
| [jlcparts](https://github.com/yaqwsx/jlcparts) (yaqwsx.github.io/jlcparts) | the whole JLCPCB catalogue: stock, price breaks, attributes, library type, preferred flag | daily, a split zip of a ~3 GB SQLite database |
| [jlcpcb-economic-parts](https://github.com/lrks/jlcpcb-economic-parts) | JLCPCB's own list of Basic and Preferred ("economic") parts, with assembly minimum quantities | weekly, a ~0.8 MB CSV |

The data belongs to its publishers and to JLCPCB, and its terms of use apply.

The economic list decides a part's class, because the catalogue's own Basic and Preferred flags lag behind it. Basic
and Preferred parts carry no per-order loading fee. Each unique Extended part type adds a fee per order, set by
`pcbdc.jlc.FEE` ($3) and the `--fee` option of `pcbdc cost`; JLCPCB's current pricing may differ.

## Downloading and updating the index

```sh
pcbdc parts update          # or: python -m pcbdc.jlc parts update
pcbdc parts status          # where the index is, its age and counts
```

`update` downloads about 250 MB and builds the index in one to three minutes. It then deletes the downloads and
leaves one file:

- **Contents:** only parts that are in stock or on the economic list, about 650k of 5M. Out-of-stock parts cannot
  be assembled anyway.
- **Size:** about 130 MB. Names are stored once, and price breaks and attributes are zlib-compressed per row with a
  shared preset dictionary. Descriptions and datasheet text are rebuilt from the attributes and the LCSC code when
  displayed.

Running `update` again refreshes the data, which is worth doing before a quote or about weekly. Nothing else needs
refreshing.

The index file `parts.sqlite3` is located at the first of these that applies:

1. `$PCBDC_JLC_INDEX`;
2. `<project>/.cache/jlc/`, for the project given with `--project`, with `PCBDC_PROJECT`, or found as the nearest
   `pcbdc.toml` above the working directory. Machines that share a project tree share the index, so one `update`
   from any of them serves all. `.cache/` belongs outside version control;
3. `~/.cache/pcbdc/jlc/`.

## Choosing and comparing parts

```sh
pcbdc parts show C25105 RB521S-30                      # by LCSC code or exact MPN: class, stock, breaks, attributes
pcbdc parts alt C8523 --class econ --qty 200           # same subcategory and package; economic first, then by price
pcbdc parts alt C8523 --any-package --class econ       # also economic parts in other packages
pcbdc parts find --sub "Low Drop Out" --package "SOT-23%" --class econ --text 3.3V
pcbdc parts find --sub Schottky --package SOD-523 --attr "Voltage - DC Reverse(Vr)=40V" --sort price
pcbdc parts compare C8523 C7502714                     # side by side, every attribute
pcbdc parts bom output/x/JLC/x-BOM.csv --boards 5 --alternatives
pcbdc parts classes controller panel --alternatives    # every assembled part of boards in the project
```

`show`, `alt`, `find` and `compare` share these options:

| Option | Meaning |
|---|---|
| `--qty N` | placements to price for (default 5: one per board on 5 boards) |
| `--class any\|econ\|basic\|preferred\|extended` | class filter (default `any`; `econ` means Basic or Preferred) |
| `--min-stock N` | minimum stock (default 100) |
| `--limit N` | rows to show (default 15) |
| `--sort class\|price` | economic parts first (default) or cheapest first |

- **`alt`** lists parts in the same subcategory and package. `--match NAME` (repeatable) requires an attribute to
  match the original, and `--any-package` also lists economic parts in other packages.
- **`find`** searches by subcategory, package, words and attributes. `--sub` matches a subcategory substring,
  `--package` an exact package or an SQL `LIKE` pattern, `--text` words in the attributes, package, subcategory or
  MPN, and `--attr NAME=VALUE` (repeatable) a substring of a named attribute.
- **`bom`** reads a JLCPCB BOM CSV (any column named like "LCSC" or "JLCPCB Part #") or a JLCPCB BOM-tool export
  (.xls/.xlsx). It prices each line at order quantity for `--boards N` boards (default 5) and totals the Extended
  fees. `--alternatives` lists economic parts in the same package for each Extended line.
- **`classes`** builds the named boards of the project and prints one line per assembled part: board, reference,
  value, LCSC code, class and package. It runs inside the project or with `--project` / `PCBDC_PROJECT`. Parts of
  every population are listed; hand-assembled parts and parts excluded from the BOM are not. A part that is not in
  the index (no code and no exact MPN, unknown or out of stock) is shown as `unresolved` rather than guessed. A part
  whose source declares a class other than the index's (`supplier(..., jlc_class=...)`) is flagged `(declared …)`.
  The summary at the end counts the unique Extended types and the loading fees they cost per order.
  `--alternatives` lists up to five economic parts of the same subcategory and package under each Extended part,
  cheapest first for `--boards N` boards (default 5), and `--json FILE` writes the summary and every row.

The order quantity is `max(placements + JLCPCB's attrition, JLCPCB's minimum patch quantity)`, which is how JLCPCB
buys parts for assembly. The unit price is the price break for that quantity, so a part used once per board on 5
boards is usually bought 20 at a time.

## Parts by function

`pcbdc parts pick` answers "which part does this job": a function name, conditions on its fields, and filters for
class, price, assembly method and footprint.

```sh
pcbdc parts pick ldo vout=3.3V "iout>=800mA" --class basic          # AMS1117-3.3, SOT-223, kicad:SOT-223-3_TabPin2
pcbdc parts pick resistor r=5.1k package=0603 --class basic --limit 3
pcbdc parts pick buck "vin>=12V" "iout>=2A" --class econ
pcbdc parts pick usb-c --assembly smd --footprint known            # TYPE-C-31-M-12 has a KiCad footprint by MPN
pcbdc parts pick pin-header pitch=2.54mm layout~1x5
pcbdc parts pick led,rgb-led color~red --max-price 0.01             # several functions at once
pcbdc parts pick "Hall Switches" --sort stock                       # any subcategory text works too
pcbdc parts functions                                              # the vocabulary
```

| Part of the command | Meaning |
|---|---|
| `FUNCTION[,FUNCTION...]` | a name of the vocabulary (`ldo`, `buck`, `boost`, `resistor`, `capacitor`, `led`, `tvs`, `polyfuse`, `mosfet`, `usb-c`, `pin-header`, `slide-switch`, `tact-switch`, `mcu`, ... about 60, with synonyms such as `regulator`, `esd`, `jst`) or any subcategory substring |
| `FIELD=VALUE` | a number equal within 0.5 %, or inside a range (`Voltage - Supply: 2.5V~6V` holds `vin=5V`); text: a substring |
| `FIELD>=VALUE`, `<=`, `>`, `<` | numbers; on a range `>=` reads its top and `<=` its bottom. Ratings are mostly maxima written as one number (an LDO's supply voltage, a switch's current), so ask for them with `>=` |
| `FIELD~TEXT` | a substring, case ignored (`color~red`, `type~Type-C`) |
| `FIELD<=VALUE@CONDITION` | a figure at a test condition, within 0.5 %: `rds<=100mOhm@4.5V`. `@<=` and `@>=` accept every figure measured within that bound, in the direction where it is a safe stand-in: `rds<=100mOhm@<=4.5V` (RDS(on) falls as the gate drive rises), `dropout<=1.3V@>=300mA` (dropout grows with current). One stand-in that holds passes; only a figure at the bound itself fails. No figure at the condition: the part is left out (`pcbdc parts verify`: unverified) |
| a value of several figures | `RDS(on): 47mΩ@10V, 60mΩ@4.5V` or `Voltage - Supply: 3.3V, 5V`: `=` matches any figure; a bound must hold for every figure, and a part whose figures disagree is left out (unverified), since the first is often the flattering one. Give the test condition with `@` |
| `--class any\|econ\|basic\|preferred\|extended` | class filter (`econ`: no loading fee) |
| `--max-price $` | largest price per piece at the order quantity of `--qty N` placements (default 5) |
| `--assembly any\|smd\|tht` | how JLCPCB assembles it: SMD, or through-hole, soldered in a separate step priced per joint |
| `--footprint any\|known` | `known`: only parts with a footprint pcbdc knows (below) |
| `--sort class\|price\|stock` | `class` (default): class, then known footprint, then price |
| `--min-stock N`, `--limit N`, `--json` | as for `find`; `--json` prints the results for a program or an agent |

A field is an alias of the function (`ldo`: `vout`, `iout`, `vin`, `dropout`, `iq`), a global alias (`vin`, `v`,
`i`, `pins`, `pitch`, `color`, `bus`, `ch`, `temp`), `package`, `mfr`, an attribute name of the catalogue or a unique
part of one. Values carry SI prefixes and units as the catalogue writes them (4.7uF, 800mA, 5.1k, 100mΩ, ±1%). The
catalogue writes some package words in Chinese; the table translates them (插件 is THT, 弯插 right-angle THT).

Each result names the footprint pcbdc already knows, best first:

| Column | Where it comes from |
|---|---|
| `project:NAME` | a footprint in the project's assets whose name contains the MPN |
| `library:NAME` | a reviewed model of `pcbdc.library` |
| `kicad:NAME` | a KiCad standard footprint: one whose name contains the MPN (`USB_C_Receptacle_HRO_TYPE-C-31-M-12`), or the one for the package (0603 resistor: `R_0603_1608Metric`; SOT-23-5, SOT-223, SOIC-8, TSSOP, SOD, SMA/SMB, pin headers and sockets) found in the footprint folders: the project's assets, `[assets] global`, `$PCBDC_ASSET_PATH`, `$KICAD*_FOOTPRINT_DIR` |
| `kicad?:NAME` | the KiCad name for the package, unchecked: KiCad's own library is not among the folders on this machine |
| `-` | none known: draw it from the datasheet's land pattern, or, as a last resort, `pcbdc parts easyeda` |

A known footprint is a starting point, not a check: compare pad numbers with the datasheet's pinout and confirm the
house's orientation with `pcbdc parts orient`. The catalogue's attributes are scraped and sometimes wrong; ratings a
design relies on come from the datasheet. From Python: `pcbdc.pick.pick(con, 'ldo', ['vout=3.3V'], cls='econ')`
returns `Pick` rows (row, price, assembly, footprint, shown fields).

## Part cards: what a part must be

A search that returns a part number has not chosen the part. A part card, declared in the board source before the
choice, says what kind of part a reference must be, its package and the ratings the design relies on:

```python
board.part_spec('SW1', 'circuit~SPDT', 'v>=6V', 'i>=50mA', function='slide-switch', reason='budget: 5 V, 20 mA LED')
board.part_spec(('R1', 'R2'), 'r=5.1k', function='resistor', package='0603', reason='Type-C sink Rd')
```

`function` is a name of the vocabulary above (its subcategories) or subcategory text; `subcategory=` gives text the
subcategory must contain. The conditions are those of `pcbdc parts pick`. `pcbdc parts verify BOARD` judges the
part each reference will be bought as: the selection database's assignment, else the board source's LCSC code or
MPN. Each line is pass, fail or unverified. It is unverified when the catalogue record does not carry the field, so
read that rating in the datasheet. A part of another kind fails whatever its numbers, such as a wire marker sold
beside the switch it fits. A part gets an advisory price note when it costs more than three times, and more than $0.05
above, the median of the five cheapest in-stock parts of its subcategory and package that meet the same card. A
Basic or Preferred part is compared with Basic and Preferred parts only, since an Extended one adds a loading fee.
The note lists those parts. It asks why this part is worth its price; it is not a verdict. The command
writes a receipt to `.cache/part-specs/BOARD.json` in the project and exits 1 when a card fails.

`pcbdc check` reads the receipt without the index and prints one line per board with cards. A failing card in a
current receipt fails the board. A missing or stale receipt (cards or parts changed since) is said and changes
nothing. The receipt does not track the index itself, so verify again after `pcbdc parts update`. Cards never change
compiled output.

## Footprints from EasyEDA (personal use, last resort)

```sh
pcbdc parts easyeda C2765186 --personal-use               # into <project assets>/footprints/EasyEDA_personal/
pcbdc parts easyeda C2765186 --personal-use --output DIR
```

When no project, library or KiCad footprint exists and drawing one from the datasheet is impractical, this converts
the footprint of the house's own EasyEDA record (the record `pcbdc parts orient` reads) into a `.kicad_mod`: pads
(rectangles, ovals, circles, polygons; SMD on either side, plated and non-plated holes, slots), holes, silkscreen
and documentation drawings, and a courtyard 0.25 mm around pads and body. It prints what it did not convert:
copper regions outside pads (check an exposed pad), paste regions, board-outline shapes, text, the 3D model.

The data belongs to JLCEDA/EasyEDA. Their terms allow personal and internal use and forbid redistribution,
derivative works and bulk downloading, and each record carries a notice that requires the source to be stated as
the "JLCEDA/EasyEDA Official Library" with links to https://lceda.cn/ and https://easyeda.com. The command therefore
refuses to run without `--personal-use`, fetches one record per part you name, and writes the source and the
record's own notice into the footprint (properties and a visible F.Fab text), into `NAME.source.json` beside it and
into the folder's `README.md`. Keep that folder out of anything you publish or share. A board uses the footprints as
`EasyEDA_personal:NAME` after `footprints_from('footprints')`. EasyEDA's drawing is not the manufacturer's: compare
it with the datasheet before relying on it.

## Assembly cost by function

```sh
pcbdc cost --order A=controller,panel --order "B=main@usb,sensor*3" --orders 5 \
    [--swap C2286=C72043] [--md cost.md] [--json cost.json]
```

`pcbdc cost` runs inside a project or with `--project` / `PCBDC_PROJECT`, and needs the parts index.

| Option | Meaning |
|---|---|
| `--order NAME=BOARD[@POPULATION][*COUNT],...` | one JLCPCB assembly order (one panel), repeatable. `@POPULATION` selects a build variant's parts (a part declared with `population=` is included only in that build), and `*COUNT` counts a board several times on the panel. |
| `--orders N` | how many panels are assembled (default 5) |
| `--swap OLD=NEW` | substitutes an LCSC code, for a variant made by BOM swap such as another LED colour (repeatable) |
| `--fee USD` | fee per unique Extended part type per order (default 3.0) |
| `--joint-fee USD` | fee per solder joint, from the index's pad count (default 0.0017) |
| `--md FILE`, `--json FILE` | write the report as Markdown or JSON |
| `--title TEXT` | the report title (default "JLC assembly cost by function") |

Each placement carries the parts cost (the line's order quantity and price, split over its placements), the
Extended fee (split over the placements that use the type) and the joint fee.

The report has these sections:

- totals by order, board and top-level function;
- each function's sub-functions with their main parts;
- the 30 most expensive part lines;
- parts not priced (no LCSC code, hand-assembled, or out of stock).

**Groups** are the components' `module` paths as authored (`board.part(..., 'power/mux')`, or
`board.integrate(..., module='audio/codec')`). When modules are named by function, the report reads by function.

**LCSC codes** come from each part's procurement, in this order:

1. `lcsc=...`;
2. a `jlcpcb.com/partdetail/C…` or `lcsc.com/product-detail/…_C…` URL in its datasheet field;
3. a `C<digits>` token in its note;
4. otherwise an exact MPN match.

**Not included:** PCB fabrication, setup and stencil, global-sourcing and hand-soldering fees, shipping and duties.
In one comparison against a real JLCPCB quote, component costs came within about 10 % of JLCPCB's figure and
Extended fees matched within one type.

## Python interface

`pcbdc.jlc` is organised from the questions down to the details, and its first screen lists the names to know.
`connect()` opens the index, `get(con, 'C25105')` finds a part, `search()` lists candidates, `unit_price()` and
`order_qty()` price one part, and `board_classes()`, `price_orders()` and `cost_report()` answer the whole-board
questions.

## Tests

`tests/test_parts_index.py` builds an index from a tiny synthetic catalogue and economic list. It covers classes,
dropping out-of-stock parts, price breaks, order quantities, alternatives, the index location, and the class report
and cost of a small board. `tests/test_pick.py` covers quantities, conditions, the assembly method, known
footprints and `pick` over such an index; `tests/test_part_specs.py` judges part cards in one; `tests/test_easyeda.py` converts a synthetic EasyEDA record and checks the
notices written with it.
