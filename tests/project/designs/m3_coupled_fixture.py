"""A single-layer crossing cannot close; coupled repair must roll back safely."""
from pcbdc.physical import Stackup
from .routing_fixture import build as crossing


def build():
    board=crossing()
    board.name='m3_coupled_fixture'
    board.stackup=Stackup(2,routing_layers=('F.Cu',))
    board.functional_block('horizontal','J1','J2')
    board.functional_block('vertical','J3','J4')
    return board
