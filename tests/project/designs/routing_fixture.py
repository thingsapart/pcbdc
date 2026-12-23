"""Controlled crossing: front-side terminals require a routed layer transition."""
from pathlib import Path
from pcbdc.board import At, Pin
from pcbdc.physical import Outline,Stackup,Fabrication
from pcbdc.board import Board


def build():
    board=Board('routing_fixture',outline=Outline(((0,0),(30,0),(30,20),(0,20))),
                stackup=Stackup(2),fabrication=Fabrication(),root=Path(__file__).parent)
    board.footprints_from('assets/fixture/footprints')
    a,b=board.net('A'),board.net('B')
    for ref,net,xy in [('J1',a,(1,10)),('J2',a,(29,10)),('J3',b,(15,2)),('J4',b,(15,18))]:
        board.part(ref,'terminal','Interop:Pad',{'1':Pin('1')},At(*xy),'test').pins(**{'1':net})
    board.route_net(a,priority=10)
    return board
