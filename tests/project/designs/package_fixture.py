"""Checked prefix ownership, a nearby blocker, and an unrelated mutable pad."""
from pcbdc.board import At, InRegion, Pin
from pcbdc.physical import Exclusion
from .routing_fixture import build as crossing


def build(*,width_mm=None,front_only=False,compact_vias=False,edge_touch=False):
    board=crossing();board.name='package_fixture'
    if compact_vias:board.components['J4'].placement=At(15,12)
    if edge_touch:
        board.part('X_EDGE','edge-aligned quarter-turn','Interop:EdgePad',{'1':Pin('1')},At(.8,18,270),'test').pins(**{'1':None})
    board.components['J1'].placement=InRegion((1,10,2,10),grid_mm=.5)
    for ref,rect in [('X_NEAR',(3,12.5,3.5,12.5)),('X_FAR',(24,14,25,14))]:
        board.part(ref,'unconnected obstacle','Interop:Pad',{'1':Pin('1')},InRegion(rect,grid_mm=.5,rotations=(0,90)),'test').pins(**{'1':None})
    nearby=board.net('NEARBY')
    for ref,xy in [('J_NEAR_L',(3.5,7.5)),('J_NEAR_R',(12,6))]:
        board.part(ref,'neighbor route','Interop:Pad',{'1':Pin('1')},At(*xy),'test').pins(**{'1':nearby})
    board.exclude(Exclusion(((1.7,10.4),(2.2,10.4),(2.2,11.1),(1.7,11.1)),kind='copper',layers=('F.Cu',),reason='A bounded positive-offset package alternative must be rejected'))
    if width_mm is not None or front_only:
        policy=dict(priority=10)
        if width_mm is not None:policy['width_mm']=width_mm
        if front_only:policy['layers']=['F.Cu']
        board.routing['net_policies']['A'].update(policy)
    return board
