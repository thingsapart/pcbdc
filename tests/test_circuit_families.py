# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The further contract families and the analog device kinds on their fixture (pcbdc/circuit/contracts: power, logic,
timing, access; kinds/analog.py; docs/circuit/internals.md 5 catalogue, 13)."""

import json
import os
import tempfile
import unittest
from collections import defaultdict
from functools import reduce
from pathlib import Path
from unittest import mock

from pcbdc import circuit
from pcbdc.board import DesignError
from pcbdc.circuit import Device, connector, crystal, diode, ic, nmos, port, regulator, spec, tvs
from pcbdc.circuit.contracts import BASELINE
from pcbdc.circuit.testing import flips, model, refit, remove, rewire, set_value, strip_evidence, swap_pads
from pcbdc.compiler import compile_design
from pcbdc.project import Project

PROJECT = Project.open(Path(__file__).parent / 'project')
FIXTURE = PROJECT.module('circuit_families_fixture')
build, ev, IO, OUT = FIXTURE.build, FIXTURE.ev, FIXTURE.IO, FIXTURE.OUT
# The contracts of pcbdc/circuit/contracts.py that tests/test_circuit_contracts.py mutates on the switch fixture
# (its basic, switching, protection and passive sections). Every other contract of that file is covered here, on
# the families fixture: a new contract has to be mutated in one of the two files. The supply integrity section is
# mutated in tests/test_circuit_supply_integrity.py, switching supplies and charging in tests/test_circuit_converters.py.
ELSEWHERE = {
    *('pin_pool', 'population_pin_on', 'linear_supply_range', 'switching_supply_range', 'charge_limits'),
    *('path', 'no_path', 'pin_on', 'not_fitted', 'part_evidence'),
    *('open_drain_pulldown', 'low_side_switch', 'high_side_switch', 'bidirectional_isolation'),
    *('reverse_polarity', 'diode_orientation', 'clamp'),
    *('pull', 'series_element', 'divider'),
}


def families():
    """{name: contract} of the contracts this file covers."""
    return {
        name: contract
        for name, contract in spec.CONTRACTS.items()
        if contract.check.__module__ == 'pcbdc.circuit.contracts' and name not in ELSEWHERE
    }


EVIDENCE = (BASELINE,)
OR, IDEAL, SHIFT, FLYBACK, RATING = (
    'circuit:supply-or:VSYS',
    'circuit:ideal-diode:Q1',
    'circuit:level-shifter:Q2',
    'circuit:flyback:D3',
    'circuit:clamp-rating:D4',
)
RC, FEEDBACK, DECOUPLED, TERMINATION, CRYSTAL = (
    'circuit:rc-time:RESET_N',
    'circuit:feedback-voltage:U1',
    'circuit:decoupled:U1',
    'circuit:termination:R12',
    'circuit:crystal-load:Y1',
)
LEVELS, PAIR, I2C, ACCESS = (
    'circuit:levels:UART_TX',
    'circuit:levels:sda-pair',
    'circuit:i2c-bus:SDA+SCL',
    'circuit:test-access:RESET_N',
)
PORTS = (LEVELS, PAIR, I2C)


def both(*mutations):
    return lambda netlist: reduce(lambda changed, mutation: mutation(changed), mutations, netlist)


def suppressor(**props):
    return tvs(a=2, k=1, evidence=ev('TVS-1'), **props)


def buck(**props):
    return regulator(
        dict(vin=port(1, 'supply', abs_max=16), gnd=port(2, 'ground'), out=port(3, 'supply'), fb=port(4, 'input')),
        feedback='fb',
        evidence=ev('BUCK-1'),
        **props,
    )


def codec(**ports):
    return ic(
        {
            **dict(
                clk=port(1, 'input', **IO),
                rx=port(2, 'input', **IO),
                sda=port(3, 'open_drain', vol=(0.4, 3e-3), **IO),
                scl=port(4, 'input', **IO),
            ),
            **ports,
        },
        evidence=ev('CODEC-1'),
    )


def processor(**ports):
    return ic(
        {
            **dict(
                clk=port(1, 'push_pull', **OUT),
                tx=port(2, 'push_pull', **OUT),
                sda=port(3, 'tristate', **{**IO, **OUT}),
                scl=port(4, 'tristate', **{**IO, **OUT}),
            ),
            **ports,
        },
        evidence=ev('MCU-1'),
    )


# (mutation, row, new status, words of its reason, other rows that change): the mistake a board makes, then what is missing in part data
MATRIX = [
    # OR-ed sources and the ideal diode: a reversed diode feeds one source into the other
    (
        swap_pads('D2', 1, 2),
        OR,
        'fail',
        (
            'D2 anode (pad 1) is on VSYS, expected VBAT',
            'anode and cathode are exchanged',
            'VBUS conducts to VBAT: D1 (pad 1 -> 2, VSYS), D2 (pad 1 -> 2, VBAT)',
        ),
        (),
    ),
    (swap_pads('D1', 1, 2), OR, 'fail', ('D1 anode (pad 1) is on VSYS, expected VBUS', 'VBAT conducts to VBUS'), ()),
    (model('D1'), OR, 'unverified', ("D1 has no device model: declare board.device('D1', diode(...))",), EVIDENCE),
    (model('D2'), OR, 'unverified', ("board.device('D2', diode(...))",), EVIDENCE),
    (
        model('D2', nmos(g=1, s=2, d=1, evidence=ev('SCHOTTKY-1'))),
        OR,
        'fail',
        ('D2 source (pad 2) is on VSYS, expected VBAT',),
        (),
    ),
    (
        swap_pads('Q1', 2, 3),
        IDEAL,
        'fail',
        (
            'Q1 drain (pad 3) is on VPROT, expected VIN',
            'drain and source are exchanged',
            'VPROT still conducts to VIN through the body diode (Q1 pad 3 -> pad 2)',
        ),
        (),
    ),
    (rewire('Q1.1', 'GND'), IDEAL, 'fail', ('Q1 gate (pad 1) is on GND, expected ID_GATE',), ()),
    (model('Q1'), IDEAL, 'unverified', ("board.device('Q1', diode(...))",), EVIDENCE),
    # single-FET level shifter: the gate belongs on the low rail
    (rewire('Q2.1', '5V'), SHIFT, 'fail', ('Q2 gate (pad 1) is on 5V, expected 3V3',), ()),
    (
        swap_pads('Q2', 2, 3),
        SHIFT,
        'fail',
        ('source and drain are exchanged', 'SIG_H still conducts to SIG_L through the body diode (Q2 pad 2 -> pad 3)'),
        (),
    ),
    (remove('R3'), SHIFT, 'fail', ('No resistor-only connection between SIG_H and 5V',), ()),
    (remove('R2'), SHIFT, 'fail', ('No resistor-only connection between SIG_L and 3V3',), ()),
    (model('Q2', FIXTURE.DEVICES['Q1']), SHIFT, 'fail', ('Q2 is modelled as pmos; the contract needs nmos',), ()),
    # flyback diode
    (
        swap_pads('D3', 1, 2),
        FLYBACK,
        'fail',
        (
            'D3 cathode (pad 2) is on COIL, expected 12V',
            'cathode and anode are exchanged',
            'No path conducts from COIL to 12V',
        ),
        (),
    ),
    (rewire('D3.1', 'GND'), FLYBACK, 'fail', ('D3 anode (pad 1) is on GND, expected COIL',), ()),
    (
        rewire('K1.1', 'VIN'),
        FLYBACK,
        'fail',
        ('K1 has none of 1, 2 on 12V: pad (pad 1) is on VIN; pad (pad 2) is on COIL',),
        (),
    ),
    (rewire('K1.2', 'RELAY'), FLYBACK, 'fail', ('K1 has none of 1, 2 on COIL',), ()),
    (model('D3'), FLYBACK, 'unverified', ("board.device('D3', diode(...))",), EVIDENCE),
    # suppressor ratings
    (
        model('D4', suppressor(v_r=3.3, v_clamp=11.0)),
        RATING,
        'fail',
        (
            'D4 stands off 3.3 V and VBUS carries up to 5.5 V: it conducts in operation; fit a part with a stand-off voltage of at least 5.5 V',
        ),
        (),
    ),
    (
        model('D4', suppressor(v_r=6.0, v_clamp=18.0)),
        RATING,
        'fail',
        ('D4 lets VBUS reach 18 V, above the absolute maximum of U5.vbus (14 V): fit a part that clamps below 14 V',),
        (),
    ),
    (
        rewire('D4.1', 'VBAT'),
        RATING,
        'fail',
        ('D4 has none of a, k on VBUS: anode (pad 2) is on GND; cathode (pad 1) is on VBAT',),
        (),
    ),
    (
        model('D4', suppressor(v_clamp=11.0)),
        RATING,
        'unverified',
        ('D4: the stand-off voltage is not stated: give v_r= in its device model (tvs(..., v_r=...))',),
        (*EVIDENCE,),
    ),
    (
        model('D4', suppressor(v_r=6.0)),
        RATING,
        'unverified',
        ('D4: the clamping voltage is not stated: give v_clamp=',),
        (*EVIDENCE,),
    ),
    (
        model('U5', ic(dict(vbus=port(1, 'supply'), gnd=port(2, 'ground')), evidence=ev('CHARGER-1'))),
        RATING,
        'unverified',
        (
            'U5.vbus: abs_max is not stated: give the port abs_max= in the device model of U5 (ic(dict(vbus=port(..., abs_max=...))))',
        ),
        (*EVIDENCE,),
    ),
    (strip_evidence('D4', 'electrical'), RATING, 'unverified', ('D4: electrical not checked for TVS-1',), EVIDENCE),
    (model('D4'), RATING, 'unverified', ("board.device('D4', diode(...))",), EVIDENCE),
    # RC time
    (
        set_value('C10', '1uF'),
        RC,
        'fail',
        (
            'RESET_N settles in 100 ms (R10 100000 ohm times C10 1 uF), more than 20 ms: change the resistor or the capacitor',
        ),
        (),
    ),
    (set_value('R10', '10k'), RC, 'fail', ('RESET_N settles in 1 ms', 'less than 5 ms'), ()),
    (remove('C10'), RC, 'fail', ('No capacitor between RESET_N and GND',), ()),
    (remove('R10'), RC, 'fail', ('No resistor-only connection between RESET_N and 3V3',), ()),
    (
        set_value('C10', 'tbd'),
        RC,
        'unverified',
        ('C10: capacitance is not known: state farads= in its device model',),
        (*EVIDENCE,),
    ),
    # feedback divider: one resistor a decade off
    (
        set_value('R11', '45k'),
        FEEDBACK,
        'fail',
        (
            'U1 regulates 3V3 to 0.87 V, expected 3.3 V within 2%: its fb (pad 4) holds 0.6 V on R11 (45 kohm) over R13 (100 kohm); '
            'for 3.3 V the upper resistance is 450 kohm',
        ),
        (),
    ),
    (
        swap_pads('U1', 3, 4),
        FEEDBACK,
        'fail',
        ('U1 regulates 3V3 to 0.6 V', 'on no resistor (0 ohm) over R11, R13 (550 kohm)'),
        (DECOUPLED,),
    ),
    (remove('R13'), FEEDBACK, 'fail', ('No resistor-only connection between FB and GND',), ()),
    (remove('R11'), FEEDBACK, 'fail', ('No resistor-only connection between 3V3 and FB',), ()),
    (
        model('U1', buck()),
        FEEDBACK,
        'unverified',
        ('U1: the reference voltage is not stated: give vref= in its device model (regulator(..., vref=...))',),
        (*EVIDENCE,),
    ),
    (strip_evidence('U1', 'electrical'), FEEDBACK, 'unverified', ('U1: electrical not checked for BUCK-1',), EVIDENCE),
    (
        refit('U1'),
        FEEDBACK,
        'unverified',
        ("U1: no fitted part declared: state it with board.sourcing('U1', manufacturer=..., mpn=...)",),
        (DECOUPLED, *EVIDENCE),
    ),
    (model('U1'), FEEDBACK, 'unverified', ("board.device('U1', regulator(...))",), (DECOUPLED, *EVIDENCE)),
    # decoupling
    (
        rewire('C11.1', 'VBAT'),
        DECOUPLED,
        'fail',
        (
            'U1 vin (pad 1) is not decoupled: no capacitor between VSYS and GND; fit a capacitor of at least 4.7 uF between them',
        ),
        (),
    ),
    (
        set_value('C11', '100nF'),
        DECOUPLED,
        'fail',
        ('U1 vin (pad 1) is not decoupled: VSYS to GND is 100 nF through C11, less than 4.7 uF',),
        (),
    ),
    (
        rewire('C12.2', 'FB'),
        DECOUPLED,
        'fail',
        ('U1 out (pad 3) is not decoupled: no capacitor between 3V3 and GND',),
        (),
    ),
    (
        rewire('C11.2', 'VBAT'),
        DECOUPLED,
        'fail',
        ('no capacitor between VSYS and GND; C11 to VBAT is not to its ground GND',),
        (),
    ),  # on the rail, to another net
    (rewire('U1.1', 'GND'), DECOUPLED, 'fail', ('U1 vin (pad 1) is not decoupled: it is on GND, a ground of U1',), ()),
    (rewire('U1.2', None), DECOUPLED, 'fail', ('U1 vin (pad 1) is not decoupled: U1 has no ground port on a net',), ()),
    (
        model('U1'),
        DECOUPLED,
        'unverified',
        ("board.device('U1', ic(...)) (or regulator(...), linear_supply(...))",),
        (FEEDBACK, *EVIDENCE),
    ),
    (refit('U1'), DECOUPLED, 'unverified', ('U1: no fitted part declared',), (FEEDBACK, *EVIDENCE)),
    (
        model(
            'U1',
            regulator(
                dict(vin=port(1, 'analog'), gnd=port(2, 'ground'), out=port(3, 'analog'), fb=port(4, 'input')),
                feedback='fb',
                vref=0.6,
                evidence=ev('BUCK-1'),
            ),
        ),
        DECOUPLED,
        'unverified',
        (
            "U1: its device model names no supply port and ground port: give them as port(pads, 'supply') and port(pads, 'ground')",
        ),
        (*EVIDENCE,),
    ),
    # series termination
    (set_value('R12', '3k3'), TERMINATION, 'fail', ('CLK_DRV to CLK is 3300 ohm through R12, more than 47',), ()),
    (
        rewire('U4.2', 'CLK_DRV'),
        TERMINATION,
        'fail',
        (
            'U4 pad 2 on CLK_DRV is between U6.clk and R12: the series resistor belongs at the driver, before every load',
        ),
        (),
    ),
    (remove('R12'), TERMINATION, 'fail', ('No path conducts from CLK_DRV to CLK',), ()),
    (
        both(rewire('R2.1', 'CLK_DRV'), rewire('R2.2', 'CLK')),
        TERMINATION,
        'fail',
        ('CLK_DRV conducts to CLK besides R12: R2 (pad 1 -> 2, CLK)',),
        (SHIFT,),
    ),
    (strip_evidence('U6', 'pads'), TERMINATION, 'unverified', ('U6: pads not checked for MCU-1',), (*PORTS, *EVIDENCE)),
    (rewire('R1.1', 'CLK_DRV'), TERMINATION, 'fail', ('R1 pad 1 on CLK_DRV is between U6.clk and R12',), ()),
    (refit('U7'), TERMINATION, 'unverified', ('U7: no fitted part declared',), (*PORTS, *EVIDENCE)),
    # crystal load: capacitors off by two
    (
        set_value('C13', '22pF'),
        CRYSTAL,
        'fail',
        (
            'Y1 is loaded with 10.76 pF (C13 22 pF on pad 1 in series with C14 12 pF on pad 2, plus 3 pF stray) and is specified at 9 pF: fit 12 pF on each pad',
        ),
        (),
    ),
    (rewire('C14.1', 'XIN'), CRYSTAL, 'fail', ('No capacitor between XOUT and GND',), ()),
    (rewire('Y1.1', None), CRYSTAL, 'fail', ('No capacitor between Y1.1 and GND',), ()),
    (
        model('Y1', crystal(1, 2, evidence=ev('XTAL-1'))),
        CRYSTAL,
        'unverified',
        ('Y1: the load capacitance is not stated: give c_load= in its device model (crystal(..., c_load=...))',),
        (*EVIDENCE,),
    ),
    (strip_evidence('Y1', 'electrical'), CRYSTAL, 'unverified', ('Y1: electrical not checked for XTAL-1',), EVIDENCE),
    (model('Y1'), CRYSTAL, 'unverified', ("board.device('Y1', crystal(...))",), EVIDENCE),
    # levels: a 5 V CMOS receiver behind a 3.3 V output; an input that does not tolerate the line
    (
        model('U7', codec(rx=port(2, 'input', vih=3.5, vil=1.5, abs_max=5.5))),
        LEVELS,
        'fail',
        (
            'U6.tx (pad 2) drives high to 2.4 V at least and U7.rx (pad 2) needs 3.5 V: shift the level or fit a receiver with matching thresholds',
        ),
        (),
    ),
    (
        model('U7', codec(rx=port(2, 'input', vih=2.0, vil=0.3, abs_max=3.6))),
        LEVELS,
        'fail',
        ('U6.tx (pad 2) drives low to 0.4 V at most and U7.rx (pad 2) needs 0.3 V or less',),
        (),
    ),
    (
        model('U7', codec(rx=port(2, 'input', abs_max=3.0, vih=2.0, vil=0.8))),
        LEVELS,
        'fail',
        (
            'U7.rx (pad 2) tolerates 3 V and UART_TX carries up to 3.45 V: shift the level or fit a part that tolerates it',
        ),
        (),
    ),
    (rewire('U4.2', 'UART_TX'), LEVELS, 'fail', ('U4.io (pad 2) tolerates 2 V and UART_TX carries up to 3.45 V',), ()),
    (
        model('U7', codec(rx=port(2, 'input', vil=0.8, abs_max=3.6))),
        LEVELS,
        'unverified',
        ('U7.rx: vih is not stated: give the port vih= in the device model of U7 (ic(dict(rx=port(..., vih=...))))',),
        (*EVIDENCE,),
    ),
    (
        model('U6', processor(tx=port(2, 'push_pull', abs_max=3.6))),
        LEVELS,
        'unverified',
        ('U6.tx: vol is not stated', 'U6.tx: voh is not stated'),
        (*EVIDENCE,),
    ),
    (
        model('U7', codec(rx=port(2, 'input', vih=2.0, vil=0.8))),
        LEVELS,
        'unverified',
        ('U7.rx: abs_max is not stated',),
        (*EVIDENCE,),
    ),
    (
        rewire('K1.2', 'UART_TX'),
        LEVELS,
        'unverified',
        (
            "K1 has a pad on UART_TX and no device model: declare board.device('K1', ic(...)) with the limits of that port",
        ),
        (FLYBACK, *EVIDENCE),
    ),
    (
        strip_evidence('U6', 'electrical'),
        LEVELS,
        'unverified',
        ('U6: electrical not checked for MCU-1',),
        (PAIR, I2C, *EVIDENCE),
    ),
    (
        strip_evidence('U6', 'pads'),
        LEVELS,
        'unverified',
        ('U6: pads not checked for MCU-1',),
        (PAIR, I2C, TERMINATION, *EVIDENCE),
    ),
    (
        strip_evidence('U7', 'pads'),
        LEVELS,
        'unverified',
        ('U7: pads not checked for CODEC-1',),
        (PAIR, I2C, TERMINATION, *EVIDENCE),
    ),
    (rewire('U7.3', 'SCL'), PAIR, 'fail', ('U7 sda (pad 3) is on SCL, expected SDA',), ()),
    (rewire('U6.3', 'SCL'), PAIR, 'fail', ('U6 sda (pad 3) is on SCL, expected SDA',), ()),
    (
        model('U6', processor(sda=port(3, 'tristate', **{**IO, **OUT, 'abs_max': 3.0}))),
        PAIR,
        'fail',
        ('U6.sda (pad 3) tolerates 3 V and SDA carries up to 3.45 V',),
        (I2C,),
    ),
    (
        model('U6', processor(sda=port(3, 'tristate', vih=2.0, vil=0.2, **OUT))),
        PAIR,
        'fail',
        ('U7.sda (pad 3) drives low to 0.4 V at most and U6.sda (pad 3) needs 0.2 V or less',),
        (),
    ),
    (
        model('U7', codec(sda=port(3, 'open_drain', vol=(0.4, 3e-3), vih=2.0, vil=0.8))),
        PAIR,
        'unverified',
        ('U7.sda: abs_max is not stated',),
        (I2C, *EVIDENCE),
    ),
    (
        model('U7', diode(a=3, k=4, evidence=ev('CODEC-1'))),
        PAIR,
        'unverified',
        ("U7.sda is not a port of a device model: declare board.device('U7', ic(...)) with its limits",),
        (LEVELS, I2C, TERMINATION, *EVIDENCE),
    ),
    # I2C: a pull-up to the wrong rail, a part that does not tolerate the bus
    (
        rewire('R14.2', '5V'),
        I2C,
        'fail',
        (
            'No resistor-only connection between SDA and 3V3',
            'SDA is also pulled to 5V through R14: a line has its pull-up to one rail, 3V3',
        ),
        (),
    ),
    (rewire('R3.1', 'SDA'), I2C, 'fail', ('SDA is also pulled to 5V through R3',), (SHIFT,)),
    (set_value('R14', '100k'), I2C, 'fail', ('SDA to 3V3 is 100000 ohm through R14, more than 10000',), ()),
    (remove('R15'), I2C, 'fail', ('No resistor-only connection between SCL and 3V3',), ()),
    (
        rewire('U4.2', 'SDA'),
        I2C,
        'fail',
        (
            'U4.io (pad 2) tolerates 2 V and SDA carries up to 3.45 V: pull the bus up to a rail every part on it tolerates, not 3V3, or shift the level',
        ),
        (),
    ),
    (
        model('U7', codec(scl=port(4, 'push_pull', **OUT))),
        I2C,
        'fail',
        ('U7.scl (pad 4) is a push-pull output on SCL: an I2C line is driven open-drain',),
        (),
    ),
    (
        model('U7', codec(scl=port(4, 'input', vih=2.0, vil=0.8))),
        I2C,
        'unverified',
        ('U7.scl: abs_max is not stated',),
        (*EVIDENCE,),
    ),
    (rewire('K1.2', 'SCL'), I2C, 'unverified', ('K1 has a pad on SCL and no device model',), (FLYBACK, *EVIDENCE)),
    (rewire('R3.1', 'SCL'), I2C, 'fail', ('SCL is also pulled to 5V through R3',), (SHIFT,)),
    (
        model('U6', processor(sda=port(3, 'push_pull', **OUT), scl=port(4, 'push_pull', **OUT))),
        I2C,
        'fail',
        ('U6.sda (pad 3) is a push-pull output on SDA', 'U6.scl (pad 4) is a push-pull output on SCL'),
        (PAIR,),
    ),
    (
        model('U7', codec(sda=port(3, 'push_pull', **OUT))),
        I2C,
        'fail',
        ('U7.sda (pad 3) is a push-pull output on SDA',),
        (),
    ),
    (
        model('U7', codec(sda=port(3, 'open_drain', vol=(0.4, 3e-3), vih=2.0, vil=0.8))),
        I2C,
        'unverified',
        ('U7.sda: abs_max is not stated',),
        (PAIR, *EVIDENCE),
    ),
    (
        strip_evidence('U6', 'electrical'),
        I2C,
        'unverified',
        ('U6: electrical not checked for MCU-1',),
        (LEVELS, PAIR, *EVIDENCE),
    ),
    (
        strip_evidence('U6', 'pads'),
        I2C,
        'unverified',
        ('U6: pads not checked for MCU-1',),
        (LEVELS, PAIR, TERMINATION, *EVIDENCE),
    ),
    (
        strip_evidence('U7', 'pads'),
        I2C,
        'unverified',
        ('U7: pads not checked for CODEC-1',),
        (LEVELS, PAIR, TERMINATION, *EVIDENCE),
    ),
    # test access
    (
        remove('TP1'),
        ACCESS,
        'fail',
        (
            'RESET_N has no test pad or connector contact: add a test point and declare it with board.device(ref, connector((1,)))',
        ),
        (),
    ),
    (rewire('TP1.1', 'CLK'), ACCESS, 'fail', ('RESET_N has no test pad or connector contact',), ()),
    (
        model('TP1'),
        ACCESS,
        'unverified',
        (
            "TP1 has a pad on RESET_N and no device model: declare board.device('TP1', connector(...)) if it is a test pad or a connector",
        ),
        (*EVIDENCE,),
    ),
]


class Families(unittest.TestCase):
    def test_the_fixture_passes(self):
        rows = {row['id']: row for row in build().circuit_report()}
        self.assertEqual({row['status'] for row in rows.values()}, {'pass'})
        self.assertEqual(
            {(row['evidence']['contract'], row['evidence']['family']) for id, row in rows.items() if id != BASELINE},
            {
                ('supply_or', 'switching'),
                ('ideal_diode', 'switching'),
                ('level_shifter', 'switching'),
                ('flyback', 'protection'),
                ('clamp_rating', 'protection'),
                ('rc_time', 'passive'),
                ('feedback_voltage', 'passive'),
                ('termination', 'passive'),
                ('crystal_load', 'passive'),
                ('decoupled', 'power'),
                ('levels', 'logic'),
                ('i2c_bus', 'logic'),
                ('test_access', 'access'),
            },
        )
        value = lambda id, what: next(c for c in rows[id]['evidence']['checks'] if c['what'] == what)
        self.assertEqual(
            (
                value(RC, 'time')['seconds'],
                value(FEEDBACK, 'regulates')['value'],
                value(CRYSTAL, 'load')['farads'],
                value(DECOUPLED, 'capacitance')['values'],
                value(RATING, 'clamps')['abs_max'],
                value(ACCESS, 'access')['ref'],
            ),
            (0.01, 3.3, 9e-12, dict(C11=1e-05), 14, 'TP1'),
        )
        self.assertEqual(
            {k: value(LEVELS, 'levels')[k] for k in ('driver', 'receiver', 'voh', 'vih', 'vol', 'vil')},
            dict(driver='U6.tx', receiver='U7.rx', voh=2.4, vih=2.0, vol=0.4, vil=0.8),
        )
        self.assertEqual(sorted(rows[I2C]['evidence']['devices']), ['R14', 'R15', 'U6', 'U7'])

    def test_every_contract_and_every_check_is_mutated(self):
        flipped, kinds = defaultdict(set), defaultdict(set)
        for mutation, id, to, says, also in MATRIX:
            with self.subTest(id=id, says=says):
                flipped[id].update(flips(self, build, mutation, id, to=to, says=says, also=also))
                kinds[id].add(to)
        rows = {row['id']: row for row in build().circuit_report()}
        declared = {row['evidence']['contract'] for row in rows.values() if 'contract' in row['evidence']}
        self.assertEqual(declared, set(families()))
        for id, row in rows.items():
            if id != BASELINE:
                self.assertEqual((id, sorted(flipped[id])), (id, list(range(len(row['evidence']['checks'])))))
                self.assertIn('fail', kinds[id], id)

    def test_the_baseline_lists_a_gap_once_for_the_claims_it_covers(self):
        netlist = build().circuit.netlist()
        row = {row['id']: row for row in circuit.evaluate(refit('U6', mpn='OTHER')(netlist), build().intent)}[BASELINE]
        said = 'U6: fitted OTHER; evidence is for MCU-1: re-review pads, electrical, mechanical'
        self.assertEqual(
            row['evidence']['gaps'],
            [dict(ref='U6', claim='pads, electrical', reason=said, affects=[TERMINATION, LEVELS, PAIR, I2C])],
        )
        self.assertEqual(row['reason'].count(said), 1)

    def test_every_contract_states_when_it_passes(self):
        for name, contract in families().items():
            self.assertTrue(contract.check.__doc__, name)

    def test_compiled_rows_equal_the_rows_of_the_source(self):
        with mock.patch.dict(
            os.environ, {'KICAD10_3DMODEL_DIR': os.environ.get('KICAD10_3DMODEL_DIR', tempfile.gettempdir())}
        ):
            data = compile_design('circuit_families_fixture', {}, project=PROJECT.root)[0]
        recorded = [
            row for row in json.loads(data['intent_json'])['annotation_findings'] if row['id'].startswith('circuit:')
        ]
        self.assertEqual(recorded, json.loads(json.dumps(build().circuit_report())))
        self.assertEqual({row['status'] for row in circuit.findings(data)}, {'pass'})
        flips(self, lambda: data, set_value('R11', '45k'), FEEDBACK, to='fail', says=('0.87 V',))


class Kinds(unittest.TestCase):
    def test_constructors_and_json(self):
        reg, xtal, clamp = (
            buck(vref=0.6),
            crystal(1, 3, c_load=12e-12),
            tvs(a=2, k=1, v_r=5.0, v_clamp=9.2, bidirectional=True),
        )
        self.assertEqual(
            (reg.kind, reg.props['feedback'], reg.props['vref'], reg.roles['fb'], reg.props['ports']['vin']),
            ('regulator', 'fb', 0.6, ('4',), dict(character='supply', abs_max=16)),
        )
        self.assertEqual(
            (xtal.kind, xtal.roles, xtal.props, xtal.symmetric),
            ('crystal', dict(a=('1',), b=('3',)), dict(c_load=12e-12), True),
        )
        self.assertEqual(
            (clamp.kind, clamp.props, clamp.symmetric),
            ('diode', dict(style='tvs', v_r=5.0, v_clamp=9.2, bidirectional=True), True),
        )
        for device in (reg, xtal, clamp):
            self.assertEqual(Device.from_dict(json.loads(json.dumps(device.to_dict()))), device)
        with self.assertRaises(DesignError):
            regulator(dict(vin=port(1, 'supply')), feedback='fb', vref=0.6)
        self.assertEqual({'regulator', 'crystal', 'tvs'} - set(circuit.__dict__), set())

    def test_elements(self):
        graph = circuit.Graph(build().circuit.netlist())
        self.assertEqual(
            sorted((e.kind, e.a, e.value['character']) for e in graph.elements if e.ref == 'U1'),
            [('PORT', '3V3', 'supply'), ('PORT', 'FB', 'input'), ('PORT', 'GND', 'ground'), ('PORT', 'VSYS', 'supply')],
        )
        self.assertEqual([(e.kind, e.a, e.b) for e in graph.elements if e.ref == 'Y1'], [('C', 'XIN', 'XOUT')])
        self.assertEqual(graph.blocks('XIN', 'XOUT')['status'], 'pass')  # a crystal conducts no DC
        self.assertEqual(graph.conducts('XIN', 'XOUT', ac=True)['status'], 'pass')


if __name__ == '__main__':
    unittest.main()
