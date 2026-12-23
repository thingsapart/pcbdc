"""Competing authored interfaces with fixed identities and a branch obligation."""
from pathlib import Path
from pcbdc.board import At, Pin
from pcbdc.physical import Outline, Stackup, Fabrication
from pcbdc.board import Board


def build():
    board = Board('bundle_fixture', outline=Outline(((0, 0), (40, 0), (40, 30), (0, 30))),
                  stackup=Stackup(2), fabrication=Fabrication(), root=Path(__file__).parent)
    board.footprints_from('assets/fixture/footprints')
    for name, source, destination, origin, target in (
            ('alpha', 'A1', 'A2', (5, 5, 0), (25, 22, 90)),
            ('beta', 'B1', 'B2', (15, 3, 0), (30, 26, 90))):
        nets = [board.net(f'{name}-{i}') for i in range(3)]
        pins = {str(i+1): Pin(str(i+1)) for i in range(3)}
        for ref, pose in ((source, origin), (destination, target)):
            board.part(ref, 'interface', 'Interop:Bus3', pins, At(*pose), name).pins(
                **{str(i+1): net for i, net in enumerate(nets)})
        board.bus(name, source, destination, nets=nets)
        if name == 'alpha':
            board.part('R1', 'fanout', 'Interop:Pad', {'1': Pin('1')}, At(35, 24), name).pins(**{'1': nets[1]})
    return board
