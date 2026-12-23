# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""USB-C breadboard supply: the worked example of the pcbdc-new-board skill, and its starter template.

Request: "Power my breadboard from a USB-C phone charger: 5 V and 3.3 V, an on/off switch and a little light so I
know it's on." Copy this file to <project>/boards/<name>.py, rename the board and replace the circuit; keep the
shape: sections in the order below, one decision per comment, every number with its source. Needs only pcbdc and
KiCad's standard footprint libraries ([assets] global in pcbdc.toml).

    VBUS -- U2 AP22653 (0.38-0.49 A limit, soft start) -- 5V --+-- J2 (5V, GND)
             EN: SW1 to VBUS, R_EN to GND                      +-- U1 AMS1117-3.3 -- 3V3 --+-- J3 (3V3, GND)
                                                                                           +-- R_LED -- D1 -- GND
    CC1, CC2 -- 5.1k Rd each to GND (sink), so a USB-C charger turns VBUS on at 5 V.

Architectures compared before parts were chosen (SKILL.md stage 1). The first draft was C, with 0.8 A of loads: it
needed a charger that advertises 1.5 A, which the board did not read [Major], and a short on J2 rested on a fuse
that a 1.5 A source need never trip. Those faults changed the design; they were not written down as open items.

    |                      | A: current-limited switch   | B: A + CC detection, 1.2 A | C: polyfuse + P-FET          |
    | load on any port     | yes, 0.35 A in total        | only from a 1.5 A charger  | no: 0.8 A from a 0.5 A port  |
    | short on an output   | constant current, 0.49 A    | constant current, 1.4 A    | up to 2 A for seconds, or on |
    | start into the load  | soft start, 0.5 ms          | soft start                 | uncontrolled                 |
    | bench supply, off    | blocked (1 uA)              | blocked                    | Q1's body diode conducts     |
    | heat at full load    | U1 0.4 W                    | U1 above 0.7 W             | U1 0.7 W                     |
    | parts (Extended)     | 15 (3)                      | about 19 (4)               | 14 (3)                       |
    | use                  | nothing to know             | an LED says "weak charger" | sags without a word          |

Taken: A. A breadboard with a few chips and LEDs needs well under 0.35 A; B is the design to take when the request
names a larger load. C saves one Basic part, and loses three protective functions.

Decisions found by the checks, not up front: small slide switches are rated 50-500 mA (`pcbdc parts pick
slide-switch`), so SW1 only drives the enable input; the AMS1117's 1.3 V dropout fails at USB's 4.75 V minimum
(`linear_supply_range`), and the low-dropout SOT-223 parts had no datasheet to hand, so the charger voltage became a
stated assumption (usb:charger-voltage).

Operating states (the spec's table, one check each in Part 6):

    | State | USB | Switch | J2/J3 | Must be true | Check |
    | 1 | any port | off | open | no output, enable held low | mode off, pull on U2.3 |
    | 2 | any port | on | max load | below 500 mA; 3.3 V in tolerance; U1 cool | limit:R_LIM, linear_supply_range |
    | 3 | any port | on | J2 or J3 shorted | current limited, nothing overheats | limit:R_LIM; U2 cycles thermally |
    | 4 | unplugged | either | bench 5 V on J2 | nothing reaches the receptacle's VBUS | no_path 5V-VBUS via rails |
    | 5 | unplugged | either | bench 3.3 V on J3 | nothing back-feeds through U1 and U2 | no_path 3V3-VBUS via rails |
    | 6 | pulled out | on | bench 5 V on J2 | VBUS goes dead | risk usb:backfeed-when-on [Moderate] |

State 6 stays open: U2 blocks once it is disabled, but a switch that was on when the plug was pulled holds its own
enable up from the bench supply. It is graded Moderate, with its basis and what was considered instead (Part 7).

End state: `pcbdc check` has 0 failing rows; `circuit:scenarios` stays unverified on one pin, U1's OUT with a bench supply on
J3, because nothing cited here says what that pin survives while U1 is off; D1's polarity stays unverified until a person compares the LED's cathode
mark with the footprint, and the Unknown and review rows of Part 7 are open. That is the honest result, not a gap to
paper over. The LED sits on 3V3: lit means switched on *and* regulating.

Parts
  1. Part models with their evidence (datasheet facts, cited)
  2. The board: outline, footprints, nets, parts, placement
  3. Purchasing: sourcing, the assembly house's part numbers and each part's card (Board.part_spec)
  4. Power tree and its checks
  5. Circuit intent: what each part must do
  6. Operating states: one check per row of the spec's table, and the scenarios of the outside
  7. Requirements only a person can close, each with its severity
  8. Critical nets: limits on the routed copper (Board.net_class)
"""

from pcbdc import At, Board, InRegion, Outline, Pin, Stackup
from pcbdc.board import Hard, Soft, Unknown
from pcbdc.circuit import Evidence, capacitor, connector, diode, ic, linear_supply, port, resistor, switch

# ---- Part 1: part models with their evidence ----
# Values come only from the cited section; `reviewed` says who compared them. An agent writes its own review as
# "agent <date>, ...; awaiting human sign-off". Leave a value out rather than guess it: the row stays unverified.

AGENT = 'agent 2026-12-21, datasheet compared line by line; awaiting human sign-off'
EV_AMS1117 = Evidence(
    'Advanced Monolithic Systems', 'AMS1117-3.3', 'SOT-223', lcsc=('C6186',),
    source='AMS1117 datasheet (data/C6186.pdf): p.1 pin connections 1 GND/ADJ, 2 VOUT (tab), 3 VIN; p.2 VOUT '
           '3.201-3.399 V over temperature at VIN 4.8 V, input 15 V absolute maximum, SOT-223 theta-JA 90 C/W; '
           'p.3 dropout 1.3 V max at 0.8 A, current limit 0.9 A min, quiescent 11 mA max, note 2 regulation up to 1.2 W '
           'in SOT-223; p.4 22 uF output capacitor',
    reviewed=AGENT, checked=('pads', 'electrical'),
)
U1_MODEL = linear_supply(
    vin='3', out='2', gnd='1', output_v=3.3, tolerance=0.03,  # 3.201-3.399 V: within 3 % (p.2, full temperature)
    dropout_max_v=1.3, current_max_a=0.8,  # dropout is guaranteed only up to 0.8 A (p.3 note 4)
    quiescent_max_a=0.011, input_max_v=15.0, evidence=EV_AMS1117,
    dissipation_max_w=1.2,  # regulation guaranteed up to 1.2 W in SOT-223 (p.3 note 2)
)
EV_AP22653 = Evidence(
    'Diodes Incorporated', 'AP22653W6-7', 'SOT-26', lcsc=('C2158037',),
    source='AP22652/53/52A/53A datasheet DS41186 Rev. 5-2 (data/C2158037.pdf): pin table IN 1, GND 2, EN 3 (high: on), '
           'FAULT 4, ILIM 5, OUT 6; absolute maximum 6.0 V on every pin; p.4 VIH 1.5 V, VIL 0.4 V, theta-JA 120 C/W; '
           'p.5 RDS(on) 135 mOhm max to 85 C, reverse leakage 1 uA max when disabled (VIN 0, VOUT 5.5 V), EN leakage '
           '2 uA; p.10 current-limit equations, thermal cycling in a lasting short',
    reviewed=AGENT, checked=('pads', 'electrical'),
)
# passes: IN and OUT are joined while EN is high, and blocked both ways while it is low (p.5). Without it a path
# check would find no element between the two rails and pass on what the model does not say.
# The 6.0 V hold with or without VIN: the table refers no pin to it ('VIN + 0.3 V' would be abs_max_over_supply=0.3).
SIX_VOLTS = dict(supply='vin', abs_max=6.0, abs_max_unpowered=6.0)
U2_MODEL = ic(
    dict(vin=port('1', 'supply', abs_max=6.0), gnd=port('2', 'ground'),
         en=port('3', 'input', vih=1.5, vil=0.4, leak_ua=2.0, **SIX_VOLTS), fault=port('4', 'open_drain', **SIX_VOLTS),
         ilim=port('5', 'analog', **SIX_VOLTS), out=port('6', 'supply', abs_max=6.0)),
    passes=[dict(a='vin', b='out', control='en', active='high', ohms=0.135)], evidence=EV_AP22653,
)
# KiCad's LED footprints put the cathode on pad 1. The LED's own drawing is checked against the house's with
# `pcbdc parts orient` before ordering; here the model states the KiCad convention, so it stays unreviewed.
D1_MODEL = diode(a='2', k='1', style='led', evidence=Evidence('Hubei KENTO Elec', 'KT-0603R', '0603', lcsc=('C2286',),
                                                              source='KiCad LED_0603 convention: pad 1 cathode'))
SW1_MODEL = switch(a='2', b='1')  # common pin 2, ON throw pin 1; pin 3 (OFF throw) is left open

# ---- Part 2: the board ----

W, H = 36.0, 24.0
KICAD_LIBRARIES = (
    'Connector_USB', 'Connector_PinHeader_2.54mm', 'Package_TO_SOT_SMD', 'Button_Switch_SMD', 'Resistor_SMD',
    'Capacitor_SMD', 'LED_SMD',
)
TWO = {'1': Pin('1'), '2': Pin('2')}
SIX = {str(pad): Pin(str(pad)) for pad in range(1, 7)}
THREE = {'1': Pin('1'), '2': Pin('2'), '3': Pin('3')}
USB_C = {name: Pin(name) for name in ('A1', 'A4', 'A5', 'A6', 'A7', 'A8', 'A9', 'A12',
                                      'B1', 'B4', 'B5', 'B6', 'B7', 'B8', 'B9', 'B12', 'SH')}


def build() -> Board:
    board = Board('usb_breadboard_power', outline=Outline(((0, 0), (W, 0), (W, H), (0, H))), stackup=Stackup(2))
    for library in KICAD_LIBRARIES:  # KiCad's own libraries: [assets] global in pcbdc.toml
        board.footprints_from(f'footprints/{library}.pretty')
    n = {name: board.net(name) for name in ('VBUS', '5V', '3V3', 'GND', 'EN', 'ILIM', 'CC1', 'CC2', 'LED_A')}

    # Connectors are fixed by the enclosure (here: the breadboard). Everything else gets a region and moves.
    j1 = board.part('J1', 'USB-C', 'Connector_USB:USB_C_Receptacle_HRO_TYPE-C-31-M-12', USB_C, At(9, H - 3.65), 'input')
    # The courtyard reaches 4.15 mm in front of the origin: 0.5 mm past the south edge, the mouth flush with it.
    board.allow_overhang('J1', maximum_mm=0.6, reason='receptacle mouth flush with the south edge')
    j2 = board.part('J2', '5V GND', 'Connector_PinHeader_2.54mm:PinHeader_1x02_P2.54mm_Vertical', TWO, At(3, 3), 'out')
    j3 = board.part('J3', '3V3 GND', 'Connector_PinHeader_2.54mm:PinHeader_1x02_P2.54mm_Vertical', TWO, At(W - 3, 3),
                    'out')
    corner = InRegion((W - 16, H - 9, W - 2, H - 2), grid_mm=0.5, rotations=(0, 180), preferred=(W - 8, H - 4))
    sw = board.part('SW1', 'PCM12', 'Button_Switch_SMD:SW_SPDT_PCM12', THREE, corner, 'switch')  # reached from above
    middle = InRegion((5, 7, W - 5, H - 6), grid_mm=0.5, rotations=(0, 90, 180, 270))
    u2 = board.part('U2', 'AP22653W6-7', 'Package_TO_SOT_SMD:SOT-23-6', SIX, middle, 'input')
    c_bus = board.part('C_BUS', '1uF', 'Capacitor_SMD:C_0603_1608Metric', TWO, middle, 'input')
    r_lim = board.part('R_LIM', '56k', 'Resistor_SMD:R_0603_1608Metric', TWO, middle, 'input')
    r_en = board.part('R_EN', '100k', 'Resistor_SMD:R_0603_1608Metric', TWO, middle, 'input')
    u1 = board.part('U1', 'AMS1117-3.3', 'Package_TO_SOT_SMD:SOT-223-3_TabPin2', THREE, middle, 'regulator')
    c_in = board.part('C_IN', '10uF', 'Capacitor_SMD:C_0805_2012Metric', TWO, middle, 'regulator')
    c_out = board.part('C_OUT', '22uF', 'Capacitor_SMD:C_0805_2012Metric', TWO, middle, 'regulator')
    r_cc1 = board.part('R_CC1', '5.1k', 'Resistor_SMD:R_0603_1608Metric', TWO, middle, 'input')
    r_cc2 = board.part('R_CC2', '5.1k', 'Resistor_SMD:R_0603_1608Metric', TWO, middle, 'input')
    r_led = board.part('R_LED', '470R', 'Resistor_SMD:R_0603_1608Metric', TWO, middle, 'indicator')
    d1 = board.part('D1', 'red', 'LED_SMD:LED_0603_1608Metric', TWO, middle, 'indicator')

    # Every pad bound; None is a deliberate no-connect (USB 2.0 data and SBU: a power-only sink).
    j1.pins(A1=n['GND'], A12=n['GND'], B1=n['GND'], B12=n['GND'], SH=n['GND'],
            A4=n['VBUS'], A9=n['VBUS'], B4=n['VBUS'], B9=n['VBUS'], A5=n['CC1'], B5=n['CC2'],
            A6=None, A7=None, B6=None, B7=None, A8=None, B8=None)
    r_cc1.pins(**{'1': n['CC1'], '2': n['GND']})
    r_cc2.pins(**{'1': n['CC2'], '2': n['GND']})
    u2.pins(**{'1': n['VBUS'], '2': n['GND'], '3': n['EN'], '4': None, '5': n['ILIM'], '6': n['5V']})  # FAULT unread
    c_bus.pins(**{'1': n['VBUS'], '2': n['GND']})
    r_lim.pins(**{'1': n['ILIM'], '2': n['GND']})
    r_en.pins(**{'1': n['EN'], '2': n['GND']})
    sw.pins(**{'1': n['VBUS'], '2': n['EN'], '3': None})
    u1.pins(**{'1': n['GND'], '2': n['3V3'], '3': n['5V']})
    c_in.pins(**{'1': n['5V'], '2': n['GND']})
    c_out.pins(**{'1': n['3V3'], '2': n['GND']})
    r_led.pins(**{'1': n['3V3'], '2': n['LED_A']})
    d1.pins(**{'1': n['GND'], '2': n['LED_A']})
    j2.pins(**{'1': n['5V'], '2': n['GND']})
    j3.pins(**{'1': n['3V3'], '2': n['GND']})

    board.device('U1', U1_MODEL)
    board.device('U2', U2_MODEL)
    board.device('D1', D1_MODEL)
    board.device('SW1', SW1_MODEL)
    # Passives need a model too, or checks that pass through them stay unverified; values come from the part value.
    board.device(('R_CC1', 'R_CC2', 'R_LIM', 'R_EN', 'R_LED'), resistor())
    board.device(('C_BUS', 'C_IN', 'C_OUT'), capacitor())
    # The output headers are connectors: something outside can drive their rails (the backfeed coverage area). J1 gets
    # its model once its drawing is reviewed: a model without evidence would leave the CC checks unverified.
    board.device(('J2', 'J3'), connector((1, 2)))
    board.rail(n['VBUS'], n['5V'], n['3V3'], n['GND'])
    board.plane(n['GND'], layer='B.Cu')
    # Two free parts are only pulled together while placing; a cell holds the capacitors at the regulator's pins
    # (SOT-223: pins 1-3 at x -3.15, the output tab at x +3.15): C_IN beside VIN, C_OUT beside the tab.
    board.cell('U1', {'C_IN': (-5.5, 1.3, 90), 'C_OUT': (6.2, 0, 90)}, reason='LDO capacitors at their pins')
    # SOT-23-6: IN, GND, EN at x -1.1, y -0.95, 0, 0.95; OUT, ILIM, FAULT opposite. C_BUS beside IN, R_LIM beside ILIM.
    board.cell('U2', {'C_BUS': (-2.9, -0.2, 270), 'R_LIM': (2.9, 0.8, 270)}, reason='IN capacitor and RLIM at their pins')
    board.decouple('U2.1', 'C_BUS', maximum_mm=3.0, reason='IN capacitor as close to the IC as possible (DS41186 pin '
                                                           'table; judgement: 3 mm)')
    board.pin_proximity('limit:near', 'U2.5', 'R_LIM.1', maximum_mm=4.0, target_mm=1.5, kind='support',
                        reason='RLIM tracks as short as possible for the limit accuracy (DS41186 p.10; project: 4 mm)')
    board.decouple('U1.3', 'C_IN', maximum_mm=4.0, reason='AMS1117 input capacitor close to VIN (judgement: 4 mm)')
    board.decouple('U1.2', 'C_OUT', maximum_mm=4.0, reason='22 uF output capacitor for stability (p.4), close to VOUT')
    purchasing(board)
    power(board, n)
    intent(board, n)
    operating_states(board, n)
    scenarios(board, n)
    open_items(board)
    critical_nets(board, n)
    return board


# ---- Part 3: purchasing ----
# Each part was specified before it was searched for (engineering/part-specs.md). Its card is a Board.part_spec: the
# `pcbdc parts pick` function (the supplier subcategories a correct part is listed in), the package and the ratings
# the design relies on, at the operating point. The same lines were the pick query; `pcbdc parts verify` judges the
# chosen part against them and `pcbdc check` prints the receipt. A line the catalogue record does not carry stays
# unverified: the datasheet settles it, and the lines only a datasheet can say are in the reason.

PARTS = {  # ref: (manufacturer, MPN, LCSC, class)
    'J1': ('Korean Hroparts Elec', 'TYPE-C-31-M-12', 'C165948', 'Extended'),
    'U2': ('Diodes Incorporated', 'AP22653W6-7', 'C2158037', 'Extended'),
    'U1': ('Advanced Monolithic Systems', 'AMS1117-3.3', 'C6186', 'Basic'),
    'SW1': ('C&K', 'PCM12SMTR', 'C221841', 'Extended'),
    'C_BUS': ('Samsung Electro-Mechanics', 'CL10A105KB8NNNC', 'C15849', 'Basic'),
    'C_IN': ('Samsung Electro-Mechanics', 'CL21A106KAYNNNE', 'C15850', 'Basic'),
    'C_OUT': ('Samsung Electro-Mechanics', 'CL21A226MAQNNNE', 'C45783', 'Basic'),
    'R_CC1': ('UNI-ROYAL', '0603WAF5101T5E', 'C23186', 'Basic'),
    'R_CC2': ('UNI-ROYAL', '0603WAF5101T5E', 'C23186', 'Basic'),
    'R_LIM': ('UNI-ROYAL', '0603WAF5602T5E', 'C23206', 'Basic'),
    'R_EN': ('UNI-ROYAL', '0603WAF1003T5E', 'C25803', 'Basic'),
    'R_LED': ('UNI-ROYAL', '0603WAF4700T5E', 'C23179', 'Basic'),
    'D1': ('Hubei KENTO Elec', 'KT-0603R', 'C2286', 'Basic'),
}

CARDS = (  # (refs, function, package, conditions, reason: the budget line and what only the datasheet says)
    ('J1', 'usb-c', None, ('mount~Surface Mount', 'i>=1A'),
     'budget: 0.5 A VBUS; USB 2.0, 16 pins; mouth at the board edge (datasheet drawing)'),
    ('U2', 'load-switch', None, (),
     'IN 3.0-5.5 V; limit 0.38-0.49 A with RLIM 56k; reverse blocking when off; soft start; SOT-26 (datasheet)'),
    ('U1', 'ldo', 'SOT-223', ('vout=3.3V', 'iout>=150mA'),
     'budget: 0.15 A at 3.3 V +-3 %; dropout <= 1.3 V at 0.15 A and stable with MLCC (datasheet)'),
    ('SW1', 'slide-switch', None, ('circuit~SPDT', 'v>=6V'),
     'drives the enable input only; side actuator at the edge (datasheet drawing)'),
    ('C_BUS', 'capacitor', '0603', ('c=1uF', 'v>=10V', 'dielectric~X5R'),
     'U2 needs 0.1 uF at IN; USB allows 10 uF on VBUS at attach'),
    ('C_IN', 'capacitor', '0805', ('c=10uF', 'v>=10V', 'dielectric~X5R'), '5.5 V working: twice the rating'),
    ('C_OUT', 'capacitor', '0805', ('c=22uF', 'v>=6.3V', 'dielectric~X5R'), 'AMS1117 stability, 3.3 V working'),
    (('R_CC1', 'R_CC2'), 'resistor', '0603', ('r=5.1k', 'tol<=1%'), 'Type-C sink Rd (applications/usb.md)'),
    ('R_LIM', 'resistor', '0603', ('r=56k', 'tol<=1%'), 'sets the current limit: 1 % part (DS41186 p.4)'),
    ('R_EN', 'resistor', '0603', ('r=100k',), 'holds U2 off while SW1 is open'),
    ('R_LED', 'resistor', '0603', ('r=470',), 'LED current about 3 mA at 3.3 V'),
    ('D1', 'led', '0603', ('color~red',), 'Vf about 2.0 V at 3 mA; cathode mark checked against the footprint'),
)


def purchasing(board: Board) -> None:
    for ref, (maker, mpn, lcsc, cls) in PARTS.items():
        board.sourcing(ref, manufacturer=maker, mpn=mpn)
        board.supplier(ref, lcsc=lcsc, jlc_class=cls)
    for refs, function, package, conditions, reason in CARDS:
        board.part_spec(refs, *conditions, function=function, package=package, reason=reason)
    for ref in ('J2', 'J3'):  # hand-soldered: the buyer chooses straight or angled pins for the breadboard
        board.assembly_flags(ref, exclude_from_bom=True, exclude_from_position_files=True)


# ---- Part 4: power tree ----


def power(board: Board, n) -> None:
    # Every USB-C source gives at least Default USB power, 500 mA from a USB 2.0 port. The board draws no more, so it
    # need not read what the charger advertises (applications/usb.md).
    board.power_source('J1.A4', volts=5.0, capacity_a=0.5, name='usb-c')
    board.power_series('U2', input='1', output='6')
    board.power_convert('U1', '3', '2', volts=3.3, linear=True)
    board.power_load('J2.1', 0.2)  # spec: 5 V output 0.2 A
    board.power_load('J3.1', 0.15)  # spec: 3.3 V output 0.15 A
    board.power_load('R_LED.1', 0.003)  # (3.3 - 2.0) V / 470 Ohm
    board.power_capacity_margin(20, reason='keep 20 % of the port current spare')
    board.dissipation('U1', theta_ja_c_per_w=90, max_c=110,
                      reason='SOT-223 theta-JA 90 C/W on a copper area (datasheet p.2); 110 C keeps 15 C below the '
                             '125 C junction limit')
    board.ampacity(reason='every power branch carries its peak current within IPC-2221 at the default rise')


# ---- Part 5: circuit intent ----


def intent(board: Board, n) -> None:
    rd = dict(min_ohm=5100 * 0.9, max_ohm=5100 * 1.1)  # USB Type-C sink Rd 5.1 kOhm +-10 % (Type-C spec, Rd)
    board.expect.pull('J1.A5', to=n['GND'], **rd, reason='CC1 Rd: the charger sees a sink and turns VBUS on')
    board.expect.pull('J1.B5', to=n['GND'], **rd, reason='CC2 Rd, for the flipped plug')
    board.expect.pull('U2.3', to=n['GND'], min_ohm=10e3, max_ohm=150e3,
                      reason='EN held low while SW1 is open: 2 uA leakage (DS41186 p.5) x 150k = 0.3 V < VIL 0.4 V')
    # DS41186 p.10: I_max = 31033 / R^1.031 and I_min = 28955 / R^1.075, in mA and kOhm; R_LIM is a 1 % part.
    board.limit_resistor('R_LIM', lambda ohms: 31.033 / (ohms * 0.99 / 1e3) ** 1.031, amps=0.475, tolerance=0.05,
                         id='limit:highest', reason='the highest limit stays below the 500 mA of any USB port')
    board.limit_resistor('R_LIM', lambda ohms: 28.955 / (ohms * 1.01 / 1e3) ** 1.075, amps=0.39, tolerance=0.05,
                         id='limit:lowest', reason='the lowest limit carries the loads: 0.2 + 0.15 + 0.014 A (LED, U1)')
    board.expect.linear_supply_range(
        device='U1', input=n['5V'], output=n['3V3'], return_net=n['GND'],
        input_min_v=4.80, input_max_v=5.50, required_min_v=3.135, required_max_v=3.465, load_a=0.153,
        reason='charger at 4.9 V or more (assumption, see usb:charger-voltage) less 0.05 V in U2 '
               '(135 mOhm) and 0.05 V in copper, up to vSafe5V 5.5 V; 3.3 V +-5 % at the 0.15 A of the spec',
    )
    board.expect.decoupled(device='U2', min_farads=0.1e-6, reason='0.1 uF at IN and OUT (DS41186 pin table)')
    board.expect.decoupled(device='U1', min_farads=10e-6, reason='10 uF in, 22 uF out (datasheet p.4)')
    board.expect.diode_orientation(device='D1', anode=n['LED_A'], cathode=n['GND'])
    board.limit_resistor('R_LED', lambda ohms: (3.3 - 2.0) / ohms, amps=0.003, tolerance=0.3,
                         reason='about 3 mA: a red 0603 LED is plainly visible (Vf about 2.0 V)')


# ---- Part 6: operating states ----
# One check per row of the spec's table (module docstring). States 2 and 3 are held by Part 5's limits.


# A path passes through no rail unless asked (pcbdc.circuit.graph): via_rails=True lets the back-feed check cross 5V,
# so it sees 3V3 -> U1 -> 5V -> U2 -> VBUS whole. U1's datasheet does not say whether it conducts in reverse; the
# check of state 5 holds all the same, because U2 behind it blocks.


def operating_states(board: Board, n) -> None:
    for name, switch_state, says in (('off', 'open', dict(below='vil')), ('on', 'closed', dict(above='vih'))):
        m = board.circuit.mode(name, reason=f'states 1 and 2: SW1 {name}, VBUS at its minimum')
        m.rail(n['VBUS'], 4.75).rail(n['GND'], 0).state('SW1', switch_state)
        m.expect.level(n['EN'], **says, of='U2.en', reason=f'U2 is {name} (VIH 1.5 V, VIL 0.4 V, DS41186 p.4)')
    board.expect.no_path(n['5V'], n['VBUS'], off=('U2',), via_rails=True,
                         reason='state 4: a bench 5 V on J2 stops at U2, whose EN is unpowered (1 uA, DS41186 p.5)')
    board.expect.no_path(n['3V3'], n['VBUS'], off=('U2',), via_rails=True,
                         reason='state 5: a bench 3.3 V on J3 stops at U2, whatever U1 conducts in reverse')


# What the outside can do, as facts: the limits of the pins are in the models, and pcbdc works out what each pin sees in
# every combination (row circuit:scenarios). J2 and J3 are named because a bench supply can drive them (states 4 to 6),
# 5V is not listed as a supply of the board: it follows from VBUS through U2, or from J2.


def scenarios(board: Board, n) -> None:
    s = board.circuit.scenarios(reason='states 1 to 6')
    s.supplies('on', {n['3V3']: 3.3}).supplies('off')
    s.outside('J1.A4', 'usb', normal=(4.75, 5.5), absent=None, reason='vSafe5V (USB Type-C)',
              cannot=dict(reversed='the receptacle takes either side of the plug', surge='vSafe5V only: no PD request is made'))
    s.outside('J2.1', 'bench5', absent=None, drives=(4.75, 5.5), reason='bench supply set to 5 V, +-10 %')
    s.outside('J3.1', 'bench33', absent=None, drives=(3.0, 3.6), reason='bench supply set to 3.3 V, +-10 %')
    s.never({'usb': 'absent', 'bench5': 'absent', 'board': 'on'}, reason='nothing feeds U1')


# ---- Part 7: what only a person can close ----
# The text starts with the severity (engineering/severity.md): what happens if the item turns out badly. A fault the
# design is known to have is a Board.risk instead: a critical or major one fails the check until the design changes.


def open_items(board: Board) -> None:
    board.requirement('fit:breadboard', Unknown,
                      '[Major] J2 and J3 plug into the breadboard power rails: check their spacing and polarity '
                      'against the breadboard')
    board.requirement('usb:charger-voltage', Unknown,
                      '[Moderate] The charger gives at least 4.9 V: the AMS1117 needs 4.70 V in (1.3 V dropout), so '
                      'at USB\'s 4.75 V minimum, after U2, the 3.3 V output may sag to about 3.35 V. A typical '
                      'charger gives 5.0-5.2 V')
    board.risk('usb:backfeed-when-on', 'moderate',
               'State 6: the plug is pulled while SW1 is on and a bench supply drives J2. U2 stays enabled from its '
               'own output and keeps the receptacle\'s VBUS live until SW1 is opened',
               basis='at most 5.5 V, clamped at 0.32 A typical in reverse (DS41186 p.6); nothing draws current from an '
                     'open receptacle, and a charger plugged in then sees that limit',
               alternatives=['AP22653A, which latches off in reverse: only above 65 mV, not reached without a load',
                             'EN from the CC pins, which are dead without a source: a comparator and three parts more',
                             'a Schottky diode to J2: 0.35 V less at the 5 V output in every use'])
    board.requirement('label:outputs', Unknown,
                      '[Minor] Silkscreen names J2 "5V GND" and J3 "3V3 GND", pin by pin, and the switch\'s ON side')
    board.requirement('review:person', Hard,
                      '[Major] A person has reviewed the agent-checked part models and the board before ordering')


# ---- Part 8: critical nets ----
# Limits on the routed copper (engineering/critical-nets.md), measured on the saved board by the KiCad check and
# tabled in summary.md. This board has no switch node, crystal or fast pair: its critical nets are the 0.5 A path,
# the current-limit pin and the CC lines. The limits are project limits; Soft, so a miss is reported for review, not a
# release block.


def critical_nets(board: Board, n) -> None:
    board.net_class(n['VBUS'], 'high_current', max_vias=0, layers=('F.Cu',), cls=Soft,
                    reason='0.5 A on the top layer from the receptacle to U2, no via bottleneck')
    board.net_class(n['5V'], 'high_current', max_vias=2, cls=Soft,
                    reason='0.5 A to J2 and U1; at most two vias, each sized by the via current table')
    board.net_class(n['ILIM'], 'signal', max_length_mm=6, max_vias=0, cls=Soft,
                    reason='noise on the RLIM track moves the limit (DS41186 p.10)')
    for net in ('CC1', 'CC2'):
        board.net_class(n[net], 'signal', max_length_mm=8, cls=Soft,
                        reason='Rd beside the receptacle (applications/usb.md)')
