"""An anchored keepout moves outside its owner's pad bounds across foreign nets."""
from pcbdc.physical import Exclusion
from .routing_obstacle_fixture import build as obstacle


def build():
    board=obstacle()
    board.name='routing_keepout_fixture'
    board.exclude(Exclusion(((6.5,-.2),(7.5,-.2),(7.5,.2),(6.5,.2)),kind='copper',reason='movable foreign-net obstruction'),anchor='R0')
    return board
