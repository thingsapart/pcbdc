"""A courtyard fits at x=.6 mm, while its copper fails the .25 mm edge rule."""
from pathlib import Path
from pcbdc.board import InRegion, Pin
from pcbdc.physical import Outline, Stackup, Fabrication
from pcbdc.board import Board


def build():
    board=Board('m3_edge_fixture',outline=Outline(((0,0),(2,0),(2,2),(0,2))),
                stackup=Stackup(2),fabrication=Fabrication(board_edge=.25),root=Path(__file__).parent)
    board.footprints_from('assets/fixture/footprints')
    board.part('J1','edge','Interop:Pad',{'1':Pin('1')},InRegion((.6,1,1,1),grid_mm=.1,preferred=(.6,1)),'mechanical/edge').pins(**{'1':board.net('EDGE')})
    return board
