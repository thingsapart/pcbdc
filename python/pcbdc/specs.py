# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Part cards: each selected part judged against what it must be (Board.part_spec), in the parts index.

A search that returns a part number has not chosen a part. A card says, before the choice, what kind of part it
must be (a `pick` function or a subcategory), its package and the ratings the design relies on. This file looks up
the part each card's references will be bought as (the selection database first, else the board source's LCSC code
or MPN), judges it line by line and writes a receipt that `pcbdc check` reads without the index:

    pcbdc parts verify BOARD...              # judge, print, write <project>/.cache/part-specs/BOARD.json
    from pcbdc.specs import verify, receipt_state
    found = verify(board, 'core', selections, con)      # {key, rows, ...}
    receipt_state(board, 'core', selections, root)      # {'state': 'fail' | 'pass' | ..., 'rows': [...]}

A line of a card is pass, fail or unverified: unverified when the catalogue record does not carry the field (read it
in the datasheet). A part whose subcategory is not the card's kind fails, whatever its numbers. A part that costs
more than PRICE_FACTOR times (and PRICE_FLOOR dollars more than) the median of the cheapest in-stock parts of its
subcategory and package that meet the same card carries an advisory price note: a choice to explain. The receipt
is current while the cards and the parts they resolve to are unchanged (`key`); the index itself is not part of
the key, so verify again after `pcbdc parts update` when the catalogue matters.

Parts
  1. The part each reference is bought as: identities
  2. Judging one part against its card: judge
  3. A board: verify, the receipt and its state
  4. The command line: verify_command
"""

from __future__ import annotations

import json
import statistics
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pcbdc import jlc
from pcbdc.pick import Condition, attribute_value, function, holds, parse_condition, verdict
from pcbdc.project import Project, assignment, digest

if TYPE_CHECKING:
    import argparse
    import sqlite3

    from pcbdc.board import Board, Report

PRICE_FACTOR = 3.0  # an advisory note above this multiple of the usual price of parts that meet the same card
PRICE_FLOOR = 0.05  # and only when it costs this much more per part (dollars): cents on a resistor are no finding
PRICE_SAMPLE = 5  # the cheapest in-stock parts meeting the card that make the usual price
PRICE_POOL = 2000  # the cheapest in-stock parts of the subcategory and package judged against the card for them
SCHEMA = 'pcbdc-part-specs/1'

# ---- Part 1: the part each reference is bought as ----


def identities(board: Board, name: str, selections: Mapping[str, Any] | None) -> dict[str, Report]:
    """{ref: {code, source}} for every ref a card names: the selection database's part (its LCSC code, else its MPN)
    when it assigns one, else the board source's LCSC code (jlc.lcsc_code) or MPN; code None when nothing names one."""
    parts = (selections or {}).get('parts', {})
    out = {}
    for item in board.intent.get('part_specs', ()):
        for ref in item['refs']:
            row = assignment(selections, name, ref, None) if selections and 'schema_version' in selections else None
            chosen = parts.get(row['part']) if row and row.get('part') else None
            if chosen:
                out[ref] = dict(code=chosen.get('lcsc') or chosen.get('mpn'), source='selections')
                continue
            proc = board.components[ref].procurement or {}
            out[ref] = dict(code=jlc.lcsc_code(proc) or proc.get('mpn') or None, source='source')
    return out


def key_of(board: Board, ids: Mapping[str, Report]) -> str:
    """What a receipt is current for: the cards and the part each ref resolves to."""
    return digest(dict(cards=board.intent.get('part_specs', []), parts={r: i['code'] for r, i in ids.items()}))


# ---- Part 2: judging one part against its card ----


def judge(row: Mapping[str, Any], card: Mapping[str, Any]) -> list[Report]:
    """One line per check of the card on a catalogue row: {what, status, said}. The kind first (function or
    subcategory), then the package, then each condition with the function's own conditions."""
    lines = []
    fn = None
    if card.get('function'):
        name, fn = function(card['function'])
        if fn.subcategories:
            ok = row['subcategory'] in fn.subcategories
            said = f'subcategory {row["subcategory"]!r}'
            said += '' if ok else f', not a {name}: {", ".join(fn.subcategories)}'
        else:  # not in the vocabulary: subcategory text, as `pick` reads it
            ok = card['function'].lower() in row['subcategory'].lower()
            said = f'subcategory {row["subcategory"]!r}' + ('' if ok else f' does not contain {card["function"]!r}')
        lines.append(dict(what='function ' + card['function'], status='pass' if ok else 'fail', said=said))
    if card.get('subcategory'):
        ok = card['subcategory'].lower() in row['subcategory'].lower()
        lines.append(dict(what='subcategory ' + card['subcategory'], status='pass' if ok else 'fail',
                          said=f'subcategory {row["subcategory"]!r}'))  # fmt: skip
    if card.get('package'):
        ok = holds(row['package'], Condition('package', '=', card['package']))
        lines.append(dict(what='package ' + card['package'], status='pass' if ok else 'fail',
                          said=f'package {row["package"]!r}'))  # fmt: skip
    own = [parse_condition(r) for r in (fn.require if fn else ())]
    for cond in [*own, *(parse_condition(c) for c in card['conditions'])]:
        lines.append(_condition(row, cond, fn))
    return lines


def _condition(row, cond, fn) -> Report:
    key = cond.field.lower()
    if key in ('package', 'mfr', 'manufacturer', 'subcategory'):
        found = (key, row[key])
    else:
        found = attribute_value(json.loads(row['attributes'] or '{}'), cond.field, fn)
    if found is None:
        return dict(what=str(cond), status='unverified', said='not in the catalogue record: read it in the datasheet')
    status, why = verdict(found[1], cond)
    return dict(what=str(cond), status=status, said=f'{found[0]} {found[1]}' + (f': {why}' if why else ''))


def price_note(
    con: sqlite3.Connection, row: Mapping[str, Any], card: Mapping[str, Any], placements: int
) -> Report | None:
    """An advisory note when the part costs more than PRICE_FACTOR times, and PRICE_FLOOR dollars more than, the
    median of the PRICE_SAMPLE cheapest in-stock parts of its subcategory and package that meet every line of the
    same card, of an economic class (Basic, Preferred) when it is one; None when it does not, no such part is found
    or a price is missing."""
    price = jlc.unit_price(row['price'], jlc.order_qty(row, placements))
    cls = 'econ' if row['class'] in ('Basic', 'Preferred') else 'any'  # an Extended peer adds a loading fee
    pool = jlc.search(con, ['p.sub=?', 'p.pkg=?'], [row['sub'], row['pkg']], placements, cls, 100, PRICE_POOL,
                      order='price')  # fmt: skip
    peers = [r for r in pool if all(line['status'] == 'pass' for line in judge(r, card))][:PRICE_SAMPLE]
    usual = [p for p in (jlc.unit_price(r['price'], jlc.order_qty(r, placements)) for r in peers) if p]
    if price is None or not usual:
        return None
    median = statistics.median(usual)
    if price <= PRICE_FACTOR * median or price - median <= PRICE_FLOOR:
        return None
    return dict(price=price, median=median, peers=[jlc.code(r) for r in peers],
                said=f'${price:.4f} each against ${median:.4f}, the median of the {len(usual)} cheapest in-stock '
                f'parts of its subcategory and package that meet the same card: check why it is worth it')  # fmt: skip


# ---- Part 3: a board ----


def verify(board: Board, name: str, selections: Mapping[str, Any] | None, con: sqlite3.Connection) -> Report:
    """The receipt of a board: {schema, board, key, index, rows}, one row per ref with a card: {ref, code, source,
    status (pass, fail, unverified), lines, price}. A ref whose part cannot be found in the index is unverified."""
    ids = identities(board, name, selections)
    count: dict[str, int] = {}
    for i in ids.values():
        count[i['code']] = count.get(i['code'], 0) + 1
    rows = []
    for card in board.intent.get('part_specs', ()):
        for ref in card['refs']:
            ident = ids[ref]
            found = jlc.get(con, ident['code']) if ident['code'] else []
            base = dict(ref=ref, code=ident['code'], source=ident['source'], reason=card['reason'])
            if not found:
                said = 'not in the parts index' if ident['code'] else 'no LCSC code or MPN to look up'
                missing = dict(what='identity', status='unverified', said=said)
                rows.append(dict(base, status='unverified', lines=[missing]))
                continue
            row = found[0]
            lines = judge(row, card)
            states = {line['status'] for line in lines}
            status = 'fail' if 'fail' in states else 'unverified' if 'unverified' in states else 'pass'
            rows.append(dict(base, lcsc=jlc.code(row), mpn=row['mfr'], subcategory=row['subcategory'],
                             package=row['package'], status=status, lines=lines,
                             price=price_note(con, row, card, count[ident['code']])))  # fmt: skip
    return dict(schema=SCHEMA, board=name, key=key_of(board, ids), index=jlc.index_meta(con).get('updated'), rows=rows)


def receipt_path(root: Path | str, name: str) -> Path:
    return Path(root) / '.cache' / 'part-specs' / f'{name}.json'


def receipt_state(board: Board, name: str, selections: Mapping[str, Any] | None, root: Path | str) -> Report:
    """{'state', 'rows'}: 'none' (the board has no card), 'missing' (never verified), 'stale' (cards or parts changed
    since), else the receipt's worst row status ('fail', 'unverified' or 'pass')."""
    if not board.intent.get('part_specs'):
        return dict(state='none', rows=[])
    path = receipt_path(root, name)
    if not path.exists():
        return dict(state='missing', rows=[])
    found = json.loads(path.read_text())
    if found.get('schema') != SCHEMA or found.get('key') != key_of(board, identities(board, name, selections)):
        return dict(state='stale', rows=[])
    states = {row['status'] for row in found['rows']}
    worst = 'fail' if 'fail' in states else 'unverified' if 'unverified' in states else 'pass'
    return dict(state=worst, rows=found['rows'])


def receipt_line(state: Report) -> str:
    """The line `pcbdc check` prints for a board with cards."""
    rows = state['rows']
    if state['state'] in ('missing', 'stale'):
        return f'part cards {state["state"]}: run pcbdc parts verify BOARD'
    counts = {s: sum(r['status'] == s for r in rows) for s in ('pass', 'fail', 'unverified')}
    priced = sum(1 for r in rows if r.get('price'))
    return (f'part cards: {counts["pass"]} pass, {counts["fail"]} fail, {counts["unverified"]} unverified'
            + (f', {priced} price note' + 's' * (priced > 1) if priced else ''))  # fmt: skip


# ---- Part 4: the command line ----


def verify_command(a: argparse.Namespace) -> int:
    """`pcbdc parts verify BOARD... [--json]`: judge every card, print one line per ref and per failing or unverified
    line, write the receipts. Exit status 1 when a card fails."""
    project = Project.open()
    selections = json.loads(project.selections.read_text()) if project.selections.exists() else None
    con = jlc.connect()
    failed = False
    out = {}
    with project.activate():
        for name in a.names:
            board = project.module(name).build()
            found = verify(board, name, selections, con)
            path = receipt_path(project.root, name)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(found, indent=1) + '\n')
            out[name] = found
            failed |= any(r['status'] == 'fail' for r in found['rows'])
            if not a.json:
                _print(name, found, path)
    if a.json:
        print(json.dumps(out, indent=1))
    return 1 if failed else 0


def _print(name: str, found: Report, path: Path) -> None:
    if not found['rows']:
        print(f'{name}: no part cards (Board.part_spec)')
    for row in found['rows']:
        print(f'{name} {row["ref"]}: {row["status"]} {row.get("lcsc") or row["code"] or "-"} '
              f'{row.get("mpn") or ""} [{row["source"]}]')  # fmt: skip
        for line in row['lines']:
            if line['status'] != 'pass':
                print(f'    {line["status"]} {line["what"]}: {line["said"]}')
        if row.get('price'):
            print(f'    price note: {row["price"]["said"]}')
    print(f'-> {path}')

