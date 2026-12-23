"""Four package pins escape to diagonally opposed terminals on four layers."""
from pathlib import Path
from pcbdc.board import At, Pin
from pcbdc.physical import Outline,Stackup,Fabrication
from pcbdc.board import Board


def build():
    board=Board('access_fixture',outline=Outline(((0,0),(30,0),(30,20),(0,20))),
                stackup=Stackup(4),fabrication=Fabrication(),root=Path(__file__).parent)
    board.footprints_from('assets/fixture/footprints')
    nets=[board.net('N'+str(i)) for i in range(1,5)]
    board.part('U1','quad','Interop:Quad',{str(i):Pin(str(i)) for i in range(1,5)},At(15,10),'test').pins(**{str(i):nets[i-1] for i in range(1,5)})
    for i,(net,xy) in enumerate(zip(nets,((26,16),(4,16),(26,4),(4,4))),1):
        board.part('J'+str(i),'terminal','Interop:Pad',{'1':Pin('1')},At(*xy),'test').pins(**{'1':net})
    return board
