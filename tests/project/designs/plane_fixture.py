"""A declared ground plane connects PTH pads; an untapped SMD pad stays open."""
from pcbdc.board import At, Pin
from pcbdc.physical import Stackup
from .routing_fixture import build as crossing


def build():
    board=crossing()
    board.name='plane_fixture'
    board.stackup=Stackup(4)
    ground=board.net('GND')
    for ref,footprint,xy in [('J5','Interop:PadTH',(4,4)),('J6','Interop:PadTH',(26,4)),('J7','Interop:Pad',(10,6))]:
        board.part(ref,'ground',footprint,{'1':Pin('1')},At(*xy),'test').pins(**{'1':ground})
    board.plane(ground,layer='In1.Cu',name='main-ground',
        holes=(((12,7),(14,7),(14,9),(12,9)),),clearance_mm=.2,
        min_thickness_mm=.2,thermal_gap_mm=.25,thermal_spoke_width_mm=.4,
        island_policy='remove_unconnected',priority=2)
    return board
