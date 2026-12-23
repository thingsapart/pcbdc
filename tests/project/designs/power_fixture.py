"""Declared two-mode copper-drop contract, independently checked after routing."""
from pathlib import Path
from pcbdc.board import At, Pin
from pcbdc.physical import Outline,Stackup,Fabrication
from pcbdc.board import Board,Hard


def build(limit=.25):
    board=Board('power_fixture',outline=Outline(((0,0),(30,0),(30,20),(0,20))),
                stackup=Stackup(2),fabrication=Fabrication(),root=Path(__file__).parent)
    board.footprints_from('assets/fixture/footprints')
    power=board.net('K:VPU_VBUS')
    for ref,x in (('J1',3),('J2',27)):
        board.part(ref,'terminal','Interop:Pad',{'1':Pin('1')},At(x,10),'power').pins(**{'1':power})
    board.route_net(power,layers=['F.Cu'],width_mm=.25)
    board.frozen('assets/fixture/power.json',section='routing')
    board.load_tolerance(net=power,max_drop_v=limit,reason='Fixture copper-drop requirement')
    board.requirement('usb-vbus-drop',Hard,'Source-to-load copper drop <= declared limit',check='power-audit')
    return board
