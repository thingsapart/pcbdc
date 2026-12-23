"""System fixture (docs/circuit/internals.md, section 6): a main board with the processor, a panel behind a same-side
flat cable (contact k meets 15 - k) with a diode scan matrix read through two chained shift registers and a rotary
encoder, and a daughter soldered to each side of the panel by seven lands. The right daughter is the same board
turned by 180: its lands meet the panel's in reverse order, and its sensor is fitted but left unpowered. Two such
units dock: the right daughter of one meets the left daughter of the other, and a serial link runs across.
build(board) gives one board; unit(), pair() the systems; system() what python -m pcbdc.circuit --system reports."""
from pathlib import Path

from pcbdc.board import Board
from pcbdc.circuit import Evidence, connector, diode, encoder, ic, port, resistor, shift_register, switch
from pcbdc.circuit.system import System, reversed_
from pcbdc.board import At, Pin
from pcbdc.physical import Fabrication, Outline, Stackup

ROWS, COLUMNS = 2, 8
SWITCHES = [f'SW{r}{c}' for r in range(ROWS) for c in range(COLUMNS)]
KEYS = {f'SW{r}{c}': (r, c) for r in range(ROWS) for c in range(COLUMNS)}      # the stated map: control -> (row, bit read)
# Main board: what the processor pads and, by the same number, the cable contacts carry.
SIGNALS = ('3V3', 'GND', 'ROW0', 'ROW1', 'SCK', 'LOAD_N', 'MISO', 'TX0', 'RX0', 'TX1', 'RX1', 'ENC_A', 'ENC_B', 'ENC_SW')
PORTS = dict(vdd='supply', gnd='ground', ROW0='push_pull', ROW1='push_pull', SCK='push_pull', LOAD_N='push_pull', MISO='input',
             TX0='push_pull', RX0='input', TX1='push_pull', RX1='input', ENC_A='input', ENC_B='input', ENC_SW='input')
# Panel: its cable contacts 1 to 14, the reverse of the main board's, under the panel's own net names.
PANEL = ('ENC_SW', 'ENC_B', 'ENC_A', 'LINK1_RX', 'LINK1_TX', 'LINK0_RX', 'LINK0_TX', 'MISO', 'LOAD_N', 'SCK', 'ROW1', 'ROW0', 'GND', '3V3')
LEFT = ('3V3', 'GND', 'LINK0_TX', 'LINK0_RX', 'SDO_L', None, 'GND')            # lands J_L1 to J_L7
RIGHT = ('GND', None, None, 'LINK1_RX', 'LINK1_TX', 'GND', None)               # J_R1 to J_R7: J_R7 would power the right sensor
LANDS = ('SENSE_VDD', 'GND', 'TX_L', 'DOCK_IN', 'SENSE_SDO', None, 'GND')      # the daughter's J_S1 to J_S7


def _ev(mpn):
    return Evidence('Maker', mpn, 'fixture', source='datasheet: pinning', reviewed='fixture 2026-11-23', checked=('pads',))


SR = shift_register(dict(D=4, C=3, B=2, A=1), q=5, ser=6, clk=7, load=8, vcc=9, gnd=10, evidence=_ev('SR-4'))


class _Build:
    """A board of raw parts on a grid; a part with an MPN gets its sourcing, a device its model."""

    def __init__(self, name, nets):
        self.board = Board(name, outline=Outline(((0, 0), (120, 0), (120, 80), (0, 80))), stackup=Stackup(2),
                           fabrication=Fabrication(), root=Path(__file__).parent)
        self.board.footprints_from('assets/fixture/footprints')
        self.nets = {net: self.board.net(net) for net in nets}
        self.count = 0

    def add(self, ref, value, nets, device=None, mpn=None, footprint='Interop:Quad'):
        at = At(4 + 6 * (self.count % 18), 4 + 6 * (self.count // 18))
        self.count += 1
        pins = {str(i): Pin(str(i)) for i in range(1, len(nets) + 1)}
        self.board.part(ref, value, footprint, pins, at, 'fixture').pins(**{str(i): self.nets[net] if net else None for i, net in enumerate(nets, 1)})
        if device is not None:
            self.board.device(ref, device)
        if mpn:
            self.board.sourcing(ref, manufacturer='Maker', mpn=mpn)

    def done(self, supply=()):
        self.board.rail(*(self.nets[net] for net in supply))
        self.board.circuit.rail('GND', 'ground')
        return self.board


def main():
    b = _Build('circuit_system_main', SIGNALS)
    roles = dict(zip(PORTS, range(1, 15)))
    b.add('U1', 'processor', SIGNALS, ic({name: port(pad, PORTS[name]) for name, pad in roles.items()}, evidence=_ev('MCU-14')), 'MCU-14')
    b.add('J_PANEL', 'FFC 14', SIGNALS, connector(range(1, 15), evidence=_ev('FFC-14')), 'FFC-14')
    return b.done(supply=('3V3',))


def panel():
    b = _Build('circuit_system_panel', {*PANEL, 'SDO_L', 'SR_LINK', *(f'COL{c}' for c in range(COLUMNS)),
                                        *(f'K{r}{c}' for r in range(ROWS) for c in range(COLUMNS))})
    b.add('J_MAIN', 'FFC 14', PANEL, connector(range(1, 15), evidence=_ev('FFC-14')), 'FFC-14')
    for r in range(ROWS):
        for c in range(COLUMNS):        # row -> diode -> switch -> column
            b.add(f'D{r}{c}', 'diode', (f'ROW{r}', f'K{r}{c}'), diode(a=1, k=2, evidence=_ev('D-1')), 'D-1')
            b.add(f'SW{r}{c}', 'key', (f'K{r}{c}', f'COL{c}'), switch())
    # Two registers of four inputs: U_SR1 is read first (bits 0 to 3: D, C, B, A), U_SR2 through its serial input.
    b.add('U_SR1', 'shift register', ('COL3', 'COL2', 'COL1', 'COL0', 'MISO', 'SR_LINK', 'SCK', 'LOAD_N', '3V3', 'GND'), SR, 'SR-4')
    b.add('U_SR2', 'shift register', ('COL7', 'COL6', 'COL5', 'COL4', 'SR_LINK', 'GND', 'SCK', 'LOAD_N', '3V3', 'GND'), SR, 'SR-4')
    b.add('ENC1', 'encoder', ('ENC_A', 'ENC_B', 'GND', 'ENC_SW', 'GND'), encoder(1, 2, 3, push=(4, 5), evidence=_ev('ENC-1')), 'ENC-1')
    for side, nets in (('L', LEFT), ('R', RIGHT)):
        for k, net in enumerate(nets, 1):
            b.add(f'J_{side}{k}', 'land', (net,), footprint='Interop:Pad')
    return b.done(supply=('3V3',))


def daughter():
    b = _Build('circuit_system_daughter', {*LANDS, 'DOCK_OUT'} - {None})
    for k, net in enumerate(LANDS, 1):
        b.add(f'J_S{k}', 'land', (net,), footprint='Interop:Pad')
    b.add('R_OUT', '100R', ('TX_L', 'DOCK_OUT'), resistor())
    b.add('J_DOCK', 'dock', ('DOCK_OUT', 'GND', 'GND', 'DOCK_IN'), connector(range(1, 5), evidence=_ev('DOCK-4')), 'DOCK-4')
    sensor = ic(dict(vdd=port(1, 'supply'), gnd=port(2, 'ground'), sdo=port(3, 'push_pull'), scl=port(4, 'input')), evidence=_ev('SENSE-1'))
    b.add('U_SENSE', 'sensor', ('SENSE_VDD', 'GND', 'SENSE_SDO', None), sensor, 'SENSE-1')
    return b.done()


BOARDS = dict(main=main, panel=panel, daughter=daughter)


def build(board='main'):
    return BOARDS[board]()


def unit(boards=None):
    """One unit. boards: {main, panel, daughter} already built (pair() shares them between its units)."""
    boards = boards or {name: make() for name, make in BOARDS.items()}
    unit = System('unit')
    main, panel = unit.board('main', boards['main']), unit.board('panel', boards['panel'])
    left, right = unit.board('left', boards['daughter']), unit.board('right', boards['daughter'], rotated=180)
    unit.cable('ffc', main['J_PANEL'], panel['J_MAIN'], reversed_(14))
    unit.joint('left-joints', [panel.pad(f'J_L{k}.1') for k in range(1, 8)], [left.pad(f'J_S{k}.1') for k in range(1, 8)])
    unit.joint('right-joints', [panel.pad(f'J_R{k}.1') for k in range(1, 8)], [right.pad(f'J_S{k}.1') for k in range(1, 8)])
    e = unit.expect
    e.pin_map('panel-cable', {main.net(net): panel.net(net) for net in ('SCK', 'LOAD_N', 'MISO', 'ROW0', 'ROW1', '3V3')})
    e.pin_map('right-lands', {panel.net('LINK1_TX'): right.net('TX_L'), panel.net('LINK1_RX'): right.net('DOCK_IN')})
    e.connects('tx1-to-dock', main.pin('U1.TX1'), right.pin('J_DOCK.1'), max_ohm=100, through=right['R_OUT'])
    e.connects('left-sensor-supply', left.pin('U_SENSE.vdd'), main.net('3V3'))
    e.not_fed('right-sensor-off', right.pin('U_SENSE.vdd'), right.pin('U_SENSE.sdo'), reason='the right daughter carries the sensor unpowered')
    e.isolated('link-lines', panel.net('LINK1_TX'), panel.net('LINK1_RX'))
    unit.scan_matrix('keys', switches=panel.parts(*SWITCHES), drive=main.pins('U1', 'ROW0', 'ROW1'),
                     sense=unit.shift_register(panel['U_SR1'], panel['U_SR2'], out=main.pin('U1.MISO')), diode='drive-to-switch', expect=KEYS)
    unit.encoder('enc1', panel['ENC1'], a=main.pin('U1.ENC_A'), b=main.pin('U1.ENC_B'), push=main.pin('U1.ENC_SW'), common=panel.net('GND'))
    return unit


def pair():
    """Two docked units: A's right daughter (turned by 180) meets B's left one, contact k on contact 5 - k."""
    boards = {name: make() for name, make in BOARDS.items()}
    pair = System('pair')
    a, b = pair.unit('A', unit(boards)), pair.unit('B', unit(boards))
    pair.mate('dock', a['right']['J_DOCK'], b['left']['J_DOCK'], reversed_(4))
    pair.expect.connects('link-a-to-b', a['main'].pin('U1.TX1'), b['main'].pin('U1.RX0'), max_ohm=100, through=a['right']['R_OUT'])
    pair.expect.connects('link-b-to-a', b['main'].pin('U1.TX0'), a['main'].pin('U1.RX1'), max_ohm=100)
    pair.expect.not_fed('sensors-off', a['right'].pin('U_SENSE.vdd'), b['right'].pin('U_SENSE.vdd'))
    return pair


def system():
    """The boards, one unit and the docked pair: the subjects of one circuit report."""
    docked = pair()
    return [*docked.boards(), unit(), docked]
