"""An unconnected moving pad obstructs a foreign net in previously empty space."""
from pcbdc.board import InRegion, Pin
from .routing_fixture import build as crossing


def build():
    board=crossing()
    board.name='routing_obstacle_fixture'
    board.part('R0','obstacle','Interop:Pad',{'1':Pin('1')},InRegion((8,5,8,10),grid_mm=1),'test').pins(**{'1':None})
    return board
