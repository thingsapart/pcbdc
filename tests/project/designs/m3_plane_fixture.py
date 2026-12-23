"""Two checked plane islands need an explicit, exact signal-layer bridge."""
from .plane_fixture import build as plane_board


def build(*, islands=True, duplicate_owner=False):
    board=plane_board()
    board.name='m3_plane_fixture'
    board.functional_block('signal/horizontal','J1','J2')
    board.functional_block('signal/vertical','J3','J4')
    board.functional_block('reference/taps','J5','J6','J7')
    if duplicate_owner:
        board.functional_block('invalid-owner','J7')
    if islands:
        board.physical['planes'].clear()
        ground=board.nets['GND']
        board.plane(ground,layer='In1.Cu',name='left-ground',outline=((0,0),(14,0),(14,20),(0,20)))
        board.plane(ground,layer='In1.Cu',name='right-ground',outline=((16,0),(30,0),(30,20),(16,20)))
    return board
