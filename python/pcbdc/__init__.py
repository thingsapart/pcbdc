# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""pcbdc: describe a printed circuit board in Python, compile it, place and route it, check it with KiCad.

This module holds the names a board file imports and nothing else:

    from pcbdc import At, Board, Hard, Outline, Pin, Stackup

`Board` and the value types are defined in pcbdc.board, the physical ones (Outline, Stackup, Fabrication, Plane,
Exclusion) in pcbdc.physical. Part descriptions, reusable sub-circuits and circuit expectations are imported
from their own modules: pcbdc.functions, pcbdc.components, pcbdc.circuit.
"""

from pcbdc.board import (
    AlongEdge,
    At,
    Board,
    Conditional,
    DesignError,
    Envelope,
    Hard,
    InRegion,
    Ladder,
    Near,
    OnSegment,
    Pin,
    PowerRail,
    Slack,
    Soft,
    Unknown,
)
from pcbdc.physical import Exclusion, Fabrication, Outline, Plane, Stackup
from pcbdc.project import pcbdc_version as _pcbdc_version


__version__ = _pcbdc_version()

__all__ = [
    'AlongEdge',
    'At',
    'Board',
    'Conditional',
    'DesignError',
    'Envelope',
    'Exclusion',
    'Fabrication',
    'Hard',
    'InRegion',
    'Ladder',
    'Near',
    'OnSegment',
    'Outline',
    'Pin',
    'Plane',
    'PowerRail',
    'Slack',
    'Soft',
    'Stackup',
    'Unknown',
]
