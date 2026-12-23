"""A three-gate corridor that requires more bends than an L/Z portfolio."""
from pathlib import Path
from pcbdc.board import At, Pin
from pcbdc.physical import Outline,Stackup,Fabrication,Exclusion
from pcbdc.board import Board


def build(competing=False,fanouts=False):
    board=Board('channel_fixture',outline=Outline(((0,0),(40,0),(40,24),(0,24))),
                stackup=Stackup(2),fabrication=Fabrication(),root=Path(__file__).parent)
    board.footprints_from('assets/fixture/footprints')
    signal=board.net('WEAVE')
    for ref,xy in (('J1',(2,12)),('J2',(38,12))):
        board.part(ref,'terminal','Interop:Pad',{'1':Pin('1')},At(*xy),'test').pins(**{'1':signal})
    board.route_net(signal,layers=['F.Cu'])
    if fanouts:
        for ref,xy in (('J_BRANCH_L',(18,3)),('J_BRANCH_R',(22,21))):
            board.part(ref,'branch','Interop:Pad',{'1':Pin('1')},At(*xy),'test').pins(**{'1':signal})
    for x,low,high in ((10,0,18),(20,6,24),(30,0,18)):
        board.exclude(Exclusion(((x-1,low),(x+1,low),(x+1,high),(x-1,high)),kind='copper',layers=('F.Cu',),reason='Alternating channel gate for native resource integration contract'))
    if competing:
        for index in (1,2):
            extra=board.net(f'WEAVE-{index}')
            for suffix,x in (('L',2),('R',38)):
                board.part(f'J{index}{suffix}','terminal','Interop:Pad',{'1':Pin('1')},At(x,12+index*2),'test').pins(**{'1':extra})
            board.route_net(extra,layers=['F.Cu'])
    return board
