"""Two two-pad nets declared as a pair, for the length-match contract (copper is authored by the test)."""
from pathlib import Path
from pcbdc.board import At, Pin
from pcbdc.physical import Outline,Stackup,Fabrication
from pcbdc.board import Board,Soft


def build():
    board=Board('pair_fixture',outline=Outline(((0,0),(30,0),(30,20),(0,20))),
                stackup=Stackup(2),fabrication=Fabrication(),root=Path(__file__).parent)
    board.footprints_from('assets/fixture/footprints')
    p,n=board.net('P'),board.net('N')
    for ref,net,xy in [('J1',p,(2,8)),('J2',p,(28,8)),('J3',n,(2,10)),('J4',n,(28,10))]:
        board.part(ref,'terminal','Interop:Pad',{'1':Pin('1')},At(*xy),'test').pins(**{'1':net})
    for net in (p,n):board.route_net(net,width_mm=0.2,priority=10)
    board.diff_pair(p,n,gap_mm=0.2,max_skew_mm=1.0,max_uncoupled_mm=30.0,cls=Soft,reason='length-match fixture')
    return board
