"""Crossing fixture with one movable terminal for invalidation checks."""
from pcbdc.board import InRegion
from .routing_fixture import build as crossing


def build():
    board = crossing()
    board.components['J4'].placement = InRegion((14, 18, 16, 18), grid_mm=1)
    return board
