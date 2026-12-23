"""Typed intent: authored precedence, ownership through an RC, protection and decoupling defaults."""
from pcbdc.board import At, Pin
from pcbdc.physical import Stackup
from .routing_fixture import build as crossing


def build():
    board=crossing()
    board.name='intent_fixture'
    board.stackup=Stackup(4)
    vcc,gnd,sig,node,out=(board.net(n) for n in ('VCC','GND','SIG','NODE','OUT'))
    pins=lambda *n:{str(i):Pin(str(i)) for i in n}
    board.part('U1','device','Interop:Quad',pins(1,2,3,4),At(15,10),'test').pins(**{'1':vcc,'2':gnd,'3':sig,'4':out})
    for ref,xy,a,b in [('C1',(6,6),vcc,gnd),('C2',(6,14),vcc,gnd),('R1',(20,6),sig,node),('C3',(20,14),node,gnd),
                       ('J9',(24,10),out,gnd),('D1',(10,17),out,gnd)]:
        board.part(ref,'two-terminal','Interop:Bus3',pins(1,2,3),At(*xy),'test').pins(**{'1':a,'2':b,'3':None})
    board.route_net(vcc,priority=5)
    board.plane(gnd,layer='In1.Cu')
    board.connector('J9')
    board.relate('bulk','C2','U1.1',target_mm=6,reason='authored reservoir')
    return board
