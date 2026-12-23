# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""USB-C breadboard supply: 5 V and 3.3 V from a phone charger, an on/off switch and a power light.

Request: "Power my breadboard from a USB-C phone charger: 5 V and 3.3 V, an on/off switch and a little light so I
know it's on." Mode: DIRECT (the request did not ask to be consulted; every decision is the agent's, recorded below
as an assumption, a requirement or a risk). Started from the pcbdc-new-board skill's worked example and changed
where its findings asked for a design change.

    VBUS -- U2 AP22653 (0.38-0.49 A limit, soft start) -- 5V --+-- J2 (5V, GND)
             EN: SW1 to VBUS, R_EN to GND                      +-- U1 AP2114H-3.3 -- 3V3 --+-- J3 (3V3, GND)
                                                                                           +-- R_LED -- D1 -- GND
    CC1, CC2 -- 5.1k Rd each to GND (sink), so a USB-C charger turns VBUS on at 5 V.

Spec (agent assumptions): 5 V output 0.2 A on J2, 3.3 V output 0.15 A on J3, together within the 500 mA every USB
source gives without negotiation; 3.3 V +-5 % at any compliant VBUS (4.75-5.5 V); 40 C ambient on a bench; two layers,
JLC assembly on the top side, J2/J3 hand-soldered (the buyer picks straight or angled pins).

Architectures compared before parts were chosen (SKILL.md stage 1):

    |                      | A: current-limited switch   | B: A + CC detection, 1.2 A | C: polyfuse + P-FET          |
    | load on any port     | yes, 0.35 A in total        | only from a 1.5 A charger  | no: 0.8 A from a 0.5 A port  |
    | short on an output   | constant current, 0.49 A    | constant current, 1.4 A    | up to 2 A for seconds, or on |
    | start into the load  | soft start, 0.5 ms          | soft start                 | uncontrolled                 |
    | bench supply, off    | blocked (1 uA)              | blocked                    | Q1's body diode conducts     |
    | heat at full load    | U1 0.33 W                   | U1 above 0.7 W             | U1 0.7 W                     |
    | parts (Extended)     | 14 (4)                      | about 19 (5)               | 14 (3)                       |
    | use                  | nothing to know             | an LED says "weak charger" | sags without a word          |

Taken: A. A breadboard with a few chips and LEDs needs well under 0.35 A; B is the design to take when the request
names a larger load. C saves a part and loses three protective functions (current limit, soft start, reverse block).

LDO: AP2114H-3.3 (Extended), not the Basic AMS1117. At USB's 4.75 V minimum less U2 and copper, U1 sees 4.68 V. The
AMS1117 needs 3.399 + 1.3 = 4.70 V (C6186 p.3), so 3.3 V would fall out of regulation on a compliant source; the
skill's example had to assume a charger of at least 4.9 V for it [Moderate]. The AP2114H needs 3.35 + 0.75 = 4.10 V
even at 1 A (DS Rev 2.2 p.11), so that assumption is gone, for one loading fee. Its 4.7 uF ceramic stability lets
C_IN and C_OUT be the same 10 uF Basic part.

Operating states (the spec's table, one check each in Part 6):

    | State | USB | Switch | J2/J3 | Must be true | Check |
    | 1 | any port | off | open | no output, enable held low | mode off, pull on U2.3 |
    | 2 | any port | on | max load | below 500 mA; 3.3 V in tolerance; U1 cool | limit:highest, linear_supply_range, dissipation |
    | 3 | any port | on | J2 or J3 shorted | current limited, nothing overheats | J2: U2 folds back to ISHORT and cycles
      |   |          |    |                  |                                    | thermally; J3: U1 folds back (50 mA)   |
    | 3b| any port | on | 3V3 overloaded to 0.49 A | U1 hot, not damaged | U1 thermal shutdown at 160 C (p.11) |
    | 4 | unplugged | either | bench 5 V on J2 | nothing reaches the receptacle's VBUS | no_path 5V-VBUS via rails |
    | 5 | unplugged | either | bench 3.3 V on J3 | nothing back-feeds through U1 and U2 | no_path 3V3-VBUS via rails |
    | 6 | pulled out | on | bench 5 V on J2 | VBUS goes dead | risk usb:backfeed-when-on [Moderate] |
    | 7 | charger | on | bench 5.5 V on J2 | little current into the charger | same risk: reverse limit 0.32 A (p.6) |
    | 8 | plugged in | either | (hot plug) | U2.IN below 6.0 V | damper R_DAMP/C_DAMP; esd:receptacle [Minor] |

State 6 stays open: U2 blocks once it is disabled, but a switch that was on when the plug was pulled holds its own
enable up from the bench supply. It is graded Moderate, with its basis and what was considered instead (Part 7).
U1's datasheet says nothing about reverse current, so its model assumes the CMOS pass device's body diode conducts
(body_diode=True): state 5 then holds only because U2 blocks, which is what the row checks.

The LED sits on 3V3: lit means switched on *and* regulating.

Independent review (electrical, physical, manufacturing; three agents that had not seen this reasoning) changed: the
outputs became labelled female sockets for jumper wires [Critical: two pin pairs on one rail pair joined 5V and 3V3];
SW1 moved to the south edge [Moderate]; R_DAMP/C_DAMP damp hot-plug ringing on VBUS [Major, plausible]; C_5V at U2.OUT
[Moderate]; states 3b, 7 and 8 were added.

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

AGENT = 'agent 2026-12-22, datasheet compared line by line; awaiting human sign-off'
EV_AP2114H = Evidence(
    'Diodes Incorporated (BCD)', 'AP2114H-3.3TRG1', 'SOT-223', lcsc=('C150716',),
    source='AP2114 datasheet Rev 2.2, Jan 2013 (data/C150716.pdf): p.3 SOT-223 (H) pins 1 GND, 2 VOUT (tab), 3 VIN; '
           'p.7 VIN 6.5 V absolute maximum, SOT-223 theta-JA 128 C/W, TJ 150 C; p.7 VIN 2.5-6.0 V operating; '
           'p.11 (3.3 V) VOUT +-1.5 % at 1-30 mA, load regulation 1 %/A max, line regulation 0.1 %/V max, dropout '
           '750 mV max at 1 A, IOUT(MAX) 1 A, IQ 80 uA max, short-circuit current 50 mA, thermal shutdown 160 C; '
           'p.1 stable with 4.7 uF ceramic CIN and COUT. Reverse current: not stated',
    reviewed=AGENT, checked=('pads', 'electrical'),
)
U1_MODEL = linear_supply(
    vin='3', out='2', gnd='1', output_v=3.3,
    tolerance=0.02,  # 1.5 % + 0.15 A x 1 %/A + 1.2 V x 0.1 %/V = 1.77 %, rounded up (p.11)
    dropout_max_v=0.75, current_max_a=1.0,  # 750 mV max at the full 1 A (p.11): conservative at 0.15 A
    quiescent_max_a=80e-6, input_max_v=6.0, evidence=EV_AP2114H,  # 6.0 V operating maximum (p.7)
    dissipation_max_w=0.5,  # (150 - 85) C / 128 C/W: TJ 150 C at the 85 C ambient maximum (p.7), derived
    body_diode=True,  # not stated in the datasheet: assume the PMOS pass device's body diode conducts OUT to IN
)
EV_AP22653 = Evidence(
    'Diodes Incorporated', 'AP22653W6-7', 'SOT-26', lcsc=('C2158037',),
    source='AP22652/53/52A/53A datasheet DS41186 Rev. 4-2, October 2024 (data/C2158037.pdf): pin table IN 1, GND 2, EN 3 (high: on), '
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
    board = Board('usbc_breadboard_power', outline=Outline(((0, 0), (W, 0), (W, H), (0, H))), stackup=Stackup(2))
    for library in KICAD_LIBRARIES:  # KiCad's own libraries: [assets] global in pcbdc.toml
        board.footprints_from(f'footprints/{library}.pretty')
    board.footprints_from('footprints/Breadboard.pretty')  # assets/: the labelled output sockets
    n = {name: board.net(name) for name in ('VBUS', '5V', '3V3', 'GND', 'EN', 'ILIM', 'CC1', 'CC2', 'LED_A', 'DAMP')}

    # Connectors are fixed by the enclosure (here: the breadboard). Everything else gets a region and moves.
    j1 = board.part('J1', 'USB-C', 'Connector_USB:USB_C_Receptacle_HRO_TYPE-C-31-M-12', USB_C, At(9, H - 3.65), 'input')
    # The courtyard reaches 4.15 mm in front of the origin: 0.5 mm past the south edge, the mouth flush with it.
    board.allow_overhang('J1', maximum_mm=0.6, reason='receptacle mouth flush with the south edge')
    # Outputs are female sockets for jumper wires, not pins for the breadboard's rails (review, Critical): two pin pairs
    # at one edge would put 5V and 3V3 on the same rail strip, or a rail and GND on one, however they are turned. A
    # socket cannot be pushed into a breadboard, and every breadboard kit has male-male wires. Each socket carries its
    # own silkscreen labels (assets/footprints/Breadboard.pretty: pcbdc has no silkscreen text of its own).
    j2 = board.part('J2', '5V GND', 'Breadboard:Socket_1x02_5V_GND', TWO, At(3, 3), 'out')
    j3 = board.part('J3', '3V3 GND', 'Breadboard:Socket_1x02_3V3_GND', TWO, At(W - 3, 3), 'out')
    # The PCM12 is side-actuated: its lever reaches 3.15 mm south of the origin. At the south edge, beside the USB plug,
    # it sticks out 0.55 mm and can be pushed with a fingernail (review: 4.8 mm inboard on the first layout).
    sw = board.part('SW1', 'PCM12', 'Button_Switch_SMD:SW_SPDT_PCM12', THREE, At(24, H - 2.6), 'switch')
    board.allow_overhang('SW1', maximum_mm=0.9, reason='side-actuated lever past the south edge')
    middle = InRegion((5, 7, W - 5, H - 6), grid_mm=0.5, rotations=(0, 90, 180, 270))
    u2 = board.part('U2', 'AP22653W6-7', 'Package_TO_SOT_SMD:SOT-23-6', SIX, middle, 'input')
    c_bus = board.part('C_BUS', '1uF', 'Capacitor_SMD:C_0603_1608Metric', TWO, middle, 'input')
    c_5v = board.part('C_5V', '1uF', 'Capacitor_SMD:C_0603_1608Metric', TWO, middle, 'input')
    r_damp = board.part('R_DAMP', '1R', 'Resistor_SMD:R_0603_1608Metric', TWO, middle, 'input')
    c_damp = board.part('C_DAMP', '4.7uF', 'Capacitor_SMD:C_0805_2012Metric', TWO, middle, 'input')
    r_lim = board.part('R_LIM', '56k', 'Resistor_SMD:R_0603_1608Metric', TWO, middle, 'input')
    r_en = board.part('R_EN', '100k', 'Resistor_SMD:R_0603_1608Metric', TWO, middle, 'input')
    # U1 lies flat (0 or 180 degrees): turned 90, its tab-side C_OUT slot left the region on seed 4.
    flat = InRegion((10, 7, W - 9, H - 6), grid_mm=0.5, rotations=(0, 180))  # x leaves room for the cell's slots
    u1 = board.part('U1', 'AP2114H-3.3', 'Package_TO_SOT_SMD:SOT-223-3_TabPin2', THREE, flat, 'regulator')
    # U1's capacitors sit at cell slots; their own region is wider than U1's, so a slot near the edge of U1's region
    # is never refused (seed 4 of the first placement put C_OUT 8 mm off its slot).
    slots = InRegion((2, 5, W - 2, H - 4), grid_mm=0.5, rotations=(0, 90, 180, 270))
    c_in = board.part('C_IN', '10uF', 'Capacitor_SMD:C_0805_2012Metric', TWO, slots, 'regulator')
    c_out = board.part('C_OUT', '10uF', 'Capacitor_SMD:C_0805_2012Metric', TWO, slots, 'regulator')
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
    c_5v.pins(**{'1': n['5V'], '2': n['GND']})
    r_damp.pins(**{'1': n['VBUS'], '2': n['DAMP']})
    c_damp.pins(**{'1': n['DAMP'], '2': n['GND']})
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
    board.device(('R_CC1', 'R_CC2', 'R_LIM', 'R_EN', 'R_LED', 'R_DAMP'), resistor())
    board.device(('C_BUS', 'C_5V', 'C_IN', 'C_OUT', 'C_DAMP'), capacitor())
    # The output headers are connectors: something outside can drive their rails (the backfeed coverage area). J1 gets
    # its model once its drawing is reviewed: a model without evidence would leave the CC checks unverified.
    board.device(('J2', 'J3'), connector((1, 2)))
    board.rail(n['VBUS'], n['5V'], n['3V3'], n['GND'])
    board.plane(n['GND'], layer='B.Cu')
    # Two free parts are only pulled together while placing; a cell holds the capacitors at the regulator's pins
    # (SOT-223: pins 1-3 at x -3.15, the output tab at x +3.15): C_IN beside VIN, C_OUT beside the tab.
    # Ground copper (plane_path, Part 8): the router joined each IC ground pad to the B.Cu pour on one 0.2 mm track,
    # which the first run's KiCad check failed. Each cell lays its own: a short wide strap and a via.
    board.cell('U1', {'C_IN': (-5.5, 1.3, 90), 'C_OUT': (5.4, 0, 90)}, reason='LDO capacitors at their pins',
               tracks=[(n['GND'], 0.6, [(-3.15, -2.3), (-3.15, -3.9)])], vias=[(n['GND'], -3.15, -3.9, 0.3, 0.6)])
    # SOT-23-6: IN, GND, EN at x -1.1, y -0.95, 0, 0.95; OUT, ILIM, FAULT opposite. C_BUS beside IN, R_LIM beside ILIM.
    # U2's ground: a 0.35 mm strap from pad 2 in under the body, where the router puts the via. A 0.6 mm via (the board's
    # minimum) of the cell's own there overlaps pad 2 or comes within 0.175 mm of ILIM's pad, and the cell refused it;
    # without the strap the router joined pad 2 on 0.2 mm and plane-path:U2.2 failed on every seed.
    # C_5V: the OUT capacitor 'close to the device' (DS41186 pin table), beside OUT (pin 6), clear of R_LIM's courtyard.
    board.cell('U2', {'C_BUS': (-2.9, -0.2, 270), 'R_LIM': (2.9, 0.8, 270), 'C_5V': (2.9, -2.2, 270)},
               reason='IN and OUT capacitors and RLIM at their pins',
               tracks=[(n['GND'], 0.35, [(-1.1375, 0), (-0.2, 0)])])
    # Hot-plug damper (review, Major): a live VBUS (USB-A to C cable) rings in the cable's ~1 uH against C_BUS. Undamped
    # it peaks near 2 x 5 V, above U2's 6.0 V absolute maximum. R_DAMP + C_DAMP across IN damp it: R = sqrt(L/C) =
    # sqrt(1 uH / 1 uF) = 1 ohm, C_DAMP >= 4 x C_BUS (the usual parallel-RC damper). VBUS stays at 5.7 uF, under USB's
    # 10 uF at attach. The 1 uH cable inductance is an estimate: requirement esd:receptacle keeps the measurement open.
    board.pin_proximity('damper:near', 'U2.1', 'R_DAMP.1', maximum_mm=6.0, target_mm=3.0, kind='support',
                        reason='damper across U2 IN, near C_BUS (project limit: 6 mm)')
    board.decouple('U2.1', 'C_BUS', maximum_mm=3.0, reason='IN capacitor as close to the IC as possible (DS41186 pin '
                                                           'table; judgement: 3 mm)')
    board.pin_proximity('limit:near', 'U2.5', 'R_LIM.1', maximum_mm=4.0, target_mm=1.5, kind='support',
                        reason='RLIM tracks as short as possible for the limit accuracy (DS41186 p.10; project: 4 mm)')
    board.decouple('U1.3', 'C_IN', maximum_mm=4.0, reason='AP2114 4.7 uF input capacitor close to VIN (p.1; judgement: 4 mm)')
    board.decouple('U1.2', 'C_OUT', maximum_mm=4.0, reason='4.7 uF or more at VOUT for stability (p.1), close to the tab')
    # Power copper: 0.5 mm carries the 0.49 A limit with a 10 C rise on 1 oz outer copper (IPC-2221) and margin.
    for net, width in (('VBUS', 0.5), ('5V', 0.5), ('3V3', 0.4)):
        board.route_net(n[net], preferred_width_mm=width)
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
    'U1': ('Diodes Incorporated', 'AP2114H-3.3TRG1', 'C150716', 'Extended'),
    'SW1': ('C&K', 'PCM12SMTR', 'C221841', 'Extended'),
    'C_BUS': ('Samsung Electro-Mechanics', 'CL10A105KB8NNNC', 'C15849', 'Basic'),
    'C_5V': ('Samsung Electro-Mechanics', 'CL10A105KB8NNNC', 'C15849', 'Basic'),
    'R_DAMP': ('UNI-ROYAL', '0603WAF100KT5E', 'C22936', 'Basic'),
    'C_DAMP': ('Samsung Electro-Mechanics', 'CL21A475KAQNNNE', 'C1779', 'Basic'),
    'C_IN': ('Samsung Electro-Mechanics', 'CL21A106KAYNNNE', 'C15850', 'Basic'),
    'C_OUT': ('Samsung Electro-Mechanics', 'CL21A106KAYNNNE', 'C15850', 'Basic'),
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
     'budget: 0.15 A at 3.3 V +-2 %; dropout <= 0.75 V, VIN to 6 V, stable with 4.7 uF MLCC (datasheet)'),
    ('SW1', 'slide-switch', None, ('circuit~SPDT', 'v>=6V'),
     'drives the enable input only (50 uA); side actuator at the south edge. $1.27: the cheaper MSK12C02 (C22435661, '
     'Extended too) has no KiCad-library footprint'),
    (('C_BUS', 'C_5V'), 'capacitor', '0603', ('c=1uF', 'v>=10V', 'dielectric~X5R'),
     'U2 needs 0.1 uF at IN and a capacitor at OUT; USB allows 10 uF on VBUS at attach'),
    ('R_DAMP', 'resistor', '0603', ('r=1',), 'damper resistance sqrt(L/C) for 1 uH and 1 uF'),
    ('C_DAMP', 'capacitor', '0805', ('c=4.7uF', 'v>=10V', 'dielectric~X5R'),
     'damper capacitance at least 4 x C_BUS; 5.5 V working'),
    ('C_IN', 'capacitor', '0805', ('c=10uF', 'v>=10V', 'dielectric~X5R'),
     '5.5 V working: about half the rating; 4.7 uF effective for the AP2114 (p.1)'),
    ('C_OUT', 'capacitor', '0805', ('c=10uF', 'v>=10V', 'dielectric~X5R'),
     'AP2114 stability: 4.7 uF effective at 3.3 V (10 uF X5R 0805 keeps about 6 uF at 3.3 V bias)'),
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
    for ref in ('J2', 'J3'):  # hand-soldered 1x02 female sockets (any 2.54 mm socket strip): not in BOM or CPL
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
    board.dissipation('U1', theta_ja_c_per_w=128, max_c=110,
                      reason='SOT-223 theta-JA 128 C/W without heatsink (AP2114 p.7); 110 C keeps 50 C below its '
                             '160 C thermal shutdown and 40 C below TJ 150 C')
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
                         id='limit:lowest', reason='the lowest limit carries the loads: 0.2 + 0.15 + 0.003 A (LED; U1 IQ 80 uA)')
    board.expect.linear_supply_range(
        device='U1', input=n['5V'], output=n['3V3'], return_net=n['GND'],
        input_min_v=4.68, input_max_v=5.50, required_min_v=3.135, required_max_v=3.465, load_a=0.153,
        reason='USB 4.75 V minimum less 0.05 V in U2 (135 mOhm at 0.35 A) and 0.02 V in copper, up to vSafe5V '
               '5.5 V; 3.3 V +-5 % at the 0.15 A of the spec',
    )
    board.expect.decoupled(device='U2', min_farads=0.1e-6, reason='0.1 uF at IN and OUT (DS41186 pin table)')
    board.expect.decoupled(device='U1', min_farads=4.7e-6, reason='4.7 uF ceramic at VIN and VOUT (AP2114 p.1)')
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
                      '[Minor] J2 and J3 are female sockets for male-male jumper wires to the breadboard\'s rails '
                      '(5V red to +, GND to -): they fit any breadboard, and cannot be pushed into one')
    board.risk('usb:backfeed-when-on', 'moderate',
               'States 6 and 7: SW1 is on and a bench supply also drives J2. With the plug pulled, U2 stays enabled '
               'from its own output and keeps the receptacle\'s VBUS live until SW1 is opened; with a charger '
               'plugged in, a bench supply above VBUS pushes current back into the charger',
               basis='at most 5.5 V, reverse current limited at 0.32 A typical (IROCP, DS41186 p.6); nothing draws '
                     'current from an open receptacle; a USB source tolerates a sink held at vSafe5V',
               alternatives=['AP22653A, which latches off in reverse: only above 65 mV, not reached without a load',
                             'EN from the CC pins, which are dead without a source: a comparator and three parts more',
                             'a Schottky diode to J2: 0.35 V less at the 5 V output in every use'])
    board.requirement('label:outputs', Unknown,
                      '[Minor] The sockets carry "5V GND" and "3V3 GND" on the silkscreen; the switch\'s ON side is '
                      'not marked (it needs the PCM12 drawing): the LED shows the state')
    board.requirement('esd:receptacle', Unknown,
                      '[Minor] No TVS on VBUS or CC: none clamps below U2\'s 6.0 V absolute maximum (a 5 V TVS clamps at '
                      'about 9 V). Hot-plug ringing is damped by R_DAMP/C_DAMP for an assumed 1 uH cable; measure the '
                      'peak at U2.IN on first power-on with an A-to-C cable. A bench supply, not a field product')
    board.requirement('load:3v3-overload', Unknown,
                      '[Minor] U2 lets up to 0.49 A reach U1: a 3V3 load above the 0.15 A rating heats U1 to its '
                      '160 C thermal shutdown (0.96 W x 128 C/W at 5.25 V). Self-protecting, but keep 3V3 at 0.15 A')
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
    # Ground copper (engineering/critical-nets.md): each IC ground pad reaches the B.Cu pour through its own via.
    board.plane_path('U1.1', min_vias=1, min_width_mm=0.4, reason='AP2114 GND carries the 0.15 A return and '
                     'the ground of C_IN/C_OUT (project limit: one via within 2 mm, 0.4 mm copper)')
    board.plane_path('U2.2', min_vias=1, min_width_mm=0.25, reason='AP22653 GND is the reference of its current '
                     'limit (DS41186 p.10; project limit: one via within 2 mm)')
    for net in ('CC1', 'CC2'):
        board.net_class(n[net], 'signal', max_length_mm=8, cls=Soft,
                        reason='Rd beside the receptacle (applications/usb.md)')
