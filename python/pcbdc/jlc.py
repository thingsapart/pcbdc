# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""JLCPCB parts and assembly cost: everything that is specific to this one assembly house, in one optional file.

The parts index is one small local SQLite file (about 130 MB) with every JLCPCB part that is in stock or on the Basic
/ Preferred list: class, stock, price breaks, package and attributes. With it you look up and compare parts, price a
BOM and cost whole board sets on any machine, offline, without KiCad or the routing engine.

Where the data comes from: nothing is bundled with pcbdc. `pcbdc parts update` downloads two public sources and
distils them into the index:
  * jlcparts (https://github.com/yaqwsx/jlcparts): the JLCPCB catalogue (stock, price breaks, attributes, library
    type, preferred flag), published daily as a split zip of a ~3 GB SQLite database.
  * jlcpcb-economic-parts (https://github.com/lrks/jlcpcb-economic-parts): JLCPCB's own list of Basic and Preferred
    ("economic") parts, collected weekly; it decides the class, because the catalogue's class flags lag behind it.
The data belongs to its publishers and to JLCPCB; respecting its terms of use is up to you.

Where it is cached (the first that applies): $PCBDC_JLC_INDEX; <project>/.cache/jlc (the project of PCBDC_PROJECT or
the nearest pcbdc.toml above the working directory, so machines sharing a project tree share the index);
~/.cache/pcbdc/jlc. The file is parts.sqlite3 in that directory.

A session:

    pcbdc parts update                                  # first download or refresh (2-3 minutes, ~250 MB transfer)
    pcbdc parts pick ldo vout=3.3V "iout>=800mA" --class econ   # parts by function (pcbdc.pick)
    pcbdc parts show C25105 RB521S-30                   # one part by LCSC code or exact MPN: class, stock, prices
    pcbdc parts alt C8523 --class econ                  # alternatives in the same subcategory and package
    pcbdc parts classes controller --alternatives       # class of every assembled part of a board in the project
    pcbdc parts verify controller                       # each part card (Board.part_spec) against its part (pcbdc.specs)
    pcbdc cost --order A=controller,panel --orders 5    # assembly cost of a board set, grouped by function

`python -m pcbdc.jlc parts ...` and `python -m pcbdc.jlc cost ...` are the same commands. Guide:
docs/parts-and-cost.md.

Classes: Basic and Preferred parts carry no per-order loading fee; each unique Extended part type costs FEE per order
(check JLCPCB's current pricing). Order quantity per part line = max(placements + JLCPCB's attrition, JLCPCB's minimum
patch quantity), which is how JLCPCB buys parts for assembly; the unit price is the price break for that quantity.

From Python: connect() opens the index, get() finds a part, search() lists candidates, unit_price() and order_qty()
price one; board_classes() and price_orders() + cost_report() are the whole-board questions.

Parts
  1. Command lines: main, parts_main (the command set), cost_main
  2. Questions about parts: show, alt, find, compare
  3. Questions about a board: bom (price a BOM file), classes (class of every part of a board source)
  4. Cost of board sets by function: price_orders, cost_report and its sections
  5. Reading the index: status, connect, get, search, prices, unit_price, order_qty
  6. Building the index: update, build_index, download, extract
  7. Parsing helpers: parts of a board source, BOM files, text tables
"""

from __future__ import annotations

import argparse
import csv
import inspect
import json
import os
import re
import sqlite3
import struct
import sys
import time
import urllib.request
import zlib
from collections.abc import Callable, Iterable, Mapping, Sequence
from collections import Counter, defaultdict
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from pcbdc.board import Board, Component, Report

JLCPARTS = 'https://yaqwsx.github.io/jlcparts/data/'
ECON = 'https://lrks.github.io/jlcpcb-economic-parts/economic-parts.csv'
FEE = 3.0  # $ per unique Extended part type per order
JOINT_FEE = 0.0017  # $ per solder joint
CLASS_ORDER = {'Basic': 0, 'Preferred': 1, 'Extended': 2}


# ---- Part 1: command lines ----


def main(argv: Sequence[str] | None = None) -> int:
    """`python -m pcbdc.jlc parts ...` or `python -m pcbdc.jlc cost ...`."""
    argv = sys.argv[1:] if argv is None else list(argv)
    commands = {'parts': parts_main, 'cost': cost_main}
    if not argv or argv[0] not in commands:
        print('usage: python -m pcbdc.jlc {parts,cost} ...   (add --help for either)', file=sys.stderr)
        return 2
    return commands[argv[0]](argv[1:]) or 0


def parts_main(argv: Sequence[str] | None = None) -> None:
    """JLCPCB parts index: choose and compare parts by class (Basic / Preferred / Extended), stock, price at order
    quantity and attributes.

        pcbdc parts update                                  # first download / refresh (~2-3 min, ~250 MB transfer)
        pcbdc parts status                                  # index location, age, counts
        pcbdc parts pick ldo vout=3.3V "iout>=800mA" --class econ --footprint known   # by function (pcbdc.pick)
        pcbdc parts functions                               # the function vocabulary of pick
        pcbdc parts show C25105 RB521S-30                   # LCSC codes or exact MPNs
        pcbdc parts alt C8523 --class econ                  # same subcategory and package, economic first
        pcbdc parts find --sub schottky --package SOD-323 --class econ --attr "Voltage - DC Reverse(Vr)=30V"
        pcbdc parts compare C8523 C7502714
        pcbdc parts bom BOARD-BOM.csv --boards 5 --alternatives   # also a JLCPCB BOM-tool .xls/.xlsx export
        pcbdc parts classes controller --alternatives       # every assembled part of a board in the project

        pcbdc parts orient runs/r1/main/seed-2              # house orientation of every assembled part (orient.py)
        pcbdc parts easyeda C2765186 --personal-use         # last resort footprint from EasyEDA (easyeda.py)

    `--class econ` means Basic or Preferred: the parts without a per-order loading fee. Prices are for the order
    quantity: placements plus JLCPCB's attrition, at least its minimum patch quantity. Guide: docs/parts-and-cost.md.
    """
    argv = sys.argv[1:] if argv is None else list(argv)
    if argv[:1] == ['orient']:
        from pcbdc import orient

        return orient.main(argv[1:])
    p = argparse.ArgumentParser(
        prog='pcbdc parts',
        description=inspect.cleandoc(parts_main.__doc__),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = p.add_subparsers(dest='cmd', required=True)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        '--qty', type=int, default=5, help='placements to price for (default 5: one per board, 5 boards)'
    )
    common.add_argument('--class', dest='cls', default='any', choices=['any', 'econ', 'basic', 'preferred', 'extended'])
    common.add_argument('--min-stock', type=int, default=100)
    common.add_argument('--limit', type=int, default=15)
    common.add_argument('--sort', default='class', choices=['class', 'price'])
    s = sub.add_parser('show', parents=[common], help='one part: class, stock, price breaks, attributes')
    s.add_argument('keys', nargs='+')
    s.set_defaults(fn=show)
    s = sub.add_parser('alt', parents=[common], help='alternatives in the same subcategory and package')
    s.add_argument('keys', nargs='+')
    s.add_argument('--match', action='append', help='attribute that must match the original (repeatable)')
    s.add_argument('--any-package', action='store_true', help='also list economic parts in other packages')
    s.set_defaults(fn=alt)
    s = sub.add_parser('find', parents=[common], help='search by subcategory, package, words and attributes')
    s.add_argument('--sub', help='subcategory substring (e.g. schottky, "chip resistor", LDO)')
    s.add_argument('--package', help='exact package or SQL LIKE pattern (SOD-323, SOT-23%%)')
    s.add_argument('--text', nargs='*', help='words in the description or MPN')
    s.add_argument('--attr', action='append', help='NAME=VALUE substring match on an attribute (repeatable)')
    s.set_defaults(fn=find)
    s = sub.add_parser('compare', parents=[common], help='parts side by side, every attribute')
    s.add_argument('keys', nargs='+')
    s.set_defaults(fn=compare)
    s = sub.add_parser('bom', help='price a BOM file at order quantity and count the Extended fees')
    s.add_argument('file')
    s.add_argument('--boards', type=int, default=5)
    s.add_argument(
        '--alternatives', action='store_true', help='list economic parts in the same package per Extended line'
    )
    s.set_defaults(fn=bom)
    s = sub.add_parser('classes', help='class of every assembled part of boards in the project')
    s.add_argument('names', nargs='+', metavar='BOARD', help='board in the project (every population is listed)')
    s.add_argument('--boards', type=int, default=5, help='boards to price the alternatives for')
    s.add_argument(
        '--alternatives', action='store_true', help='list economic parts in the same package per Extended part'
    )
    s.add_argument('--json', type=Path, help='write the report (summary and every part) here')
    s.set_defaults(fn=classes)
    s = sub.add_parser('verify', help='judge the selected part of every part card (Board.part_spec) of boards')
    s.add_argument('names', nargs='+', metavar='BOARD', help='board in the project')
    s.add_argument('--json', action='store_true', help='print the receipts as JSON')
    s.set_defaults(fn=lambda a: __import__('pcbdc.specs', fromlist=['verify_command']).verify_command(a))
    s = sub.add_parser(
        'pick',
        help='parts by function: pick ldo vout=3.3V "iout>=800mA" --class basic --footprint known (pcbdc.pick)',
        description=inspect.cleandoc(__import__('pcbdc.pick', fromlist=['pick']).__doc__.split('\n\nParts\n')[0]),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    s.add_argument(
        'function', help='function name(s), comma-separated (see `pcbdc parts functions`), or subcategory text'
    )
    s.add_argument('conditions', nargs='*', help='FIELD OP VALUE with OP one of = >= <= > < ~ (quote < and >)')
    s.add_argument('--qty', type=int, default=5, help='placements to price for (default 5)')
    s.add_argument('--class', dest='cls', default='any', choices=['any', 'econ', 'basic', 'preferred', 'extended'])
    s.add_argument('--min-stock', type=int, default=100)
    s.add_argument('--max-price', type=float, help='largest $ per piece at the order quantity')
    s.add_argument('--assembly', default='any', choices=['any', 'smd', 'tht'], help='SMD, or THT (soldered separately)')
    s.add_argument(
        '--footprint', default='any', choices=['any', 'known'], help='known: only parts pcbdc has a footprint for'
    )
    s.add_argument('--sort', default='class', choices=['class', 'price', 'stock'])
    s.add_argument('--limit', type=int, default=15)
    s.add_argument('--json', action='store_true', help='print the results as JSON')
    s.set_defaults(fn=pick_command)
    sub.add_parser('functions', help='the function vocabulary of `pick`').set_defaults(fn=functions_command)
    s = sub.add_parser(
        'easyeda',
        help="last resort: a KiCad footprint from EasyEDA's library, personal use only (pcbdc.easyeda)",
        description=inspect.cleandoc(__import__('pcbdc.easyeda', fromlist=['easyeda']).__doc__.split('\n\nParts\n')[0]),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    s.add_argument('codes', nargs='+', metavar='LCSC')
    s.add_argument(
        '--personal-use', action='store_true', help='required: confirms the footprint stays in your own designs'
    )
    s.add_argument('--output', type=Path, help='folder (default: the project assets footprints/EasyEDA_personal)')
    s.add_argument('--refresh', action='store_true', help='fetch the record again instead of using the cache')
    s.set_defaults(fn=easyeda_command)
    sub.add_parser('status', help='where the index is, its age and counts').set_defaults(fn=status)
    sub.add_parser('update', help='download the sources and rebuild the index').set_defaults(fn=update)
    a = p.parse_args(argv)
    return a.fn(a)


def cost_main(argv: Sequence[str] | None = None) -> int:
    """JLCPCB assembly cost of board sets, grouped by function: the module paths in the board sources (power/mux,
    audio/codec, ...).

        pcbdc cost --order A=controller,panel --order "B=main@usb,sensor*3" [--orders 5] [--swap OLD=NEW] [--md out.md]

    Run inside a project or with PCBDC_PROJECT. Each --order is one JLCPCB assembly order (one panel):
    BOARD[@POPULATION][*COUNT] per board on it. Per part line: order quantity = placements x count x --orders +
    JLCPCB's attrition, at least the minimum patch quantity; price = the break for that quantity, from the parts index
    (`pcbdc parts update` first). Extended fee: --fee per unique Extended type per order, split over the placements
    using it. Joint fee: --joint-fee per solder joint (the index's pad count). Parts without an LCSC code, out of
    stock or hand-assembled are listed, not priced. LCSC codes come from each part's procurement: lcsc=..., a
    jlcpcb.com/partdetail/C... or lcsc.com URL in the datasheet field, or a C-number in the note. --swap substitutes
    codes (e.g. an LED variant made by BOM swap). Guide: docs/parts-and-cost.md.

    Not included: PCB fabrication, setup, stencil, global-sourcing and hand-soldering fees, shipping, duties.
    """
    p = argparse.ArgumentParser(
        prog='pcbdc cost',
        description=inspect.cleandoc(cost_main.__doc__),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument('--order', action='append', required=True, help='NAME=BOARD[@POP][*N],...')
    p.add_argument('--orders', type=int, default=5, help='panels (assembled boards) per order')
    p.add_argument('--swap', action='append', default=[], help='OLD=NEW LCSC substitution (e.g. LED variant)')
    p.add_argument('--fee', type=float, default=FEE)
    p.add_argument('--joint-fee', type=float, default=JOINT_FEE)
    p.add_argument('--md', type=Path)
    p.add_argument('--json', type=Path)
    p.add_argument('--title', default='JLC assembly cost by function')
    a = p.parse_args(argv)
    con = connect()
    lines, unpriced = price_orders(con, a.order, a.orders, dict(x.split('=') for x in a.swap), a.fee, a.joint_fee)
    terms = (
        f'Orders: {"; ".join(a.order)}; {a.orders} assembled panels each. Prices: parts index '
        f'{index_meta(con).get("updated")} (jlcparts + JLC economic list). '
        f'Extended fee ${a.fee:g}/type/order, joints ${a.joint_fee:g}. '
        'Excludes PCB, setup, stencil, global sourcing, shipping, duties.'
    )
    text = cost_report(a.title, terms, lines, unpriced, a.orders)
    if a.md:
        a.md.write_text(text)
    if a.json:
        a.json.write_text(
            json.dumps([{k: v for k, v in r.items() if k != 'rec'} for r in lines], indent=1, default=str)
        )
    print(text)
    return 0


# ---- Part 2: questions about parts (show, alt, find, compare) ----

BRIEF = ['LCSC', 'class', 'MPN', 'package', 'stock', '$/pc', 'description']


def show(a: argparse.Namespace) -> None:
    """Everything the index knows about each part: class, stock, price breaks, order quantity, attributes."""
    con = connect()
    for key in a.keys:
        found = get(con, key)
        if not found:
            print(f'\n{key}: not in the catalogue')
            continue
        r = found[0]
        e = con.execute('SELECT * FROM econ WHERE lcsc=?', (r['lcsc'],)).fetchone()
        print(
            f'\n{code(r)}  {r["mfr"]}  ({r["manufacturer"]})  {r["package"]}  — {r["class"]}'
            + (f'  [{len(found)} parts share this MPN]' if len(found) > 1 else '')
        )
        print(f'  {r["category"]} / {r["subcategory"]}; stock {r["stock"]}; joints {r["joints"]}')
        if e:
            print(
                f'  economic list: {"removed " + e["removed"] if e["removed"] else "listed"} ({e["library"]}), '
                f'first seen {e["first_seen"]}, PCBA minimum {e["pcba_min_qty"]} pcs'
            )
        print('  ' + describe(r))
        if r['price']:
            print(
                '  price: '
                + ', '.join(f'{lo}{"+" if hi is None else "-" + str(hi)}: {p:g}' for lo, hi, p in prices(r['price']))
            )
            q = order_qty(r, a.qty)
            print(f'  order for {a.qty} placements: {q} pcs at ${unit_price(r["price"], q):g}')
        for k, v in json.loads(r['attributes'] or '{}').items():
            print(f'    {k}: {v}')
        print(f'  https://jlcpcb.com/partdetail/{code(r)}   https://www.lcsc.com/product-detail/{code(r)}.html')


def alt(a: argparse.Namespace) -> None:
    """Alternatives to each part: same subcategory and package, optionally other packages too."""
    con = connect()
    for key in a.keys:
        found = get(con, key)
        if not found:
            print(f'{key}: not in the catalogue')
            continue
        r = found[0]
        print(f'\n{code(r)} {r["mfr"]} ({r["class"]}, {r["package"]}, {r["subcategory"]}):')
        table([brief(r, a.qty)], BRIEF)
        attrs = json.loads(r['attributes'] or '{}')
        keep = [(k, attrs[k]) for k in a.match or [] if k in attrs]
        rows = search(
            con,
            ['p.sub=?', 'p.pkg=?', 'p.lcsc<>?'],
            [r['sub'], r['pkg'], r['lcsc']],
            a.qty,
            a.cls,
            a.min_stock,
            100000,
            a.sort,
        )
        rows = [x for x in rows if attr_filters(x, keep)][: a.limit]
        print(f'  same subcategory and package{" with " + ", ".join(f"{k}={v}" for k, v in keep) if keep else ""}:')
        table([brief(x, a.qty) for x in rows], BRIEF)
        if a.any_package:
            rows = search(
                con,
                ['p.sub=?', 'p.pkg<>?'],
                [r['sub'], r['pkg']],
                a.qty,
                'econ' if a.cls == 'any' else a.cls,
                a.min_stock,
                100000,
                a.sort,
            )
            rows = [x for x in rows if attr_filters(x, keep)][: a.limit]
            print('  other packages:')
            table([brief(x, a.qty) for x in rows], BRIEF)


def find(a: argparse.Namespace) -> None:
    """Parts by subcategory substring, package, words and attribute values."""
    con = connect()
    where, args = ['1'], []
    if a.sub:
        where.append('p.subcategory LIKE ?')
        args.append(f'%{a.sub}%')
    if a.package:
        where.append('p.package LIKE ?')
        args.append(a.package)
    for w in a.text or []:
        where.append("(p.attributes || ' ' || p.package || ' ' || p.subcategory || ' ' || p.mfr) LIKE ?")
        args.append(f'%{w}%')
    pairs = [x.split('=', 1) for x in a.attr or []]
    rows = search(con, where, args, a.qty, a.cls, a.min_stock, 100000, a.sort)
    rows = [r for r in rows if attr_filters(r, pairs)][: a.limit]
    table([brief(r, a.qty) for r in rows], BRIEF)


def pick_command(a: argparse.Namespace) -> None:
    """`pcbdc parts pick`: parts by function (pcbdc.pick), one line each with assembly method and known footprint."""
    from pcbdc import pick

    try:
        found = pick.pick(
            connect(),
            a.function,
            a.conditions,
            qty=a.qty,
            cls=a.cls,
            min_stock=a.min_stock,
            max_price=a.max_price,
            assembly_method=a.assembly,
            footprint=a.footprint,
            sort=a.sort,
            limit=a.limit,
        )
    except ValueError as error:
        raise SystemExit(str(error)) from error
    if a.json:
        print(
            json.dumps(
                [
                    dict(
                        lcsc=code(p.row),
                        cls=p.row['class'],
                        mpn=p.row['mfr'],
                        manufacturer=p.row['manufacturer'],
                        package=p.row['package'],
                        assembly=p.assembly,
                        stock=p.row['stock'],
                        price=p.price,
                        function=p.function,
                        footprint=p.footprint.identity,
                        footprint_source=p.footprint.source,
                        fields=p.shown,
                    )
                    for p in found
                ],
                indent=1,
                ensure_ascii=False,
            )
        )
        return
    table(
        [
            [
                code(p.row),
                p.row['class'],
                p.row['mfr'][:26],
                pick.english_package(p.row['package'])[:18],
                p.assembly,
                p.row['stock'],
                money(p.price),
                str(p.footprint)[:40],
                ' '.join(f'{k}={v}' for k, v in p.shown.items())[:80],
            ]
            for p in found
        ],
        ['LCSC', 'class', 'MPN', 'package', 'mount', 'stock', '$/pc', 'footprint', 'fields'],
    )
    if not found:
        print('  try fewer conditions, --class any, or `pcbdc parts functions` for the field names')


def functions_command(_a: argparse.Namespace) -> None:
    """`pcbdc parts functions`: the vocabulary of `pick`."""
    from pcbdc import pick

    table(pick.vocabulary(), ['function', 'fields', 'requires / note', 'subcategories'])
    print('\n  global fields: ' + ', '.join(pick.ALIASES) + '; also package, mfr and any attribute name')


def easyeda_command(a: argparse.Namespace) -> None:
    """`pcbdc parts easyeda`: KiCad footprints converted from EasyEDA records (pcbdc.easyeda), personal use only."""
    from pcbdc import easyeda

    if not a.personal_use:
        raise SystemExit(
            easyeda.TERMS + '\nAdd --personal-use to confirm, or use a KiCad library or datasheet footprint.'
        )
    for c in a.codes:
        try:
            path, notes = easyeda.import_footprint(c, a.output, refresh=a.refresh)
        except (OSError, ValueError) as error:
            print(f'{c}: {error}')
            continue
        print(f'{c}: {path}')
        for n in notes:
            print('  ' + n)


def compare(a: argparse.Namespace) -> None:
    """The parts side by side: class, package, stock, price at order quantity and every attribute."""
    con = connect()
    parts = [found[0] for found in (get(con, k) for k in a.keys) if found]
    keys = ['class', 'mfr', 'manufacturer', 'package', 'subcategory', 'stock', 'joints']
    attrs = [json.loads(p['attributes'] or '{}') for p in parts]
    names = sorted({k for x in attrs for k in x})
    rows = [[k, *(str(p[k])[:26] for p in parts)] for k in keys]
    rows.append([f'$/pc @ {a.qty}', *(money(unit_price(p['price'], order_qty(p, a.qty))) for p in parts)])
    rows.append(['order pcs', *(str(order_qty(p, a.qty)) for p in parts)])
    rows += [[k[:34], *(str(x.get(k, '-'))[:26] for x in attrs)] for k in names]
    table(rows, ['', *(code(p) for p in parts)])


# ---- Part 3: questions about a board (price a BOM file, class of every part of a board source) ----


def bom(a: argparse.Namespace) -> None:
    """Price each line of a BOM file at its order quantity; total the parts and the Extended fees."""
    con = connect()
    lines, total, ext, out = bom_lines(a.file), 0.0, {}, []
    for refs, comment, lcsc in lines:
        n = len([x for x in refs.split(',') if x.strip()])
        found = get(con, lcsc) if lcsc else []
        if not found:
            out.append([lcsc or '?', '?', comment[:24], n, '-', '-', '0', 'out of stock / unknown', ''])
            continue
        r = found[0]
        q = order_qty(r, n * a.boards)
        p = unit_price(r['price'], q) if r['price'] else None
        cost = (p or 0) * q
        total += cost
        best = ''
        if r['class'] == 'Extended':
            ext.setdefault(code(r), []).append(comment)
            if a.alternatives:
                best = '; '.join(f'{code(x)} {x["mfr"][:16]}' for x in economic_alternatives(con, r, n * a.boards, 3))
        out.append([code(r), r['class'], comment[:24], n, q, money(p), f'{cost:.2f}', r['stock'], best])
    out.sort(key=lambda x: -float(x[6]))
    cols = ['LCSC', 'class', 'part', '/board', 'order', '$/pc', '$ line', 'stock'] + (
        ['economic alternatives (same package)'] if a.alternatives else []
    )
    table([x[: len(cols)] for x in out], cols)
    fee = FEE * len(ext)
    print(
        f'\n{len(lines)} lines, {a.boards} boards: parts ${total:.2f} + {len(ext)} Extended types x ${FEE:g} = '
        f'${fee:.2f} -> ${total + fee:.2f} (excl. PCB, setup, stencil, joints, shipping)'
    )


def classes(a: argparse.Namespace) -> None:
    """Print the class of every assembled part of the named boards, then the summary as JSON."""
    report = board_classes(connect(), a.names, alternatives=a.alternatives, boards=a.boards)
    for row in report['parts']:
        flag = ' (declared %s)' % row['declared_mismatch'] if row.get('declared_mismatch') else ''
        print(
            '%-8s %-24s %-28s %-9s %-10s %s%s'
            % (
                row['board'],
                row['ref'],
                (row['value'] or '')[:28],
                row.get('lcsc') or '-',
                row.get('library', row['status']),
                row.get('package') or '',
                flag,
            )
        )
        for x in row.get('economic_alternatives', []):
            print(
                '           economic alternative: %s %s %s %s (stock %s)'
                % (x['lcsc'], x['class'], x['mfr'], x['package'], x['stock'])
            )
    print(json.dumps(report['summary'], indent=1))
    if a.json:
        a.json.write_text(json.dumps(report, indent=1) + '\n')


def board_classes(con: sqlite3.Connection, names: list[str], alternatives: bool = False, boards: int = 5) -> dict:
    """Class of every assembled part of the boards `names` of the current project.

    Returns {'summary': ..., 'parts': [row, ...]}. A row is resolved through its LCSC code (see lcsc_code), else an
    exact match of its MPN or value; a part that is not found is reported as unresolved, never guessed. A row whose
    source declares another class than the index (supplier(jlc_class=...)) carries 'declared_mismatch'. With
    `alternatives`, each Extended row lists up to five economic parts of the same subcategory and package, cheapest
    first for `boards` boards. The summary counts the unique Extended types and the loading fees they cost per order.
    """
    rows = [row for name in names for row in sourced_parts(name)]
    extended = {}
    for row in rows:
        key = lcsc_code(row)
        found = by_code(con, key) if key else by_mpn(con, row.get('mpn') or row['value'])
        if not found:
            reason = 'LCSC code not in the index (unknown or out of stock)' if key else 'no LCSC code and no exact MPN'
            row.update(status='unresolved', reason=reason)
            continue
        r = found[0]
        row.update(
            lcsc=code(r),
            library=r['class'],
            subcategory=r['subcategory'],
            stock=r['stock'],
            package=r['package'],
            matches=len(found),
            status='resolved',
        )
        if row.get('jlc_class') and row['jlc_class'] != row['library']:
            row['declared_mismatch'] = row['jlc_class']
        if row['library'] == 'Extended':
            extended.setdefault(row['lcsc'], []).append(row['ref'])
    if alternatives:
        list_alternatives(con, rows, extended, boards)
    summary = dict(
        parts=len(rows),
        unresolved=sum(r['status'] == 'unresolved' for r in rows),
        extended_types=len(extended),
        extended_refs=sum(map(len, extended.values())),
        estimated_extended_fees_usd=len(extended) * FEE,
        extended=extended,
    )
    return dict(summary=summary, parts=rows)


def list_alternatives(
    con: sqlite3.Connection, rows: Iterable[Report], extended: Mapping[str, Sequence[str]], boards: int
) -> None:
    """Give each Extended row its 'economic_alternatives', searched once per part type."""
    choices = {}
    for row in rows:
        lcsc = row.get('lcsc')
        if row.get('library') != 'Extended':
            continue
        if lcsc not in choices:
            found = economic_alternatives(con, by_code(con, lcsc)[0], len(extended[lcsc]) * boards, 5)
            choices[lcsc] = [
                {'lcsc': code(x), 'class': x['class'], 'mfr': x['mfr'], 'package': x['package'], 'stock': x['stock']}
                for x in found
            ]
        row['economic_alternatives'] = choices[lcsc]


def economic_alternatives(
    con: sqlite3.Connection, record: sqlite3.Row | Mapping[str, Any], placements: int, limit: int
) -> list:
    """Basic and Preferred parts in the subcategory and package of `record` with stock, cheapest class first."""
    return search(con, ['p.sub=?', 'p.pkg=?'], [record['sub'], record['pkg']], placements, 'econ', 100, limit)


# ---- Part 4: cost of board sets by function ----
#
# price_orders gives one row per priced placement (a part on a board of an order) with its share of the line's parts
# cost, of the Extended fee and its joint fee; cost_report totals those rows by order, board and function.


def price_orders(
    con: sqlite3.Connection,
    orders: list[str],
    panels: int,
    swap: dict | None = None,
    fee: float = FEE,
    joint_fee: float = JOINT_FEE,
) -> tuple[list[Report], list[Report]]:
    """Price every placement of the orders ('NAME=BOARD[@POPULATION][*COUNT],...' each), `panels` panels per order.

    Returns (priced rows, unpriced rows). `swap` maps an LCSC code in the sources to the code to price instead.
    """
    lines, unpriced = [], []
    for spec in orders:
        order, _, boards = spec.partition('=')
        by_part, skipped = order_placements(con, order, boards.split(','), swap or {})
        unpriced += skipped
        for placements in by_part.values():
            lines += price_line(placements, panels, fee, joint_fee)
    return lines, unpriced


def order_placements(
    con: sqlite3.Connection, order: str, boards: Iterable[str], swap: Mapping[str, str]
) -> tuple[defaultdict[str, list[Report]], list[Report]]:
    """The parts of one order's boards, looked up in the index: ({LCSC code: rows}, rows that cannot be priced)."""
    by_part, unpriced = defaultdict(list), []
    for board in boards:
        rows, count = board_rows(board)
        for r in rows:
            r.update(order=order, count=count)
            if r['excluded']:
                unpriced.append(dict(r, reason='hand assembly / excluded'))
                continue
            key = swap.get(r['lcsc'], r['lcsc'])
            found = get(con, key) if key else (get(con, r['mpn']) if r['mpn'] else [])
            if not found:
                unpriced.append(dict(r, reason='no LCSC code' if not key else 'out of stock / not in index'))
                continue
            rec = found[0]
            r.update(lcsc=code(rec), cls=rec['class'], mpn=rec['mfr'], joints=rec['joints'] or 2, rec=rec)
            by_part[r['lcsc']].append(r)
    return by_part, unpriced


def price_line(rows: list[Report], panels: int, fee: float, joint_fee: float) -> list[Report]:
    """Price one part line of one order (all `rows` are the same part) and split it over its placements."""
    rec = rows[0]['rec']
    n = sum(r['count'] for r in rows) * panels
    q = order_qty(rec, n)
    unit = unit_price(rec['price'], q) or 0
    line_parts = unit * q
    line_fee = fee if rec['class'] == 'Extended' else 0
    for r in rows:
        share = r['count'] * panels / n
        r.update(
            parts=line_parts * share,
            fee=line_fee * share,
            joint=r['joints'] * r['count'] * panels * joint_fee,
            unit=unit,
            order_qty=q,
            placements=r['count'] * panels,
        )
        r['total'] = r['parts'] + r['fee'] + r['joint']
    return rows


def cost_report(title: str, terms: str, lines: list, unpriced: list, panels: int) -> str:
    """The cost report as Markdown: totals, then one section per way of grouping the priced rows."""
    out = [f'# {title}', '', terms, '', cost_summary(lines, panels), '']
    out += totals_table('By order', 'order', lines, panels, lambda r: r['order'])
    out += totals_table('By board', 'board', lines, panels, lambda r: r['board'])
    out += totals_table('By function', 'function', lines, panels, function_of)
    out += sub_function_tables(lines, panels)
    out += expensive_lines_table(lines)
    out += unpriced_table(unpriced)
    return '\n'.join(out)


def function_of(row: Mapping[str, Any]) -> str:
    """Top-level function of a placement: the first element of its module path."""
    return row['module'].split('/')[0]


def totals(lines: Iterable[Mapping[str, Any]], key: Callable[[Mapping[str, Any]], str]) -> list[tuple[str, Report]]:
    """[(group, sums)] of the priced rows grouped by key(row), most expensive group first."""
    groups = defaultdict(lambda: dict(parts=0, fee=0, joint=0, total=0, n=0, ext=set()))
    for r in lines:
        g = groups[key(r)]
        for f in ('parts', 'fee', 'joint', 'total'):
            g[f] += r[f]
        g['n'] += r['placements']
        if r['cls'] == 'Extended':
            g['ext'].add(r['lcsc'])
    return sorted(groups.items(), key=lambda kv: -kv[1]['total'])


def cost_summary(lines: Sequence[Mapping[str, Any]], panels: int) -> str:
    grand = sum(r['total'] for r in lines)
    return (
        f'**Total ${grand:.2f}** for {panels} sets = **${grand / panels:.2f} per set** '
        f'(parts ${sum(r["parts"] for r in lines):.2f}, Extended fees ${sum(r["fee"] for r in lines):.2f}, '
        f'joints ${sum(r["joint"] for r in lines):.2f}).'
    )


def totals_table(
    title: str, label: str, lines: Sequence[Mapping[str, Any]], panels: int, key: Callable[[Mapping[str, Any]], str]
) -> list[str]:
    out = [
        f'## {title}',
        '',
        f'| {label} | $ total | $/set | parts | ext. fees | joints | placements | Extended types |',
        '|---|---:|---:|---:|---:|---:|---:|---:|',
    ]
    for k, g in totals(lines, key):
        out.append(
            f'| {k} | {g["total"]:.2f} | {g["total"] / panels:.2f} | {g["parts"]:.2f} | {g["fee"]:.2f} | '
            f'{g["joint"]:.2f} | {g["n"]} | {len(g["ext"])} |'
        )
    return [*out, '']


def sub_function_tables(lines: Sequence[Mapping[str, Any]], panels: int) -> list[str]:
    """One table per top-level function: its sub-functions (full module paths) with their main parts."""
    out = ['## By function and sub-function', '']
    for top, g in totals(lines, function_of):
        out += [
            f'### {top} — ${g["total"]:.2f} (${g["total"] / panels:.2f}/set)',
            '',
            '| sub-function | $ total | $/set | main parts |',
            '|---|---:|---:|---|',
        ]
        for module, s in totals([r for r in lines if function_of(r) == top], lambda r: r['module']):
            out.append(f'| {module} | {s["total"]:.2f} | {s["total"] / panels:.2f} | {main_parts(lines, module)} |')
        out.append('')
    return out


def main_parts(lines: Iterable[Mapping[str, Any]], module: str) -> str:
    """The four most expensive part types of a module: 'MPN (class initial) $total, ...'."""
    rows = sorted((r for r in lines if r['module'] == module), key=lambda r: -r['total'])
    seen, described = set(), []
    for r in rows:
        if r['lcsc'] in seen:
            continue
        seen.add(r['lcsc'])
        described.append(
            f'{r["mpn"][:22]} ({r["cls"][0]}) ${sum(x["total"] for x in rows if x["lcsc"] == r["lcsc"]):.2f}'
        )
    return ', '.join(described[:4])


def expensive_lines_table(lines: Sequence[Mapping[str, Any]]) -> list[str]:
    """The 30 most expensive part lines (one part in one order)."""
    out = [
        '## Most expensive part lines',
        '',
        '| LCSC | class | part | where | placements | order | $/pc | $ total |',
        '|---|---|---|---|---:|---:|---:|---:|',
    ]
    by_line = defaultdict(list)
    for r in lines:
        by_line[(r['order'], r['lcsc'])].append(r)
    for (order, lcsc), rs in sorted(by_line.items(), key=lambda kv: -sum(r['total'] for r in kv[1]))[:30]:
        where = ', '.join(sorted({r['module'] for r in rs}))[:50]
        out.append(
            f'| {lcsc} | {rs[0]["cls"]} | {rs[0]["mpn"][:24]} | {order}: {where} | '
            f'{sum(r["placements"] for r in rs)} | {rs[0]["order_qty"]} | {rs[0]["unit"]:.4f} | '
            f'{sum(r["total"] for r in rs):.2f} |'
        )
    return [*out, '']


def unpriced_table(unpriced: Sequence[Mapping[str, Any]]) -> list[str]:
    if not unpriced:
        return []
    out = ['## Not priced', '', '| board | ref | value | function | reason |', '|---|---|---|---|---|']
    for r in sorted(unpriced, key=lambda r: (r['reason'], r['board'], r['ref'])):
        out.append(f'| {r["board"]} | {r["ref"]} | {r["value"]} | {r["module"]} | {r["reason"]} |')
    return [*out, '']


# ---- Part 5: reading the index ----

VIEW = """
CREATE TEMP VIEW v AS
SELECT p.lcsc, p.mfr, m.name AS manufacturer, k.name AS package, s.category, s.name AS subcategory,
       CASE p.cls WHEN 0 THEN 'Basic' WHEN 1 THEN 'Preferred' ELSE 'Extended' END AS class,
       p.stock, p.joints, field(p.data, 0) AS price, field(p.data, 1) AS attributes, p.attrition, p.sub, p.pkg
FROM parts p JOIN names m ON m.id = p.man JOIN names k ON k.id = p.pkg JOIN names s ON s.id = p.sub
"""


def status(_a: argparse.Namespace | None) -> None:
    """Where the index is, when it was built and how many parts of each class it holds."""
    con = connect()
    db = index_path()
    meta = index_meta(con)
    age = (time.time() - db.stat().st_mtime) / 86400
    print(f'{db} ({db.stat().st_size / 1e6:.0f} MB), updated {meta.get("updated")} ({age:.1f} days ago)')
    print(
        f'  {meta.get("parts")} parts; {meta.get("economic")} economic (Basic/Preferred), '
        f'{meta.get("economic_removed")} removed from the list'
    )
    print('  ' + str(dict(con.execute('SELECT class, count(*) FROM v GROUP BY class').fetchall())))


def index_dir() -> Path:
    """Where the index lives: $PCBDC_JLC_INDEX, the project's .cache/jlc, else ~/.cache/pcbdc/jlc."""
    if os.environ.get('PCBDC_JLC_INDEX'):
        return Path(os.environ['PCBDC_JLC_INDEX']).expanduser()
    root = os.environ.get('PCBDC_PROJECT')
    if not root:
        here = Path.cwd().resolve()
        root = next((p for p in (here, *here.parents) if (p / 'pcbdc.toml').is_file()), None)
    if root:
        root = Path(root).expanduser().resolve()
        return (root.parent if root.is_file() else root) / '.cache' / 'jlc'
    return Path.home() / '.cache' / 'pcbdc' / 'jlc'


def index_path() -> Path:
    return index_dir() / 'parts.sqlite3'


def connect(path: Path | str | None = None) -> sqlite3.Connection:
    """Open the index (read-only use); rows of the temp view `v` carry decoded price and attributes."""
    db = Path(path) if path else index_path()
    if not db.exists():
        raise SystemExit(f'no parts index at {db}: run  pcbdc parts update  (or: python -m pcbdc.jlc parts update)')
    con = sqlite3.connect(db)
    con.row_factory = sqlite3.Row
    zdict = con.execute("SELECT value FROM meta WHERE key='zdict'").fetchone()[0]
    cache = {}

    def field(blob, i):
        if blob not in cache:
            if len(cache) > 64:
                cache.clear()
            z = zlib.decompressobj(-15, zdict)
            cache[blob] = (z.decompress(blob) + z.flush()).decode().split('\0')
        return cache[blob][i]

    con.create_function('field', 2, field, deterministic=True)
    con.execute(VIEW)
    return con


def index_meta(con: sqlite3.Connection) -> dict:
    """What `update` recorded about the index: 'updated' time, source URLs and counts."""
    return dict(con.execute('SELECT key, value FROM meta').fetchall())


def get(con: sqlite3.Connection, key: str) -> list[sqlite3.Row]:
    """Rows for an LCSC code or an exact MPN (most stock first)."""
    return by_code(con, key) if re.fullmatch(r'[Cc]\d+', key) else by_mpn(con, key)


def by_code(con: sqlite3.Connection, key: str) -> list[sqlite3.Row]:
    return con.execute('SELECT * FROM v WHERE lcsc=?', (int(key[1:]),)).fetchall()


def by_mpn(con: sqlite3.Connection, mpn: str) -> list[sqlite3.Row]:
    return con.execute('SELECT * FROM v WHERE mfr=? ORDER BY stock DESC', (mpn,)).fetchall()


def search(
    con: sqlite3.Connection,
    where: list[str],
    args: list[Any],
    qty: int,
    cls: str,
    min_stock: int,
    limit: int,
    order: str = 'class',
) -> list[sqlite3.Row]:
    """Rows of the view (alias p) matching the SQL conditions `where` with parameters `args`, the class filter
    `cls` (any, econ, basic, preferred, extended) and the minimum stock; sorted by class then price at the order
    quantity for `qty` placements (order='class') or by price then class."""
    if cls == 'econ':
        where.append("p.class IN ('Basic','Preferred')")
    elif cls in ('basic', 'preferred', 'extended'):
        where.append('p.class=?')
        args.append(cls.capitalize())
    where.append('p.stock>=?')
    args.append(min_stock)
    rows = con.execute('SELECT * FROM v p WHERE ' + ' AND '.join(where) + ' LIMIT 20000', args).fetchall()
    key = (
        (lambda r: (CLASS_ORDER[r['class']], unit_price(r['price'], order_qty(r, qty)) or 1e9))
        if order == 'class'
        else (lambda r: (unit_price(r['price'], order_qty(r, qty)) or 1e9, CLASS_ORDER[r['class']]))
    )
    return sorted(rows, key=key)[:limit]


def attr_filters(r: sqlite3.Row | Mapping[str, Any], pairs: Iterable[tuple[str, str]]) -> bool:
    """Whether every (attribute name, value substring) pair matches the part, ignoring case."""
    attrs = json.loads(r['attributes'] or '{}')
    for k, v in pairs:
        val = next((x for kk, x in attrs.items() if kk.lower() == k.lower()), None)
        if val is None or v.lower() not in str(val).lower():
            return False
    return True


def prices(text: str | None) -> list[tuple[int, int | None, float]]:
    """Price breaks [(from quantity, to quantity or None, unit price)] of the index's 'lo:price,...' text."""
    los = sorted(
        (int(q.split('-')[0]), float(p)) for q, p in (x.split(':') for x in (text or '').split(',') if ':' in x)
    )
    return [(lo, los[i + 1][0] - 1 if i + 1 < len(los) else None, p) for i, (lo, p) in enumerate(los)]


def unit_price(text: str | None, qty: int) -> float | None:
    """Unit price at quantity `qty`: its price break, else the first break; None without prices."""
    br = prices(text)
    for lo, hi, p in br:
        if qty >= lo and (hi is None or qty <= hi):
            return p
    return br[0][2] if br else None


def order_qty(record: sqlite3.Row | Mapping[str, Any], placements: int) -> int:
    """Parts JLC buys for `placements` placements: attrition added, at least the minimum patch quantity."""
    loss, patch, least = (int(x) for x in (record['attrition'] or '0,0,1').split(','))
    return max(placements + loss, patch, least)


def code(r: sqlite3.Row | Mapping[str, Any]) -> str:
    return 'C%d' % r['lcsc']


def describe(r: sqlite3.Row | Mapping[str, Any]) -> str:
    """Description rebuilt from the attributes (the catalogue's text is the same values plus package and category)."""
    return (
        ' '.join(str(v) for v in json.loads(r['attributes'] or '{}').values()) + f' {r["package"]} {r["subcategory"]}'
    )


# ---- Part 6: building the index ----
#
# update: download both sources -> extract the catalogue database from its split zip -> build_index -> delete the
# downloads. The index keeps only parts in stock or on the economic list (out-of-stock parts cannot be assembled),
# stores each manufacturer, package and subcategory name once, and compresses price breaks and attributes per row
# with a shared preset dictionary. Description and datasheet text are not kept: describe() rebuilds the first from
# the attributes, and the LCSC code gives the part's web pages.

SCHEMA = """
CREATE TABLE names (id INTEGER PRIMARY KEY, kind TEXT, name TEXT, category TEXT);  -- manufacturer / package / subcategory
CREATE TABLE parts (lcsc INTEGER PRIMARY KEY, mfr TEXT, man INTEGER, pkg INTEGER, sub INTEGER, cls INTEGER,
                    stock INTEGER, joints INTEGER, data BLOB, attrition TEXT) WITHOUT ROWID;
-- data: zlib (preset dictionary meta.zdict) of 'price breaks' + NUL + attributes JSON; price breaks 'lo:price,...'
CREATE TABLE econ (lcsc INTEGER PRIMARY KEY, library TEXT, removed TEXT, first_seen TEXT, pcba_min_qty INTEGER) WITHOUT ROWID;
CREATE TABLE meta (key TEXT PRIMARY KEY, value);
"""


def update(_args: argparse.Namespace | None = None) -> None:
    """Download both sources, build the index, delete the downloads (one consistent jlcparts publication)."""
    cache = index_dir()
    cache.mkdir(parents=True, exist_ok=True)
    stage = cache / 'staging'
    stage.mkdir(exist_ok=True)
    for f in stage.iterdir():
        f.unlink()
    t0 = time.time()
    print(f'index: {cache}', flush=True)
    print('economic parts list ...', flush=True)
    download(ECON, stage / 'economic-parts.csv')
    print('jlcparts catalogue ...', flush=True)
    volumes = []
    for i in range(1, 100):
        try:
            download(JLCPARTS + 'cache.z%02d' % i, stage / ('cache.z%02d' % i))
        except Exception:
            break
        volumes.append(stage / ('cache.z%02d' % i))
    download(JLCPARTS + 'cache.zip', stage / 'cache.zip')
    full = stage / 'full.sqlite3'
    extract(volumes + [stage / 'cache.zip'], full)
    for v in volumes + [stage / 'cache.zip']:
        v.unlink()
    print('building index ...', flush=True)
    meta = build_index(full, stage / 'economic-parts.csv', cache / 'parts.sqlite3')
    full.unlink()
    (stage / 'economic-parts.csv').unlink()
    stage.rmdir()
    db = cache / 'parts.sqlite3'
    print(
        f'{db}: {meta["parts"]} of {meta["catalogue"]} catalogue parts (in stock or economic), {meta["economic"]} '
        f'economic, {db.stat().st_size / 1e6:.0f} MB, {time.time() - t0:.0f} s'
    )


def build_index(full_db: Path | str, econ_csv: Path | str, target: Path | str) -> dict:
    """Write the index at `target` from a jlcparts catalogue database and the economic-parts CSV (local files)."""
    target = Path(target)
    econ = economic_list(econ_csv)
    active = {c: r for c, r in econ.items() if r['deleted'] == '0'}
    tmp = target.with_suffix('.building')
    tmp.unlink(missing_ok=True)
    con = sqlite3.connect(tmp)
    con.execute('PRAGMA page_size=4096')
    con.executescript(SCHEMA)
    src = sqlite3.connect(full_db)
    zdict = shared_dictionary(src)
    con.execute('INSERT INTO meta VALUES (?,?)', ('zdict', zdict))
    n = copy_parts(src, con, econ, active, zdict)
    con.executemany(
        'INSERT INTO econ VALUES (?,?,?,?,?)',
        [
            (
                c,
                r['library'],
                None if r['deleted'] == '0' else r['lastSeen'][:10],
                r['firstSeen'][:10],
                int(float(r['pcbaMinQty'] or 0)),
            )
            for c, r in econ.items()
        ],
    )
    meta = dict(
        updated=time.strftime('%Y-%m-%d %H:%M:%S'),
        jlcparts=JLCPARTS,
        economic_parts=ECON,
        parts=n,
        catalogue=src.execute('SELECT count(*) FROM jlc_components').fetchone()[0],
        economic=len(active),
        economic_removed=len(econ) - len(active),
    )
    src.close()
    con.executemany('INSERT INTO meta VALUES (?,?)', [(k, str(v)) for k, v in meta.items()])
    con.executescript('CREATE INDEX parts_sub ON parts(sub, pkg); CREATE INDEX parts_mfr ON parts(mfr);')
    con.commit()
    con.execute('VACUUM')
    con.close()
    tmp.replace(target)
    return meta


def economic_list(econ_csv: Path | str) -> dict:
    """{LCSC number: CSV row} of the economic-parts list, removed parts included (their 'deleted' is not '0')."""
    with Path(econ_csv).open(encoding='utf-8') as f:
        return {int(r['code'][1:]): r for r in csv.DictReader(f) if re.fullmatch(r'C\d+', r['code'])}


def part_class(listed: Mapping[str, str] | None, library_type: str, preferred: bool | int) -> str:
    """Class of a catalogue part: the economic list decides when the part is on it (`listed` is its row there),
    else the catalogue's own library type and preferred flag."""
    if (listed and listed['library'] == 'base') or (not listed and library_type == 'base'):
        return 'Basic'
    return 'Preferred' if listed or preferred else 'Extended'


def copy_parts(
    src: sqlite3.Connection,
    con: sqlite3.Connection,
    econ: Mapping[int, Mapping[str, str]],
    active: Mapping[int, Mapping[str, str]],
    zdict: bytes,
) -> int:
    """Copy the catalogue parts that are in stock or on the economic list into the index; returns their number."""
    ids = {}

    def name(kind, value, category=None):
        k = (kind, value)
        if k not in ids:
            ids[k] = len(ids) + 1
            con.execute('INSERT INTO names VALUES (?,?,?,?)', (ids[k], kind, value, category))
        return ids[k]

    batch, n = [], 0
    econ_codes = ','.join(map(str, econ)) or '-1'
    for lcsc, mfr, man, pkg, cat, sub, lib, pref, stock, joints, price, attrs, attrition in src.execute(
        'SELECT lcsc, mfr, manufacturer, package, category, subcategory, library_type, preferred, stock, joints, '
        'price, attributes, attrition FROM jlc_components WHERE stock > 0 OR lcsc IN (%s)' % econ_codes
    ):
        a = json.loads(attrition or '{}')
        z = zlib.compressobj(9, zlib.DEFLATED, -15, 9, zlib.Z_DEFAULT_STRATEGY, zdict)
        batch.append(
            (
                lcsc,
                mfr,
                name('m', man),
                name('p', pkg),
                name('s', sub, cat),
                CLASS_ORDER[part_class(active.get(lcsc), lib, pref)],
                stock,
                joints,
                z.compress(pack(price, attrs)) + z.flush(),
                f'{a.get("lossNumber") or 0},{a.get("leastPatchNumber") or 0},{a.get("minPurchaseNum") or 1}',
            )
        )
        n += 1
        if len(batch) >= 50000:
            con.executemany('INSERT INTO parts VALUES (?,?,?,?,?,?,?,?,?,?)', batch)
            batch = []
    con.executemany('INSERT INTO parts VALUES (?,?,?,?,?,?,?,?,?,?)', batch)
    return n


def pack(price: str | None, attrs: str | None) -> bytes:
    """One part's price breaks ('lo:price,...') + NUL + attributes JSON, before compression."""
    breaks = ','.join(
        f'{part.split(":")[0].split("-")[0]}:{part.split(":")[1]}' for part in (price or '').split(',') if ':' in part
    )
    return (breaks + '\0' + json.dumps(json.loads(attrs or '{}'), ensure_ascii=False, separators=(',', ':'))).encode()


def shared_dictionary(src: sqlite3.Connection, size: int = 32768) -> bytes:
    """Preset zlib dictionary: the most frequent attribute names and values (weighted by length) of a sample."""
    count = Counter()
    for (attrs,) in src.execute('SELECT attributes FROM jlc_components WHERE stock > 0 ORDER BY random() LIMIT 60000'):
        for k, v in json.loads(attrs or '{}').items():
            count[f'"{k}":'] += 1
            count[f'"{v}"'] += 1
    words = sorted(count, key=lambda w: count[w] * len(w), reverse=True)
    out, total = [], 0
    for w in words:
        b = w.encode()
        if total + len(b) > size:
            break
        out.append(b)
        total += len(b)
    return b''.join(reversed(out))  # zlib favours the dictionary's end: most frequent last


def download(url: str, target: Path | str) -> None:
    request = urllib.request.Request(url, headers={'User-Agent': 'pcbdc-parts-index'})
    with urllib.request.urlopen(request, timeout=300) as r, open(target, 'wb') as out:
        while chunk := r.read(1 << 20):
            out.write(chunk)


def extract(volumes: Sequence[Path | str], target: Path | str) -> None:
    """Stream-inflate the one deflated member of the jlcparts split zip (volumes in order); checks CRC and size."""
    with open(volumes[-1], 'rb') as f:
        tail = f.read()
    eocd = tail.rfind(b'PK\x05\x06')
    cd_offset = struct.unpack('<I', tail[eocd + 16 : eocd + 20])[0]
    method, crc, compressed, size = struct.unpack('<H4xIII', tail[cd_offset:][10:28])
    if method != 8:
        raise ValueError('Unsupported jlcparts archive compression')

    def chunks():
        for volume in volumes:
            with open(volume, 'rb') as f:
                while block := f.read(1 << 20):
                    yield block

    stream, buffer = chunks(), b''
    while len(buffer) < 4096:
        buffer += next(stream)
    if buffer[:4] != b'PK\x07\x08' or buffer[4:8] != b'PK\x03\x04':
        raise ValueError('Unexpected jlcparts archive layout')
    name_len, extra_len = struct.unpack('<HH', buffer[30:34])
    pending, remaining = buffer[4 + 30 + name_len + extra_len :], compressed
    inflate, check, written = zlib.decompressobj(-15), 0, 0
    with open(Path(target).with_suffix('.tmp'), 'wb') as out:
        while remaining > 0:
            block = pending[:remaining]
            remaining -= len(block)
            data = inflate.decompress(block)
            check, written = zlib.crc32(data, check), written + len(data)
            out.write(data)
            pending = next(stream, b'') if remaining > 0 else b''
        data = inflate.flush()
        check, written = zlib.crc32(data, check), written + len(data)
        out.write(data)
    if check != crc or written != size:
        raise ValueError('jlcparts archive CRC/size mismatch')
    Path(target).with_suffix('.tmp').replace(target)


# ---- Part 7: parsing helpers (parts of a board source, BOM files, text tables) ----


def built_board(name: str) -> Board:
    """The board `name` of the current project, built from its source (run inside a project or set PCBDC_PROJECT)."""
    from pcbdc.project import Project

    project = Project.open()
    with project.activate():
        return project.module(name).build()


def hand_placed(component: Component) -> bool:
    """Whether the assembly house does not place this part: excluded from the BOM or marked for hand assembly."""
    return bool(component.exclude_from_bom or (component.procurement or {}).get('kind') == 'hand_assembly')


def board_rows(spec: str) -> tuple[list[Report], int]:
    """The parts of 'BOARD[@POPULATION][*COUNT]' for costing: ([row per part of that population], count)."""
    name, _, count = spec.partition('*')
    name, _, population = name.partition('@')
    rows = []
    for ref, c in built_board(name).components.items():
        if c.population is not None and c.population != population:
            continue
        proc = c.procurement or {}
        rows.append(
            dict(
                board=name,
                ref=ref,
                value=c.value,
                module=c.module or '(none)',
                footprint=c.footprint,
                excluded=hand_placed(c),
                lcsc=lcsc_code(proc),
                mpn=proc.get('mpn'),
            )
        )
    return rows, int(count or 1)


def sourced_parts(board: str) -> list[Report]:
    """The assembled parts of a board, every population, with what the source says about buying each."""
    rows = []
    for ref, c in built_board(board).components.items():
        if hand_placed(c):
            continue
        proc = c.procurement or {}
        rows.append(
            dict(
                board=board,
                ref=ref,
                value=c.value,
                footprint=c.footprint,
                **{k: proc.get(k) for k in ('lcsc', 'jlc_class', 'mpn', 'datasheet', 'note')},
            )
        )
    return rows


def lcsc_code(proc: Mapping[str, Any]) -> str | None:
    """LCSC code of a part's procurement record: lcsc=, a JLC/LCSC URL in the datasheet, or a C-number in the note."""
    if proc.get('lcsc'):
        return str(proc['lcsc']).upper()
    for field in ('datasheet', 'note'):
        m = re.search(r'(?:partdetail/|lcsc\.com/product-detail/[^ ]*_|\b)(C\d{3,9})\b', proc.get(field) or '')
        if m:
            return m.group(1).upper()
    return None


def bom_lines(path: Path | str) -> list[tuple[str, str, str]]:
    """[(designators, comment, lcsc)] from a JLCPCB BOM CSV or a JLCPCB BOM-tool export (.xls/.xlsx)."""
    path = Path(path)
    if path.suffix.lower() in ('.xls', '.xlsx'):
        rows = read_xlsx(path)
        hdr = next(i for i, r in enumerate(rows) if r.get('A') == 'Designator')
        cols = {v: k for k, v in rows[hdr].items()}
        matched = [k for v, k in cols.items() if v.strip() == 'JLCPCB Part #']
        col = matched[-1]  # the matched part (order information), not the uploaded column
        return [(r['A'], r.get(cols.get('Comment'), ''), r.get(col, '')) for r in rows[hdr + 1 :] if r.get('A')]
    rows = list(csv.DictReader(path.open(newline='', encoding='utf-8-sig')))
    k = next(c for c in rows[0] if 'lcsc' in c.lower() or 'jlcpcb part' in c.lower())
    return [(r['Designator'], r.get('Comment', ''), r[k]) for r in rows]


def read_xlsx(path: Path | str) -> list[dict[str, str]]:
    """Rows of the first sheet of an .xlsx file as {column letter: text}."""
    import xml.etree.ElementTree as ET
    import zipfile

    ns = '{http://schemas.openxmlformats.org/spreadsheetml/2006/main}'
    z = zipfile.ZipFile(path)
    ss = (
        [
            ''.join(t.text or '' for t in si.iter(ns + 't'))
            for si in ET.fromstring(z.read('xl/sharedStrings.xml')).iter(ns + 'si')
        ]
        if 'xl/sharedStrings.xml' in z.namelist()
        else []
    )
    sheet = sorted(n for n in z.namelist() if n.startswith('xl/worksheets/sheet'))[0]
    out = []
    for row in ET.fromstring(z.read(sheet)).iter(ns + 'row'):
        cells = {}
        for c in row.iter(ns + 'c'):
            col = re.match(r'[A-Z]+', c.get('r')).group()
            v = c.find(ns + 'v')
            cells[col] = (
                (ss[int(v.text)] if c.get('t') == 's' else v.text)
                if v is not None
                else ''.join(t.text or '' for t in c.iter(ns + 't'))
            )
        out.append(cells)
    return out


def brief(r: sqlite3.Row | Mapping[str, Any], qty: int) -> list[Any]:
    """One part as a row of the BRIEF columns, priced for `qty` placements."""
    p = unit_price(r['price'], order_qty(r, qty)) if r['price'] else None
    return [code(r), r['class'], r['mfr'][:28], r['package'][:18], r['stock'], money(p), describe(r)[:70]]


def table(rows: Sequence[Sequence[Any]], cols: Sequence[str]) -> None:
    """Print rows under the column titles, columns padded to their widest cell."""
    if not rows:
        print('  (none)')
        return
    w = [max(len(str(c)), *(len(str(r[i])) for r in rows)) for i, c in enumerate(cols)]
    print('  ' + '  '.join(str(c).ljust(w[i]) for i, c in enumerate(cols)))
    for r in rows:
        print('  ' + '  '.join(str(v).ljust(w[i]) for i, v in enumerate(r)))


def money(v: float | None) -> str:
    return '-' if v is None else f'{v:.4f}' if v < 1 else f'{v:.2f}'


if __name__ == '__main__':
    sys.exit(main())
