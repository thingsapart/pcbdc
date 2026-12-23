# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""rp2350_fc: a 4-layer RP2350B flight controller, 36 x 36 mm with the 30.5 mm M3 pattern, made with the pcbdc skill.

Request: "4-layer RP2350 flight controller: 2-6S LiPo input with 5 V and 3.3 V regulators and battery voltage
sensing, an IMU, a barometer, 8 MB QSPI flash, four DShot motor outputs, a receiver UART and a GPS UART, USB-C,
boot and reset buttons". Mode: DIRECT (the agent decided; every decision is an assumption below). Results: README.md.

    J2 ESC: VBAT --+-- D_TVS SMF28CA (bidirectional)
                   +-- Q1 HL2309 P-FET (reverse pack) -- VP --+-- U5 LV2862X buck, L1 22 uH, D3 -- 5V --+-- J3 receiver
                                                              +-- R_VT/R_VB 150k/10k -- VBAT_SENSE      +-- J4 GPS
                                                                                                        +-- D_OR --+
    J1 USB-C: VBUS -- D2 ---------------------------------------------------------------------------------- SYS ----+
    SYS -- U6 AP2112K-3.3 -- 3V3: U1 RP2350B (core regulator, Y1 12 MHz via R_XOUT) + U2 W25Q64JV 8 MB QSPI
                                  + U3 LSM6DS3TR-C (SPI) + U4 LPS22HH (I2C)
    U1: M1-M4 DShot on PIO; CURR through R_CURR/C_CURR (ADC); TLM; UARTs to J3, J4; USB through U7 USBLC6 and 27 R;
        SW1 BOOT (QSPI_SS through 1k), SW2 RESET (RUN).

Architectures compared for the power path (stage 1). The earlier example of this request fed 5V from USB through one
diode: USB then held up the buck output, and through the LV2862's high-side body diode the pack line, so a USB cable
put about 4.3 V on the ESC connector; a reversed pack shorted through the TVS and the catch diode.

    |                         | A: diode-OR into SYS, P-FET   | B: 5V from USB and buck,       | C: series Schottky on the |
    |                         |    at the pack                |    no reverse protection       |    pack, diode-OR         |
    | USB alone               | 3V3 only; ESC line dead       | 5V and VBAT back-fed (4.3 V)   | 3V3 only                  |
    | reversed pack           | Q1 off, nothing conducts      | TVS and D3 short the pack      | blocked                   |
    | battery reading         | VP = VBAT less 0.1 V          | exact                          | 0.3-0.5 V low, temp drift |
    | receiver/GPS on USB     | unpowered                     | powered                        | unpowered                 |
    | parts (Extended)        | +5 (0)                        | 0                              | +2 (0)                    |

Taken: A. B has a Major back-feed and no reverse protection. C loses the reading accuracy and 0.15 W at 2S. The cost
of A: receiver and GPS are unpowered on USB alone (configure them with the pack connected). Recorded as an assumption.

Decisions, each with its cause:
- Q1 HL2309 (60 V, -1.25 A, 550 mohm at -4.5 V) drain to the pack: its body diode conducts first, then R_G (100k
  to GND) turns it on, Vgs = -VP up to 12 V, where D_Z (12 V, G to S) takes over: -6.4 V at 2S, -12 V (11.4-12.6 V)
  from 12.6 V to 25.2 V and through spikes up to the TVS's 45.4 V clamp, inside +-20 V. Zener current at 25.2 V:
  0.13 mA. (A first draft added a 100k G-S divider; it only cost room at the crowded ESC connector.)
- D_TVS SMF28CA is bidirectional: a reversed 6S pack (-25.2 V) stays below its 28 V stand-off. A unidirectional
  TVS conducts a reversed pack.
- Buck LV2862X (65 V abs at VIN, SW): the TVS clamp 45.4 V keeps 19.6 V margin. 600 mA, 1.7 x the 0.35 A budget.
  770 kHz; L1 22 uH (equation 2 at 25.2 V, 40 % ripple: 21.7 uH), Isat 2.1 A above the 1.2 A limit. 5.05 V from
  56k/10k. D3 is the catch diode (60 V).
- SYS = max(5V, VBUS) less one Schottky: U6 always regulates (4.75 - 0.45 V = 4.3 V > 3.3 + 0.4 V dropout).
  Neither source can reach the other: D_OR and D2 face SYS.
- Battery sense 150k/10k (1/16): 25.2 V reads 1.58 V, the 45.4 V clamp 2.84 V, both below the ADC pin's 3.8 V;
  tapped from VP, behind Q1, so a reversed pack never reaches the ADC.
- CURR from the ESC through R_CURR 1k with C_CURR 100 nF at the ADC pin: 1.6 kHz low-pass, and 1k between the ESC
  harness and the pin.
- Crystal YSX321SL (C9002, CL 20 pF, ESR <= 80 ohm, drive <= 200 uW): 33 pF load capacitors; R_XOUT 330 ohm, near
  the reactance of C_X2 at 12 MHz (402 ohm, ST AN2867's starting point), limits the drive. Unlimited drive estimate:
  80 ohm x (2 pi 12 MHz x 23 pF x 1.17 V)^2 = 0.33 mW, above the limit.
- IMU at the centre of the mounting pattern; battery, switch-node and motor copper kept out from under it.
- Top-side assembly only (user). With the SOIC-8 flash every part did not fit on top at 36 x 36 mm (no legal pose on
  any seed); the same W25Q64JV in XSON-8 4 x 4 mm (W25Q64JVXGIQ, C2940195, Extended like the SOIC) frees the room.
  Its footprint is drawn from datasheet 10.4; its centre pad goes to GND without vias (page 68).
- USB 27 R terminations about 5-7 mm from pads 66/67 on U1's south side, not at the pads: there they would wall in
  the QSPI pads beside them.

Parts
  1. Part models with their evidence
  2. The board: outline, footprints, nets, parts, placement
  3. Processor pins and its supply parts
  4. Purchasing
  5. Power tree
  6. Circuit intent
  7. Operating states and scenarios
  8. Critical nets and copper
  9. Open items
"""

from dataclasses import replace

from pcbdc import At, Board, InRegion, Outline, Pin, Stackup, library
from pcbdc.board import DesignError, Hard, Soft, Unknown
from pcbdc.circuit import (Evidence, with_limits, bypass, capacitor, connector, crystal, diode, ic, link, linear_supply, mosfet, port,
                           resistor, switch, switching_supply, tvs)
from pcbdc.functions import I2C, IN, OUT, SPI, UART, Part, Supply
from pcbdc.physical import Fabrication

from .mcu import rp2350b as TABLE

# ---- Part 1: part models with their evidence ----
# Every number from the cited section. An agent's review awaits a person.

AGENT = 'agent 2026-12-22, datasheet compared section by section; awaiting human sign-off'
EV_BUCK = Evidence(
    'Texas Instruments', 'LV2862XLVDDCR', 'SOT-23-6', lcsc=('C3200285',), reviewed=AGENT, checked=('pads', 'electrical'),
    source='LV2862 datasheet SNVSA49B (June 2023, https://www.ti.com/lit/ds/symlink/lv2862.pdf): table 5-1 pins 1 CB, '
           '2 GND, 3 FB, 4 SHDN, 5 VIN, 6 SW; 6.1 VIN, SHDN, SW 65 V abs; 6.3 VIN 4-60 V; 6.5 VFB 0.74/0.765/0.79 V, X '
           'fSW 560-980 kHz, SHDN rising 1.38 V max, UVLO rising 4 V, DMAX 96 %, current limit 1.2 A; 6.4 theta-JA '
           '102 C/W; 8.2.2 22 uH, 2.2-10 uF in; 8.4.1 layout items 1-5')
U5_MODEL = switching_supply(
    topology='buck', vin='5', gnd='2', sw='6', fb='3', en='4', vref_v=0.765, vref_tol=0.033,
    input_min_v=4.0, input_max_v=60.0, current_max_a=0.6, frequency_hz=(560e3, 980e3), duty_max=0.96,
    enable_on_v=1.38, enable_leak_ua=4.2, uvlo_max_v=4.0, evidence=EV_BUCK,  # SHDN current: typical only (6.5)
    body_diode=True,  # the high-side switch conducts SW to VIN
    headroom_v=1.1,  # derived: (5.05 V + 0.5 V diode + 0.9 ohm x 0.35 A) / DMAX 0.96 = 6.1 V at 0.35 A
).needing(
    bypass('vin', to='gnd', farads=(2.2e-6, None), name='cin', source='SNVSA49B 8.2.2.5 and 8.4.1 item 2'),
)
EV_LDO = Evidence(
    'Diodes Incorporated', 'AP2112K-3.3TRG1', 'SOT-25', lcsc=('C51118',), reviewed=AGENT, checked=('pads', 'electrical'),
    source='AP2112 datasheet DS39724 Rev 2-2 (data/C51118.pdf): SOT25 pins 1 VIN, 2 GND, 3 EN, 4 NC, 5 VOUT; 6.5 V abs; '
           'VIN 2.5-6.0 V; 3.3 V +-1.5 %, 600 mA, dropout 400 mV max at 600 mA, IQ 80 uA max; EN high 1.5 V; '
           'theta-JA 184 C/W; 1 uF in and out (note 4). Reverse current is not specified: body_diode=True assumed')
U5_MODEL = with_limits(U5_MODEL, {'vin': dict(abs_min=-0.3, abs_max=65.0), 'en': dict(abs_min=-0.3, abs_max=65.0), 'fb': dict(abs_min=-0.3, abs_max=7.0)})  # 6.1
U6_MODEL = linear_supply(
    vin='1', out='5', gnd='2', en='3', output_v=3.3, tolerance=0.015, dropout_max_v=0.4, current_max_a=0.6,
    quiescent_max_a=80e-6, input_max_v=6.0, enable_on_v=1.5, evidence=EV_LDO, body_diode=True,
    dissipation_max_w=0.326,  # (110 C - 50 C) / 184 C/W
    enable_pulldown_ohms=3.0e6,  # DS39724 AP2112-3.3 electrical characteristics: RPD EN pull-down 3.0 Mohm (typ)
).needing(
    bypass('vin', to='gnd', farads=(1e-6, None), name='cin', source='DS39724 note 4'),
    bypass('out', to='gnd', farads=(1e-6, None), name='cout', source='DS39724 note 4'),
)
EV_FLASH = Evidence(
    'Winbond', 'W25Q64JVXGIQ', 'XSON-8 4x4 mm', lcsc=('C2940195',), reviewed=AGENT, checked=('pads',),
    source='W25Q64JV datasheet Revision J 3.2-3.3 (XSON 4x4 pads as WSON): 1 /CS, 2 DO, 3 /WP, 4 GND, 5 DI, 6 CLK, '
           '7 /HOLD, 8 VCC; 10.4 (page 69) outline; page 68: centre pad unconnected inside, float or GND, no exposed vias')
U2_MODEL = ic(dict(vcc=port(8, 'supply'), gnd=port(4, 'ground')), evidence=EV_FLASH).needing(
    bypass('vcc', to='gnd', farads=(100e-9, None), name='vcc', level='should', source='common practice: 100 nF at VCC'))
EV_IMU = Evidence(
    'STMicroelectronics', 'LSM6DS3TR-C', 'LGA-14 2.5 x 3', lcsc=('C967633',), reviewed=AGENT, checked=('pads',),
    source='LSM6DS3TR-C datasheet DocID030071 Rev 3 (data/LSM6DS3TR-C.pdf): table 2 pins 1 SDO, 2 SDx, 3 SCx, 4 INT1, '
           '5 VDDIO, 6-7 GND, 8 VDD, 9 INT2, 10-11 NC, 12 CS, 13 SPC, 14 SDI; table 3 VDD 1.71-3.6 V; 4.8 V abs; '
           '7.1 100 nF on VDD and VDDIO')
U3_MODEL = ic(dict(vdd=port(8, 'supply', abs_max=4.8), vddio=port(5, 'supply', abs_max=4.8),
                   gnd=port((6, 7), 'ground')), evidence=EV_IMU).needing(
    bypass(('vdd', 'vddio'), to='gnd', farads=(100e-9, None), name='supply', source='DocID030071 7.1'))
EV_BARO = Evidence(
    'STMicroelectronics', 'LPS22HHTR', 'HLGA-10 2 x 2', lcsc=('C2827824',), reviewed=AGENT,
    checked=('pads', 'electrical'),
    source='LPS22HH datasheet DocID030890 Rev 2 (https://www.st.com/resource/en/datasheet/lps22hh.pdf): table 2 pins '
           '1 VDD_IO, 2 SCL, 3 reserved (GND), 4 SDA, 5 SA0, 6 CS, 7 INT_DRDY, 8-9 GND, 10 VDD; table 4 VDD 1.7-3.6 V; '
           'table 8 control pins -0.3 to VDD_IO + 0.3 V, VDD 4.8 V; section 6 100 nF at the supply pads, CS to VDD_IO '
           'for I2C, address 5Ch with SA0 low')
U4_MODEL = ic(dict(vdd=port(10, 'supply', abs_max=4.8), vddio=port(1, 'supply', abs_max=4.8),
                   sda=port(4, 'open_drain', supply='vddio', abs_max=3.6, abs_max_over_supply=0.3),
                   scl=port(2, 'input', supply='vddio', abs_max=3.6, abs_max_over_supply=0.3),
                   gnd=port((8, 9), 'ground')), evidence=EV_BARO).needing(
    bypass('vdd', to='gnd', farads=(100e-9, None), name='vdd', source='DocID030890 section 6'))
EV_ESD = Evidence(
    'STMicroelectronics', 'USBLC6-2SC6', 'SOT23-6L', lcsc=('C7519',), reviewed=AGENT, checked=('pads', 'electrical'),
    source='USBLC6-2 datasheet Doc ID 11265 Rev 5 (data/C7519.pdf) figure 1: 1 I/O1, 2 GND, 3 I/O2, 4 I/O2, 5 VBUS, '
           '6 I/O1; table 2 VRM 5.25 V, IRM 150 nA max, VBR (VBUS to GND) 6 V min')
U7_MODEL = ic(dict(io1=port((1, 6), 'analog', leak_ua=0.15), io2=port((3, 4), 'analog', leak_ua=0.15),
                   vbus=port(5, 'supply', abs_max=6.0), gnd=port(2, 'ground')), evidence=EV_ESD)
EV_TVS = Evidence('hongjiacheng', 'SMF28CA', 'SOD-123FL', lcsc=('C19077517',), reviewed=AGENT, checked=('electrical',),
                  source='SMF series datasheet (hongjiacheng, via jlcpcb.com/partdetail/C19077517) electrical table: '
                         'SMF28CA bidirectional, VRWM 28 V, VBR 31.1-34.4 V at 1 mA, VC 45.4 V at IPP 4.4 A, 200 W '
                         '10/1000 us')
D_TVS_MODEL = tvs(a='2', k='1', v_r=28.0, v_clamp=45.4, bidirectional=True, evidence=EV_TVS)
EV_PFET = Evidence('hongjiacheng', 'HL2309', 'SOT-23', lcsc=('C28646263',), reviewed=AGENT, checked=('pads', 'electrical'),
                   source='HL2309 datasheet Rev 2.2 (Zhuhai Hongjiacheng, via jlcpcb.com/partdetail/C28646263) p.1 pins '
                          '1 G, 2 S, 3 D; VDS -60 V, VGS +-20 V, ID -1.25 A, RthJA 357 C/W; p.2 VGS(th) -1.0 to -3.0 V, '
                          'RDS(on) 550 mohm max at -4.5 V / -1 A, 340 mohm at -10 V, VSD -1.2 V max')
Q1_MODEL = mosfet('p', g='1', s='2', d='3', vgs_th=(1.0, 3.0), vgs_on=4.5, rds_on=0.55, vgs_max=20, vds_max=60,
                  id_max=1.25, body_vf=(0.5, 1.2), evidence=EV_PFET)
EV_ZENER = Evidence('hongjiacheng', 'BZT52C12', 'SOD-123', lcsc=('C19077410',), reviewed=AGENT,
                    source='BZT52 series datasheet (hongjiacheng, via jlcpcb.com/partdetail/C19077410): BZT52C12 VZ '
                           '11.40/12/12.60 V at IZT 5 mA, VF 0.9 V max at 10 mA, 350 mW; cathode line marks the cathode (KiCad pad 1)',
                    checked=('pads', 'electrical'))
D_Z_MODEL = diode(a='2', k='1', style='zener', vz=12.0, vf=(0.5, 0.9), evidence=EV_ZENER)  # VF 0.9 V max at 10 mA
EV_SCHOTTKY = Evidence('Jiangsu Changjing', 'B5819W SL', 'SOD-123', lcsc=('C8598',), reviewed=AGENT,
                       checked=('pads', 'electrical'),
                       source='JCET B5817W-B5819W datasheet (via jlcpcb.com/partdetail/C8598): B5819W V(BR) 40 V, VF '
                              '0.6 V max at 1 A, 0.9 V at 3 A; marking bar is the cathode (KiCad pad 1)')
SCHOTTKY_MODEL = diode(a='2', k='1', vf=(0.2, 0.6), v_r=40.0, i_f=1.0, evidence=EV_SCHOTTKY)
EV_CATCH = Evidence('hongjiacheng', 'DSK16', 'SOD-123FL', lcsc=('C22466351',), reviewed=AGENT,
                    checked=('pads', 'electrical'),
                    source='DSK12-DSK120 datasheet (hongjiacheng, via jlcpcb.com/partdetail/C22466351): DSK16 VRRM 60 V, '
                           'IF(AV) 1 A, IFSM 25 A, VF 0.70 V max at 1 A, RthJA 85 C/W; cathode line (KiCad pad 1)')
D3_MODEL = diode(a='2', k='1', vf=(0.2, 0.7), v_r=60.0, i_f=1.0, evidence=EV_CATCH)
EV_XTAL = Evidence('YXC', 'X322512MSB4SI (YSX321SL)', 'SMD3225-4P', lcsc=('C9002',), reviewed=AGENT,
                   checked=('pads', 'electrical'),
                   source='YXC YSX321SL datasheet p.1 (modem/data/C9002.pdf): CL 20 pF, C0 3 pF max, drive 10-200 uW '
                          '(100 typ), ESR 80 ohm max at 12-15 MHz; pads 1 and 3 crystal, 2 and 4 GND')
Y1_MODEL = crystal('1', '3', c_load=20e-12, evidence=EV_XTAL)
EV_LED = Evidence('Hubei KENTO Elec', 'KT-0603R / KT-0805G', '0603 / 0805', lcsc=('C2286', 'C2297'),
                  source='KiCad LED_0603/0805 convention: pad 1 cathode (the LED drawings were not read)')
LED_MODEL = diode(a='2', k='1', style='led', evidence=EV_LED)
EV_USBC = Evidence('Korean Hroparts Elec', 'TYPE-C-31-M-12', 'SMD', lcsc=('C165948',), reviewed=AGENT, checked=('pads',),
                   source='KiCad 10 USB_C_Receptacle_HRO_TYPE-C-31-M-12 pads A1 A4-A9 A12 B1 B4-B9 B12 SH: the USB '
                          'Type-C contact names (A4/A9/B4/B9 VBUS, A5/B5 CC, A6/B6 D+, A7/B7 D-, A8/B8 SBU, A1/A12/B1/B12 GND)')
EV_JST = Evidence('JST', 'SM0xB-SRSS-TB', 'SMD 1 mm', lcsc=('C160407', 'C160404'),
                  source='KiCad JST_SH_SM0xB-SRSS-TB footprints: contacts 1-n, MP mounting tabs; JST-SH 1 A per contact')
EV_L1 = Evidence('ZE', 'ZEMS322520S220MBCA', '1210', lcsc=('C48945865',),
                 source='JLC catalogue C48945865: 22 uH, 1.9 A rated, 2.1 A saturation, DCR 315 mohm (no datasheet read)')

# RP2350B with its GPIO limits (datasheet table 1680, 14.9.1; pin types table 1673). Bank 0 GPIO0-39 are fault
# tolerant: 5.5 V with IOVDD at 3.3 V, 3.63 V with IOVDD at 0 V. GPIO40-47 (ADC) are standard: IOVDD + 0.5 V.
# USB_DP/DM (USB IO, supplied from USB_OTP_VDD, table 1673) are not fault tolerant: the standard row, supply + 0.5 V.
# Leakage 1 uA (GPIO and USB IO characteristics). One port per pad: the pads of one role are one terminal.
FT = dict(character='tristate', supply='iovdd', abs_min=-0.5, abs_max=5.5, abs_max_unpowered=3.63, leak_ua=1.0)
STD = dict(character='tristate', supply='iovdd', abs_min=-0.5, abs_max_over_supply=0.5, leak_ua=1.0)
GPIO_PORTS = {f'gpio{g}': (pad, FT if g < 40 else STD) for pad, g in TABLE.HEADER_GPIO.items()}
GPIO_PORTS.update(usb_dp=('67', {**STD, 'supply': 'usb_otp_vdd'}), usb_dm=('66', {**STD, 'supply': 'usb_otp_vdd'}))
_BASE = library.device('RP2350B')
MCU_MODEL = replace(
    _BASE, roles={**_BASE.roles, **{name: (pad,) for name, (pad, _) in GPIO_PORTS.items()}},
    props={**_BASE.props, 'ports': {**_BASE.props['ports'], **{name: lim for name, (_, lim) in GPIO_PORTS.items()}}})
EV_RES = Evidence('UNI-ROYAL', '0402WGF / 0603WAF', '0402 / 0603', reviewed=AGENT, checked=('electrical',),
                  lcsc=('C25744', 'C25741', 'C25905', 'C25900', 'C11702', 'C25796', 'C25755', 'C25104',
                        'C25190', 'C25105'),
                  source='JLC catalogue records: thick-film chip resistors, +-1 %, values as fitted')
LIBRARY_CAPS = ('C_VIN', 'C_VOUT', 'C_FILT', 'C_DVF', 'C_DV1', 'C_DV2', 'C_ADC', 'C_IO1', 'C_IO2', 'C_IO3', 'C_IO4',
                'C_IO5', 'C_IO6')  # their models come from pcbdc.library
EV_MLCC475 = Evidence('Samsung Electro-Mechanics', 'CL05A475MP5NRNC', '0402', lcsc=('C23733',), reviewed=AGENT,
                      checked=('electrical',),
                      source='Samsung characteristics data for CL05A475MP5NRNC (fm2350_pdc data/Samsung_CL05A475MP5NRNC_'
                             'frequency.csv, 0 V, 25 C, typical): ESR 4.8-6.5 mohm from 0.5 to 4.8 MHz (RP2350 6.3.8.2 '
                             'asks <= 50 / 250 mohm); |Z| 54 mohm at 39 MHz above resonance: ESL 0.22 nH (<= 6 nH); '
                             'part number: X5R, +-20 %, 10 V')
PULL_UP = Part('4.7k', 'Resistor_SMD:R_0402_1005Metric', ('1', '2'), kind='resistor', untyped=('1', '2'))

# ---- Part 2: the board ----

W = H = 36.0
HOLES = ((2.75, 2.75), (33.25, 2.75), (2.75, 33.25), (33.25, 33.25))  # 30.5 mm pattern on the board centre
KICAD = ('Connector_USB', 'Connector_JST', 'Package_DFN_QFN', 'Package_SO', 'Package_LGA', 'Package_TO_SOT_SMD',
         'Crystal', 'Button_Switch_SMD', 'Inductor_SMD', 'Diode_SMD', 'LED_SMD', 'Resistor_SMD', 'Capacitor_SMD')
R0402, C0402, C0805 = 'Resistor_SMD:R_0402_1005Metric', 'Capacitor_SMD:C_0402_1005Metric', 'Capacitor_SMD:C_0805_2012Metric'
NETS = ('GND', 'VBAT', 'VP', 'GATE', '5V', '5V_FB', 'SYS', '3V3', 'VBUS', 'SW', 'CB', 'FB', 'SHDN', 'VBAT_SENSE', 'CURR', 'CURR_F',
        'TLM', 'M1', 'M2', 'M3', 'M4', 'RX_TX', 'RX_RX', 'GPS_TX', 'GPS_RX', 'CC1', 'CC2', 'USB_DP', 'USB_DM', 'DP', 'DM',
        'QSPI_SS', 'QSPI_SCLK', 'QSPI_SD0', 'QSPI_SD1', 'QSPI_SD2', 'QSPI_SD3', 'BOOT', 'RUN', 'XIN', 'XOUT', 'XOUT_R',
        'DVDD', 'LX', 'VREG_AVDD', 'IMU_SCK', 'IMU_MOSI', 'IMU_MISO', 'IMU_CS', 'IMU_INT', 'SDA', 'SCL',
        'LED_STAT', 'LED_STAT_A', 'LED_PWR_A', 'SWCLK', 'SWDIO')
CENTRE = (W / 2, H / 2)


def pins(count: int, *extra: str) -> dict:
    return {str(p): Pin(str(p)) for p in (*range(1, count + 1), *extra)}


USB_C_PINS = {name: Pin(name) for name in (
    'A1', 'A4', 'A5', 'A6', 'A7', 'A8', 'A9', 'A12', 'B1', 'B4', 'B5', 'B6', 'B7', 'B8', 'B9', 'B12', 'SH')}


def build() -> Board:
    board = Board('rp2350_fc', outline=Outline(((0, 0), (W, 0), (W, H), (0, H)), corner_radius=1.0),
                  stackup=Stackup(4, routing_layers=('F.Cu', 'In2.Cu', 'B.Cu')),
                  # JLC multilayer limits (0.09 mm track/gap, 0.15 mm drill), kept above them: the 0.4 mm-pitch
                  # QFN-80 pads take no 0.2 mm track.
                  fabrication=Fabrication(clearance=0.1, track_width=0.1, via_diameter=0.45, via_drill=0.2))
    for lib in KICAD:
        board.footprints_from(f'footprints/{lib}.pretty')
    board.footprints_from('footprints/FC.pretty')
    n = {name: board.net(name) for name in NETS}

    # Mechanical: holes, then the edge parts, then the IMU on the centre.
    for i, (x, y) in enumerate(HOLES, 1):
        board.part(f'H{i}', 'M3', 'FC:MountingHole_M3', {}, At(x, y), 'mech')
        board.allow_overhang(f'H{i}', maximum_mm=0.6, reason='screw-head courtyard past the board edge')
    board.part('J1', 'USB-C', 'Connector_USB:USB_C_Receptacle_HRO_TYPE-C-31-M-12', USB_C_PINS, At(18, 3.65, 180), 'usb')
    board.allow_overhang('J1', maximum_mm=0.6, reason='receptacle mouth flush with the north edge')
    board.part('J2', 'ESC', 'Connector_JST:JST_SH_SM08B-SRSS-TB_1x08-1MP_P1.00mm_Horizontal', pins(8, 'MP'),
               At(24, H - 3.28, 0), 'esc')
    board.part('J3', 'RX', 'Connector_JST:JST_SH_SM04B-SRSS-TB_1x04-1MP_P1.00mm_Horizontal', pins(4, 'MP'),
               At(W - 3.28, 12, 90), 'uart')
    board.part('J4', 'GPS', 'Connector_JST:JST_SH_SM04B-SRSS-TB_1x04-1MP_P1.00mm_Horizontal', pins(4, 'MP'),
               At(W - 3.28, 21, 90), 'uart')
    board.part('SW1', 'BOOT', 'Button_Switch_SMD:SW_SPST_TS-1088-xR020', pins(2), At(9.4, 2.0, 0), 'mcu')
    board.part('SW2', 'RESET', 'Button_Switch_SMD:SW_SPST_TS-1088-xR020', pins(2), At(26.6, 2.0, 0), 'mcu')
    board.part('U3', 'LSM6DS3TR-C', 'Package_LGA:LGA-14_3x2.5mm_P0.5mm_LayoutBorder3x4y', pins(14), At(*CENTRE, 0),
               'imu')
    # Processor west of the IMU, turned 180 degrees: QSPI and core regulator face south, crystal and SWD north.
    mcu = board.add(MCU, 'U1', At(8.4, 18, 180), 'mcu')
    processor(board, n, mcu)

    north = InRegion((6.5, 5.0, 29.5, 12.5), grid_mm=0.25, rotations=(0, 90, 180, 270))
    south = InRegion((4.0, 23.5, 17.0, 32.5), grid_mm=0.25, rotations=(0, 90, 180, 270))
    power_area = InRegion((18.0, 20.5, 31.5, 30.0), grid_mm=0.25, rotations=(0, 90, 180, 270))
    east = InRegion((20.0, 6.0, 29.5, 20.5), grid_mm=0.25, rotations=(0, 90, 180, 270))
    near_imu = InRegion((15.0, 13.0, 21.5, 23.0), grid_mm=0.25, rotations=(0, 90, 180, 270))

    # Flash south of U1's QSPI edge, in XSON 4 x 4 mm: the SOIC-8 208 mil left no legal pose with every part on top.
    flash_area = InRegion((4.0, 24.0, 20.0, 34.0), grid_mm=0.25, rotations=(0, 90, 180, 270))
    board.part('U2', 'W25Q64JV', 'FC:Winbond_XSON-8-1EP_4x4mm_P0.8mm_EP2.3x3mm', pins(9), flash_area, 'flash')
    board.part('U4', 'LPS22HH', 'Package_LGA:ST_HLGA-10_2x2mm_P0.5mm_LayoutBorder3x2y', pins(10),
               InRegion((22.0, 6.0, 29.0, 10.0), grid_mm=0.25, rotations=(0, 90, 180, 270)), 'baro')
    board.part('U5', 'LV2862X', 'Package_TO_SOT_SMD:SOT-23-6', pins(6),
               InRegion((24.5, 23.9, 26.0, 24.6), grid_mm=0.1, rotations=(180,), preferred=(25.24, 24.0)), 'buck')
    board.part('L1', '22uH', 'Inductor_SMD:L_1210_3225Metric', pins(2), power_area, 'buck')
    board.part('D3', 'DSK16', 'Diode_SMD:D_SOD-123F', pins(2), power_area, 'buck')
    # Input protection: TVS by the ESC connector, reverse-pack FET with its gate parts beside the buck. A cell for Q1
    # reshuffled the placement order and left the flash without a pose; the 3 mm rev-zener pull holds D_Z instead.
    input_area = InRegion((15.0, 13.0, 34.3, 33.5), grid_mm=0.25, rotations=(0, 90, 180, 270))
    board.part('D_TVS', 'SMF28CA', 'Diode_SMD:D_SOD-123F', pins(2), input_area, 'input')
    board.part('Q1', 'HL2309', 'Package_TO_SOT_SMD:SOT-23', pins(3), input_area, 'input')
    board.part('D_Z', 'BZT52C12', 'Diode_SMD:D_SOD-123', pins(2), input_area, 'input')
    board.part('U6', 'AP2112K-3.3', 'Package_TO_SOT_SMD:SOT-23-5', pins(5), east, 'ldo')
    board.part('D_OR', 'B5819W', 'Diode_SMD:D_SOD-123', pins(2), east, 'ldo')
    board.part('U7', 'USBLC6-2SC6', 'Package_TO_SOT_SMD:SOT-23-6', pins(6), north, 'usb')
    board.part('D2', 'B5819W', 'Diode_SMD:D_SOD-123', pins(2), north, 'usb')
    # Crystal fixed above XIN/XOUT (U1 pads 30-31 face north); R_XOUT between it and the pads, at the driver.
    board.part('Y1', '12MHz', 'Crystal:Crystal_SMD_3225-4Pin_3.2x2.5mm', pins(4), At(7.6, 8.0, 90), 'mcu')
    board.part('D_PWR', 'red', 'LED_SMD:LED_0603_1608Metric', pins(2), east, 'ldo')
    board.part('D_STAT', 'green', 'LED_SMD:LED_0805_2012Metric', pins(2), east, 'mcu')

    def two(ref, value, fp, a, b, where, module):
        return board.part(ref, value, fp, pins(2), where, module).pins(**{'1': n[a], '2': n[b]})
    two('C_VB1', '10uF', C0805, 'VP', 'GND', power_area, 'buck')
    two('C_VB2', '100nF', C0402, 'VP', 'GND', power_area, 'buck')
    two('C_CB', '100nF', C0402, 'CB', 'SW', power_area, 'buck')
    two('R_FBT', '56k', R0402, '5V_FB', 'FB', power_area, 'buck')
    # The feedback line is its own net, joined to 5V only by NT1 at C_5V's pad: a routed board once fed J3, J4 and D_OR
    # through the sense line's copper (sense-tap failed on every seed), which a shared net cannot prevent.
    board.net_tie('NT1', n['5V'], n['5V_FB'], 'FC:NetTie_2_Vertical', power_area, 'buck',
                  reason='5 V feedback taken at C_5V.1 and nowhere else (SNVSA49B 8.4.1 items 1, 4)')
    two('R_FBB', '10k', R0402, 'FB', 'GND', power_area, 'buck')
    two('R_EN', '100k', R0402, 'VP', 'SHDN', power_area, 'buck')
    two('C_5V', '22uF', C0805, '5V', 'GND', power_area, 'buck')
    two('R_G', '100k', R0402, 'GATE', 'GND', input_area, 'input')
    two('R_VT', '150k', R0402, 'VP', 'VBAT_SENSE', power_area, 'sense')
    two('R_VB', '10k', R0402, 'VBAT_SENSE', 'GND', south, 'sense')
    two('C_VS', '100nF', C0402, 'VBAT_SENSE', 'GND', south, 'sense')
    two('R_CURR', '1k', R0402, 'CURR', 'CURR_F', south, 'sense')
    two('C_LI', '1uF', C0402, 'SYS', 'GND', east, 'ldo')
    two('C_LO', '1uF', C0402, '3V3', 'GND', east, 'ldo')
    two('R_CC1', '5.1k', R0402, 'CC1', 'GND', north, 'usb')
    two('R_CC2', '5.1k', R0402, 'CC2', 'GND', north, 'usb')
    # USB_DP/DM leave U1 on its south side (pads 67/66 face south with U1 at 180 deg): the 27 R source terminations sit
    # south-east of U1, not at the receptacle 20 mm away. Directly in front of the pads they would wall in the QSPI
    # pads beside them (flash is south too); 8 mm at full speed (rise >= 4 ns, ~0.6 m electrical length) is short.
    at_usb_pads = InRegion((5.0, 23.0, 17.0, 30.0), grid_mm=0.1, rotations=(0, 90, 180, 270))
    two('R_DP', '27R', 'Resistor_SMD:R_0603_1608Metric', 'USB_DP', 'DP', at_usb_pads, 'usb')
    two('R_DM', '27R', 'Resistor_SMD:R_0603_1608Metric', 'USB_DM', 'DM', at_usb_pads, 'usb')
    two('C_IMU1', '100nF', C0402, '3V3', 'GND', near_imu, 'imu')
    two('C_IMU2', '100nF', C0402, '3V3', 'GND', near_imu, 'imu')
    two('C_BARO', '100nF', C0402, '3V3', 'GND', east, 'baro')
    for ref, line in (('R_SDA', 'SDA'), ('R_SCL', 'SCL')):  # kind='resistor': the I2C check counts it as a pull-up
        board.add(PULL_UP, ref, east, 'baro').pins(**{'1': n[line], '2': n['3V3']})
    two('C_FL', '100nF', C0402, '3V3', 'GND', flash_area, 'flash')
    two('R_BOOT', '1k', R0402, 'QSPI_SS', 'BOOT', south, 'mcu')
    # Load capacitors fixed beside the fixed crystal's pads 1 (XIN, bottom right) and 3 (XOUT, top left). R_XOUT sits
    # west of Y1, on XOUT's way from pad 31 round to pad 3: between Y1 and the line of capacitors there is no room
    # (Y1 moved 1 mm north to make some hit H1 or the U1 cell).
    two('C_X1', '33pF', C0402, 'XIN', 'GND', At(10.4, 9.1, 0), 'mcu')
    two('C_X2', '33pF', C0402, 'XOUT_R', 'GND', At(4.8, 6.9, 180), 'mcu')
    two('R_XOUT', '330R', R0402, 'XOUT', 'XOUT_R', At(5.0, 9.0, 90), 'mcu')
    two('R_PWR', '1k', R0402, '3V3', 'LED_PWR_A', east, 'ldo')
    two('R_STAT', '1k', R0402, 'LED_STAT', 'LED_STAT_A', east, 'mcu')

    # Every pad bound; None is a deliberate no-connect.
    board.components['J1'].pins(A1=n['GND'], A12=n['GND'], B1=n['GND'], B12=n['GND'], SH=n['GND'],
                               A4=n['VBUS'], A9=n['VBUS'], B4=n['VBUS'], B9=n['VBUS'], A5=n['CC1'], B5=n['CC2'],
                               A6=n['USB_DP'], B6=n['USB_DP'], A7=n['USB_DM'], B7=n['USB_DM'], A8=None, B8=None)
    # ESC cable: 1 VBAT, 2 GND, 3 CURR, 4 TLM, 5-8 M1-M4 (open item esc:pinout). Mounting tabs unconnected.
    board.components['J2'].pins(**{'1': n['VBAT'], '2': n['GND'], '3': n['CURR'], '4': n['TLM'], '5': n['M1'],
                                  '6': n['M2'], '7': n['M3'], '8': n['M4'], 'MP': None})
    # Receiver and GPS: 1 5V, 2 GND, 3 board TX (to the module's RX), 4 board RX.
    board.components['J3'].pins(**{'1': n['5V'], '2': n['GND'], '3': n['RX_TX'], '4': n['RX_RX'], 'MP': None})
    board.components['J4'].pins(**{'1': n['5V'], '2': n['GND'], '3': n['GPS_TX'], '4': n['GPS_RX'], 'MP': None})
    board.components['SW1'].pins(**{'1': n['BOOT'], '2': n['GND']})
    board.components['SW2'].pins(**{'1': n['RUN'], '2': n['GND']})
    board.components['U2'].pins(**{'1': n['QSPI_SS'], '2': n['QSPI_SD1'], '3': n['QSPI_SD2'], '4': n['GND'],
                                  '5': n['QSPI_SD0'], '6': n['QSPI_SCLK'], '7': n['QSPI_SD3'], '8': n['3V3'],
                                  '9': n['GND']})  # centre pad: no internal connection; GND, no vias (datasheet p. 68)
    board.components['U3'].pins(**{'1': n['IMU_MISO'], '2': n['GND'], '3': n['GND'], '4': n['IMU_INT'], '5': n['3V3'],
                                  '6': n['GND'], '7': n['GND'], '8': n['3V3'], '9': None, '10': None, '11': None,
                                  '12': n['IMU_CS'], '13': n['IMU_SCK'], '14': n['IMU_MOSI']})
    board.components['U4'].pins(**{'1': n['3V3'], '2': n['SCL'], '3': n['GND'], '4': n['SDA'], '5': n['GND'],
                                  '6': n['3V3'], '7': None, '8': n['GND'], '9': n['GND'], '10': n['3V3']})
    board.components['U5'].pins(**{'1': n['CB'], '2': n['GND'], '3': n['FB'], '4': n['SHDN'], '5': n['VP'],
                                  '6': n['SW']})
    board.components['L1'].pins(**{'1': n['SW'], '2': n['5V']})
    board.components['D3'].pins(**{'1': n['SW'], '2': n['GND']})
    board.components['D_TVS'].pins(**{'1': n['VBAT'], '2': n['GND']})
    board.components['Q1'].pins(**{'1': n['GATE'], '2': n['VP'], '3': n['VBAT']})
    board.components['D_Z'].pins(**{'1': n['VP'], '2': n['GATE']})
    board.components['D2'].pins(**{'1': n['SYS'], '2': n['VBUS']})
    board.components['D_OR'].pins(**{'1': n['SYS'], '2': n['5V']})
    board.components['U6'].pins(**{'1': n['SYS'], '2': n['GND'], '3': n['SYS'], '4': None, '5': n['3V3']})
    board.components['U7'].pins(**{'1': n['USB_DP'], '6': n['USB_DP'], '3': n['USB_DM'], '4': n['USB_DM'],
                                  '5': n['VBUS'], '2': n['GND']})
    board.components['Y1'].pins(**{'1': n['XIN'], '2': n['GND'], '3': n['XOUT_R'], '4': n['GND']})
    board.components['D_PWR'].pins(**{'1': n['GND'], '2': n['LED_PWR_A']})
    board.components['D_STAT'].pins(**{'1': n['GND'], '2': n['LED_STAT_A']})

    models(board)
    board.rail(n['VBAT'], n['VP'], n['5V'], n['SYS'], n['3V3'], n['VBUS'], n['DVDD'], n['VREG_AVDD'], n['GND'])
    board.plane(n['GND'], layer='In1.Cu')
    board.connector('J1', 'J2', 'J3', 'J4')
    placement_rules(board)
    purchasing(board)
    power(board, n)
    intent(board, n)
    operating_states(board, n)
    scenarios(board, n)
    critical_nets(board, n)
    open_items(board)
    bottom = sorted(ref for ref, c in board.components.items() if c.side != 'F')
    if bottom:  # top-side assembly only (user): one JLC assembly side
        raise DesignError(f'top-side assembly only, but on the bottom: {", ".join(bottom)}')
    return board


def models(board: Board) -> None:
    for ref, model in (('U2', U2_MODEL), ('U3', U3_MODEL), ('U4', U4_MODEL), ('U5', U5_MODEL), ('U6', U6_MODEL),
                       ('U7', U7_MODEL), ('D_TVS', D_TVS_MODEL), ('Q1', Q1_MODEL), ('D_Z', D_Z_MODEL),
                       ('D2', SCHOTTKY_MODEL), ('D_OR', SCHOTTKY_MODEL), ('D3', D3_MODEL), ('Y1', Y1_MODEL)):
        board.device(ref, model)
    board.device(('D_PWR', 'D_STAT'), LED_MODEL)
    board.device(('SW1', 'SW2'), switch())
    board.device('L1', link(henries=22e-6, ohms=0.315, i_max=1.9, evidence=EV_L1))
    board.device(tuple(r for r in board.components if r.startswith('R_')), resistor(tol=0.01, evidence=EV_RES))
    board.device('NT1', resistor(ohms=0.0, tol=0.0, evidence=Evidence(
        'project', 'NetTie_2_Vertical', 'net tie', reviewed=AGENT, checked=('electrical',),
        source='assets/footprints/FC.pretty/NetTie_2_Vertical.kicad_mod: pads 1 and 2 joined by copper')))
    board.device(tuple(r for r in board.components if r.startswith('C_') and r not in LIBRARY_CAPS + ('C_VS',)),
                 capacitor())
    # The 4.7 uF of the core regulator: the library model plus ESR and ESL from Samsung's characteristics data.
    board.device(('C_VIN', 'C_VOUT', 'C_FILT', 'C_DVF'), capacitor(tol=0.2, v_rated=10, esr_ohms=0.0065,
                                                                    esl_henries=0.3e-9, evidence=EV_MLCC475))
    board.device('C_VS', capacitor(tol=0.1))  # X7R +-10 %: the scenario filter time needs its low end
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
           mux_pads=tuple(TABLE.HEADER_GPIO), device=MCU_MODEL, manufacturer='Raspberry Pi',
           mpn='RP2350B', lcsc='C42415655')
AROUND_U1 = InRegion((1.0, 7.0, 17.0, 29.0), grid_mm=0.25, rotations=(0, 90, 180, 270))  # cell members' domain
# QFN-80 paste: nine 0.91 mm apertures at 1.13 mm pitch. A 0.45 mm via fits the four crossings of the gaps
# (+-0.565, +-0.565) with 0.025 mm to each aperture's rounded corner: under no paste.
EP_VIAS = [('GND', x, y, 0.2, 0.45) for x in (-0.565, 0.565) for y in (-0.565, 0.565)]


def processor(board: Board, n, mcu) -> None:
    mcu.pins(**{pad: n[net] for pad, net in MCU_SUPPLY.items()})
    plan = board.mcu_pins(mcu, table='rp2350b')
    plan.bus('imu', SPI.controller, sck=n['IMU_SCK'], mosi=n['IMU_MOSI'], miso=n['IMU_MISO'], cs=n['IMU_CS'])
    plan.bus('baro', I2C, sda=n['SDA'], scl=n['SCL'])
    plan.bus('receiver', UART, tx=n['RX_TX'], rx=n['RX_RX'])
    plan.bus('gps', UART, tx=n['GPS_TX'], rx=n['GPS_RX'])
    plan.lines('motors', OUT, kind='pio', swappable=True, m1=n['M1'], m2=n['M2'], m3=n['M3'], m4=n['M4'])
    plan.lines('inputs', IN, imu_int=n['IMU_INT'], tlm=n['TLM'])
    plan.lines('led', OUT, stat=n['LED_STAT'])
    plan.adc('sense', vbat=n['VBAT_SENSE'], curr=n['CURR_F'])
    plan.assign()
    for pad in TABLE.HEADER_GPIO:  # GPIOs the plan left free stay open
        if pad not in board.components['U1'].connections:
            mcu.pins(**{pad: None})
    board.permit(pin_swaps=True)

    # Core regulator and supply parts (sections 6.1, 6.3.8, figure 22) in one cell, in U1's frame (rotation 0: pads
    # 1-20 west, 21-40 south, 41-60 east, 61-80 north, centres at +-4.95 mm, 0.4 mm pitch). Each capacitor points
    # straight out from the pad it serves, so the pads beside it escape (a tangential ring walled off 51 escapes).
    for ref, source, a, b in (
        ('L2', 'AOTA-B201610S3R3-101-T', 'LX', 'DVDD'),
        *((r, 'CL05A475MP5NRNC', a, b) for r, a, b in (('C_VIN', '3V3', 'GND'), ('C_VOUT', 'DVDD', 'GND'),
                                                       ('C_FILT', 'VREG_AVDD', 'GND'), ('C_DVF', 'DVDD', 'GND'))),
        *((r, 'CL05B104KO5NNNC', 'DVDD', 'GND') for r in ('C_DV1', 'C_DV2')),
        *((r, 'CL05B104KO5NNNC', '3V3', 'GND') for r in ('C_ADC', 'C_IO1', 'C_IO2', 'C_IO3', 'C_IO4', 'C_IO5', 'C_IO6')),
    ):
        board.add(library.part(source), ref, AROUND_U1, 'mcu').pins(**{'1': n[a], '2': n[b]})
    board.add(library.part('CL05B104KO5NNNC'), 'C_CURR', AROUND_U1, 'mcu').pins(**{'1': n['CURR_F'], '2': n['GND']})
    board.part('R_FILT', '33R', R0402, pins(2), AROUND_U1, 'mcu').pins(**{'1': n['3V3'], '2': n['VREG_AVDD']})
    board.cell('U1', {
        'C_VIN': (2.6, -6.9, 90), 'L2': (4.2, -7.4, 90), 'C_VOUT': (4.2, -9.8, 0),
        'C_FILT': (6.4, -5.0, 270), 'R_FILT': (6.4, -7.0, 270),
        'C_ADC': (6.8, -3.4, 0), 'C_DV2': (6.8, -1.0, 0), 'C_IO5': (6.8, 0.2, 0), 'C_IO4': (6.8, 3.8, 0),
        'C_IO1': (-6.8, -2.2, 180), 'C_DV1': (-6.8, -0.2, 180), 'C_IO2': (-6.8, 1.8, 180),
        'C_IO3': (-1.0, 6.8, 270), 'C_DVF': (1.1, 6.8, 270), 'C_IO6': (-2.2, -6.8, 90),
        'C_CURR': curr_slot(board),
    }, reason='RP2350 supply capacitors and core regulator at their pads (sections 6.1, 6.3.8)',
       vias=EP_VIAS, area=(-7.8, -7.8, 7.8, 7.8))
    board.allow_via_in_pad('U1', ['81'])
    for pad, ref, mm in (('64', 'C_VIN', 2.5), ('68', 'C_VIN', 3.0), ('61', 'C_FILT', 3.0), ('32', 'C_DVF', 3.0),
                         ('10', 'C_DV1', 3.0), ('51', 'C_DV2', 3.0), ('59', 'C_ADC', 3.0), ('5', 'C_IO1', 3.0),
                         ('15', 'C_IO2', 3.0), ('29', 'C_IO3', 3.0), ('41', 'C_IO4', 3.0), ('50', 'C_IO5', 3.0),
                         ('76', 'C_IO6', 3.0)):
        board.decouple(f'U1.{pad}', ref, maximum_mm=mm, id=f'decouple:U1.{pad}',
                       reason=f'RP2350 section 6.1/6.3.8: close to pad {pad} (3 mm: our limit)')
    board.pin_proximity('vreg-lx', 'U1.63', 'L2.1', maximum_mm=3.0, reason='LX loop small (section 6.3.8.1)')
    board.pin_proximity('vreg-cout', 'L2.2', 'C_VOUT.1', maximum_mm=2.0, reason='COUT at the inductor output (fig. 26)')


def curr_slot(board: Board) -> tuple:
    # The CURR filter capacitor in front of the ADC pad the plan chose (east side, pads 41-60 upward from y +3.8),
    # 0.8 mm south of it, between C_IO5 (pad 50) and C_IO4 (pad 41) for the GPIO40 the plan gives it (pad 49).
    pad = int(adc_pad(board, 'CURR_F'))
    if pad != 49:
        raise ValueError(f'CURR_F on pad {pad}: the C_CURR slot is laid out for pad 49 (GPIO40)')
    return (6.8, 3.8 - 0.4 * (pad - 41) + 0.8, 0)


def placement_rules(board: Board) -> None:
    # LV2862 cell (SOT-23-6: 1 CB, 2 GND, 3 FB at x -1.14; 6 SW, 5 VIN, 4 SHDN at x +1.14; y -0.95, 0, 0.95),
    # SNVSA49B 8.4.1: L1 and D3 above SW, COUT at L1's output, CIN beside VIN, feedback parts beside FB.
    # The 5 V sense line (R_FBT.1 to C_5V.1, items 1 and 4) runs on In2.Cu, under the In1.Cu ground plane, away from
    # the switch node on F.Cu; it joins 5V only through NT1 beside C_5V's pad. U5 stays in a small window at y >= 23.9:
    # that keeps the In2.Cu run (y >= 20.8) out of the IMU's 5V keep-out (U3 courtyard + 1 mm, to y 20.5).
    board.cell('U5', {
        'L1': (2.6, -3.5, 0), 'D3': (-2.0, -3.5, 180), 'C_5V': (6.6, -3.5, 0),
        'C_VB2': (3.0, 0.0, 90), 'C_VB1': (5.6, 0.6, 90), 'R_EN': (3.0, 2.0, 180),
        'C_CB': (-3.1, -0.9, 180), 'R_FBB': (-3.1, 1.0, 180), 'R_FBT': (-3.1, 2.2, 0), 'NT1': (5.65, -1.78, 0),
    }, reason='LV2862 switching loop and its small parts at their pins (SNVSA49B 8.4.1)',
       tracks=[('5V', 0.25, [(5.65, -3.5), (5.65, -2.13)]),
               ('5V_FB', 0.25, [(5.65, -1.43), (6.5, -1.43)]),
               ('5V_FB', 0.25, [(-3.61, 2.2), (-3.61, 3.1)]),
               ('5V_FB', 0.25, [(-3.61, 3.1), (6.5, 3.1), (6.5, -1.43)], 'In2.Cu')],
       vias=[('5V_FB', 6.5, -1.43, 0.2, 0.45), ('5V_FB', -3.61, 3.1, 0.2, 0.45)],
       area='auto', follow=True)
    # HL2309 (SOT-23: 1 G and 2 S at x -0.94, y -0.95 and +0.95; 3 D at x +0.94): the gate clamp across G and S,
    # the gate resistor above G, the TVS on the drain (pack) side.
    # HL2309 (SOT-23: 1 G and 2 S at x -0.94, y -0.95 and +0.95; 3 D at x +0.94): the gate clamp beside G and S,
    # the gate resistor above G.
    # HL2309 (SOT-23: 1 G and 2 S at x -0.94, y -0.95 and +0.95; 3 D at x +0.94): the gate clamp beside G and S,
    # the gate resistor above G.
    board.pin_proximity('rev-zener', 'Q1.1', 'D_Z.2', maximum_mm=3.0, reason='gate clamp across G-S at Q1')
    board.pin_proximity('tvs-esc', 'J2.1', 'D_TVS.1', maximum_mm=5.0, reason='pack TVS at the connector')
    board.cell('U6', {'C_LI': (-3.6, -0.95, 180), 'C_LO': (3.6, -0.95, 0)},
               reason='AP2112 input and output capacitors at their pins', area='auto', follow=True)
    board.cell('U3', {'C_IMU1': (2.4, 0.75, 90), 'C_IMU2': (-0.5, 2.2, 0)}, reason='LSM6DS3TR-C 7.1 capacitors',
               area='auto', follow=True)
    board.cell('U4', {'C_BARO': (-0.5, -2.2, 0)}, reason='LPS22HH 100 nF at VDD (pad 10)', area='auto', follow=True)
    board.decouple('U5.5', 'C_VB2', maximum_mm=2.5, reason='LV2862 8.4.1 item 2: CIN close to VIN')
    board.decouple('U5.5', 'C_VB1', maximum_mm=5.0, id='decouple-bulk:U5.5', reason='LV2862 8.2.2.5 bulk input capacitor')
    board.pin_proximity('buck-sw', 'U5.6', 'L1.1', maximum_mm=4.0, reason='LV2862 8.4.1 item 3: L1 close to SW')
    board.pin_proximity('buck-diode', 'U5.6', 'D3.1', maximum_mm=4.0, reason='catch diode on the switch node')
    board.pin_proximity('buck-cb', 'U5.1', 'C_CB.1', maximum_mm=2.0, reason='boot capacitor at CB')
    board.pin_proximity('buck-fb', 'U5.3', 'R_FBB.1', maximum_mm=3.0, reason='LV2862 8.4.1 item 1: FB divider close')
    board.decouple('L1.2', 'C_5V', maximum_mm=4.0, reason='LV2862 8.4.1 item 4: COUT at L1 and D3')
    board.pin_proximity('rev-fet', 'J2.1', 'Q1.3', maximum_mm=11.5,
                        reason='reverse protection near the pack input (6 mm left no pose with every part on top)')
    board.pin_proximity('rev-fet-buck', 'Q1.2', 'U5.5', maximum_mm=8.0, reason='short VP from Q1 to the buck input')
    board.decouple('U6.1', 'C_LI', maximum_mm=2.5, reason='AP2112 1 uF at VIN')
    board.decouple('U6.5', 'C_LO', maximum_mm=2.5, reason='AP2112 1 uF at VOUT')
    board.decouple('U3.8', 'C_IMU1', maximum_mm=2.5, reason='LSM6DS3TR-C 7.1: 100 nF at VDD')
    board.decouple('U3.5', 'C_IMU2', maximum_mm=2.5, reason='LSM6DS3TR-C 7.1: 100 nF at VDDIO')
    board.decouple('U4.10', 'C_BARO', maximum_mm=2.0, reason='LPS22HH section 6: 100 nF at the supply pads')
    board.decouple('U2.8', 'C_FL', maximum_mm=4.5, reason='flash VCC decoupling (our limit)')
    board.pin_proximity('esd-usb', 'J1.A6', 'U7.1', maximum_mm=8.0, reason='ESD array at the receptacle')
    board.pin_proximity('xtal-c1', 'Y1.1', 'C_X1.1', maximum_mm=2.5, reason='load capacitor at the crystal')
    board.pin_proximity('xtal-c2', 'Y1.3', 'C_X2.1', maximum_mm=2.5, reason='load capacitor at the crystal')
    board.pin_proximity('vbat-filter', 'R_VB.1', 'C_VS.1', maximum_mm=3.0, reason='sense filter at the divider')
    board.escape_rooms(reason='fine-pitch pads need room to leave', min_pads=10, exclude=('J1', 'J2', 'U1', 'U3'))


# ---- Part 4: purchasing ----

PARTS = {  # ref: (manufacturer, MPN, LCSC, class)
    'U1': ('Raspberry Pi', 'RP2350B', 'C42415655', 'Extended'),
    'U2': ('Winbond', 'W25Q64JVXGIQ', 'C2940195', 'Extended'),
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
    'D_TVS': ('hongjiacheng', 'SMF28CA', 'C19077517', 'Preferred'),
    'Q1': ('hongjiacheng', 'HL2309', 'C28646263', 'Preferred'),
    'D_Z': ('hongjiacheng', 'BZT52C12', 'C19077410', 'Preferred'),
    'D2': ('Jiangsu Changjing', 'B5819W SL', 'C8598', 'Basic'),
    'D_OR': ('Jiangsu Changjing', 'B5819W SL', 'C8598', 'Basic'),
    'D3': ('hongjiacheng', 'DSK16', 'C22466351', 'Preferred'),
    'Y1': ('YXC', 'X322512MSB4SI', 'C9002', 'Basic'),
    'SW1': ('XUNPU', 'TS-1088-AR02016', 'C720477', 'Basic'),
    'SW2': ('XUNPU', 'TS-1088-AR02016', 'C720477', 'Basic'),
    'D_PWR': ('Hubei KENTO Elec', 'KT-0603R', 'C2286', 'Basic'),
    'D_STAT': ('Hubei KENTO Elec', 'KT-0805G', 'C2297', 'Basic'),
    'C_VB1': ('Murata', 'GRM21BR61H106KE43L', 'C440198', 'Basic'),
    'C_VB2': ('Samsung Electro-Mechanics', 'CL05B104KB54PNC', 'C307331', 'Basic'),
    'C_5V': ('Samsung Electro-Mechanics', 'CL21A226MAQNNNE', 'C45783', 'Basic'),
    'R_FBT': ('UNI-ROYAL', '0402WGF5602TCE', 'C25796', 'Preferred'),
    'R_VT': ('UNI-ROYAL', '0402WGF1503TCE', 'C25755', 'Preferred'),
    'R_XOUT': ('UNI-ROYAL', '0402WGF3300TCE', 'C25104', 'Basic'),
    'R_DP': ('UNI-ROYAL', '0603WAF270JT5E', 'C25190', 'Preferred'),
    'R_DM': ('UNI-ROYAL', '0603WAF270JT5E', 'C25190', 'Preferred'),
    'C_X1': ('FH', '0402CG330J500NT', 'C1562', 'Basic'),
    'C_X2': ('FH', '0402CG330J500NT', 'C1562', 'Basic'),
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
        if ref.startswith('NT'):  # net tie: copper only, outside the BOM and position files by its footprint
            continue
        if ref.startswith('H'):
            board.assembly_flags(ref, exclude_from_bom=True, exclude_from_position_files=True)
            continue
        if ref in PARTS:
            maker, mpn, lcsc, cls = PARTS[ref]
        else:
            kind = 'resistor' if ref.startswith('R_') else 'capacitor'
            maker, mpn, lcsc = BY_VALUE[(kind, c.value)]
            cls = 'Basic'
        board.sourcing(ref, manufacturer=maker, mpn=mpn)
        board.supplier(ref, lcsc=lcsc, jlc_class=cls)
    board.part_spec('U5', 'vin>=40V', 'iout>=0.5A', function='buck', package='SOT-23-6',
                    reason='budget: 0.35 A at 5 V from 6.6-25.2 V; 65 V absolute above the 45.4 V TVS clamp')
    board.part_spec('U6', 'vout=3.3V', 'iout>=300mA', function='ldo',
                    reason='budget: 0.15 A at 3.3 V; dropout <= 0.4 V from 4.3 V (datasheet)')
    board.part_spec('Q1', 'type~P', 'v>=60V', 'id>=1A', function='mosfet', package='SOT-23',
                    reason='reverse pack: VDS above the 45.4 V clamp; 0.3 A at 2S; RDS(on) at -4.5 V (datasheet)')
    board.part_spec('D_TVS', 'vrwm>=26V', 'vclamp<=50V', 'polarity~Bi', function='tvs',
                    reason='stand-off above 25.2 V both ways (reversed pack), clamp below the 60 V of Q1 and 65 V of U5')
    board.part_spec('D_Z', 'vz=12V', function='zener', reason='gate clamp below the +-20 V VGS of Q1')
    board.part_spec('L1', 'l=22uH', 'isat>=1.2A', function='inductor', reason='above the 1.2 A LV2862 current limit')
    board.part_spec('D3', 'v>=40V', 'i>=1A', function='schottky', reason='catch diode, 1.25 x 25.2 V (8.2.2.4)')
    board.part_spec(('D2', 'D_OR'), 'v>=20V', 'i>=1A', function='schottky', reason='SYS OR diodes, 0.5 A')
    board.part_spec('C_VB1', 'c=10uF', 'v>=50V', function='capacitor', package='0805', reason='2 x the 25.2 V pack')
    board.part_spec('C_5V', 'c=22uF', 'v>=10V', function='capacitor', package='0805', reason='5 V output, 10-100 uF')
    board.part_spec('Y1', 'f=12MHz', function='crystal', reason='USB bootloader default 12 MHz (RP2350 table 2)')


# ---- Part 5: power tree ----


def power(board: Board, n) -> None:
    board.power_environment(ambient_c=50, rise_c=20)
    board.power_source('J2.1', volts=25.2, capacity_a=1.0, name='battery')  # JST-SH contact rating 1 A
    board.power_source('J1.A4', volts=5.0, capacity_a=0.5, name='usb')  # default USB 2.0 port
    board.power_series('Q1', input='3', output='2', sources=('battery',))
    board.power_convert('U5', '5', '6', volts=5.05, efficiency=0.8, sources=('battery',))
    board.power_series('L1', sources=('battery',))
    board.power_series('D_OR', input='2', output='1', sources=('battery',))
    board.power_series('D2', input='2', output='1', sources=('usb',))
    board.power_convert('U6', '1', '5', volts=3.3, linear=True)
    # 5 V loads: planning values to measure at bring-up (a receiver 50-100 mA, an M10 GPS 30-60 mA).
    board.power_load('J3.1', 0.10)
    board.power_load('J4.1', 0.10)
    # 3.3 V: RP2350 at 150 MHz with USB (planning), flash 25 mA max, sensors under 1 mA each, LED 1.3 mA.
    board.power_load('U1.64', 0.10)
    board.power_load('U2.8', 0.025)
    board.power_load('U3.8', 0.001)
    board.power_load('U4.10', 0.001)
    board.power_load('R_PWR.1', 0.0013)
    board.power_capacity_margin(20, reason='keep 20 % of the USB port and of the JST-SH contact spare')
    board.dissipation('U6', theta_ja_c_per_w=184, max_c=110, reason='SOT25 184 C/W (DS39724); 50 C inside a frame')
    board.dissipation('U5', theta_ja_c_per_w=102, max_c=110, reason='SOT-23-6 102 C/W (SNVSA49B 6.4), 80 % '
                      'efficiency assumed at 25.2 V')
    board.dissipation('Q1', theta_ja_c_per_w=357, max_c=110, reason='HL2309 RthJA 357 C/W (p.1)')
    board.ampacity(reason='every power branch carries its peak within IPC-2221 at 20 C rise')
    for net, w in (('VBAT', 0.5), ('VP', 0.5), ('5V', 0.4), ('SW', 0.5), ('VBUS', 0.4), ('SYS', 0.4)):
        board.route_net(n[net], width_mm=0.25, preferred_width_mm=w, priority=2)
    board.route_net(n['3V3'], width_mm=0.2, preferred_width_mm=0.3, priority=1)
    board.route_net(n['GND'], width_mm=0.2, preferred_width_mm=0.3)


# ---- Part 6: circuit intent ----


def intent(board: Board, n) -> None:
    g = n['GND']
    # 6.6 V: 2S at 3.3 V per cell, the usual low-voltage alarm, less Q1's 0.17 V (0.3 A x 0.55 ohm) = 6.43 V: 25 mV
    # above the regulation limit (output maximum plus headroom). Below 3.3 V per cell the 5 V rail sags.
    board.expect.switching_supply_range(device='U5', input=n['VP'], output=n['5V'], return_net=g,
                                        input_min_v=6.43, input_max_v=25.2, required_min_v=4.75, required_max_v=5.35,
                                        load_a=0.35)
    board.expect.linear_supply_range(device='U6', input=n['SYS'], output=n['3V3'], return_net=g, input_min_v=4.15,
                                     input_max_v=5.35, required_min_v=3.2, required_max_v=3.4, load_a=0.15,
                                     reason='USB 4.75 V less 0.6 V in D2 at the low end; 5.35 V less 0 V at the top')
    for ref in ('U2', 'U3', 'U4', 'U6'):
        board.expect.decoupled(device=ref, min_farads=100e-9)
    board.expect.i2c_bus(sda=n['SDA'], scl=n['SCL'], rail=n['3V3'], volts=3.3)
    board.expect.crystal_load(device='Y1', return_net=g, stray=3e-12, tolerance=0.1)
    board.expect.divider(top=n['VP'], tap=n['VBAT_SENSE'], bottom=g, ratio=10 / 160, tolerance=0.02)
    rd = dict(min_ohm=5100 * 0.9, max_ohm=5100 * 1.1)  # Type-C sink Rd 5.1k
    board.expect.pull('J1.A5', to=g, **rd)
    board.expect.pull('J1.B5', to=g, **rd)
    board.expect.diode_orientation(device='D2', anode=n['VBUS'], cathode=n['SYS'])
    board.expect.diode_orientation(device='D_OR', anode=n['5V'], cathode=n['SYS'])
    board.expect.diode_orientation(device='D3', anode=g, cathode=n['SW'])
    board.expect.diode_orientation(device='D_Z', anode=n['GATE'], cathode=n['VP'])
    board.expect.diode_orientation(device='D_PWR', anode=n['LED_PWR_A'], cathode=g)
    board.expect.diode_orientation(device='D_STAT', anode=n['LED_STAT_A'], cathode=g)
    board.expect.clamp_rating(device='D_TVS', line=n['VBAT'], v_max=25.2, protects=['U5.vin'],
                              reason='6S full 25.2 V below the 28 V stand-off; 45.4 V clamp below Q1 60 V, U5 65 V')
    board.expect.clamp(device='U7', lines=[n['USB_DP'], n['USB_DM']], return_net=g, rail=n['VBUS'])
    board.expect.series_element(a='J1.A6', b='U1.67', through=['R_DP'], min_ohm=25.6, max_ohm=28.4)
    board.expect.series_element(a='J1.A7', b='U1.66', through=['R_DM'], min_ohm=25.6, max_ohm=28.4)
    board.limit_resistor('R_PWR', lambda ohms: (3.3 - 2.0) / ohms, amps=0.0013, tolerance=0.3,
                         reason='about 1.3 mA: visible, not glaring (Vf about 2.0 V)')
    board.series('R_DP', 'R_DM')


# ---- Part 7: operating states and scenarios ----
# The spec's states table, one row per line:
#
#   | State                  | Must be true                                      | Check                              |
#   | 1 pack 2S-6S, no USB   | Q1 on, Vgs within 20 V; 5V and 3V3 in range        | modes pack-11v/2s, supply ranges    |
#   | 2 pack reversed        | Q1 off, nothing conducts, ADC sees nothing         | reverse_polarity Q1, scenarios      |
#   | 3 USB alone            | VBUS reaches neither 5V nor the pack line          | no_path VBUS->5V, VBUS->VBAT        |
#   | 4 pack and USB         | 5V cannot reach VBUS                               | no_path 5V->VBUS                    |
#   | 5 pack surge 45.4 V    | U5 VIN, Q1 VDS, ADC pin within limits              | clamp_rating, scenarios (surge)     |
#   | 6 ESC/receiver signals | every GPIO within its limits, powered or not       | scenarios                           |


def operating_states(board: Board, n) -> None:
    # 11 V is about the highest pack the solver can judge: above 11.4 V D_Z may conduct, and diode breakdown is not
    # solved. From there to 25.2 V D_Z holds Vgs at -11.4 to -12.6 V, inside +-20 V.
    for name, volts, why in (('pack-11v', 11.0, 'just below the zener clamp'), ('pack-2s', 6.6, '2S at its alarm')):
        m = board.circuit.mode(name, reason=f'state 1: {why}')
        m.rail(n['VBAT'], volts).rail(n['VP'], volts - 0.17).rail(n['GND'], 0).rail(n['5V'], 5.05).rail(n['3V3'], 3.3)
        m.expect.on('Q1', reason='R_G pulls the gate to GND: Vgs = -VP, -6.4 V at 2S (RDS(on) stated at -4.5 V)')
        m.expect.ratings('Q1', reason='VGS +-20 V, VDS 60 V (HL2309 p.1)')
    board.expect.reverse_polarity(device='Q1', input=n['VBAT'], output=n['VP'], return_net=n['GND'],
                                  reason='state 2: a reversed pack leaves Q1 off')
    board.expect.no_path(n['VBUS'], n['5V'], via_rails=True, reason='state 3: USB never feeds the ESC/receiver 5V')
    board.expect.no_path(n['VBUS'], n['VBAT'], via_rails=True, reason='state 3: USB never reaches the pack line')
    board.expect.no_path(n['5V'], n['VBUS'], via_rails=True, reason='state 4: the buck never back-feeds the host')
    board.expect.no_path(n['VBAT'], n['VBUS'], via_rails=True, reason='state 4: the pack never back-feeds the host')
    # Fails, by design knowledge: risk power:5v-backfeed-esc (Part 9). Soft so it stays listed with its risk.
    board.expect.no_path(n['5V'], n['VBAT'], via_rails=True, off=('U5',), cls=Soft,
                         reason='a 5 V held up from J3/J4 pin 1 with no pack must not reach the ESC line')
    board.expect.supply_or(sources=[n['5V'], n['VBUS']], devices=['D_OR', 'D2'], output=n['SYS'],
                           reason='SYS takes the higher of 5V and VBUS, each through its own diode')


def scenarios(board: Board, n) -> None:
    s = board.circuit.scenarios(reason='states 1 to 6')
    s.supplies('on', {n['3V3']: 3.3, n['5V']: (0.0, 5.35)}).supplies('off')
    s.outside('J2.1', 'pack', normal=(6.6, 25.2), absent=None, reversed=-25.2, surge=45.4, lasts_s={'surge': 1e-3},
              reason='2S-6S LiPo on the ESC harness; spikes clamped by D_TVS at 45.4 V, 1 ms (10/1000 us pulse)')
    s.outside(['J2.3', 'J2.4', 'J2.5', 'J2.6', 'J2.7', 'J2.8'], 'esc', drives=(0, 3.3), absent=None,
              reason='ESC current output, telemetry and DShot lines (bidirectional DShot): 3.3 V logic')
    s.outside(['J3.3', 'J3.4'], 'receiver', drives=(0, 3.6), absent=None, reason='CRSF/SBUS receiver at 3.3 V logic')
    s.outside(['J4.3', 'J4.4'], 'gps', drives=(0, 3.6), absent=None, reason='GPS module at 3.3 V logic')
    s.outside(['J3.1', 'J4.1'], 'module-supply', absent=None,
              reason='receiver and GPS supply input: a load that drives nothing')
    s.outside('J1.A4', 'usb', normal=(4.75, 5.5), absent=None, reason='vSafe5V (USB Type-C)',
              cannot=dict(reversed='the receptacle takes either side of the plug', surge='vSafe5V only: no PD request'))
    s.outside(['J1.A6', 'J1.A7'], 'usb-data', drives=(0, 3.6), absent=None, reason='USB full-speed host lines')
    s.never({'pack': 'normal', 'board': 'off'}, reason='the board runs whenever the pack is connected')
    s.never({'pack': 'surge', 'board': 'off'}, reason='the board runs whenever the pack is connected')
    for other in ('esc', 'receiver', 'gps'):
        s.never({other: 'drives', 'pack': 'absent'}, reason=f'the {other} is powered from the pack or from 5V')
        s.never({other: 'drives', 'pack': 'reversed'}, reason=f'the {other} is unpowered with a reversed pack')
    for other in ('esc', 'receiver', 'gps'):
        s.never({other: 'drives', 'board': 'off'}, reason=f'the {other} runs only with the pack, which runs the board')
    s.never({'usb': 'normal', 'board': 'off'}, reason='VBUS runs the board through D2 and U6')
    s.never({'usb': 'absent', 'pack': 'absent', 'board': 'on'}, reason='nothing powers the board')
    s.never({'usb': 'absent', 'pack': 'reversed', 'board': 'on'}, reason='nothing powers the board')
    s.never({'usb-data': 'drives', 'usb': 'absent'}, reason='the host drives data only with VBUS present')


# ---- Part 8: critical nets and copper ----


def critical_nets(board: Board, n) -> None:
    board.net_class(n['SW'], 'switch_node', max_area_mm2=20, max_vias=0, layers=('F.Cu',), cls=Soft,
                    reason='LV2862 8.4.1: SW, L1, D3 copper as small as possible')
    board.net_class(n['LX'], 'switch_node', max_area_mm2=6, max_vias=0, layers=('F.Cu',), cls=Soft,
                    reason='RP2350 6.3.8.1: VREG_LX loop small, on the top layer')
    board.net_class(n['FB'], 'feedback', max_length_mm=6, cls=Soft, reason='LV2862 8.4.1 item 1: FB short')
    board.net_class(n['CB'], 'boot', max_length_mm=5, max_vias=0, cls=Soft, reason='boot capacitor at CB and SW')
    for net in ('XIN', 'XOUT', 'XOUT_R'):
        board.net_class(n[net], 'crystal', max_length_mm=8, max_vias=0, cls=Soft,
                        reason='crystal beside its pads; 8 mm of track over GND is under 1 pF, inside the 3 pF stray')
    board.net_class(n['VBAT_SENSE'], 'analog', max_length_mm=25, cls=Soft, reason='ADC input, filtered by C_VS')
    board.net_class(n['CURR_F'], 'analog', max_length_mm=40, cls=Soft,
                    reason='R_CURR sits by J2, C_CURR at the ADC pin: noise coupled onto the run is shunted by C_CURR')
    for net in ('VBAT', 'VP'):
        board.net_class(n[net], 'high_current', max_vias=6, cls=Soft,
                        reason='0.4 A pack path from J2 through Q1 to the buck; vias in parallel share it')
    board.diff_pair(n['USB_DP'], n['USB_DM'], gap_mm=0.2, max_skew_mm=10, max_uncoupled_mm=30, cls=Soft,
                    reason='USB full speed (12 Mbit/s): loose limits, coupled routing not needed')
    board.signal_path('usb-dp', 'U1.67', 'J1.A6', through=['R_DP'], source_within_mm=8, max_vias=8, cls=Soft,
                      reason='27 R source termination near the RP2350 (datasheet 1.2.3: 27 ohm series); 8 mm and 8 vias: '
                             'our limits (7 mm missed by 0.2 mm with every part on top) (U1 faces J1 with its back; at 12 Mbit/s a via is negligible)')
    board.signal_path('usb-dm', 'U1.66', 'J1.A7', through=['R_DM'], source_within_mm=8, max_vias=8, pair='usb-dp',
                      cls=Soft, reason='27 R source termination at the RP2350')
    board.signal_path('xout', 'U1.31', 'Y1.3', through=['R_XOUT'], source_within_mm=5, max_vias=0, cls=Soft,
                      reason='drive-limiting resistor near the XOUT pin (ST AN2867); 5 mm: the crystal itself is 5 mm away')
    board.signal_path('curr', 'J2.3', 'U1.' + adc_pad(board, 'CURR_F'), through=['R_CURR'], max_length_mm=40, cls=Soft,
                      reason='ESC current through the 1k of its RC filter; C_CURR sits at the ADC pad in the U1 cell')
    # Ground copper (stage 5): EP vias between the paste apertures; the rest by the router.
    board.plane_path('U1.81', min_vias=4, min_width_mm=0.3, reason='RP2350 EP: ground and heat (6.3.8.1)')
    for pin in ('U5.2', 'D3.2', 'D_TVS.2', 'U6.2', 'U7.2', 'U2.4', 'U3.6', 'U3.7', 'U4.8', 'U4.9', 'U1.62'):
        board.plane_path(pin, min_vias=1, min_width_mm=0.2, reason='ground pad to the In1.Cu plane, short')
    board.sense_tap('R_FBT.1', 'NT1.2', reason='5 V sensed at the output capacitor (SNVSA49B 8.4.1 items 1, 4)')
    board.keep_nets_out('U3', [n[x] for x in ('VBAT', 'VP', 'SW', '5V', 'M1', 'M2', 'M3', 'M4', 'LX')], margin_mm=1.0,
                        reason='IMU: no pack, switch-node or motor current under the sensor')
    board.keep_nets_out('Y1', [n[x] for x in ('SW', 'M1', 'M2', 'M3', 'M4', 'USB_DP', 'USB_DM')], margin_mm=0.5,
                        reason='no fast edges under the crystal')


def adc_pad(board: Board, net: str) -> str:
    return next(p for p, c in board.components['U1'].connections.items() if c is not None and c.name == net)


# ---- Part 9: open items ----


def open_items(board: Board) -> None:
    board.requirement('esc:pinout', Unknown, '[Major] J2 order 1 VBAT, 2 GND, 3 CURR, 4 TLM, 5-8 M1-M4 matches the '
                      'chosen 4-in-1 ESC cable; a mismatch can put the pack on a signal pin')
    board.risk('power:5v-backfeed-esc', 'moderate',
               'No pack, and a peripheral on J3/J4 drives pin 1 (5V): L1, the LV2862 high-side body diode and Q1 '
               '(turned on from its source side) put about 4 V on the ESC connector\'s VBAT pin',
               basis='the spec makes J3/J4 pin 1 a 5 V output (assumption); with USB alone D_OR blocks USB from 5V. '
                     'An ESC at 4 V is below its 2S minimum and does not run motors; no part exceeds a rating',
               alternatives=['a Schottky from 5V to J3/J4 pin 1: receivers then get 4.5-4.9 V, below some GPS minimums',
                             'a P-FET guard lifting Q1\'s gate to VP when VBAT is absent: three more parts in the '
                             'crowded input area'])
    board.requirement('power:loads', Unknown, '[Moderate] Receiver and GPS draw at most 0.1 A each (planning values)')
    board.requirement('power:usb-peripherals', Unknown, '[Minor] Receiver and GPS are unpowered on USB alone (assumption '
                      '(agent): configure them with the pack connected)')
    board.requirement('baro:cover', Unknown, '[Moderate] Open-cell foam over U4 against prop wash and light')
    board.requirement('imu:axes', Unknown, '[Moderate] Firmware maps the LSM6DS3TR-C axes (U3 at 0 degrees) to the board')
    board.requirement('xtal:drive', Unknown, '[Moderate] Measure the 12 MHz amplitude and start-up with R_XOUT 330 ohm; '
                      'drive below 200 uW (YSX321SL p.1)')
    board.requirement('firmware:pin-map', Unknown, '[Major] Firmware uses the routed pin-map.csv (pins may swap)')
    board.requirement('datasheets:catalogue-only', Unknown, '[Moderate] L1, D2, D_OR, D3 values are from the JLC '
                      'catalogue; read their datasheets before ordering')
    board.requirement('silk:labels', Unknown, '[Minor] Silkscreen names each connector pin, BOOT and RESET')
    board.requirement('review:person', Hard, '[Major] A person has reviewed the agent-checked part models and the '
                      'board before ordering')
