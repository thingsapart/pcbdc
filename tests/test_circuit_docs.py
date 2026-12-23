# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The circuit documentation cannot rot (docs/circuit/*.md, fixture circuit_docs_fixture.py).

- Every ```python block of the docs is preceded by `<!-- example: NAME -->` and equals the region NAME of the
  fixture or of this file (lines between `# [NAME]` and `# [/NAME]`, dedented), which runs here.
- Every block preceded by `<!-- output: NAME -->` shows lines of what OUTPUTS[NAME]() really prints: each shown
  line, with `...` standing for omitted text, occurs in the output in order; a line `...` alone omits lines.
- Every ```sh block is preceded by `<!-- command: NAME -->` and runs (its -o directory redirected to a temporary
  one), unless it is one of UNRUN.
- The generated tables of reference.md equal what the registries give now, and every registered contract, device
  kind, Spec extension, evaluator, report section, mode expectation and system expectation is documented.

    PYTHONPATH=python python3 tests/test_circuit_docs.py --update     # rewrite the generated tables of reference.md
"""
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock
import inspect
import io
import json
import os
import re
import shlex
import sys
import tempfile
import textwrap
import unittest

from pcbdc import circuit
from pcbdc.circuit import Evidence, modes, nmos, spec, report, system as systems, testing
from pcbdc.circuit.__main__ import main as cli
from pcbdc.circuit.testing import model, refit, remove, set_value, strip_evidence
from pcbdc import pin_plan
from pcbdc.compiler import compile_design
from pcbdc.project import Project

ROOT = Path(__file__).parent
DOCS = ROOT.parent / 'docs' / 'circuit'
PROJECT = Project.open(ROOT / 'project')
FIXTURE = PROJECT.module('circuit_docs_fixture')
OPTIONS = PROJECT.module('circuit_option_fixture')          # the guide's boards configured after assembly
SOURCES = (Path(FIXTURE.__file__), Path(OPTIONS.__file__), Path(__file__))
MODELS = {'KICAD10_3DMODEL_DIR': os.environ.get('KICAD10_3DMODEL_DIR', tempfile.gettempdir())}
UNRUN = {   # shell lines the docs show but this test does not run: the test suite itself
    "PYTHONPATH=python python3 -m unittest discover -s tests -p 'test_circuit*.py'",
    'PYTHONPATH=python python3 tests/test_circuit_docs.py --update',
}


def regions():
    found = {}
    for path in SOURCES:
        lines = path.read_text().splitlines()
        for i, line in enumerate(lines):
            start = re.fullmatch(r'\s*# \[([\w-]+)\]', line)
            if start:
                end = next(j for j in range(i + 1, len(lines)) if lines[j].strip() == f'# [/{start[1]}]')
                found[start[1]] = textwrap.dedent('\n'.join(lines[i + 1:end])).strip()
    return found


def blocks(path):
    """[(marker kind or None, name, fence language, body)] of a markdown file."""
    text, out = path.read_text(), []
    for match in re.finditer(r'(?:<!-- (example|output|command): ([\w-]+) -->\n)?```(\w*)\n(.*?)\n```', text, re.S):
        out.append((match[1], match[2], match[3], match[4]))
    return out


def printed(function, *args, **kwargs):
    buffer = io.StringIO()
    with redirect_stdout(buffer):
        function(*args, **kwargs)
    return buffer.getvalue()


def shown(case, block, output, where):
    """Assert that every line the docs show occurs in the output, in order."""
    lines, at = output.splitlines(), 0
    for line in block.splitlines():
        if line.strip() in ('...', '…', ''):
            continue
        pieces = [p.strip() for p in line.split('...') if p.strip()]
        for k in range(at, len(lines)):
            column = 0
            for piece in pieces:
                column = lines[k].find(piece, column)
                if column < 0:
                    break
                column += len(piece)
            if column >= 0:
                at = k + 1
                break
        else:
            case.fail(f'{where}: shown line not in the output (in order): {line!r}\n--- output:\n{output}')


def rows_text(rows):
    return ''.join(f"{row['status']:10} {row['id']}  {row['reason']}\n" for row in rows)


def compiled(board_build):
    with mock.patch.object(FIXTURE, 'build', board_build), mock.patch.dict(os.environ, MODELS):
        return compile_design('circuit_docs_fixture', project=PROJECT.root)[0]


def swap(data, ref, a, b):
    """Exchange the nets of two pads of a compiled design, as a routing run's pin swap does."""
    c = next(c for c in data['components'] if c['reference'] == ref)
    pads = {data['pads'][i]['number']: i for i in range(c['first_pad'], c['first_pad'] + c['pad_count'])}
    return pin_plan.apply(data, {pads[a]: pads[b], pads[b]: pads[a]})


def routed():
    """The quick-start board compiled as it is today, then pin-swapped as a routing run may (R1 pads 1, 2)."""
    return swap(compiled(FIXTURE.build), 'R1', '1', '2')


def section(markdown, title):
    return markdown.split(f'## {title}\n', 1)[1].split('\n## ', 1)[0]


def _whatif_markdown():
    data = report.collect(FIXTURE.main(), substitute={'Q1': FIXTURE.PARTS['NFET-3']})
    return report.markdown(data)


def _maps():
    with tempfile.TemporaryDirectory() as directory:
        FIXTURE.main().circuit.export_maps(directory)
        return (Path(directory) / 'circuit_docs_main-control-map.h').read_text()


def _overlay_wiring():
    data = report.collect(FIXTURE.overlay(FIXTURE.build()), designs={'circuit_docs_fixture': routed()})
    return section(report.markdown(data), 'Wiring')


SUPPORT = PROJECT.module('circuit_support_fixture')     # datasheets.md

# [ds-part]
from pcbdc.circuit import Evidence, bypass, ic, port, series
from pcbdc.functions import Part

EV_BUCK = Evidence('Maker', 'BUCK-1', 'QFN-16', source='BUCK-1 datasheet rev B: 4 pinning, 8.2 component values',
                   reviewed='A. Reviewer 2026-12-01', checked=('pads', 'electrical'))
BUCK = Part('BUCK-1', 'Interop:Quad', (1, 2, 3, 4), untyped=(1, 2, 3, 4), device=ic(
    dict(vin=port(1, 'supply'), lx=port(2, 'analog'), fb=port(3, 'analog'), gnd=port(4, 'ground')), evidence=EV_BUCK,
).needing(
    bypass('vin', to='gnd', farads=(4.7e-6, None), name='cin', within_mm=2.0,
           source='8.2: CIN at least 4.7 uF, close to VIN (2 mm: project limit)'),
    series('lx', 'fb', kind='link', value=(2.64e-6, 3.96e-6), props=dict(ohms=(None, 0.25), i_max=(1.5, None)),
           name='lx', unless=('fb', 'gnd'), source='8.2: 3.3 uH +-20 %, DCR <= 250 mohm, Isat >= 1.5 A'),
    bypass('fb', to='gnd', farads=(3.76e-6, 5.64e-6), name='cout', unless=('fb', 'gnd'), beside='lx', within_mm=1.6,
           source='8.2: COUT 4.7 uF +-20 % at the inductor output (1.6 mm: project limit)'),
))
# [/ds-part]

# [ds-copper]
COUT = bypass('fb', to='gnd', farads=(3.76e-6, 5.64e-6), name='cout', within_mm=1.6, path_mm=4.0, loop_nh=3.0,
              source='8.2, 9.1 layout: COUT at the inductor output, short and wide (4 mm, 3 nH: project limits)')
# [/ds-copper]


def _support_rows():
    board = SUPPORT.build(values={'C1': '10nF'}, omit=('C4',))
    return rows_text(r for r in board.circuit_report() if r['id'].startswith('circuit:support:'))


OUTPUTS = {
    'ds-rows': _support_rows,
    'qs-pass': lambda: printed(FIXTURE.show, FIXTURE.build()),
    'qs-fail': lambda: printed(FIXTURE.show, FIXTURE.build(mistake=True)),
    'guide-rows': lambda: printed(FIXTURE.show, FIXTURE.main()),
    'guide-gaps': lambda: section(report.markdown(report.collect(FIXTURE.main())), 'Evidence gaps'),
    'guide-system': lambda: rows_text(FIXTURE.system().findings()),
    'guide-maps': _maps,
    'guide-modes': lambda: section(report.markdown(report.collect(FIXTURE.main())), 'modes'),
    'guide-whatif': lambda: section(_whatif_markdown(), 'Substitution'),
    'guide-wiring': _overlay_wiring,
    'guide-points': lambda: section(report.markdown(report.collect(OPTIONS.build())), 'points'),
    'guide-supplies': lambda: rows_text(FIXTURE.supplies().circuit_report()),
}


def run_command(line):
    """Run `python -m pcbdc.circuit ...` in the fixture project; returns what it prints."""
    words = shlex.split(line)
    assert words[:3] == ['python', '-m', 'pcbdc.circuit'], line
    args = words[3:]
    with tempfile.TemporaryDirectory() as directory, mock.patch.dict(os.environ, dict(PCBDC_PROJECT=str(PROJECT.root))):
        if '-o' in args:
            args[args.index('-o') + 1] = directory
        else:
            args += ['-o', directory]
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            status = cli(args)
        return buffer.getvalue() + f'exit status {status}\n'


# Mutation tests as the guide shows them.

# [guide-flips]
from pcbdc.circuit.testing import flips, swap_pads, rewire
from pcbdc.circuit.system import on


class Mutations(unittest.TestCase):
    def test_exchanged_drain_and_source_fail(self):
        flips(self, FIXTURE.build, swap_pads('Q1', '2', '3'), 'circuit:open-drain-pulldown:Q1',
              to='fail', says=('drain and source are exchanged', 'body diode'))

    def test_a_fed_spare_sensor_fails(self):
        flips(self, FIXTURE.system, on('probe', rewire('U8.1', 'S_VDD')), 'system:unit:not-fed:spare-unpowered',
              to='fail', says=('U8',))
# [/guide-flips]


# What an unverified row says, for the table of the guide: (board, mutation, row, words of its reason).
NFET_UNREVIEWED = nmos(g=1, s=2, d=3, evidence=Evidence('Maker', 'NFET-1', 'SOT-23', source='a forum post'))
LSW_BARE = circuit.ic(dict(vin=circuit.port(1, 'supply'), gnd=circuit.port(2, 'ground'), vout=circuit.port(4, 'supply'),
                           en=circuit.port(3, 'input', supply='vin', vih=1.2, vil=0.4, leak_ua=1)), evidence=FIXTURE.EV_SWITCH)
QS, ODP = FIXTURE.build, 'circuit:open-drain-pulldown:Q1'
MESSAGES = [
    (QS, model('Q1'), ODP, "Q1 has no device model: declare board.device('Q1', nmos(...))"),
    (QS, refit('Q1'), ODP, "Q1: no fitted part declared: state it with board.sourcing('Q1', manufacturer=..., mpn=...)"),
    (QS, refit('Q1', mpn='NFET-9'), ODP, 'Q1: fitted NFET-9; evidence is for NFET-1: re-review pads, electrical, mechanical, or claim the model for the fitted part with evidence.also(...)'),
    (QS, strip_evidence('Q1'), ODP, 'Q1: the device model has no evidence: give the device evidence=Evidence(...) for the part fitted'),
    (QS, strip_evidence('Q1', 'pads'), ODP, 'Q1: pads not checked for NFET-1'),
    (QS, model('Q1', NFET_UNREVIEWED), ODP, 'Q1: evidence for NFET-1 is not reviewed'),
    (FIXTURE.main, None, 'circuit:pin-on:U3.irq', 'U3 pad 5: pad map open (RADIO-A data; RADIO-B datasheet not obtained)'),
    (FIXTURE.main, None, 'circuit:mode:radio:margin:U1.rx', 'U3: electrical not checked for RADIO-B'),
    (FIXTURE.main, set_value('R2', 'tbd'), 'circuit:pull:Q1.g', 'R2: resistance is not known: state ohms= in its device model'),
    (FIXTURE.main, model('Q1', nmos(g=1, s=2, d=3, vgs_th=(1.5, 3.0), vgs_on=4.5, rds_on=2.0, coss=60e-12, evidence=FIXTURE.EV_NFET)),
     'circuit:mode:reset:on:Q1', 'Q1: Vgs 3.3 V lies between the threshold minimum 1.5 V and vgs_on 4.5 V: neither off nor fully on'),
    (FIXTURE.main, model('U2', LSW_BARE), 'circuit:mode:run:rise:LOAD_EN', 'U2.en: c_in is not stated: state c_in= in port(...) of the device model of U2'),
    (FIXTURE.main, model('U2', LSW_BARE), 'circuit:height:lid', "U2 (at (38, 6), origin only) can lie in lid and has no height"),
    (FIXTURE.main, None, 'circuit:mode:reset:preconditions', 'Mode reset rests on preconditions the hardware cannot show'),
]


FAILS = [(FIXTURE.main, remove('R2'), 'circuit:mode:reset:on:Q1', 'EN_N floats (it controls Q1)')]


def reason(build, mutation, id):
    board = build()
    netlist = board.circuit.netlist()
    rows = {row['id']: row for row in circuit.evaluate(mutation(netlist) if mutation else netlist, board.intent)}
    return rows[id]


# Generated tables of reference.md, from the registries.

def _param(name, p):
    kind = f'[{p.kind}]' if p.many else p.kind
    kind += f' {" or ".join(map(str, p.choices))}' if p.choices else ''
    kind += f', {p.rail} rail' if p.rail else ''
    return f'`{name}` {kind}' if p.required else f'`{name}={p.default!r}` {kind}'


def generated():
    contracts = ['| Contract | Family | Parameters, in positional order | Default class | Row id |', '|---|---|---|---|---|']
    for name, c in sorted(spec.CONTRACTS.items(), key=lambda kv: (kv[1].family, kv[0])):
        contracts.append(f'| `{name}` | {c.family} | ' + ', '.join(_param(k, p) for k, p in c.params.items()) +
                         f' | {c.cls} | `circuit:{name.replace("_", "-")}:<{"+".join(c.subject)}>` |')
    kinds = ['| Kind | Roles (word in diagnostics) | Pads claim needed |', '|---|---|---|']
    for name, k in sorted(spec.KINDS.items()):
        roles = ', '.join(f'`{r}` ({w})' for r, w in k.roles.items()) if k.roles else 'named by each device'
        symmetric = 'depends on the device' if callable(k.symmetric) else 'no' if k.symmetric else 'yes'
        kinds.append(f'| `{name}` | {roles} | {symmetric} |')
    registries = ['| Registry | Names |', '|---|---|']
    for label, table in (('evaluator (intent key)', spec.EVALUATORS), ('extension (`board.circuit.NAME`)', spec.EXTENSIONS),
                         ('report section', spec.REPORT_SECTIONS), ('behaviour helper (`plugins.behaviour_helper`)', spec.BEHAVIOURS)):
        registries.append(f'| {label} | ' + ', '.join(f'`{n}`' for n in sorted(table)) + ' |')
    registries.append('| mode expectation (`m.expect.NAME`; `preconditions` comes from `m.assume`) | ' +
                      ', '.join(f'`{n}`' for n in modes._EXPECT if n != 'preconditions') + ' |')
    registries.append('| system expectation (`system.expect.NAME`) | ' + ', '.join(f'`{n}`' for n in systems._CHECKS) + ' |')
    return {'contracts': '\n'.join(contracts), 'kinds': '\n'.join(kinds), 'registries': '\n'.join(registries)}


def _generated_in(text):
    return {name: body.rstrip('\n') for name, body in re.findall(r'<!-- generated: (\w+) -->\n(.*?)<!-- /generated -->', text, re.S)}


def update():
    path = DOCS / 'reference.md'
    text = path.read_text()
    for name, table in generated().items():
        text = re.sub(rf'(<!-- generated: {name} -->\n).*?(<!-- /generated -->)', lambda m: m[1] + table + '\n' + m[2], text, flags=re.S)
    path.write_text(text)


class Docs(unittest.TestCase):
    files = sorted(DOCS.glob('*.md'))

    def test_tiers_exist_and_state_their_subject(self):
        self.assertEqual([p.name for p in self.files],
                         ['README.md', 'agents.md', 'datasheets.md', 'guide.md', 'internals.md', 'quick-start.md', 'reference.md'])
        for path in self.files:
            if path.name != 'README.md':
                self.assertRegex(path.read_text().splitlines()[2], r'^This (document|guide|reference) ', path.name)
        budget = {'quick-start.md': 120, 'guide.md': 570}
        for name, lines in budget.items():
            self.assertLessEqual(len((DOCS / name).read_text().splitlines()), lines, name)

    def test_python_blocks_are_the_examples_that_run(self):
        found, used = regions(), set()
        for path in self.files:
            for kind, name, language, body in blocks(path):
                if language == 'python':
                    self.assertEqual(kind, 'example', f'{path.name}: python block without <!-- example: NAME -->:\n{body[:200]}')
                    self.assertIn(name, found, f'{path.name}: no region {name}')
                    self.assertEqual(body.strip(), found[name], f'{path.name}: block {name} differs from its region')
                    used.add(name)
        self.assertEqual(set(found) - used, set(), 'regions no doc shows')

    def test_outputs_are_real(self):
        cache = {}
        for path in self.files:
            for kind, name, language, body in blocks(path):
                if kind == 'output':
                    if f'<!-- command: {name} -->' in path.read_text():
                        continue                                    # a command's output: test_commands_run
                    self.assertIn(name, OUTPUTS, f'{path.name}: unknown output {name}')
                    cache.setdefault(name, OUTPUTS[name]())
                    shown(self, body, cache[name], f'{path.name} output {name}')

    def test_commands_run(self):
        for path in self.files:
            for kind, name, language, body in blocks(path):
                if language not in ('sh', 'bash', 'shell'):
                    continue
                if kind != 'command':
                    self.assertTrue(set(body.splitlines()) <= UNRUN, f'{path.name}: shell block that does not run:\n{body}')
                    continue
                for line in body.splitlines():
                    output = run_command(line)
                    expected = re.search(rf'<!-- command: {name} -->\n```\w*\n.*?\n```\n+<!-- output: {name} -->\n```\w*\n(.*?)\n```',
                                         path.read_text(), re.S)
                    if expected:
                        shown(self, expected[1], output, f'{path.name} command {name}')

    def test_reference_tables_are_generated_from_the_registries(self):
        text = (DOCS / 'reference.md').read_text()
        self.assertEqual(_generated_in(text), generated(), 'run: PYTHONPATH=python python3 tests/test_circuit_docs.py --update')

    def test_reference_documents_every_registered_name(self):
        text = (DOCS / 'reference.md').read_text()
        hand = re.sub(r'<!-- generated: \w+ -->.*?<!-- /generated -->', '', text, flags=re.S)    # outside generated tables
        names = [*spec.CONTRACTS, *spec.KINDS, *spec.EXTENSIONS, *spec.EVALUATORS, *spec.REPORT_SECTIONS, *spec.BEHAVIOURS,
                 *modes._EXPECT, *systems._CHECKS,
                 *(n for n, f in inspect.getmembers(testing, inspect.isfunction) if f.__module__ == testing.__name__ and not n.startswith('_')),
                 'reverse_map', 'move_joint', 'reorient', 'on', 'move', 'to_side', 'package', 'substitute']
        for name in names:
            self.assertRegex(hand, rf'[`.]{name}[(`.]', f'reference.md does not describe {name} outside the generated tables')

    def test_unverified_messages_of_the_guide(self):
        guide = (DOCS / 'guide.md').read_text()
        for build, mutation, id, words in MESSAGES:
            found = reason(build, mutation, id)
            self.assertIn(found['status'], ('unverified',), (id, found['reason']))
            self.assertIn(words, found['reason'])
            self.assertIn(words.replace('|', '\\|'), guide, f'guide.md lacks the message: {words}')
        for build, mutation, id, words in FAILS:
            found = reason(build, mutation, id)
            self.assertEqual(found['status'], 'fail', found['reason'])
            self.assertIn(words, found['reason'])
            self.assertIn(words, guide)


if __name__ == '__main__':
    if sys.argv[1:] == ['--update']:
        update()
    else:
        unittest.main()
