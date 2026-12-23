"""Bridge transport for creating the RP2350 example.

Parts
  1. Source preparation
  2. Bridge entry point
"""
from pathlib import Path
import subprocess
import json
import sys


def prepare():
    root = Path(__file__).resolve().parents[2]
    dest = root / 'examples/rp2350-reference-fc'
    def previous(path):
        return subprocess.check_output(['git', 'show', 'HEAD:examples/rp2350-fc/' + path], cwd=root, text=True)
    (dest / 'boards/mcu').mkdir(parents=True, exist_ok=True)
    (dest / 'assets/footprints/FC.pretty').mkdir(parents=True, exist_ok=True)
    for path in ('boards/mcu/rp2350b.py', 'assets/footprints/FC.pretty/MountingHole_M3.kicad_mod'):
        (dest / path).write_text(previous(path))
    (dest / 'pcbdc.toml').write_text(previous('pcbdc.toml').replace('rp2350-fc', 'rp2350-reference-fc'))
    src = previous('boards/rp2350_fc.py')
    start = src.index('"""')
    end = src.index('"""', start + 3) + 3
    src = src[:start] + '''"""RP2350 reference flight controller, 46 mm square, four layers.

Derived from the repository's earlier generic RP2350 fixture. This example
adds a protected battery rail and separates peripheral 5 V from USB setup
power. Firmware, vehicle integration and manufacturing approval remain separate.

Power: VBAT -> reverse PMOS -> VP -> LV2862 -> 5V -> diode -> SYS -> AP2112 -> 3V3.
USB VBUS -> diode -> SYS; it cannot feed the buck or peripheral connectors.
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
"""''' + src[end:]
    src = src.replace('resistor, switch, switching_supply, tvs)', 'resistor, switch, switching_supply, tvs, mosfet)')
    replacements = {
        'W = H = 36.0': 'W = H = 46.0',
        '((2.75, 2.75), (33.25, 2.75), (2.75, 33.25), (33.25, 33.25))': '((7.75, 7.75), (38.25, 7.75), (7.75, 38.25), (38.25, 38.25))',
        "At(18, 3.65, 180)": "At(23, 3.65, 180)",
        'At(24, H - 3.28, 0)': 'At(27, H - 3.28, 0)',
        'At(W - 3.28, 12, 90)': 'At(W - 3.28, 14, 90)',
        'At(W - 3.28, 21, 90)': 'At(W - 3.28, 24, 90)',
        'At(9.4, 2.0, 0)': 'At(13, 2.0, 0)',
        'At(26.6, 2.0, 0)': 'At(34, 2.0, 0)',
        'At(8.4, 18, 180)': 'At(12, 23, 180)',
        '(6.5, 5.0, 29.5, 12.5)': '(6.5, 5.0, 39.5, 17.5)',
        '(4.0, 23.5, 17.0, 32.5)': '(4.0, 29.0, 24.0, 42.0)',
        '(17.5, 20.5, 30.0, 29.5)': '(27.0, 29.0, 39.0, 39.0)',
        '(20.0, 6.0, 29.5, 20.5)': '(29.0, 6.0, 39.5, 27.0)',
        '(15.0, 13.0, 21.5, 23.0)': '(20.0, 18.0, 26.5, 28.0)',
        '(8.5, 26.5, 17.0, 32.5)': '(11.0, 34.0, 24.0, 42.0)',
        '(22.0, 6.0, 29.0, 10.0)': '(29.0, 10.0, 36.0, 15.0)',
        'At(7.6, 8.0, 90)': 'At(11.2, 13.0, 90)',
        'At(10.4, 9.1, 0)': 'At(14.0, 14.1, 0)',
        'At(4.8, 6.9, 180)': 'At(8.4, 11.9, 180)',
        '(1.0, 7.0, 17.0, 29.0)': '(4.6, 12.0, 20.6, 34.0)',
        "'VBAT', '5V'": "'VBAT', 'VP', 'SYS', 'GATE', 'XOUT_R', '5V'",
        "current_max_a=0.6, frequency_hz=": "current_max_a=0.6, body_diode=True, frequency_hz=",
        "quiescent_max_a=80e-6, input_max_v=": "quiescent_max_a=80e-6, body_diode=True, input_max_v=",
        "two('C_VB1', '10uF', C0805, 'VBAT'": "two('C_VB1', '10uF', C0805, 'VP'",
        "two('C_VB2', '100nF', C0402, 'VBAT'": "two('C_VB2', '100nF', C0402, 'VP'",
        "two('R_EN', '100k', R0402, 'VBAT'": "two('R_EN', '100k', R0402, 'VP'",
        "two('R_VT', '100k', R0402, 'VBAT'": "two('R_VT', '180k', R0402, 'VP'",
        "two('C_LI', '1uF', C0402, '5V'": "two('C_LI', '1uF', C0402, 'SYS'",
        "'5': n['VBAT']": "'5': n['VP']",
        "board.components['D1'].pins(**{'1': n['VBAT']": "board.components['D1'].pins(**{'1': n['VP']",
        "board.components['D2'].pins(**{'1': n['5V']": "board.components['D2'].pins(**{'1': n['SYS']",
        "board.components['U6'].pins(**{'1': n['5V'], '2': n['GND'], '3': n['5V']": "board.components['U6'].pins(**{'1': n['SYS'], '2': n['GND'], '3': n['SYS']",
        "'3': n['XOUT']": "'3': n['XOUT_R']",
        "'3': n['CURR'], '4': n['TLM']": "'3': None, '4': None",
        "plan.lines('inputs', IN, imu_int=n['IMU_INT'], tlm=n['TLM'])": "plan.lines('inputs', IN, imu_int=n['IMU_INT'])",
        "plan.adc('sense', vbat=n['VBAT_SENSE'], curr=n['CURR'])": "plan.adc('sense', vbat=n['VBAT_SENSE'])",
        "board.power_convert('U6', '1', '5', volts=3.3, linear=True)": "board.power_series('D_OR', input='2', output='1', sources=('battery',))\n    board.power_series('Q_REV', input='2', output='3', sources=('battery',))\n    board.power_convert('U6', '1', '5', volts=3.3, linear=True)",
        "output='1', sources=('usb',))": "output='1', sources=('usb',))",
        "input=n['VBAT'], output=n['5V']": "input=n['VP'], output=n['5V']",
        "device='U6', input=n['5V']": "device='U6', input=n['SYS']",
        "top=n['VBAT'], tap=n['VBAT_SENSE'], bottom=g, ratio=10 / 110": "top=n['VP'], tap=n['VBAT_SENSE'], bottom=g, ratio=10 / 190",
        "anode=n['VBUS'], cathode=n['5V']": "anode=n['VBUS'], cathode=n['SYS']",
        "device='D1', line=n['VBAT']": "device='D1', line=n['VP']",
        "for net in ('XIN', 'XOUT')": "for net in ('XIN', 'XOUT', 'XOUT_R')",
    }
    for old, new in replacements.items():
        if old not in src:
            print('Unmatched replacement:', old)
        src = src.replace(old, new)
    # New protective and oscillator components are authored in the board source.
    marker = '    models(board)\n'
    src = src.replace(marker, '''    board.part('Q_REV', 'DMP6023LE', 'Package_TO_SOT_SMD:SOT-223-3_TabPin2', pins(3),
               At(34, 35, 0), 'input').pins(**{'1': n['GATE'], '2': n['VBAT'], '3': n['VP']})
    two('R_GATE', '100k', R0402, 'GATE', 'GND', At(29, 38, 0), 'input')
    two('D_Z', 'BZT52C12', 'Diode_SMD:D_SOD-123', 'VP', 'GATE', At(30, 35, 90), 'input')
    two('D_OR', 'B5819W', 'Diode_SMD:D_SOD-123', 'SYS', '5V', east, 'power-or')
    two('R_XOUT', '1k', R0402, 'XOUT', 'XOUT_R', At(7, 13, 90), 'mcu')
    models(board)
''')
    # Source facts remain unreviewed until independently compared; no inherited review assertion.
    src = src.replace("AGENT = 'agent 2026-12-21, datasheet compared section by section; awaiting human sign-off'",
                      "AGENT = None  # inherited model facts awaiting comparison for this example")
    src = src.replace("    board.device(('D_PWR', 'D_STAT'), LED_MODEL)", '''    board.device('D_OR', D2_MODEL)
    board.device('Q_REV', mosfet('p', g='1', d='2', s='3', vgs_th=(1, 3), vgs_on=4.5,
        rds_on=0.035, vgs_max=20, vds_max=60, id_max=7, body_vf=(0.5, 1.2),
        evidence=Evidence('Diodes Incorporated', 'DMP6023LE-13', 'SOT-223', lcsc=('C154901',),
            source='DMP6023LE datasheet: 60 V, 35 mohm at -4.5 V; 1 G, 2 D, 3 S; awaiting review')))
    board.device('D_Z', diode(a='2', k='1', style='zener', vz=12,
        evidence=Evidence('MDD', 'BZT52C12', 'SOD-123', lcsc=('C173429',), source='12 V gate clamp; awaiting review')))
    board.device(('D_PWR', 'D_STAT'), LED_MODEL)''')
    src = src.replace("PARTS = {", "PARTS = {\n    'Q_REV': ('Diodes Incorporated', 'DMP6023LE-13', 'C154901', 'Extended'),\n    'D_Z': ('MDD', 'BZT52C12', 'C173429', 'Extended'),\n    'D_OR': ('Jiangsu Changjing', 'B5819W SL', 'C8598', 'Basic'),\n    'R_VT': ('UNI-ROYAL', '0402WGF1803TCE', 'C25761', 'Basic'),")
    # The old fixture's open faults are replaced by actual protection and explicit integration gates.
    src = src[:src.index('def open_items(board: Board)')] + '''def open_items(board: Board) -> None:
    board.requirement('review:person', Hard, '[Major] Electrical, physical and manufacturing review is required')
    board.requirement('bench:startup', Hard, '[Major] Verify startup, transients, USB attach current and ADC limits on hardware')
    board.requirement('interfaces:external-drive', Hard, '[Major] Verify powered external UART/ESC signals with this controller unpowered')
    board.requirement('integration:frame', Unknown, '[Moderate] Frame centre must coincide with the mounting centre; foam over barometer')
    board.requirement('integration:firmware', Unknown, '[Moderate] Use the generated pin map, implement USB power budgeting and sensor axes')
'''
    (dest / 'boards/rp2350_fc.py').write_text(src)
    print('Prepared', dest)


if __name__ == '__main__':
    if len(sys.argv) == 1:
        prepare()
    else:
        root = Path(__file__).resolve().parents[2] / 'examples/rp2350-reference-fc'
        for change in json.loads(Path(sys.argv[1]).read_text()):
            path = root / change['path']
            if 'text' in change:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(change['text'])
            else:
                text = path.read_text()
                for old, new in change['replacements']:
                    if old not in text:
                        raise ValueError('Unmatched replacement: ' + old[:100])
                    text = text.replace(old, new)
                path.write_text(text)
            print('Wrote', path.relative_to(root))
