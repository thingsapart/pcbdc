# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""RP2350 reference flight controller, 46 mm square, four layers.

Derived from the repository's earlier generic RP2350 fixture. This example
adds a protected battery rail and separates peripheral 5 V from USB setup
power. Firmware, vehicle integration and manufacturing approval remain separate.

Power: VBAT -> reverse PMOS -> VP -> LV2862 -> 5V -> diode -> SYS -> AP2112 -> 3V3.
USB VBUS -> diode -> SYS; it cannot feed the buck or peripheral connectors.
U7 steering returns to SYS, not connector VBUS; divided VBUS is sensed by GPIO.
Reference ABM8 crystal uses 15 pF loads and a 1k damping resistor.
IMU at (23,23), mounting pattern centre; barometer away from power conversion.

Parts
  1. Part models and evidence
  2. Board and interfaces
  3. Processor and support
  4. Purchasing
  5. Power budget
  6. Electrical checks
  7. Critical copper
  8. Integration requirements
"""

from pcbdc import At, Board, InRegion, Outline, Stackup, library
from pcbdc.board import Hard, Soft, Unknown
from pcbdc.circuit import (Evidence, bypass, capacitor, connector, crystal, diode, ic, link, linear_supply, port,
                           resistor, switch, switching_supply, tvs, mosfet)
from pcbdc.functions import I2C, IN, OUT, SPI, UART, Part, Supply
from pcbdc.physical import Fabrication

from .mcu import rp2350b as TABLE

# ---- Part 1: part models with their evidence ----
# Every number from the cited section. `reviewed` says who compared it; an agent's review awaits a person.

AGENT = None  # inherited model facts awaiting comparison for this example
EV_BUCK = Evidence(
    'Texas Instruments', 'LV2862XLVDDCR', 'SOT-23-6', lcsc=('C3200285',), reviewed=AGENT, checked=('pads', 'electrical'),
    source='LV2862 datasheet SNVSA49B (revised June 2023, https://www.ti.com/lit/ds/symlink/lv2862.pdf): table 5-1 '
           'pins 1 CB, 2 GND, 3 FB, 4 SHDN, 5 VIN, 6 SW; 6.1 VIN, SHDN, SW 65 V abs; 6.3 VIN 4-60 V; 6.5 VFB 0.74/'
           '0.765/0.79 V, X fSW 560-980 kHz, SHDN rising 1.05-1.38 V, UVLO rising 4 V, DMAX 96 %, current limit '
           '1.2 A; 6.4 theta-JA 102 C/W; 7.3.5 SHDN may tie to VIN through 100k; 8.2.2 22 uH, 10 uF out, 2.2-10 uF '
           'in, 100 nF CB, Schottky 1.25 x VIN')
U5_MODEL = switching_supply(
    topology='buck', vin='5', gnd='2', sw='6', fb='3', en='4', vref_v=0.765, vref_tol=0.033,
    input_min_v=4.0, input_max_v=60.0, current_max_a=0.6, body_diode=True, frequency_hz=(560e3, 980e3), duty_max=0.96,
    enable_on_v=1.38, uvlo_max_v=4.0, evidence=EV_BUCK,
    headroom_v=1.1,  # derived, not stated: (5.05 V + 0.5 V diode + 0.9 ohm x 0.35 A) / DMAX 0.96 = 6.1 V at 0.35 A
).needing(
    bypass('vin', to='gnd', farads=(2.2e-6, None), name='cin', source='SNVSA49B 8.2.2.5: 2.2-10 uF X5R/X7R at VIN; '
           '8.4.1 item 2 close to the VIN pin'),
)  # The 80 ns minimum on-time is stated for the Y version only (6.5); nothing here relies on it.
EV_LDO = Evidence(
    'Diodes Incorporated', 'AP2112K-3.3TRG1', 'SOT-25', lcsc=('C51118',), reviewed=AGENT, checked=('pads', 'electrical'),
    source='AP2112 datasheet DS39724 Rev 2-2 (June 2017, data/C51118.pdf): pin descriptions SOT25 1 VIN, 2 GND, '
           '3 EN, 4 NC, 5 VOUT; 6.5 V abs; VIN 2.5-6.0 V; 3.3 V: +-1.5 %, 600 mA, dropout 400 mV max at 600 mA, '
           'IQ 80 uA max; EN high 1.5-6.0 V; theta-JA SOT25 184 C/W; 1 uF X5R/X7R in and out (note 4)')
U6_MODEL = linear_supply(
    vin='1', out='5', gnd='2', en='3', output_v=3.3, tolerance=0.015, dropout_max_v=0.4, current_max_a=0.6,
    quiescent_max_a=80e-6, body_diode=True, input_max_v=6.0, enable_on_v=1.5, evidence=EV_LDO,
    dissipation_max_w=0.326,  # our limit: (110 C - 50 C ambient) / 184 C/W (SOT25, DS39724), as board.dissipation
).needing(
    bypass('vin', to='gnd', farads=(1e-6, None), name='cin', source='DS39724 note 4: 1 uF ceramic input capacitor'),
    bypass('out', to='gnd', farads=(1e-6, None), name='cout', source='DS39724 note 4: 1 uF ceramic output capacitor'),
)
EV_FLASH = Evidence(
    'Winbond', 'W25Q64JVSSIQ', 'SOIC-8 208 mil', lcsc=('C179171',), reviewed=AGENT, checked=('pads',),
    source='W25Q64JV datasheet Revision J (data/C179171.pdf) 3.3: 1 /CS, 2 DO (IO1), 3 /WP (IO2), 4 GND, 5 DI (IO0), '
           '6 CLK, 7 /HOLD (IO3), 8 VCC')
U2_MODEL = ic(dict(vcc=port(8, 'supply'), gnd=port(4, 'ground')), evidence=EV_FLASH).needing(
    bypass('vcc', to='gnd', farads=(100e-9, None), name='vcc', level='should',
           source='common practice: 100 nF at VCC (the datasheet states no value)'))
EV_IMU = Evidence(
    'STMicroelectronics', 'LSM6DS3TR-C', 'LGA-14 2.5 x 3', lcsc=('C967633',), reviewed=AGENT, checked=('pads',),
    source='LSM6DS3TR-C datasheet DocID030071 Rev 3 (May 2017, data/LSM6DS3TR-C.pdf): table 2 pins 1 SDO, 2 SDx, '
           '3 SCx (mode 1: to VDDIO or GND), 4 INT1, 5 VDDIO, 6-7 GND, 8 VDD, 9 INT2, 10-11 NC (leave unconnected), '
           '12 CS, 13 SCL/SPC, 14 SDA/SDI; table 3 VDD 1.71-3.6 V, VDDIO 1.62 V-VDD+0.1 V, SPI 10 MHz; 7.1 100 nF on '
           'VDD and on VDDIO')
U3_MODEL = ic(dict(vdd=port(8, 'supply', abs_max=4.8), vddio=port(5, 'supply', abs_max=4.8),
                   gnd=port((6, 7), 'ground')), evidence=EV_IMU).needing(
    bypass(('vdd', 'vddio'), to='gnd', farads=(100e-9, None), name='supply', source='DocID030071 7.1: C1, C2 = '
           '100 nF ceramic as near as possible to the supply pins'))
EV_BARO = Evidence(
    'STMicroelectronics', 'LPS22HHTR', 'HLGA-10 2 x 2', lcsc=('C2827824',), reviewed=AGENT, checked=('pads',),
    source='LPS22HH datasheet DocID030890 Rev 2 (February 2019, https://www.st.com/resource/en/datasheet/lps22hh.pdf): '
           'table 2 pins 1 VDD_IO, 2 SCL, 3 reserved (to GND), 4 SDA, 5 SDO/SA0, 6 CS, 7 INT_DRDY, 8-9 GND, 10 VDD; '
           'VDD 1.7-3.6 V, 4.8 V abs; section 6: 100 nF at the supply pads, CS to VDD_IO for I2C; 7-bit address '
           '5Ch with SA0 on GND')
U4_MODEL = ic(dict(vdd=port(10, 'supply', abs_max=4.8), vddio=port(1, 'supply', abs_max=4.8),
                   sda=port(4, 'open_drain', abs_max=4.8), scl=port(2, 'input', abs_max=4.8),
                   gnd=port((8, 9), 'ground')), evidence=EV_BARO).needing(
    bypass('vdd', to='gnd', farads=(100e-9, None), name='vdd', source='DocID030890 section 6: C1 100 nF as near as '
           'possible to the supply pads'))
EV_ESD = Evidence(
    'STMicroelectronics', 'USBLC6-2SC6', 'SOT23-6L', lcsc=('C7519',), reviewed=AGENT, checked=('pads',),
    source='USBLC6-2 datasheet Doc ID 11265 Rev 5 (October 2011, data/C7519.pdf) figure 1: 1 I/O1, 2 GND, 3 I/O2, '
           '4 I/O2, 5 VBUS, 6 I/O1; VBR 6 V min')
U7_MODEL = ic(dict(io1=port((1, 6), 'analog'), io2=port((3, 4), 'analog'), vbus=port(5, 'supply'),
                   gnd=port(2, 'ground')), evidence=EV_ESD)
EV_TVS = Evidence('hongjiacheng', 'SMF28A', 'SOD-123FL', lcsc=('C41376091',),
                  source='JLC catalogue C41376091: VRWM 28 V, VC 45.4 V, unidirectional (no datasheet read)')
D1_MODEL = tvs(a='2', k='1', v_r=28.0, v_clamp=45.4, evidence=EV_TVS)  # KiCad SOD-123F: pad 1 cathode
EV_SCHOTTKY = Evidence('Jiangsu Changjing', 'B5819W SL', 'SOD-123', lcsc=('C8598',),
                       source='JLC catalogue C8598: 40 V, 1 A, VF 600 mV at 1 A (no datasheet read)')
D2_MODEL = diode(a='2', k='1', vf=(0.2, 0.6), v_r=40.0, i_f=1.0, evidence=EV_SCHOTTKY)
EV_CATCH = Evidence('hongjiacheng', 'DSK16', 'SOD-123FL', lcsc=('C22466351',),
                    source='JLC catalogue C22466351: 60 V, 1 A, VF 700 mV at 1 A (no datasheet read)')
D3_MODEL = diode(a='2', k='1', vf=(0.2, 0.7), v_r=60.0, i_f=1.0, evidence=EV_CATCH)
EV_XTAL = Evidence('Abracon', 'ABM8-272-T3', 'SMD3225-4P', lcsc=('C20625731',),
                   source='Raspberry Pi Hardware design with RP2350 section 4: ABM8-272-T3, 12 MHz, CL 10 pF, ESR 50 ohm, 1k drive resistor and 15 pF loads; catalogue identity checked; awaiting review')
Y1_MODEL = crystal('1', '3', c_load=10e-12, evidence=EV_XTAL)
EV_LED = Evidence('Hubei KENTO Elec', 'KT-0603R / KT-0805G', '0603 / 0805', lcsc=('C2286', 'C2297'),
                  source='KiCad LED_0603/0805 convention: pad 1 cathode (the LED drawings were not read)')
LED_MODEL = diode(a='2', k='1', style='led', evidence=EV_LED)  # cathode mark checked with `pcbdc parts orient`
EV_USBC = Evidence('Korean Hroparts Elec', 'TYPE-C-31-M-12', 'SMD', lcsc=('C165948',),
                   source='KiCad USB_C_Receptacle_HRO_TYPE-C-31-M-12 pad names (A1-B12, SH): USB Type-C contact names')
EV_JST = Evidence('JST', 'SM0xB-SRSS-TB', 'SMD 1 mm', lcsc=('C160407', 'C160404'),
                  source='KiCad JST_SH_SM0xB-SRSS-TB footprints: contacts 1-n, MP mounting tabs; JST-SH 1 A per contact')
EV_L1 = Evidence('ZE', 'ZEMS322520S220MBCA', '1210', lcsc=('C48945865',),
                 source='JLC catalogue C48945865: 22 uH, 1.9 A rated, 2.1 A saturation, DCR 315 mohm (no datasheet read)')
PULL_UP = Part('4.7k', 'Resistor_SMD:R_0402_1005Metric', ('1', '2'), kind='resistor', untyped=('1', '2'))

# ---- Part 2: the board ----

W = H = 46.0
HOLES = ((7.75, 7.75), (38.25, 7.75), (7.75, 38.25), (38.25, 38.25))  # 30.5 mm pattern on the board centre
KICAD = ('Connector_USB', 'Connector_JST', 'Package_DFN_QFN', 'Package_SO', 'Package_LGA', 'Package_TO_SOT_SMD',
         'Crystal', 'Button_Switch_SMD', 'Inductor_SMD', 'Diode_SMD', 'LED_SMD', 'Resistor_SMD', 'Capacitor_SMD')
R0402, C0402, C0805 = 'Resistor_SMD:R_0402_1005Metric', 'Capacitor_SMD:C_0402_1005Metric', 'Capacitor_SMD:C_0805_2012Metric'
NETS = ('GND', 'VBAT', 'VP', 'SYS', 'GATE', 'XOUT_R', '5V', '3V3', 'VBUS', 'SW', 'CB', 'FB', 'SHDN', 'VBAT_SENSE', 'CURR', 'TLM',
        'M1', 'M2', 'M3', 'M4', 'RX_TX', 'RX_RX', 'GPS_TX', 'GPS_RX', 'CC1', 'CC2', 'USB_DP', 'USB_DM', 'DP', 'DM',
        'QSPI_SS', 'QSPI_SCLK', 'QSPI_SD0', 'QSPI_SD1', 'QSPI_SD2', 'QSPI_SD3', 'BOOT', 'RUN', 'XIN', 'XOUT',
        'DVDD', 'LX', 'VREG_AVDD', 'IMU_SCK', 'IMU_MOSI', 'IMU_MISO', 'IMU_CS', 'IMU_INT', 'SDA', 'SCL',
        'VBUS_SENSE', 'LED_STAT', 'LED_STAT_A', 'LED_PWR_A', 'SWCLK', 'SWDIO')
CENTRE = (W / 2, H / 2)


def build() -> Board:
    board = Board('rp2350_fc', outline=Outline(((0, 0), (W, 0), (W, H), (0, H)), corner_radius=1.0),
                  stackup=Stackup(4, routing_layers=('F.Cu', 'In2.Cu', 'B.Cu')),
                  # JLC multilayer floor (0.09 mm track/gap, 0.15 mm via drill), kept above it. Lesson: the
                  # 0.2 mm defaults let no track enter the 0.4 mm-pitch QFN-80 pads (0.2 mm wide, 0.2 mm gaps).
                  fabrication=Fabrication(clearance=0.1, track_width=0.1, via_diameter=0.45, via_drill=0.2))
    for lib in KICAD:
        board.footprints_from(f'footprints/{lib}.pretty')
    board.footprints_from('footprints/FC.pretty')
    n = {name: board.net(name) for name in NETS}

    # Mechanical: holes, then the edge parts (connectors and buttons), then the IMU on the centre.
    for i, (x, y) in enumerate(HOLES, 1):
        board.part(f'H{i}', 'M3', 'FC:MountingHole_M3', {}, At(x, y), 'mech')
        # The courtyard is the 5.5 mm screw head plus 0.55 mm: it reaches past the edge on the 30.5 mm pattern.
        board.allow_overhang(f'H{i}', maximum_mm=0.6, reason='screw-head courtyard past the board edge')
    # USB-C on the north edge, mouth north (rotation 0 faces south); the courtyard's mouth side reaches 4.15 mm.
    board.part('J1', 'USB-C', 'Connector_USB:USB_C_Receptacle_HRO_TYPE-C-31-M-12', USB_C_PINS, At(23, 3.65, 180), 'usb')
    board.allow_overhang('J1', maximum_mm=0.6, reason='receptacle mouth flush with the north edge')
    # JST-SH side entry, mouth on the mounting-tab side (+y at rotation 0): ESC south, receiver and GPS east.
    board.part('J2', 'ESC', 'Connector_JST:JST_SH_SM08B-SRSS-TB_1x08-1MP_P1.00mm_Horizontal', pins(8, 'MP'),
               At(27, H - 3.28, 0), 'esc')
    board.part('J3', 'RX', 'Connector_JST:JST_SH_SM04B-SRSS-TB_1x04-1MP_P1.00mm_Horizontal', pins(4, 'MP'),
               At(W - 3.28, 14, 90), 'uart')
    board.part('J4', 'GPS', 'Connector_JST:JST_SH_SM04B-SRSS-TB_1x04-1MP_P1.00mm_Horizontal', pins(4, 'MP'),
               At(W - 3.28, 24, 90), 'uart')
    board.part('SW1', 'BOOT', 'Button_Switch_SMD:SW_SPST_TS-1088-xR020', pins(2), At(13, 2.0, 0), 'mcu')
    board.part('SW2', 'RESET', 'Button_Switch_SMD:SW_SPST_TS-1088-xR020', pins(2), At(34, 2.0, 0), 'mcu')
    board.part('U3', 'LSM6DS3TR-C', 'Package_LGA:LGA-14_3x2.5mm_P0.5mm_LayoutBorder3x4y', pins(14), At(*CENTRE, 0),
               'imu')
    # The processor west of the IMU, turned 180 degrees: QSPI and the core regulator face south (flash, power), the
    # crystal and SWD face north, its GPIO0-20 side faces the IMU.
    mcu = board.add(MCU, 'U1', At(12, 23, 180), 'mcu')

    north = InRegion((6.5, 5.0, 39.5, 17.5), grid_mm=0.25, rotations=(0, 90, 180, 270))
    south = InRegion((4.0, 29.0, 24.0, 42.0), grid_mm=0.25, rotations=(0, 90, 180, 270))
    power_area = InRegion((27.0, 29.0, 39.0, 39.0), grid_mm=0.25, rotations=(0, 90, 180, 270))
    east = InRegion((29.0, 6.0, 39.5, 27.0), grid_mm=0.25, rotations=(0, 90, 180, 270))
    near_imu = InRegion((20.0, 18.0, 26.5, 28.0), grid_mm=0.25, rotations=(0, 90, 180, 270))

    # Flash south of the QSPI pads (pads 70-75, now on the south side).
    board.part('U2', 'W25Q64JV', 'Package_SO:SOIC-8_5.3x5.3mm_P1.27mm', pins(8),
               At(16, 37.5, 0), 'flash')
    # Barometer north-east, away from the buck's heat and the USB-C mouth; foam over it is an open item.
    board.part('U4', 'LPS22HH', 'Package_LGA:ST_HLGA-10_2x2mm_P0.5mm_LayoutBorder3x2y', pins(10),
               At(25, 13, 0), 'baro')
    board.part('U5', 'LV2862X', 'Package_TO_SOT_SMD:SOT-23-6', pins(6), power_area, 'buck')
    board.part('L1', '22uH', 'Inductor_SMD:L_1210_3225Metric', pins(2), power_area, 'buck')
    board.part('D3', 'DSK16', 'Diode_SMD:D_SOD-123F', pins(2), power_area, 'buck')
    board.part('D1', 'SMF28A', 'Diode_SMD:D_SOD-123F', pins(2), power_area, 'buck')
    board.part('U6', 'AP2112K-3.3', 'Package_TO_SOT_SMD:SOT-23-5', pins(5), At(33, 14, 0), 'ldo')
    board.part('U7', 'USBLC6-2SC6', 'Package_TO_SOT_SMD:SOT-23-6', pins(6), north, 'usb')
    board.part('D2', 'B5819W', 'Diode_SMD:D_SOD-123', pins(2), north, 'usb')
    board.part('Y1', '12MHz', 'Crystal:Crystal_SMD_3225-4Pin_3.2x2.5mm', pins(4),
               At(11.2, 13.0, 90), 'mcu')  # fixed above XIN/XOUT (U1 pads 30-31 face north): a free Y1 left its cell
               # capacitors ~0.7 mm off their slots on every seed against the U1 reservation
    board.part('D_PWR', 'red', 'LED_SMD:LED_0603_1608Metric', pins(2), east, 'ldo')
    board.part('D_STAT', 'green', 'LED_SMD:LED_0805_2012Metric', pins(2), east, 'mcu')

    two = lambda ref, value, fp, a, b, where, module: board.part(ref, value, fp, pins(2), where, module).pins(
        **{'1': n[a], '2': n[b]})
    # Buck: input capacitors, boot, feedback, enable pull-up, output capacitor.
    two('C_VB1', '10uF', C0805, 'VP', 'GND', power_area, 'buck')
    two('C_VB2', '100nF', C0402, 'VP', 'GND', power_area, 'buck')
    two('C_CB', '100nF', C0402, 'CB', 'SW', power_area, 'buck')
    two('R_FBT', '56k', R0402, '5V', 'FB', power_area, 'buck')
    two('R_FBB', '10k', R0402, 'FB', 'GND', power_area, 'buck')
    two('R_EN', '100k', R0402, 'VP', 'SHDN', power_area, 'buck')
    two('C_5V', '22uF', C0805, '5V', 'GND', power_area, 'buck')
    # Protected battery sense: 1.326 V at full 6S, 2.389 V at nominal TVS clamp.
    two('R_VT', '180k', R0402, 'VP', 'VBAT_SENSE', At(2.8, 18.7, 0), 'sense')
    two('R_VB', '10k', R0402, 'VBAT_SENSE', 'GND', At(2.8, 20.7, 0), 'sense')
    two('C_VS', '100nF', C0402, 'VBAT_SENSE', 'GND', At(2.8, 22.4, 0), 'sense')
    # 3.3 V regulator.
    two('C_LI', '1uF', C0402, 'SYS', 'GND', east, 'ldo')
    two('C_LO', '1uF', C0402, '3V3', 'GND', east, 'ldo')
    # USB: CC pull-downs, series terminations at the processor.
    two('R_CC1', '5.1k', R0402, 'CC1', 'GND', north, 'usb')
    two('R_CC2', '5.1k', R0402, 'CC2', 'GND', north, 'usb')
    two('R_DP', '27R', R0402, 'USB_DP', 'DP', north, 'usb')
    two('R_DM', '27R', R0402, 'USB_DM', 'DM', north, 'usb')
    two('R_VBUS_T', '4.7k', R0402, 'VBUS', 'VBUS_SENSE', north, 'usb')
    two('R_VBUS_B', '4.7k', R0402, 'VBUS_SENSE', 'GND', north, 'usb')
    two('C_ESD', '100nF', C0402, 'SYS', 'GND', north, 'usb')
    # Sensors.
    two('C_IMU1', '100nF', C0402, '3V3', 'GND', near_imu, 'imu')
    two('C_IMU2', '100nF', C0402, '3V3', 'GND', near_imu, 'imu')
    two('C_BARO', '100nF', C0402, '3V3', 'GND', east, 'baro')
    for ref, line in (('R_SDA', 'SDA'), ('R_SCL', 'SCL')):  # kind='resistor': the I2C check counts it as a pull-up
        board.add(PULL_UP, ref, east, 'baro').pins(**{'1': n[line], '2': n['3V3']})
    two('C_FL', '100nF', C0402, '3V3', 'GND', south, 'flash')
    # Buttons, LEDs, crystal.
    two('R_BOOT', '1k', R0402, 'QSPI_SS', 'BOOT', south, 'mcu')
    # Load capacitors fixed beside the fixed crystal's pads 1 and 3 (a cell of Y1 lost its slots to the legalizer).
    # Y1 at 90: pad 1 (XIN) bottom right, straight above U1.30; pad 3 (XOUT) top left, reached west of pad 4.
    # Lessons: at 0 the lines crossed (XOUT took 2 vias on every seed); at 180 XIN had to pass GND pad 2 (2 vias).
    two('C_X1', '15pF', C0402, 'XIN', 'GND', At(14.0, 14.1, 0), 'mcu')
    two('C_X2', '15pF', C0402, 'XOUT_R', 'GND', At(8.4, 11.9, 180), 'mcu')
    two('R_PWR', '1k', R0402, '3V3', 'LED_PWR_A', east, 'ldo')
    two('R_STAT', '1k', R0402, 'LED_STAT', 'LED_STAT_A', east, 'mcu')

    # Every pad bound; None is a deliberate no-connect.
    board.components['J1'].pins(A1=n['GND'], A12=n['GND'], B1=n['GND'], B12=n['GND'], SH=n['GND'],
                               A4=n['VBUS'], A9=n['VBUS'], B4=n['VBUS'], B9=n['VBUS'], A5=n['CC1'], B5=n['CC2'],
                               A6=n['USB_DP'], B6=n['USB_DP'], A7=n['USB_DM'], B7=n['USB_DM'], A8=None, B8=None)
    # Custom ESC cable: VBAT, GND, NC, NC, M1-M4; verify the mating cable. Tabs unconnected.
    board.components['J2'].pins(**{'1': n['VBAT'], '2': n['GND'], '3': None, '4': None, '5': n['M1'],
                                  '6': n['M2'], '7': n['M3'], '8': n['M4'], 'MP': None})
    # Receiver and GPS: 1 5V, 2 GND, 3 board TX (to the module's RX), 4 board RX.
    board.components['J3'].pins(**{'1': n['5V'], '2': n['GND'], '3': n['RX_TX'], '4': n['RX_RX'], 'MP': None})
    board.components['J4'].pins(**{'1': n['5V'], '2': n['GND'], '3': n['GPS_TX'], '4': n['GPS_RX'], 'MP': None})
    board.components['SW1'].pins(**{'1': n['BOOT'], '2': n['GND']})
    board.components['SW2'].pins(**{'1': n['RUN'], '2': n['GND']})
    board.components['U2'].pins(**{'1': n['QSPI_SS'], '2': n['QSPI_SD1'], '3': n['QSPI_SD2'], '4': n['GND'],
                                  '5': n['QSPI_SD0'], '6': n['QSPI_SCLK'], '7': n['QSPI_SD3'], '8': n['3V3']})
    board.components['U3'].pins(**{'1': n['IMU_MISO'], '2': n['GND'], '3': n['GND'], '4': n['IMU_INT'], '5': n['3V3'],
                                  '6': n['GND'], '7': n['GND'], '8': n['3V3'], '9': None, '10': None, '11': None,
                                  '12': n['IMU_CS'], '13': n['IMU_SCK'], '14': n['IMU_MOSI']})
    board.components['U4'].pins(**{'1': n['3V3'], '2': n['SCL'], '3': n['GND'], '4': n['SDA'], '5': n['GND'],
                                  '6': n['3V3'], '7': None, '8': n['GND'], '9': n['GND'], '10': n['3V3']})
    board.components['U5'].pins(**{'1': n['CB'], '2': n['GND'], '3': n['FB'], '4': n['SHDN'], '5': n['VP'],
                                  '6': n['SW']})
    board.components['L1'].pins(**{'1': n['SW'], '2': n['5V']})
    board.components['D3'].pins(**{'1': n['SW'], '2': n['GND']})
    board.components['D1'].pins(**{'1': n['VP'], '2': n['GND']})
    board.components['D2'].pins(**{'1': n['SYS'], '2': n['VBUS']})
    board.components['U6'].pins(**{'1': n['SYS'], '2': n['GND'], '3': n['SYS'], '4': None, '5': n['3V3']})
    board.components['U7'].pins(**{'1': n['USB_DP'], '6': n['USB_DP'], '3': n['USB_DM'], '4': n['USB_DM'],
                                  '5': n['SYS'], '2': n['GND']})
    board.components['Y1'].pins(**{'1': n['XIN'], '2': n['GND'], '3': n['XOUT_R'], '4': n['GND']})
    board.components['D_PWR'].pins(**{'1': n['GND'], '2': n['LED_PWR_A']})
    board.components['D_STAT'].pins(**{'1': n['GND'], '2': n['LED_STAT_A']})

    board.part('Q_REV', 'DMP6023LE', 'Package_TO_SOT_SMD:SOT-223-3_TabPin2', pins(3),
               At(31.75, 20, 0), 'input').pins(**{'1': n['GATE'], '2': n['VBAT'], '3': n['VP']})
    two('R_GATE', '100k', R0402, 'GATE', 'GND', power_area, 'input')
    two('D_Z', 'BZT52C12', 'Diode_SMD:D_SOD-123', 'VP', 'GATE', power_area, 'input')
    two('D_OR', 'B5819W', 'Diode_SMD:D_SOD-123', 'SYS', '5V', east, 'power-or')
    two('R_XOUT', '1k', R0402, 'XOUT', 'XOUT_R', AROUND_U1, 'mcu')
    processor(board, n, mcu)
    models(board)
    board.rail(n['VP'], n['SYS'], n['VBAT'], n['5V'], n['3V3'], n['VBUS'], n['DVDD'], n['VREG_AVDD'], n['GND'])
    board.plane(n['GND'], layer='In1.Cu')
    board.connector('J1', 'J2', 'J3', 'J4')
    placement_rules(board)
    purchasing(board)
    power(board, n)
    intent(board, n)
    critical_nets(board, n)
    open_items(board)
    return board


def pins(count: int, *extra: str) -> dict:
    from pcbdc import Pin
    return {str(p): Pin(str(p)) for p in (*range(1, count + 1), *extra)}


USB_C_PINS = {name: __import__('pcbdc').Pin(name) for name in (
    'A1', 'A4', 'A5', 'A6', 'A7', 'A8', 'A9', 'A12', 'B1', 'B4', 'B5', 'B6', 'B7', 'B8', 'B9', 'B12', 'SH')}


def models(board: Board) -> None:
    for ref, model in (('U2', U2_MODEL), ('U3', U3_MODEL), ('U4', U4_MODEL), ('U5', U5_MODEL), ('U6', U6_MODEL),
                       ('U7', U7_MODEL), ('D1', D1_MODEL), ('D2', D2_MODEL), ('D3', D3_MODEL), ('Y1', Y1_MODEL)):
        board.device(ref, model)
    board.device('D_OR', D2_MODEL)
    board.device('Q_REV', mosfet('p', g='1', d='2', s='3', vgs_th=(1, 3), vgs_on=4.5,
        rds_on=0.035, vgs_max=20, vds_max=60, id_max=7, body_vf=(0.5, 1.2),
        evidence=Evidence('Diodes Incorporated', 'DMP6023LE-13', 'SOT-223', lcsc=('C154901',),
            source='DMP6023LE datasheet: 60 V, 35 mohm at -4.5 V; 1 G, 2 D, 3 S; awaiting review')))
    board.device('D_Z', diode(a='2', k='1', style='zener', vz=12,
        evidence=Evidence('MDD', 'BZT52C12', 'SOD-123', lcsc=('C173429',), source='12 V gate clamp; awaiting review')))
    board.device(('D_PWR', 'D_STAT'), LED_MODEL)
    board.device(('SW1', 'SW2'), switch())
    board.device('L1', link(henries=22e-6, ohms=0.315, i_max=1.9, evidence=EV_L1))
    board.device(tuple(r for r in board.components if r.startswith('R_')), resistor(tol=0.01))  # 1 % parts
    board.device(tuple(r for r in board.components if r.startswith('C_')), capacitor())
    board.device('J1', connector(('A4', 'A5', 'A6', 'A7', 'B5', 'A1'), evidence=EV_USBC))
    board.device('J2', connector(('1', '2', '3', '4', '5', '6', '7', '8'), rated_a=1.0, evidence=EV_JST))
    board.device(('J3', 'J4'), connector(('1', '2', '3', '4'), rated_a=1.0, evidence=EV_JST))


# ---- Part 3: processor pins and its supply parts ----
# Pads by role from the RP2350 datasheet figure 3 (mcu/rp2350b.py); the library model carries the section 6 needs.

IOVDD = ('5', '15', '24', '29', '41', '50', '60', '76')
MCU_SUPPLY = {**dict.fromkeys(IOVDD, '3V3'), '59': '3V3', '64': '3V3', '68': '3V3', '69': '3V3',
              '10': 'DVDD', '32': 'DVDD', '51': 'DVDD', '65': 'DVDD', '61': 'VREG_AVDD', '62': 'GND', '63': 'LX',
              '81': 'GND', '30': 'XIN', '31': 'XOUT', '33': 'SWCLK', '34': 'SWDIO', '35': 'RUN', '66': 'DM',
              '67': 'DP', '70': 'QSPI_SD3', '71': 'QSPI_SCLK', '72': 'QSPI_SD0', '73': 'QSPI_SD2', '74': 'QSPI_SD1',
              '75': 'QSPI_SS'}
MCU = Part('RP2350B', library.QFN80, tuple(str(p) for p in range(1, 82)),
           untyped=tuple(p for p in MCU_SUPPLY if p not in ('5', '81')),
           functions=dict(supply=Supply(vdd='5', gnd='81')),  # names 3V3 a supply for the I2C pull-up check
           mux=type('PadMux', (), {'allows': staticmethod(
               lambda pad, kind, instance=None, role=None: TABLE.allows(TABLE.HEADER_GPIO[str(pad)], kind, instance, role))})(),
           mux_pads=tuple(TABLE.HEADER_GPIO), device=library.device('RP2350B'), manufacturer='Raspberry Pi',
           mpn='RP2350B', lcsc='C42415655')


AROUND_U1 = InRegion((4.6, 12.0, 20.6, 34.0), grid_mm=0.25, rotations=(0, 90, 180, 270))  # cell members' domain


def processor(board: Board, n, mcu) -> None:
    mcu.pins(**{pad: n[net] for pad, net in MCU_SUPPLY.items()})
    plan = board.mcu_pins(mcu, table='rp2350b')
    plan.bus('imu', SPI.controller, sck=n['IMU_SCK'], mosi=n['IMU_MOSI'], miso=n['IMU_MISO'], cs=n['IMU_CS'])
    plan.bus('baro', I2C, sda=n['SDA'], scl=n['SCL'])
    plan.bus('receiver', UART, tx=n['RX_TX'], rx=n['RX_RX'])
    plan.bus('gps', UART, tx=n['GPS_TX'], rx=n['GPS_RX'])
    plan.lines('motors', OUT, kind='pio', swappable=True, m1=n['M1'], m2=n['M2'], m3=n['M3'], m4=n['M4'])
    plan.lines('inputs', IN, imu_int=n['IMU_INT'], usb_vbus=n['VBUS_SENSE'])
    plan.lines('led', OUT, stat=n['LED_STAT'])
    plan.adc('sense', vbat=n['VBAT_SENSE'])
    plan.assign()
    for pad in TABLE.HEADER_GPIO:  # GPIOs the plan left free stay open
        if pad not in board.components['U1'].connections:
            mcu.pins(**{pad: None})
    board.permit(pin_swaps=True)

    # Core regulator and supply parts (datasheet sections 6.1 and 6.3.8, figure 22; values from the library models)
    # in one cell, in U1's own frame (rotation 0: pads 1-20 west, 21-40 south, 41-60 east, 61-80 north, centres at
    # +-4.95 mm, 0.4 mm pitch). Each capacitor sits just outside the 5.6 mm courtyard, in front of the pad it serves. The
    # north row keeps x < 2 free: USB (pads 66-67) and QSPI (70-75) leave there; the crystal pads 30-31 keep a gap in
    # the south row. The regulator loop (LX 63, VIN 64, FB 65, AVDD 61) sits off the north-east corner.
    for ref, source, a, b in (
        ('L2', 'AOTA-B201610S3R3-101-T', 'LX', 'DVDD'),
        *((r, 'CL05A475MP5NRNC', a, b) for r, a, b in (('C_VIN', '3V3', 'GND'), ('C_VOUT', 'DVDD', 'GND'),
                                                       ('C_FILT', 'VREG_AVDD', 'GND'), ('C_DVF', 'DVDD', 'GND'))),
        *((r, 'CL05B104KO5NNNC', 'DVDD', 'GND') for r in ('C_DV1', 'C_DV2')),
        *((r, 'CL05B104KO5NNNC', '3V3', 'GND') for r in ('C_ADC', 'C_IO1', 'C_IO2', 'C_IO3', 'C_IO4', 'C_IO5', 'C_IO6')),
    ):
        board.add(library.part(source), ref, AROUND_U1, 'mcu').pins(**{'1': n[a], '2': n[b]})
    board.part('R_FILT', '33R', 'Resistor_SMD:R_0402_1005Metric', pins(2), AROUND_U1, 'mcu').pins(
        **{'1': n['3V3'], '2': n['VREG_AVDD']})
    board.cell('U1', {
        'R_DP': (1.3, -7.2, 270), 'R_DM': (0.1, -7.2, 270),
        'R_XOUT': (1.1, 6.8, 270),
        'C_VIN': (2.6, -6.9, 90), 'L2': (4.2, -7.4, 90), 'C_VOUT': (4.2, -9.8, 0),       # VIN 64, LX 63, COUT at L2
        'C_FILT': (6.4, -5.0, 270), 'R_FILT': (6.4, -7.0, 270),                          # AVDD 61 RC filter
        'C_ADC': (6.8, -3.4, 0), 'C_DV2': (6.8, -1.0, 0), 'C_IO5': (6.8, 0.2, 0), 'C_IO4': (6.8, 3.8, 0),
        'C_IO1': (-6.8, -2.2, 180), 'C_DV1': (-6.8, -0.2, 180), 'C_IO2': (-6.8, 1.8, 180),
        'C_IO3': (-1.0, 6.8, 270), 'C_DVF': (3.2, 6.8, 270), 'C_IO6': (-2.2, -6.8, 90),
    }, reason='RP2350 supply capacitors and core regulator at their pads (sections 6.1, 6.3.8)',
       # Each capacitor is radial, straight out from the pad it serves, so the pads beside it escape past its
       # 0.5 mm width. Lesson: a first ring of tangential capacitors 1 mm in front of the pads walled off 51
       # escapes on every seed. C_IO3 and C_DVF keep clear of XIN/XOUT (pads 30-31). The reservation covers the
       # ring only: the IMU sits east and the flash south of it.
       area=(-7.8, -10.1, 7.8, 7.8), follow=True,
       vias=[('GND', x, y, 0.2, 0.45) for x in (-0.9, 0, 0.9) for y in (-0.9, 0, 0.9)])
    board.allow_via_in_pad('U1', ('81',), treatment='filled-capped')
    for pad, ref, mm in (('64', 'C_VIN', 2.5), ('68', 'C_VIN', 3.0), ('61', 'C_FILT', 3.0), ('32', 'C_DVF', 3.0),
                         ('10', 'C_DV1', 3.0), ('51', 'C_DV2', 3.0), ('59', 'C_ADC', 3.0), ('5', 'C_IO1', 3.0),
                         ('15', 'C_IO2', 3.0), ('29', 'C_IO3', 3.0), ('41', 'C_IO4', 3.0), ('50', 'C_IO5', 3.0),
                         ('76', 'C_IO6', 3.0)):
        board.decouple(f'U1.{pad}', ref, maximum_mm=mm, id=f'decouple:U1.{pad}',
                       reason=f'RP2350 section 6.1/6.3.8: close to pad {pad} (3 mm: our limit)')
    board.pin_proximity('vreg-lx', 'U1.63', 'L2.1', maximum_mm=3.0, reason='LX loop small (section 6.3.8.1)')
    board.pin_proximity('vreg-cout', 'L2.2', 'C_VOUT.1', maximum_mm=2.0, reason='COUT at the inductor output '
                        '(figure 26)')


def placement_rules(board: Board) -> None:
    # Cells: exact slots in each owner's frame at rotation 0, so the loops are decided at compile time.
    # LV2862 (SOT-23-6: 1 CB, 2 GND, 3 FB left; 4 SHDN, 5 VIN, 6 SW right, 0.95 mm pitch): L1 and D3 above SW,
    # COUT at L1's output, CIN beside VIN, boot and feedback parts beside CB and FB (section 8.4.1).
    board.cell('Q_REV', {'D_Z': (5.8, 0, 90), 'R_GATE': (5.8, 3, 0)},
               reason='Reverse PMOS and gate clamp kept together', area='auto', follow=True)
    board.cell('U5', {
        'L1': (2.6, -3.5, 0), 'D3': (-2.0, -3.5, 180), 'C_5V': (6.2, -3.5, 90),
        'C_VB2': (3.0, 0.0, 90), 'C_VB1': (5.6, 0.6, 90), 'R_EN': (3.0, 2.0, 180),
        'C_CB': (-3.1, -0.9, 180), 'R_FBB': (-3.1, 1.0, 180), 'R_FBT': (-3.1, 2.2, 0),
    }, reason='LV2862 switching loop and its small parts at their pins (SNVSA49B 8.4.1)', area='auto', follow=True)
    # AP2112K (SOT-25: 1 VIN, 2 GND, 3 EN left; 4 NC, 5 VOUT right): 1 uF at VIN and at VOUT.
    board.cell('U7', {'C_ESD': (3.4, 0, 0), 'R_VBUS_T': (0, -2.4, 0),
                      'R_VBUS_B': (2.4, -2.4, 0)}, area='auto', follow=True,
               reason='Local ESD supply bypass and cable VBUS detector; return to isolated SYS')
    board.cell('U6', {'C_LI': (-3.6, -0.95, 180), 'C_LO': (3.6, -0.95, 0)},
               reason='AP2112 input and output capacitors at their pins', area='auto', follow=True)
    # Off its slot by 0.3-1.3 mm on every seed (the legalizer moves it; no refusal is recorded), within 3 mm.
    board.cell('R_VB', {'C_VS': (0.0, 1.7, 0), 'R_VT': (0.0, -2.0, 0)}, reason='sense filter capacitor beside the divider\'s low leg',
               area='auto', follow=True)
    # LSM6DS3TR-C (LGA-14: VDD pad 8 at (1.16, 0.75), VDDIO pad 5 at (-0.5, 0.91)): 100 nF at each.
    board.cell('U3', {'C_IMU1': (2.4, 0.75, 90), 'C_IMU2': (-0.5, 2.2, 0)}, reason='LSM6DS3TR-C 7.1 capacitors',
               area='auto', follow=True)
    board.cell('U4', {'C_BARO': (-0.5, -2.2, 0)}, reason='LPS22HH 100 nF at VDD (pad 10)', area='auto', follow=True)
    board.cell('U2', {'C_FL': (3.6, -3.6, 0)}, reason='flash 100 nF at VCC (pad 8)', area='auto', follow=True)
    board.decouple('U5.5', 'C_VB2', maximum_mm=2.5, reason='LV2862 8.4.1 item 2: CIN close to VIN')
    board.decouple('U5.5', 'C_VB1', maximum_mm=5.0, id='decouple-bulk:U5.5', reason='LV2862 8.2.2.5 bulk input capacitor')
    board.pin_proximity('buck-sw', 'U5.6', 'L1.1', maximum_mm=4.0, reason='LV2862 8.4.1 item 3: L1 close to SW')
    board.pin_proximity('buck-diode', 'U5.6', 'D3.1', maximum_mm=4.0, reason='catch diode on the switch node')
    board.pin_proximity('buck-cb', 'U5.1', 'C_CB.1', maximum_mm=2.0, reason='boot capacitor at CB')
    board.pin_proximity('buck-fb', 'U5.3', 'R_FBB.1', maximum_mm=3.0, reason='LV2862 8.4.1 item 1: FB divider close')
    board.decouple('L1.2', 'C_5V', maximum_mm=4.0, reason='LV2862 8.4.1 item 4: COUT at L1 and D1')
    board.pin_proximity('tvs-esc', 'J2.1', 'D1.1', maximum_mm=10.0, reason='TVS at the pack input')
    board.decouple('U6.1', 'C_LI', maximum_mm=2.5, reason='AP2112 1 uF at VIN')
    board.decouple('U6.5', 'C_LO', maximum_mm=2.5, reason='AP2112 1 uF at VOUT')
    board.decouple('U3.8', 'C_IMU1', maximum_mm=2.5, reason='LSM6DS3TR-C 7.1: 100 nF at VDD')
    board.decouple('U3.5', 'C_IMU2', maximum_mm=2.5, reason='LSM6DS3TR-C 7.1: 100 nF at VDDIO')
    board.decouple('U4.10', 'C_BARO', maximum_mm=2.0, reason='LPS22HH section 6: 100 nF at the supply pads')
    board.decouple('U2.8', 'C_FL', maximum_mm=3.0, reason='flash VCC decoupling')
    board.pin_proximity('esd-usb', 'J1.A6', 'U7.1', maximum_mm=8.0, reason='ESD array at the receptacle')
    board.pin_proximity('xtal-in', 'U1.30', 'Y1.1', maximum_mm=6.0, reason='crystal next to XIN/XOUT')
    board.pin_proximity('xtal-c1', 'Y1.1', 'C_X1.1', maximum_mm=2.5, reason='load capacitor at the crystal')
    board.pin_proximity('xtal-c2', 'Y1.3', 'C_X2.1', maximum_mm=2.5, reason='load capacitor at the crystal')
    board.pin_proximity('vbat-filter', 'R_VB.1', 'C_VS.1', maximum_mm=3.0, reason='sense filter at the divider')
    board.escape_rooms(reason='fine-pitch pads need room to leave', min_pads=10, exclude=('J1', 'J2', 'U1', 'U3'))  # U1, U3: cell caps and the fixed IMU


# ---- Part 4: purchasing ----

PARTS = {
    'Q_REV': ('Diodes Incorporated', 'DMP6023LE-13', 'C154901', 'Extended'),
    'D_Z': ('MDD', 'BZT52C12', 'C173429', 'Extended'),
    'D_OR': ('Jiangsu Changjing', 'B5819W SL', 'C8598', 'Basic'),
    'R_VT': ('UNI-ROYAL', '0402WGF1803TCE', 'C25760', 'Extended'),  # ref: (manufacturer, MPN, LCSC, class)
    'U1': ('Raspberry Pi', 'RP2350B', 'C42415655', 'Extended'),
    'U2': ('Winbond', 'W25Q64JVSSIQ', 'C179171', 'Extended'),
    'U3': ('STMicroelectronics', 'LSM6DS3TR-C', 'C967633', 'Extended'),
    'U4': ('STMicroelectronics', 'LPS22HHTR', 'C2827824', 'Extended'),
    'U5': ('Texas Instruments', 'LV2862XLVDDCR', 'C3200285', 'Extended'),
    'U6': ('Diodes Incorporated', 'AP2112K-3.3TRG1', 'C51118', 'Extended'),
    'U7': ('STMicroelectronics', 'USBLC6-2SC6', 'C7519', 'Extended'),
    'L1': ('ZE', 'ZEMS322520S220MBCA', 'C48945865', 'Extended'),
    'L2': ('Abracon', 'AOTA-B201610S3R3-101-T', 'C42411119', 'Extended'),
    'J1': ('Korean Hroparts Elec', 'TYPE-C-31-M-12', 'C165948', 'Extended'),
    'J2': ('JST', 'SM08B-SRSS-TB(LF)(SN)', 'C160407', 'Extended'),
    'J3': ('JST', 'SM04B-SRSS-TB(LF)(SN)', 'C160404', 'Extended'),
    'J4': ('JST', 'SM04B-SRSS-TB(LF)(SN)', 'C160404', 'Extended'),
    'D1': ('hongjiacheng', 'SMF28A', 'C41376091', 'Preferred'),
    'D2': ('Jiangsu Changjing', 'B5819W SL', 'C8598', 'Basic'),
    'D3': ('hongjiacheng', 'DSK16', 'C22466351', 'Preferred'),
    'Y1': ('Abracon', 'ABM8-272-T3', 'C20625731', 'Extended'),
    'SW1': ('XUNPU', 'TS-1088-AR02016', 'C720477', 'Basic'),
    'SW2': ('XUNPU', 'TS-1088-AR02016', 'C720477', 'Basic'),
    'D_PWR': ('Hubei KENTO Elec', 'KT-0603R', 'C2286', 'Basic'),
    'D_STAT': ('Hubei KENTO Elec', 'KT-0805G', 'C2297', 'Basic'),
    'C_VB1': ('Murata', 'GRM21BR61H106KE43L', 'C440198', 'Basic'),
    'C_VB2': ('Samsung Electro-Mechanics', 'CL05B104KB54PNC', 'C307331', 'Basic'),
    'C_5V': ('Samsung Electro-Mechanics', 'CL21A226MAQNNNE', 'C45783', 'Basic'),
    'R_FBT': ('UNI-ROYAL', '0402WGF5602TCE', 'C25796', 'Preferred'),
    'R_DP': ('UNI-ROYAL', '0402WGF270JTCE', 'C25100', 'Extended'),
    'R_DM': ('UNI-ROYAL', '0402WGF270JTCE', 'C25100', 'Extended'),
    'C_X1': ('FH', '0402CG150J500NT', 'C1548', 'Basic'),
    'C_X2': ('FH', '0402CG150J500NT', 'C1548', 'Basic'),
    'R_FILT': ('UNI-ROYAL', '0402WGF330JTCE', 'C25105', 'Basic'),
}
BY_VALUE = {  # 0402 Basic parts by value
    ('resistor', '10k'): ('UNI-ROYAL', '0402WGF1002TCE', 'C25744'),
    ('resistor', '100k'): ('UNI-ROYAL', '0402WGF1003TCE', 'C25741'),
    ('resistor', '5.1k'): ('UNI-ROYAL', '0402WGF5101TCE', 'C25905'),
    ('resistor', '4.7k'): ('UNI-ROYAL', '0402WGF4701TCE', 'C25900'),
    ('resistor', '1k'): ('UNI-ROYAL', '0402WGF1001TCE', 'C11702'),
    ('capacitor', '100nF'): ('Samsung Electro-Mechanics', 'CL05B104KO5NNNC', 'C1525'),
    ('capacitor', '1uF'): ('Samsung Electro-Mechanics', 'CL05A105KA5NQNC', 'C52923'),
    ('capacitor', '4.7uF'): ('Samsung Electro-Mechanics', 'CL05A475MP5NRNC', 'C23733'),
}


def purchasing(board: Board) -> None:
    for ref, c in board.components.items():
        if ref.startswith('H'):
            board.assembly_flags(ref, exclude_from_bom=True, exclude_from_position_files=True)
            continue
        if ref in PARTS:
            maker, mpn, lcsc, cls = PARTS[ref]
        else:
            kind = 'resistor' if ref.startswith('R_') else 'capacitor'
            maker, mpn, lcsc = BY_VALUE[(kind, c.value.replace('uF', 'uF'))]
            cls = 'Basic'
        board.sourcing(ref, manufacturer=maker, mpn=mpn)
        board.supplier(ref, lcsc=lcsc, jlc_class=cls)
    board.part_spec('Q_REV', 'type~P-Channel', 'v>=60V', 'rds<=35mOhm@4.5V',
                    function='mosfet', package='SOT-223', reason='6S reverse input; clamped gate drive')
    board.part_spec('D_Z', 'vz=12V', function='zener', package='SOD-123',
                    reason='Keep PMOS gate below its 20 V maximum')
    board.part_spec('R_VT', 'r=180k', 'v>=50V', function='resistor', package='0402',
                    reason='Battery divider above reversed-pack protection; 45.4 V transient')
    board.part_spec('D_OR', 'v>=20V', 'i>=1A', function='schottky', reason='Block SYS from buck/peripheral rail')
    board.part_spec('U5', 'vin>=40V', 'iout>=0.5A', function='buck', package='SOT-23-6',
                    reason='budget: 0.35 A at 5 V from 6-25.2 V; 65 V absolute for 6S spikes (datasheet)')
    board.part_spec('U6', 'vout=3.3V', 'iout>=300mA', function='ldo',
                    reason='budget: 0.15 A at 3.3 V; dropout <= 0.4 V from 4.3 V (datasheet)')
    board.part_spec('L1', 'l=22uH', 'isat>=1.2A', function='inductor', reason='above the 1.2 A LV2862 current limit')
    board.part_spec('D3', 'v>=40V', 'i>=1A', function='schottky', reason='catch diode, 1.25 x 25.2 V (8.2.2.4)')
    board.part_spec('D2', 'v>=20V', 'i>=1A', function='schottky', reason='VBUS OR diode, 0.5 A')
    board.part_spec('D1', 'vrwm>=26V', 'vclamp<=60V', function='tvs', reason='stand-off above 25.2 V, clamp below 65 V')
    board.part_spec('C_VB1', 'c=10uF', 'v>=50V', function='capacitor', package='0805', reason='2 x the 25.2 V pack')
    board.part_spec('C_5V', 'c=22uF', 'v>=10V', function='capacitor', package='0805', reason='5 V output, 10-100 uF')
    board.part_spec('Y1', 'f=12MHz', function='crystal', reason='USB bootloader default 12 MHz (RP2350 table 2)')


# ---- Part 5: power tree ----


def power(board: Board, n) -> None:
    board.power_environment(ambient_c=50, rise_c=20)
    board.power_source('J2.1', volts=25.2, capacity_a=1.0, name='battery')  # JST-SH contact rating 1 A
    board.power_source('J1.A4', volts=5.0, capacity_a=0.5, name='usb')  # default USB 2.0 port
    board.power_convert('U5', '5', '6', volts=5.05, efficiency=0.8, sources=('battery',))
    board.power_series('L1', sources=('battery',))
    board.power_series('D2', input='2', output='1', sources=('usb',))
    board.power_series('D_OR', input='2', output='1', sources=('battery',))
    board.power_series('Q_REV', input='2', output='3', sources=('battery',))
    board.power_convert('U6', '1', '5', volts=3.3, linear=True)
    # 5 V loads: planning values to measure at bring-up (a receiver 50-100 mA, an M10 GPS 30-60 mA).
    board.power_load('J3.1', 0.10)
    board.power_load('J4.1', 0.10)
    # 3.3 V: RP2350 at 150 MHz with USB (planning), flash read 25 mA max, sensors under 1 mA each, LEDs 1.3 mA (the status LED is in U1's figure).
    board.power_load('U1.64', 0.10)
    board.power_load('U2.8', 0.025)
    board.power_load('U3.8', 0.001)
    board.power_load('U4.10', 0.001)
    board.power_load('R_PWR.1', 0.0013)
    board.power_capacity_margin(20, reason='keep 20 % of the USB port and of the JST-SH contact spare')
    board.dissipation('U6', theta_ja_c_per_w=184, max_c=110, reason='SOT25 184 C/W (DS39724); 110 C keeps 40 C '
                      'below the 150 C junction limit at 50 C inside a frame')
    board.dissipation('U5', theta_ja_c_per_w=102, max_c=110, reason='SOT-23-6 102 C/W (SNVSA49B 6.4), 80 % '
                      'efficiency assumed at 25.2 V (figure 6-2 shows 12 V only)')
    board.ampacity(reason='every power branch carries its peak within IPC-2221 at 20 C rise')
    for net, w in (('VBAT', 0.5), ('VP', 0.5), ('SYS', 0.4), ('5V', 0.4), ('SW', 0.5), ('VBUS', 0.4)):
        board.route_net(n[net], width_mm=0.25, preferred_width_mm=w, priority=20 if net == 'SW' else 2,
                        layers=('F.Cu',) if net == 'SW' else None)
    board.route_net(n['3V3'], width_mm=0.2, preferred_width_mm=0.3, priority=1)


# ---- Part 6: circuit intent ----


def intent(board: Board, n) -> None:
    g = n['GND']
    # 6.6 V: 2S at 3.3 V per cell, the usual low-voltage alarm; below about 6.4 V the 5 V rail can fall out of
    # regulation (output maximum plus the derived headroom), which a 2S pack only reaches past its alarm.
    board.expect.switching_supply_range(device='U5', input=n['VP'], output=n['5V'], return_net=g,
                                        input_min_v=6.6, input_max_v=25.2, required_min_v=4.75, required_max_v=5.35,
                                        load_a=0.35)
    board.expect.linear_supply_range(device='U6', input=n['SYS'], output=n['3V3'], return_net=g, input_min_v=4.3,
                                     input_max_v=5.4, required_min_v=3.2, required_max_v=3.4, load_a=0.15)
    for ref in ('U2', 'U3', 'U4', 'U6'):
        board.expect.decoupled(device=ref, min_farads=100e-9)
    board.expect.i2c_bus(sda=n['SDA'], scl=n['SCL'], rail=n['3V3'], volts=3.3)
    board.expect.crystal_load(device='Y1', return_net=g, stray=3e-12, tolerance=0.1)
    board.expect.divider(top=n['VBUS'], tap=n['VBUS_SENSE'], bottom=g, ratio=0.5, tolerance=0.02)
    board.expect.decoupled(device='U7', min_farads=100e-9)
    board.expect.divider(top=n['VP'], tap=n['VBAT_SENSE'], bottom=g, ratio=10 / 190, tolerance=0.02)
    rd = dict(min_ohm=5100 * 0.9, max_ohm=5100 * 1.1)  # Type-C sink Rd 5.1k
    board.expect.pull('J1.A5', to=g, **rd)
    board.expect.pull('J1.B5', to=g, **rd)
    board.expect.diode_orientation(device='D2', anode=n['VBUS'], cathode=n['SYS'])
    board.expect.diode_orientation(device='D3', anode=g, cathode=n['SW'])
    board.expect.diode_orientation(device='D_PWR', anode=n['LED_PWR_A'], cathode=g)
    board.expect.diode_orientation(device='D_STAT', anode=n['LED_STAT_A'], cathode=g)
    board.expect.clamp_rating(device='D1', line=n['VP'], v_max=25.2)
    board.expect.clamp(device='U7', lines=[n['USB_DP'], n['USB_DM']], return_net=g, rail=n['SYS'])
    board.expect.reverse_polarity(device='Q_REV', input=n['VBAT'], output=n['VP'], return_net=g)
    board.expect.supply_or(sources=[n['VBUS'], n['5V']], devices=['D2', 'D_OR'], output=n['SYS'])
    board.expect.no_path(n['SYS'], n['VBAT'], via_rails=True, cls=Hard)
    board.expect.no_path(n['SYS'], n['5V'], via_rails=True, cls=Hard)
    board.expect.no_path(n['5V'], n['VBUS'], via_rails=True, cls=Hard)  # the buck never back-feeds the host
    board.expect.series_element(a='J1.A6', b='U1.67', through=['R_DP'], min_ohm=25.6, max_ohm=28.4)
    board.expect.series_element(a='J1.A7', b='U1.66', through=['R_DM'], min_ohm=25.6, max_ohm=28.4)
    board.limit_resistor('R_PWR', lambda ohms: (3.3 - 2.0) / ohms, amps=0.0013, tolerance=0.3,
                         reason='about 1.3 mA: visible, not glaring (Vf about 2.0 V)')
    board.series('R_DP', 'R_DM')


# ---- Part 7: critical nets ----


def critical_nets(board: Board, n) -> None:
    for net in ('DP', 'DM', 'USB_DP', 'USB_DM'):
        board.route_net(n[net], layers=('F.Cu',), priority=30)
    for net in ('LX', 'XIN', 'XOUT', 'XOUT_R'):
        board.route_net(n[net], layers=('F.Cu',), priority=20,
                        role='power' if net in ('SW', 'LX') else 'clock')
    board.keep_nets_out('U3', [n[x] for x in ('VBAT', 'VP', 'SW', 'LX', 'M1', 'M2', 'M3', 'M4')],
                        margin_mm=1, reason='Keep switched and external drive copper away from gyro')
    board.net_class(n['SW'], 'switch_node', max_area_mm2=20, max_vias=0, layers=('F.Cu',), cls=Soft,
                    reason='LV2862 8.4.1: SW, L1, D3 copper as small as possible')
    board.net_class(n['LX'], 'switch_node', max_area_mm2=6, max_vias=0, layers=('F.Cu',), cls=Soft,
                    reason='RP2350 6.3.8.1: VREG_LX loop small, on the top layer')
    board.net_class(n['FB'], 'feedback', max_length_mm=8, cls=Soft, reason='LV2862 8.4.1 item 1: FB short')
    for net in ('XIN', 'XOUT', 'XOUT_R'):
        board.net_class(n[net], 'crystal', max_length_mm=10, max_vias=0, cls=Soft,
                        reason='crystal beside its pads; 10 mm of 0.1-0.2 mm track over GND is under 1 pF, inside the '
                               '3 pF stray of crystal_load')
    board.signal_path('usb-dp', 'U1.67', 'J1.A6', through=['R_DP'], source_within_mm=3,
                      max_length_mm=60, max_vias=4, reason='USB full-speed source resistor beside MCU')
    board.signal_path('usb-dm', 'U1.66', 'J1.A7', through=['R_DM'], source_within_mm=3,
                      max_length_mm=60, max_vias=4, pair='usb-dp', max_skew_mm=3,
                      reason='USB full-speed source resistor beside MCU')
    board.route_net(n['GND'], preferred_width_mm=0.3)
    for pin in ('U1.62', 'U1.81', 'U2.4', 'U3.6', 'U3.7', 'U4.8', 'U4.9', 'U5.2', 'U6.2', 'U7.2', 'D1.2', 'D3.2'):
        board.plane_path(pin, min_vias=9 if pin == 'U1.81' else 1,
                         min_width_mm=0.3 if pin == 'U1.81' else 0.1, within_mm=3,
                         reason='Project minimum ground access; MCU EP thermal array needs review')
    board.requirement('ground:thermal-array', Hard, '[Major] Verify MCU EP ground copper and thermal vias against reference design')
    board.diff_pair(n['USB_DP'], n['USB_DM'], gap_mm=0.2, max_skew_mm=10, max_uncoupled_mm=30, cls=Soft,
                    reason='USB full speed (12 Mbit/s): loose limits, coupled routing not needed')


# ---- Part 8: open items ----
# The text starts with the severity: what happens if the item turns out badly.


def open_items(board: Board) -> None:
    board.requirement('usb:vbus-control', Hard, '[Major] Firmware enables USB pullup only with valid VBUS; BOOTSEL must use USB-only power until qualified')
    board.requirement('usb:input-surges', Hard, '[Major] U7 protects data relative to SYS; qualify VBUS hot-plug and ESD at J1 separately')
    board.requirement('verification:coverage', Hard, '[Major] Close exposed I/O, source-state, transient and component-rating coverage before hardware use')
    board.requirement('esc:pinout', Hard, '[Major] Verify custom ESC cable: VBAT,GND,NC,NC,M1,M2,M3,M4; not a universal pinout')
    board.requirement('review:person', Hard, '[Major] Electrical, physical and manufacturing review is required')
    board.requirement('bench:startup', Hard, '[Major] Verify startup, transients, USB attach current and ADC limits on hardware')
    board.requirement('interfaces:external-drive', Hard, '[Major] Verify powered external UART/ESC signals with this controller unpowered')
    board.requirement('integration:frame', Unknown, '[Moderate] Frame centre must coincide with the mounting centre; foam over barometer')
    board.requirement('integration:firmware', Unknown, '[Moderate] Use the generated pin map, implement USB power budgeting and sensor axes')
