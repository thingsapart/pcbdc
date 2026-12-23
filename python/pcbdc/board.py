# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""A board described in Python: the `Board` class and the small value types it is built from.

A board file defines `build()`, which returns a `Board`. Everything on the board is declared by calling a
method: nets, parts and their pin bindings, where parts may go, how nets are routed, and what must hold when
the board is done. Declaring is all a board file does; the compiler turns the board into the engine's input,
the engine places and routes it, and independent checkers decide the declared requirements.

    from pcbdc import At, Board, Outline, Pin, Stackup

    def build():
        board = Board('blinker', outline=Outline(((0, 0), (30, 0), (30, 20), (0, 20))), stackup=Stackup(2))
        board.footprints_from('footprints')  # assets/footprints/<Library>/<Name>.kicad_mod of the project
        vcc, gnd, led = board.net('VCC'), board.net('GND'), board.net('LED')
        two_pins = {'1': Pin('1'), '2': Pin('2')}
        board.part('R1', '330R', 'Passive:R_0603', two_pins, At(10, 10), 'indicator').pins(**{'1': vcc, '2': led})
        board.part('D1', 'red', 'Passive:LED_0603', two_pins, At(16, 10), 'indicator').pins(**{'1': led, '2': gnd})
        board.plane(gnd, layer='B.Cu')
        board.route_net(vcc, width_mm=0.4)
        return board

Lengths are millimetres, angles degrees, y grows downward as in KiCad. A mistake in a declaration raises
`DesignError` (a `ValueError`) at the line that made it. Most methods return the board, so calls can be chained.

Parts:
  1. Value types: DesignError, Net, PowerRail, Pin, Component; where a part goes (At, Near, InRegion,
     AlongEdge, OnSegment, Slack, Envelope); requirement classes (Hard, Soft, Conditional, Unknown); Ladder
  2. Board basics: construction, nets and parts, assets and footprints, sourcing
  3. Placement: fixed poses, relative placement, cells, exclusions, groups and ownership
  4. Copper rules: planes, net routing policy, fanout, escape rooms, links, buses
  5. Workflow intent: requirements, permissions, finishing, router settings, layout strategies, circuit intent
  6. check(), the reports and to_dict()
  7. Helpers

The checked annotations of a board (power tree, pull resistors, ratings, widths, decoupling distance, pairs)
are methods of `Board` too; they live in annotations.py.
"""

from __future__ import annotations

import hashlib
import math
import re
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Self, TypeAlias

from pcbdc.physical import (
    Exclusion,
    Fabrication,
    Outline,
    PackageGeometry,
    Plane,
    Stackup,
    directional_settings,
    neck_minimums,
    placement_order,
    rectangle,
    trunk_minimums,
    validate_loop,
)
from pcbdc.project import authored_at, authored_frame

if TYPE_CHECKING:
    from pcbdc.circuit.devices import Device
    from pcbdc.circuit.spec import Expect, Spec
    from pcbdc.components import Definition, Integration, NetNamespace
    from pcbdc.functions import Instance, Part, Port, Registry
    from pcbdc.pin_plan import McuPins

# The recurring shapes of the API. Lengths are millimetres; NetRef and Placement follow their classes below.
Point: TypeAlias = tuple[float, float]  # a point (x, y) in mm
Rect: TypeAlias = tuple[float, float, float, float]  # a rectangle (x1, y1, x2, y2) in mm
Polygon: TypeAlias = Sequence[Point]  # corner points in mm, the closing point not repeated
Pose: TypeAlias = tuple[float, float, float]  # (x_mm, y_mm, rotation_deg)
PinRef: TypeAlias = str  # a pad written 'REF.PIN', such as 'U1.3'
Layer: TypeAlias = str  # a KiCad copper layer name: 'F.Cu', 'In1.Cu', ..., 'B.Cu'
RequirementClass: TypeAlias = str  # how binding a requirement is: Hard, Soft, Conditional or Unknown
Report: TypeAlias = dict[str, Any]  # a plain JSON-like record or report

# ---- Part 1: value types ----


class DesignError(ValueError):
    """A mistake in a board declaration: an unknown part or net, an impossible value, a missing reason."""


@dataclass(frozen=True)
class PowerRail:
    """The voltage range of a supply net, in volts, against its reference net."""

    nominal_v: float
    minimum_v: float
    maximum_v: float
    reference: str = 'GND'

    def __post_init__(self) -> None:
        if not (self.minimum_v <= self.nominal_v <= self.maximum_v):
            raise DesignError('Invalid power rail range')


@dataclass(frozen=True)
class Net:
    """A net of the board, made with `Board.net`. `rail` marks a supply net and gives its voltage range."""

    name: str
    rail: PowerRail | None = None


@dataclass(frozen=True)
class Pin:
    """One logical pin of a part: the footprint pad `number` it sits on and, for power pins, what it can take.

    role: 'passive', 'power_in', 'power_out' or another role the electrical rule report understands.
    Power pins state their voltage range and current (drawn or supplied) so `Board.check` can compare them
    with the rail they are bound to."""

    number: str
    role: str = 'passive'
    minimum_v: float | None = None
    maximum_v: float | None = None
    current_ma: float | None = None


NetRef: TypeAlias = Net | str  # a Net of the board or its name


@dataclass
class Component:
    """A part on the board, made with `Board.part` or `Board.add`. Bind its pins with `.pins(NAME=net)`."""

    ref: str
    value: str
    footprint: str
    pin_map: dict[str, Pin]
    placement: Placement
    module: str
    connections: dict[str, Net | None] = field(default_factory=dict)
    side: str = 'F'
    population: str | None = None
    procurement: dict[str, Any] = field(default_factory=dict)
    exclude_from_bom: bool = False
    exclude_from_position_files: bool = False
    source: dict[str, Any] = field(default_factory=dict)

    def pins(self, **bindings: Net | None) -> Self:
        """Bind logical pins to nets: `.pins(VCC=rail, EN=None)`. None states that a pin stays unconnected;
        every pin must be bound one way or the other before the board is checked or compiled."""
        unknown = set(bindings) - set(self.pin_map)
        if unknown:
            raise DesignError(f'{self.ref}: unknown pins {sorted(unknown)}')
        duplicate = set(bindings) & set(self.connections)
        if duplicate:
            raise DesignError(f'{self.ref}: pins already bound {sorted(duplicate)}')
        if any(net is not None and not isinstance(net, Net) for net in bindings.values()):
            raise DesignError(f'{self.ref}: bind a Net or explicit None for no-connect')
        self.connections.update(bindings)
        return self


# Where a part goes. One of these is the `at` argument of Board.part and Board.add: At fixes the part, the
# others give the placer a domain to choose from.


@dataclass(frozen=True)
class At:
    """A fixed position (footprint origin) and rotation."""

    x: float
    y: float
    rotation: float = 0


@dataclass(frozen=True)
class Near:
    """One of several offsets (dx, dy) from the position of the part `anchor`."""

    anchor: str
    offsets: tuple[tuple[float, float], ...]
    rotation: float = 0


@dataclass(frozen=True)
class InRegion:
    """Anywhere on a grid inside the rectangle (x1, y1, x2, y2), at one of the rotations; the placer prefers
    the point `preferred` when one is given."""

    rect: tuple[float, float, float, float]
    grid_mm: float = 2
    rotations: tuple[float, ...] = (0,)
    preferred: tuple[float, float] | None = None


@dataclass(frozen=True)
class AlongEdge:
    """On a line parallel to a board edge ('north', 'south', 'east', 'west' of the outline's bounding box),
    `inset_mm` inside it, between `start_mm` and `end_mm` along the edge."""

    edge: str
    inset_mm: float
    start_mm: float
    end_mm: float
    pitch_mm: float = 2
    rotation: float = 0


@dataclass(frozen=True)
class OnSegment:
    """Anywhere on the segment from `start` to `end` (connectors along an edge, a module on its rails)."""

    start: tuple[float, float]
    end: tuple[float, float]
    grid_mm: float = 0.5
    rotations: tuple[float, ...] = (0,)

    def __post_init__(self) -> None:
        if self.grid_mm <= 0 or not self.rotations or math.dist(self.start, self.end) < 0:
            raise DesignError('OnSegment needs a positive grid and at least one rotation')


Placement: TypeAlias = At | Near | InRegion | AlongEdge | OnSegment  # where a part goes (`at` of Board.part)


def Slack(
    x: float,
    y: float,
    dx: float = 0.0,
    dy: float | None = None,
    *,
    radius: float | None = None,
    rotations: Sequence[float] = (0,),
    grid_mm: float = 0.5,
) -> At | InRegion:
    """A nominal position with room to move: +-dx / +-dy in mm, or a radius.

    The placer prefers the nominal point and may use the whole region. A radius is honoured as its inscribed
    square, because a placement region is a rectangle. Without any room this is simply an `At`."""
    if radius is not None:
        dx = dy = radius / 2**0.5
    dy = dx if dy is None else dy
    if dx < 0 or dy < 0:
        raise DesignError('Slack needs non-negative slack')
    if dx == 0 and dy == 0 and len(rotations) == 1:
        return At(x, y, rotations[0])
    return InRegion((x - dx, y - dy, x + dx, y + dy), grid_mm=grid_mm, rotations=tuple(rotations), preferred=(x, y))


def Envelope(
    points: Polygon, *, rotations: Iterable[float] = (0,), grid_mm: float = 0.5, preferred: Point | None = None
) -> InRegion:
    """A placement region given as a polygon for the part's centre.

    A placement region is a rectangle, so this returns the largest axis-aligned rectangle found inside the
    polygon on `grid_mm` (exact for rectangles): every allowed centre is inside the polygon."""
    pts = [tuple(map(float, q)) for q in points]
    if len(pts) < 3:
        raise DesignError('Envelope needs at least three points')
    xs = [q[0] for q in pts]
    ys = [q[1] for q in pts]
    nx = max(1, int((max(xs) - min(xs)) / grid_mm))
    ny = max(1, int((max(ys) - min(ys)) / grid_mm))
    cells = [
        [_in_polygon(pts, min(xs) + (i + 0.5) * grid_mm, min(ys) + (j + 0.5) * grid_mm) for i in range(nx)]
        for j in range(ny)
    ]
    area, i1, j1, i2, j2 = _largest_rectangle(cells)
    if not area:
        raise DesignError('Envelope encloses no grid cell')
    rect = (min(xs) + i1 * grid_mm, min(ys) + j1 * grid_mm, min(xs) + i2 * grid_mm, min(ys) + j2 * grid_mm)
    return InRegion(rect, grid_mm=grid_mm, rotations=tuple(rotations), preferred=preferred)


# How binding a requirement is (the `cls` argument of Board.requirement and of every checked annotation):
# a Hard requirement that does not pass blocks release, a Soft one is reported, a Conditional one depends on
# something stated in its text, an Unknown one still has to be found out.
Hard, Soft, Conditional, Unknown = 'hard', 'soft', 'conditional', 'unknown'
CLASSES = (Hard, Soft, Conditional, Unknown)

# A condition of a part card (Board.part_spec): FIELD OP VALUE, the form `pcbdc parts pick` reads (pcbdc.pick).
_SPEC_CONDITION = re.compile(r'^\s*[^<>=~!\s][^<>=~!]*?\s*(>=|<=|=|~|>|<)\s*\S.*$')


@dataclass(frozen=True)
class Ladder:
    """How the vias of a bus leave a part (the `ladder` argument of Board.bus): staggered `step_mm` apart
    starting `base_mm` from the pins and `lateral_mm` aside, the pin nearest the destination shallowest."""

    step_mm: float = 1.2
    lateral_mm: float = 1.27
    base_mm: float = 2.7


# ---- Part 2: Board basics ----

# The annotation methods need the value types above, so this import cannot be at the top of the file.
from pcbdc.annotations import Annotations  # noqa: E402


class Board(Annotations):
    """One printed circuit board: its nets, parts, placement freedom, copper rules and requirements.

    State a board file may also read or set directly:
      nets, components        {name: Net}, {reference: Component}
      assemblies              names of the assembly variants (the `population` of a part names one)
      physical['overlaps']    [{refs: [a, b], reason}] pairs of parts that are meant to overlap
      routing, placement      router and placement-search settings kept with the board
      intent                  everything declared for the workflow and the checkers, as plain data
      documentation           free-form notes carried into `to_dict()`
    """

    def __init__(
        self,
        name: str,
        width_mm: float | None = None,
        height_mm: float | None = None,
        layers: int | None = None,
        *,
        outline: Outline | None = None,
        stackup: Stackup | None = None,
        fabrication: Fabrication | None = None,
        root: str | Path | None = None,
    ) -> None:
        """A board called `name` (letters, digits, '_', '.', '-': it becomes a file name).

        Give `outline=Outline(...)`, or width_mm and height_mm for a plain rectangle, and `stackup=Stackup(...)`,
        or layers=N for N copper layers that all carry tracks. `fabrication` defaults to `Fabrication()`.
        Footprints, 3D models and other assets are looked up in the project that is being compiled; `root`
        names a folder to look in instead, for a board built outside a project."""
        if layers is None and stackup is None:
            raise DesignError('Specify layers=... or stackup=Stackup(...) explicitly')
        if stackup is not None and layers is not None and layers != stackup.copper_layers:
            raise DesignError('layers and stackup.copper_layers disagree')
        self.name = name
        self.stackup = stackup or Stackup(layers)
        self.stackup.to_dict()
        self.fabrication = fabrication or Fabrication()
        self.outline = outline
        if outline is not None:
            outer = outline.to_dict()['outer']
            width_mm = max(p[0] for p in outer) - min(p[0] for p in outer)
            height_mm = max(p[1] for p in outer) - min(p[1] for p in outer)
        self.width_mm, self.height_mm, self.layers = width_mm, height_mm, self.stackup.copper_layers
        from pcbdc.project import current_project

        self._project = current_project() if root is None else None
        self._root = self._project.root if self._project is not None else Path(root or '.')
        self._project_assets = self._project is not None
        self.nets: dict[str, Net] = {}
        self.components: dict[str, Component] = {}
        self.assemblies: list[str] = []
        self.footprint_assets: dict[str, dict[str, str]] = {}
        self.footprint_paths: dict[str, Path] = {}
        self.documentation: dict[str, Any] = {}
        self.functional_groups: dict[str, list[str]] = {}
        self.placement_intent: dict[str, list[Any]] = dict(
            relationships=[], ownership=[], groups=[], connectors=[], rails=[]
        )
        self.intent: dict[str, Any] = dict(
            derive=[],
            load_tolerances=[],
            buses=[],
            requirements=[],
            permissions={},
            finishing={},
            placement_study={},
            router={},
            power_profile=None,
            placement_guidance={},
            organization=None,
            adjacency=None,
        )
        # The compiler writes this dictionary into its output whole. 'keepouts', 'drawings', 'recipes' and
        # 'vias' have no method that fills them and must stay empty: the compiler refuses a board that uses them.
        self.physical: dict[str, Any] = {
            'overlaps': [],
            'overhangs': [],
            'planes': [],
            'keepouts': [],
            'drawings': [],
            'recipes': [],
            'vias': [],
            'graphics': {},
            'packages': {},
            'exclusions': [],
        }
        self.routing: dict[str, Any] = {'power_nets': [], 'grid_mm': 0.1, 'repair_grid_mm': 0.05}
        self.placement: dict[str, float] = dict(
            max_nodes=20000,
            max_solutions=8,
            timeout_s=15,
            routing_attempts=3,
            wire_weight=0.05,
            preference_weight=1,
            cluster_weight=0.02,
        )

    # -- nets and parts --

    def net(self, name: str, rail: PowerRail | None = None) -> Net:
        """Declare a net and return it; `rail=PowerRail(...)` marks a supply and gives its voltage range."""
        if name in self.nets:
            raise DesignError(f'Duplicate net {name}')
        net = Net(name, rail)
        self.nets[name] = net
        return net

    def part(
        self,
        ref: str,
        value: str,
        footprint: str,
        pins: dict[str, Pin],
        at: Placement,
        module: str,
        side: str = 'F',
        population: str | None = None,
    ) -> Component:
        """Declare a part and return its `Component`; bind its pins with `.pins(NAME=net)`.

        footprint: a registered 'Library:Name' (see footprints_from). pins: {logical name: Pin}. at: At(...) or
        a placement domain (InRegion, Near, AlongEdge, OnSegment). module: a label that groups parts of one
        circuit. side: 'F' or 'B'. population: the assembly variant that fits the part (None: every variant)."""
        if ref in self.components:
            raise DesignError(f'Duplicate component {ref}')
        numbers = [pin.number for pin in pins.values()]
        if len(set(numbers)) != len(numbers):
            raise DesignError(f'{ref}: duplicate logical pad number')
        component = Component(ref, value, footprint, pins, at, module)
        if side not in {'F', 'B'}:
            raise DesignError('Invalid board side')
        frame = authored_frame()
        component.source = dict(path=frame.f_code.co_filename, line=frame.f_lineno)
        component.side, component.population = side, population
        self.components[ref] = component
        return component

    def add(
        self,
        part: Part,
        ref: str,
        at: Placement,
        module: str,
        *,
        value: str | None = None,
        footprint: str | None = None,
        side: str = 'F',
        population: str | None = None,
        cls: RequirementClass = Hard,
    ) -> Instance:
        """Declare a part from a part description (`pcbdc.functions.Part`), which knows its pins and what they do.

        Returns the placed instance: bind nets with `.pins(PAD=net)` or `port.on(signal=net)`. A part whose
        pins carry functions gets one requirement 'part:REF', decided at compile time: every function is
        wired completely, to pins that can do it."""
        component = self.part(
            ref, value or part.value, footprint or part.footprint, part.pin_map(), at, module, side, population
        )
        instance = self.functions.add(part, ref, component)
        if part.device is not None and part.device.needs:
            from pcbdc.circuit.support import declare

            declare(self.circuit, ref, part.device)
        if part.functions or part.mux_pads:
            self._function_baseline()
            self.requirement(
                'part:' + ref,
                cls,
                f'{ref} ({part.value}): every function wired completely and correctly',
                check='netlist',
            )
        return instance

    @property
    def functions(self) -> Registry:
        """The parts declared with add(): board.functions['U1'] is the placed instance with its ports."""
        if not hasattr(self, '_functions'):
            from pcbdc.functions import Registry

            self._functions = Registry(self)
        return self._functions

    def connect(self, name: str, *ports: Port, reason: str = '', cls: RequirementClass = Hard) -> Self:
        """Declare that ports belong together (an SPI controller and its peripheral): pads still unbound get
        the net their mate is on.

        One requirement 'function:NAME', decided at compile time: the ports meet signal for signal, directly or
        through parts named in series()."""
        from pcbdc.functions import _mate

        self.functions.link(name, ports, reason)
        interface, first = ports[0].function.interface, ports[0]
        for other in ports[1:]:
            for signal, bits in first.function.bits.items():
                partner = _mate(interface, first, other, signal)
                for mine, theirs in zip(bits, other.function.bits.get(partner, [])):
                    a = first.instance.component.connections.get(mine[0])
                    b = other.instance.component.connections.get(theirs[0])
                    for port, pads, net in ((first, mine, b), (other, theirs, a)):
                        if net is not None and all(p not in port.instance.component.connections for p in pads):
                            port.instance.pins(**{p: net for p in pads})
        self._function_baseline()
        return self.requirement(
            'function:' + name,
            cls,
            f'{name}: ' + ', '.join(p.label for p in ports) + ' meet signal for signal',
            check='netlist',
        )

    def series(self, *refs: str) -> Self:
        """Declare two-terminal parts a signal passes through (series resistor, link, ferrite); connect()
        treats the nets on both sides as one."""
        for ref in refs:
            if ref not in self.components or len(self.components[ref].pin_map) != 2:
                raise DesignError('series() needs a known two-terminal part: ' + str(ref))
            self.functions.series.add(ref)
        return self

    def integrate(
        self,
        definition: Definition,
        name: str,
        nets: NetNamespace | None = None,
        *,
        connect: Mapping[str, NetRef | None] | None = None,
        place: Mapping[str, Placement] | None = None,
        where: Placement | None = None,
        module: str | None = None,
        refs: Mapping[str, str] | None = None,
        net_names: Mapping[str, str] | None = None,
        group: str | None = None,
        layout: bool = False,
    ) -> Integration:
        """Put a reusable sub-circuit (a definition from `pcbdc.components`) on this board and return its
        integration.

        name: instance name; it goes into the references (local U_SW in HOST is U_HOST_SW) and prefixes the
        inner nets (HOST_ILIM). nets: mapping that returns the board net for a name (default: board nets by
        plain name, created on first use). connect: {terminal: net or net name}; every terminal that is not
        optional must be connected. place: {local part: placement}, where: placement of every other part.
        module: module label of the parts. refs / net_names: explicit names for local parts / inner nets.
        group: a reason turns the parts into a functional group. layout=True applies the reference layout the
        definition (and its inner components) ships: its cells, whose parts then follow their owner, and
        the pin escape room of its parts. One requirement 'component:NAME', decided at compile time."""
        from pcbdc.components import integrate

        return integrate(
            self,
            definition,
            name,
            nets,
            connect=connect,
            place=place,
            where=where,
            module=module,
            refs=refs,
            net_names=net_names,
            group=group,
            layout=layout,
        )

    def mcu_pins(self, target: Instance | Integration, *, table: str) -> McuPins:
        """Start declaring what a microcontroller's signals need and let pcbdc choose the pins (pin_plan.py).

        target: the microcontroller's instance from add() or its integration. table: name of its pin-function
        table among the project's board definitions (mcu/<table>). Returns the declaration object; finish
        with its assign()."""
        from pcbdc.pin_plan import McuPins

        pins = McuPins(self, target, table)
        self.__dict__.setdefault('_mcu_pins', []).append(pins)
        return pins

    def replay_pin_map(self, path: str | Path) -> Self:
        """Use exactly the pin assignment recorded in an earlier pin-map.json instead of choosing again.

        Call before assign(), which fails if the recorded map no longer fits the declarations."""
        from pcbdc.pin_plan import load

        path = Path(path)
        self._pin_map_replay = load(path if path.is_absolute() else self.asset(str(path)))
        self.intent['pin_map_replay'] = dict(path=str(path), sha256=self._pin_map_replay['sha256'])
        return self

    # -- assets and footprints --

    def asset(self, relative: str) -> Path:
        """The path of an asset file: in the project's asset folders, or under `root` for a board built
        with one."""
        if self._project_assets:
            return self._project.asset(relative)
        path = Path(self._root) / relative
        if not path.is_file():
            raise DesignError('Missing asset ' + str(path))
        return path

    def footprints_from(self, folder: str) -> Self:
        """Register every KiCad footprint under an asset folder as 'Library:Name':
        folder/<Library>/<Name>.kicad_mod, or folder/<Library>.pretty/<Name>.kicad_mod."""
        roots = self._project.asset_folders(folder) if self._project_assets else [Path(self._root, folder)]
        registered = set()
        for root in roots:
            paths = root.glob('*.kicad_mod') if root.name.endswith('.pretty') else root.glob('*/*.kicad_mod')
            for path in sorted(paths):
                identity = path.parent.name.removesuffix('.pretty') + ':' + path.stem
                if identity in registered:
                    continue  # the project's own assets come before the shared asset folders
                registered.add(identity)
                self.footprint_asset(identity, path)
        return self

    def footprint_asset(self, identifier: str, source: str | Path) -> str:
        """Register one KiCad footprint file (.kicad_mod) as 'Library:Name' and return that identifier."""
        if not re.fullmatch(r'[A-Za-z0-9_.+-]+:[A-Za-z0-9_.+-]+', identifier):
            raise DesignError('Expected a safe Library:Footprint identifier')
        if identifier in self.footprint_assets:
            raise DesignError('Duplicate footprint asset ' + identifier)
        text = Path(source).read_text()
        if not re.match(r'\s*\(footprint\s', text):
            raise DesignError('Expected a KiCad .kicad_mod footprint')
        self.footprint_paths[identifier] = Path(source).resolve()
        self.footprint_assets[identifier] = dict(text=text, sha256=hashlib.sha256(text.encode()).hexdigest())
        return identifier

    def step_model(
        self,
        ref: str,
        file: str,
        *,
        offset: Iterable[float] = (0, 0, 0),
        rotation: Iterable[float] = (0, 0, 0),
        policy: str = 'replace',
    ) -> Self:
        """Attach a STEP file from the asset folder 'models' (assets/models under `root`) to one part, for
        the 3D view only.

        policy: 'replace' the footprint's own model, 'append' to it, or 'hide' it."""
        if ref not in self.components or policy not in ('append', 'replace', 'hide'):
            raise DesignError('step_model needs a known part and append/replace/hide')
        self.asset(('models/' if self._project_assets else 'assets/models/') + file)
        self.intent.setdefault('step_models', []).append(
            dict(ref=ref, file=file, offset=list(offset), rotation=list(rotation), policy=policy)
        )
        return self

    def step_models_for(self, footprint: str, file: str, **transform: Any) -> Self:
        """Attach the same STEP file to every part that uses a footprint (see step_model)."""
        refs = [r for r, c in self.components.items() if c.footprint == footprint]
        for ref in refs:
            self.step_model(ref, file, **transform)
        return self

    def frozen(self, relative: str, *, section: str, pin_map: Mapping[str, PinRef] | None = None) -> Self:
        """Load recorded data from an asset file into the board's input: JSON {provenance, <section>: {...}}
        with section 'placement' (guidance for the placer) or 'routing' (for example a power tree).

        pin_map: {name in the file: 'REF.PIN' on this board} for data recorded against other pin names. The
        compiler stores the file's hash and content with the design."""
        if section not in ('placement', 'routing'):
            raise DesignError('frozen() supports placement or routing sections')
        self.asset(relative)
        declaration = dict(path=relative, section=section)
        if pin_map:
            for old, new in pin_map.items():
                ref, sep, pin = new.rpartition('.')
                if (
                    not old
                    or not sep
                    or ref not in self.components
                    or pin not in {p.number for p in self.components[ref].pin_map.values()}
                ):
                    raise DesignError('Frozen pin remap needs explicit known destination pins')
            declaration['pin_map'] = dict(pin_map)
        self.intent.setdefault('frozen', []).append(declaration)
        return self

    # -- sourcing and assembly --

    def sourcing(
        self,
        ref: str,
        *,
        manufacturer: str = '',
        mpn: str = '',
        datasheet: str = '',
        alternates: Iterable[str] = (),
        reviewed: bool = False,
        kind: str = 'component',
        note: str = '',
        **metadata: Any,
    ) -> Self:
        """Declare what to buy for a part: manufacturer, exact part number, datasheet, alternates.

        kind: 'component', 'jlc_assembly' (placed by the assembly house from its own stock), 'board_feature'
        (nothing to buy: a pad, a hole) or 'hand_assembly'. reviewed=True states that a person checked the
        choice against the datasheet and needs all of manufacturer, mpn, datasheet and note. Further keyword
        arguments are stored with the part."""
        assembly_house = kind == 'jlc_assembly'
        kind = 'component' if assembly_house else kind
        if ref not in self.components or kind not in ('component', 'board_feature', 'hand_assembly'):
            raise DesignError('Sourcing requires a known component and supported kind')
        if type(reviewed) is not bool or (
            reviewed and kind == 'component' and not all((manufacturer, mpn, datasheet, note))
        ):
            raise DesignError('Reviewed sourcing needs manufacturer, exact MPN, datasheet and review note')
        self.components[ref].procurement = dict(
            manufacturer=manufacturer,
            mpn=mpn,
            datasheet=datasheet,
            alternates=list(alternates),
            reviewed=reviewed,
            kind=kind,
            note=note,
            **metadata,
        )
        if assembly_house:
            self.components[ref].procurement['kind'] = 'jlc_assembly'
        return self

    def supplier(self, ref: str, *, lcsc: str, jlc_class: str, **extra: Any) -> Self:
        """Declare the assembly house's own part number (LCSC code) for a part and its class there:
        'Basic', 'Preferred' or 'Extended'. Call after sourcing(), which replaces what is stored."""
        if ref not in self.components or jlc_class not in ('Basic', 'Preferred', 'Extended') or not lcsc:
            raise DesignError('supplier() needs a known part, an LCSC code and a JLC class')
        self.components[ref].procurement.update(lcsc=lcsc, jlc_class=jlc_class, **extra)
        return self

    def part_spec(
        self,
        refs: str | Iterable[str],
        *conditions: str,
        function: str | None = None,
        subcategory: str | None = None,
        package: str | None = None,
        reason: str,
    ) -> Self:
        """Declare what a part must be, independently of the part chosen: the card it is bought against.

        function: a `pcbdc parts pick` function name (its catalogue subcategories), or subcategory: text the
        supplier's subcategory must contain. conditions: FIELD OP VALUE as in `pcbdc parts pick` ('v>=6V',
        'type~SPDT'), the ratings the design relies on. package: the catalogue package ('0603', 'SOT-23').
        `pcbdc parts verify BOARD` judges the selected part of every ref against its card in the parts index and
        writes a receipt; `pcbdc check` reports it. Nothing here changes compiled output or a verdict."""
        names = [refs] if isinstance(refs, str) else list(refs)
        if not names or any(ref not in self.components for ref in names):
            raise DesignError('part_spec needs known component references')
        if function is None and subcategory is None:
            raise DesignError('part_spec needs function= or subcategory=: what kind of part it must be')
        if any(not isinstance(c, str) or not _SPEC_CONDITION.match(c) for c in conditions):
            raise DesignError("part_spec conditions are 'FIELD OP VALUE' with OP one of = >= <= > < ~ (e.g. 'v>=6V')")
        if not reason:
            raise DesignError('part_spec needs a reason: where the card comes from (a budget line, the spec)')
        specs = self.intent.setdefault('part_specs', [])
        if any(ref in item['refs'] for item in specs for ref in names):
            raise DesignError('part_spec: a part has one card; give it once with every condition')
        specs.append(
            dict(
                refs=names,
                conditions=list(conditions),
                reason=reason,
                **({} if function is None else dict(function=function)),
                **({} if subcategory is None else dict(subcategory=subcategory)),
                **({} if package is None else dict(package=package)),
            )
        )
        return self

    def assembly_flags(
        self, ref: str, *, exclude_from_bom: bool = False, exclude_from_position_files: bool = False
    ) -> Self:
        """Declare that a part stays out of the bill of materials or the pick-and-place file (a part
        soldered by hand, a pad that is only copper). The part stays on the board and in the netlist."""
        if ref not in self.components or any(
            type(v) is not bool for v in (exclude_from_bom, exclude_from_position_files)
        ):
            raise DesignError('Assembly flags require a known reference and booleans')
        self.components[ref].exclude_from_bom = exclude_from_bom
        self.components[ref].exclude_from_position_files = exclude_from_position_files
        return self

    def net_tie(
        self,
        ref: str,
        a: NetRef,
        b: NetRef,
        footprint: str,
        at: Placement,
        module: str,
        *,
        reason: str,
        side: str = 'F',
    ) -> Component:
        """Declare a net tie: two nets that stay separate for routing and checking but meet in copper at one place,
        inside the tie's footprint (a sense line taken from a capacitor pad, a ground joined at one point).

        footprint: a KiCad net-tie footprint, with `net_tie_pad_groups` naming its pads 1 and 2 and the copper that
        joins them drawn in the footprint; pad 1 takes `a`, pad 2 `b`. The router treats the two pads as ordinary
        pads of their nets and does not see the joining copper, so draw it only between the pads, in a gap narrower
        than a track plus twice the clearance (nothing else can pass there). The tie stays out of the BOM and the
        position files, and the circuit sees a 0 ohm link between the nets. Place it like any part, usually in a
        cell slot at the pad it ties to."""
        if not reason:
            raise DesignError('net_tie needs a reason')
        if any(isinstance(n, str) and n not in self.nets for n in (a, b)):
            raise DesignError(f'{ref}: a net tie joins declared nets')
        nets = [self.nets[n] if isinstance(n, str) else n for n in (a, b)]
        if nets[0] is nets[1]:
            raise DesignError(f'{ref}: a net tie joins two different nets')
        component = self.part(ref, 'NetTie', footprint, {'1': Pin('1'), '2': Pin('2')}, at, module, side=side)
        component.pins(**{'1': nets[0], '2': nets[1]})
        self.assembly_flags(ref, exclude_from_bom=True, exclude_from_position_files=True)
        from pcbdc.circuit.kinds import link

        self.device(ref, link(ohms=0.0))
        self.intent.setdefault('net_ties', []).append(dict(ref=ref, nets=[n.name for n in nets], reason=reason))
        return component

    # ---- Part 3: placement ----

    # -- fixed poses --

    def pin_poses(self, poses: Mapping[str, Sequence[float]]) -> Self:
        """Fix parts at given poses {ref: (x_mm, y_mm, rotation_deg)}, replacing their placement domain.

        The workflow uses it to build the board a second time with the pose the placer chose for a free
        module; attached cutouts of those parts then become real cutouts of the outline."""
        for ref, pose in poses.items():
            if ref not in self.components:
                raise DesignError('pin_poses: unknown part ' + ref)
            x, y, rotation = pose
            self.components[ref].placement = At(float(x), float(y), float(rotation))
        return self

    # -- relative placement --

    def relate(
        self,
        kind: str,
        a: str | tuple[str, Iterable[str]],
        b: str | tuple[str, Iterable[str]] | None = None,
        *,
        target_mm: float | None = None,
        weight: float | None = None,
        reason: str = '',
    ) -> Self:
        """Declare that two parts or pins belong close together, and in what role.

        kind: 'decouples', 'bulk', 'power_path', 'current_loop', 'protects', 'support', 'terminates', 'timing',
        'signal_path' or 'bank'. a, b: 'REF', 'REF.PIN' or ('REF', [pins]). target_mm and weight replace the
        defaults of the kind. The placer pulls the two together; nothing is checked (pin_proximity declares a
        checked distance)."""
        from pcbdc.intent import KINDS

        if kind not in KINDS:
            raise DesignError('Unknown relationship kind: ' + kind)
        self.placement_intent['relationships'].append(
            dict(
                kind=kind,
                a=self._endpoint(a),
                b=self._endpoint(b) if b is not None else None,
                target_mm=target_mm,
                weight=weight,
                reason=reason,
                source=authored_at(),
            )
        )
        return self

    def relative_placement(
        self,
        id: str,
        a: str,
        b: str,
        *,
        dx_mm: float | tuple[float, float] | None = None,
        dy_mm: float | tuple[float, float] | None = None,
        max_distance_mm: float | None = None,
        slack_mm: float = 0.0,
        reason: str,
    ) -> Self:
        """Declare where part b sits relative to part a (footprint origins, board axes).

        dx_mm / dy_mm are (low, high) ranges for b - a; a single number means exactly that offset.
        max_distance_mm bounds the distance. slack_mm widens every limit. Declare it after both parts have
        their placement: b's own placement domain is clipped to a's domain grown by the window, and the placer
        places a first and holds b's offsets from a's actual pose. One hard requirement `id`, measured on the
        saved board."""
        for ref in (a, b):
            if ref not in self.components:
                raise DesignError('relative_placement: unknown component ' + ref)
        dx, dy = _offset_range(dx_mm, slack_mm), _offset_range(dy_mm, slack_mm)
        reach = None if max_distance_mm is None else max_distance_mm + slack_mm
        if dx is None and dy is None and reach is None:
            raise DesignError('relative_placement needs dx_mm, dy_mm or max_distance_mm')
        home = _extent(self.components[a].placement)
        if home is not None:
            self._clip_placement(id, b, _relative_window(home, dx, dy, reach))
        nm = lambda v: None if v is None else [round(v[0] * 1e6), round(v[1] * 1e6)]
        self.intent.setdefault('relative_placement', []).append(
            dict(
                id=id,
                a=a,
                b=b,
                dx_nm=nm(dx),
                dy_nm=nm(dy),
                max_distance_nm=None if reach is None else round(reach * 1e6),
                reason=reason,
            )
        )
        self.requirement(id, Hard, reason, check='relative-placement')
        return self

    def _clip_placement(self, id, ref, window):
        """Clip the placement domain of `ref` to the rectangle `window`; a fixed part must lie inside it."""
        there = self.components[ref].placement
        own = _extent(there)
        if own is None:
            return
        clip = max(own[0], window[0]), max(own[1], window[1]), min(own[2], window[2]), min(own[3], window[3])
        if clip[0] > clip[2] + 1e-9 or clip[1] > clip[3] + 1e-9:
            raise DesignError(f'relative_placement {id}: {ref} has no position satisfying it inside its own domain')
        if isinstance(there, InRegion):
            self.components[ref].placement = replace(there, rect=clip)
        elif isinstance(there, OnSegment):
            self.components[ref].placement = replace(there, start=(clip[0], clip[1]), end=(clip[2], clip[3]))
        elif isinstance(there, At) and (
            clip[0] > there.x or clip[2] < there.x or clip[1] > there.y or clip[3] < there.y
        ):
            raise DesignError(f'relative_placement {id}: fixed {ref} violates it')

    # -- cells --

    def cell(
        self,
        owner: str,
        slots: Mapping[str, Pose],
        *,
        reason: str,
        tracks: Iterable[tuple[NetRef, float, Sequence[Point]] | tuple[NetRef, float, Sequence[Point], Layer]] = (),
        vias: Iterable[tuple[NetRef, float, float, float, float]] = (),
        keepouts: Iterable[Rect] = (),
        copper_keepouts: Iterable[tuple[Polygon, Sequence[Layer]] | tuple[Polygon, Sequence[Layer], str]] = (),
        area: Rect | str | None = None,
        exits: Sequence[PinRef] = (),
        follow: bool = False,
    ) -> Self:
        """Declare a placement cell: parts at exact positions around an owner part, as
        {ref: (dx_mm, dy_mm, rotation_deg)} in the owner's own frame at rotation 0.

        Use it where the layout of a group is known, such as a converter with its inductor and capacitors
        laid out as the datasheet shows. The cell is one rigid body for the placer: a free owner is given a
        pose only where every slot of its cell is legal (board edge, cutouts, exclusions, other parts), the
        members are attached at once, and the cell then moves and turns with the owner. Inside a cell no
        spacing margin applies: the geometry is the author's. Only when no pose in the owner's domain takes the
        whole cell is the owner placed alone; the refused slots are named in the placement report with what
        blocked them, and those parts are placed like any other part. The cell of a fixed owner is attached
        before any free part is placed.

        follow: True gives every member that has a placement region the whole board at any right angle as its
          domain, so the member goes where the owner goes. Without it a slot outside the member's own region
          is refused.
        tracks: copper that belongs to the cell, as (net, width_mm, [(x_mm, y_mm), ...]) polylines in the
          owner frame, optionally with a layer as fourth item (default 'F.Cu').
        vias: (net, x_mm, y_mm, drill_mm, diameter_mm). Tracks and vias are laid right after placement, before
          any routing, so the router works around them; a piece that is not clear on a given placement is
          skipped and reported.
        keepouts: (x1, y1, x2, y2) rectangles in the owner frame that no other part may occupy (the lanes
          the cell's copper needs); only the cell's members may sit in them.
        copper_keepouts: (polygon, layers) in the owner frame, or (polygon, layers, member) in that member's own
          frame (footprint origin, rotation 0), where no copper may go on those layers: no tracks, vias or plane
          fill, for any net (an inductor's switching node with no inner-layer copper beneath it). Each is an
          exclusion anchored to its part (Board.exclude), so it moves with the cell; the cell's own copper must
          stay out of it as well.
        area: (x1, y1, x2, y2) of the whole cell in the owner frame, kept free of every part that is not the
          owner's own. 'auto' lets the compiler derive it from the footprints: the courtyards of the owner
          and the members at their slots, plus a lane for each track and via of the cell that leaves that
          box. The default is the slots' origins plus 2.4 mm.
        exits: ('REF.PIN', ...) pads where the cell's nets continue; the rest of such a net is attached there
          and nowhere else on the cell's copper.

        The compiler reports slots that overlap, cell copper outside what the cell reserves, and a fixed cell
        that meets another fixed part (under 'layout' in its report)."""
        if owner not in self.components:
            raise DesignError('cell: unknown owner ' + owner)
        rows = self._cell_slots(owner, slots, follow)
        auto = self._cell_reservations(owner, slots, area, keepouts)
        copper, holes = self._cell_copper(tracks, vias)
        for item in copper_keepouts:
            shape, layers_, anchor = (*item, owner) if len(item) == 2 else item
            if anchor != owner and anchor not in slots:
                raise DesignError(f'cell: copper keep-out anchored to {anchor}, which is not in the {owner} cell')
            if not layers_:
                raise DesignError('cell: a copper keep-out needs its layers')
            self.exclude(
                Exclusion(
                    tuple(shape),
                    kind='copper',
                    side='both',
                    layers=tuple(layers_),
                    reason=f'cell: copper keep-out of the {owner} cell ({reason})',
                ),
                anchor=anchor,
            )
        for pin in exits:
            ref, _, name = pin.partition('.')
            if ref not in self.components or name not in self.components[ref].pin_map:
                raise DesignError('cell: unknown exit ' + pin)
        self.intent.setdefault('cells', []).append(
            dict(
                owner=owner,
                slots=rows,
                reason=reason,
                tracks=copper,
                vias=holes,
                **(dict(exits=list(exits)) if exits else {}),
                **(dict(area='auto') if auto else {}),
            )
        )
        return self

    def _cell_slots(self, owner, slots, follow):
        """Check the slots of a cell and make the owner own its members: {ref: [dx_nm, dy_nm, rotation]}."""
        rows = {}
        for ref, (dx, dy, rot) in slots.items():
            if ref not in self.components or ref == owner:
                raise DesignError('cell: unknown part ' + ref)
            if not all(math.isfinite(v) for v in (dx, dy, rot)) or rot % 90:
                raise DesignError('cell: slot needs finite offsets and a rotation in steps of 90 degrees')
            rows[ref] = [round(dx * 1e6), round(dy * 1e6), int(rot) % 360]
            if follow and isinstance(self.components[ref].placement, InRegion):
                xs, ys = zip(
                    *(self.outline.outer if self.outline is not None else ((0, 0), (self.width_mm, self.height_mm)))
                )
                self.components[ref].placement = replace(
                    self.components[ref].placement,
                    rect=(min(xs), min(ys), max(xs), max(ys)),
                    rotations=(0, 90, 180, 270),
                    preferred=None,
                )
            if not any(ref in members for _, members, _ in self.placement_intent['ownership']):
                self.owns(owner, ref)
        return rows

    def _cell_reservations(self, owner, slots, area, keepouts):
        """Keep other parts out of the cell's area and copper lanes; True when the compiler derives the area."""
        auto = area == 'auto'
        if area is None and slots:
            xs = [v[0] for v in slots.values()]
            ys = [v[1] for v in slots.values()]
            area = (min(xs) - 2.4, min(ys) - 2.4, max(xs) + 2.4, max(ys) + 2.4)
        if area and not auto:
            x1, y1, x2, y2 = area
            self.exclude(
                Exclusion(
                    ((x1, y1), (x2, y1), (x2, y2), (x1, y2)),
                    kind='component',
                    side='F',
                    reason=f'cell: area of the {owner} cell',
                ),
                anchor=owner,
            )
        for x1, y1, x2, y2 in keepouts:
            self.exclude(
                Exclusion(
                    ((x1, y1), (x2, y1), (x2, y2), (x1, y2)),
                    kind='component',
                    side='F',
                    reason=f'cell: copper lane of the {owner} cell',  # only the cell's members may enter
                ),
                anchor=owner,
            )
        return auto

    def _cell_copper(self, tracks, vias):
        """The tracks and vias of a cell in nanometres, as the workflow lays them."""
        copper = []
        for track in tracks:
            net, width, points = track[0], track[1], track[2]
            layer = track[3] if len(track) > 3 else 'F.Cu'
            if len(points) < 2 or not width > 0:
                raise DesignError('cell: a track needs a positive width and at least two points')
            copper.append(
                dict(
                    net=self._net_name(net, 'cell track'),
                    width_nm=round(width * 1e6),
                    layer=layer,
                    points=[[round(x * 1e6), round(y * 1e6)] for x, y in points],
                )
            )
        holes = [
            dict(
                net=self._net_name(net, 'cell via'),
                at=[round(x * 1e6), round(y * 1e6)],
                drill_nm=round(drill * 1e6),
                diameter_nm=round(diameter * 1e6),
            )
            for net, x, y, drill, diameter in vias
        ]
        return copper, holes

    # -- exclusions and mechanical allowances --

    def exclude(self, region: Exclusion, *, anchor: str | None = None) -> Self:
        """Declare a keep-out region (`pcbdc.physical.Exclusion`: no parts, no copper, or a height limit).

        With `anchor` the polygon is given in that part's own frame (footprint origin, rotation 0) and moves
        and turns with the part; without it, in board coordinates."""
        self.physical['exclusions'].append(dict(region.to_dict(), anchor=anchor))
        return self

    def cable_corridor(
        self, ref: str, *, width_mm: float, depth_mm: float, mouth_offset_mm: float, reason: str
    ) -> Self:
        """Declare a rectangle in front of a connector's cable mouth that stays free of parts, on both sides.

        The rectangle starts mouth_offset_mm from the footprint origin on its +Y side, is width_mm wide and
        depth_mm deep, and turns with the part. Tracks and covered vias may cross it."""
        if ref not in self.components or min(width_mm, depth_mm) <= 0:
            raise DesignError('cable_corridor needs a known part and positive size')
        w, y0 = width_mm / 2, mouth_offset_mm
        self.exclude(
            Exclusion(
                ((-w, y0), (w, y0), (w, y0 + depth_mm), (-w, y0 + depth_mm)),
                kind='component',
                reason=reason,
                side='both',
            ),
            anchor=ref,
        )
        return self

    def attached_cutout(self, ref: str, polygon: Polygon, *, reason: str) -> Self:
        """Declare a board cutout that belongs to a part (the clearance under a module), as a polygon in the
        part's own frame (footprint origin, rotation 0).

        For a part with a fixed pose the compiler makes it a real cutout of the outline at that pose. While
        the part is free (InRegion, for example under a free-module strategy) it is a keep-out for parts and
        copper on every layer that travels with the part; the workflow then builds the board again with the
        pose the placer chose, so the saved board has the hole."""
        if ref not in self.components:
            raise DesignError('attached_cutout: unknown part ' + ref)
        points = [(float(x), float(y)) for x, y in polygon]
        if len(points) < 3 or not reason:
            raise DesignError('attached_cutout needs a polygon of at least three points and a reason')
        self.physical.setdefault('attached_cutouts', []).append(dict(ref=ref, polygon=points, reason=reason))
        return self

    def allow_overhang(self, ref: str, *, maximum_mm: float, reason: str) -> Self:
        """Declare that a part may reach past the board edge by up to maximum_mm (an edge connector)."""
        self.physical['overhangs'].append(dict(ref=ref, maximum_mm=maximum_mm, reason=reason))
        return self

    def geometry(self, ref: str, geometry: PackageGeometry) -> Self:
        """Declare the real body of a part (`pcbdc.physical.PackageGeometry`: outline, height, source).

        The enclosure clearance check of the circuit package reads the height."""
        self.physical['packages'][ref] = geometry.to_dict()
        return self

    # -- groups and ownership --

    def owns(self, owner: str, *members: str) -> Self:
        """Declare that parts belong to an owner part (its decoupling capacitors, its pull-ups): the placer
        keeps them with it. Without a declaration ownership is derived from the netlist where it is clear."""
        self.placement_intent['ownership'].append((owner, list(members), authored_at()))
        return self

    def group(self, name: str, *references: str, kind: str = 'circuit') -> Self:
        """Declare parts that form one group the placer keeps together.

        kind: 'circuit', 'bank', 'array', 'rigid', 'module' or 'functional' (see functional_group)."""
        from pcbdc.intent import GROUP_KINDS

        if kind not in GROUP_KINDS or not references:
            raise DesignError('Group needs members and a known kind')
        self.placement_intent['groups'].append((name, list(references), kind, authored_at()))
        return self

    def functional_group(self, name: str, *references: str, reason: str) -> Self:
        """Declare parts that should sit together as one functional group (a regulator with its capacitors
        and its load, a connector with its driver and protection), beyond what pin relations ask for.

        Best effort: the placer pulls the members toward their common centre about 20 times as hard as a
        group derived from the netlist; nothing is checked. References that are not on this board are
        ignored."""
        members = [r for r in references if r in self.components]
        if len(members) >= 2:
            self.group('functional/' + name, *members, kind='functional')
            self.intent.setdefault('functional_groups', []).append(dict(name=name, members=members, reason=reason))
        return self

    def functional_block(self, path: str, *refs: str) -> Self:
        """Declare which functional block parts belong to, as a path such as 'power/input'.

        A part has one block; parts without one are grouped by their module label. The compiler turns each
        block into a placement group."""
        try:
            _assign_block(self, path, *refs)
            self.functional_groups[path] = list(refs)
            return self
        except ValueError as exc:
            raise DesignError(str(exc)) from exc

    def connector(self, *references: str) -> Self:
        """Declare parts that are connectors: no owner is derived for them from the nets they share with
        one device."""
        self.placement_intent['connectors'].extend(references)
        return self

    def rail(self, *nets: NetRef) -> Self:
        """Declare supply nets for the derived placement relationships, in addition to the nets with a plane,
        in the power tree or with a power routing policy. Parts are not grouped by sharing a supply net."""
        self.placement_intent['rails'].extend(getattr(n, 'name', n) for n in nets)
        return self

    def placement_guidance(self, **items: Any) -> Self:
        """Declare named hints for placement and pin assignment, stored as given: escape_clearance
        ({reference: mm} of free room around a part), pin_swap_groups (pins the workflow may exchange)."""
        self.intent['placement_guidance'].update(items)
        return self

    # ---- Part 4: copper rules ----

    def plane(
        self,
        net: NetRef,
        *,
        layer: Layer,
        polygon: Polygon | None = None,
        rect: Rect | None = None,
        clearance: float | None = None,
        **fields: Any,
    ) -> Self:
        """Declare a copper pour for a net on one layer; without polygon or rect it covers the whole board.

        rect: (x1, y1, x2, y2). clearance: gap to other nets in mm. Further keyword arguments are the fields of
        `pcbdc.physical.Plane`, for example connection='solid', reserve_layer=False or priority=1."""
        if polygon is not None and rect is not None:
            raise DesignError('Choose polygon or rect')
        if polygon is not None:
            fields['outline'] = polygon
        if rect is not None:
            fields['outline'] = rectangle(*rect)
        if clearance is not None:
            fields['clearance_mm'] = clearance
        name = getattr(net, 'name', net)
        if name not in self.nets or (not isinstance(net, str) and self.nets[name] is not net):
            raise DesignError('Unknown or foreign plane net')
        self.physical['planes'].append(Plane(net=name, layer=layer, **fields).to_dict())
        return self

    def route_net(
        self,
        net: NetRef,
        *,
        layers: Iterable[Layer] | None = None,
        width_mm: float | None = None,
        priority: int = 0,
        preferred_width_mm: float | None = None,
        require_explicit_copper: bool = False,
        role: str | None = None,
        pair: NetRef | None = None,
        prefer_layers: Iterable[Layer] | None = None,
        neck_min_mm: dict[Layer, float] | None = None,
        trunk_min_mm: dict[Layer, float] | None = None,
        branch_only_strict: bool = False,
    ) -> Self:
        """Declare how a net is routed: the layers it may use, its minimum track width and its priority
        (nets with a higher priority are routed first). A net without a declaration may use every routing
        layer at the fabrication track width.

        preferred_width_mm: the width the router uses wherever it fits (power nets); width_mm stays the floor.
        role: 'signal', 'power', 'diff_pair' (with pair=<partner net>), 'clock' or 'analog'. A power net counts
          as a supply for placement; the role is also recorded for routing and the electrical rule report.
        prefer_layers: orders the allowed layers by preference: the first costs its length, each following
          one a further 100 % per mm, so long runs settle on the first and the others carry short hops.
          Without it, nets of a pair or plane-reference requirement prefer the layer nearest a reserved plane
          when the stackup declares its dielectric thicknesses.
        neck_min_mm: {layer: mm}, a hard minimum width per layer: on that layer no segment of the net, pad
          necks included, is laid narrower. Where it does not fit the router changes layer or leaves the
          connection open; it never goes thinner. Use it for thin inner copper (0.5 oz), where a narrow neck
          that is fine on 1 oz outer copper cannot carry the current.
        trunk_min_mm: {layer: mm}, the minimum per layer for copper outside pad necks, replacing the value
          the workflow derives from the power tree (pcbdc.annotations.trunk_minimums: the largest branch, or the
          trunk where the copper is necessarily shared); 0 removes it on that layer. Inside the neck zone of
          a pad narrower than the minimum the ordinary neck rule applies.
        require_explicit_copper: True demands that tracks and vias join every pad of the net; a plane of the
          net is still filled but does not count as its connection.
        branch_only_strict: True (experimental) lets only the copper of single load branches run on a layer
          that is too thin for the net's shared trunk current, in every routing stage."""
        if role not in (None, 'signal', 'power', 'diff_pair', 'clock', 'analog'):
            raise DesignError('Routing role must be signal, power, diff_pair, clock or analog')
        if (pair is not None) != (role == 'diff_pair'):
            raise DesignError('diff_pair nets name their partner with pair=; other roles do not')
        if type(require_explicit_copper) is not bool:
            raise DesignError('Explicit copper requirement must be boolean')
        name = getattr(net, 'name', net)
        if require_explicit_copper and (
            name not in self.nets or (not isinstance(net, str) and self.nets[name] is not net)
        ):
            raise DesignError('Explicit copper requires a known local net')
        policies = self.routing.setdefault('net_policies', {})
        if name in policies:
            raise DesignError('Duplicate routing policy for ' + name)
        copper_layers = self.stackup.to_dict()['copper_layers']
        policy = dict(
            layers=list(layers or self.stackup.to_dict()['routing_layers']),
            width_mm=self.fabrication.track_width if width_mm is None else width_mm,
            priority=priority,
        )
        if preferred_width_mm is not None:
            policy['preferred_width_mm'] = preferred_width_mm
        try:
            if neck_min_mm is not None:
                policy['neck_min_mm'] = neck_minimums(neck_min_mm, copper_layers)
            if branch_only_strict is not False:
                if branch_only_strict is not True:
                    raise ValueError('branch_only_strict must be boolean')
                policy['branch_only_strict'] = True
            if trunk_min_mm is not None:
                policy['trunk_min_mm'] = trunk_minimums(trunk_min_mm, copper_layers)
        except ValueError as error:
            raise DesignError(str(error)) from None
        if prefer_layers is not None:
            order = list(prefer_layers)
            if not order or len(set(order)) != len(order) or not set(order) <= set(policy['layers']):
                raise DesignError("prefer_layers must order some of the net's allowed layers")
            policy['prefer_layers'] = order
        if require_explicit_copper:
            policy['require_explicit_copper'] = True
        if role is not None:
            policy['role'] = role
        if pair is not None:
            policy['pair'] = getattr(pair, 'name', pair)
        policies[name] = policy
        return self

    def fanout(self, reference: str, *, rings: int = 3, ring_pitch_mm: float = 0.8, fan_pitch_mm: float = 0.0) -> Self:
        """Declare how the pins of a fine-pitch package leave it: each signal pin goes straight outward to a
        via, staggered over `rings` rings `ring_pitch_mm` apart; pins on a plane net reach their plane at
        the same place. The router prefers these escapes and keeps its ordinary ones as fallbacks."""
        if not 1 <= rings <= 6 or not 0.3 <= ring_pitch_mm <= 3 or not 0 <= fan_pitch_mm <= 3:
            raise DesignError('Fanout needs 1-6 rings, a 0.3-3 mm ring pitch and a 0-3 mm fan pitch')
        self.intent.setdefault('fanout', {})[reference] = dict(
            rings=int(rings), ring_pitch_nm=int(round(ring_pitch_mm * 1e6)), fan_pitch_nm=int(round(fan_pitch_mm * 1e6))
        )
        return self

    ESCAPE_SIDES: tuple[str, ...] = ('N', 'E', 'S', 'W')

    def escape_room(
        self, reference: str, *, reason: str, depth_mm: float | None = None, sides: Collection[str] | None = None
    ) -> Self:
        """Declare pin escape room: a band in front of each pad row of a part that stays free, wherever the
        part is placed and however it is turned.

        No other part may stand in the band (the part's own owned parts and cell members may: they connect
        there), and the band must lie on the board, clear of the edge and of cutouts, so a pad row never
        faces an edge or a neighbour at less than the band's depth. The placer treats it as a rule, not as a
        preference.

        depth_mm: depth of the band from the outer end of the pads. Default: room for half of the row's
          connected pads to leave sideways, one beside the other at the board's track width and clearance
          (0.5 to 2 mm).
        sides: rows to keep, as seen at rotation 0 from the populated side ('N' is the row at the footprint's
          smallest y, then 'E', 'S', 'W'); default every side that has connected pads. A row is the pads
          whose outer end lies on the pad bounding box, so a centre pad needs no room."""
        if reference not in self.components:
            raise DesignError('escape_room: unknown component ' + str(reference))
        if depth_mm is not None and not (math.isfinite(depth_mm) and 0 < depth_mm <= 10):
            raise DesignError('escape_room: depth_mm must be in (0, 10]')
        if sides is not None and (not sides or set(sides) - set(self.ESCAPE_SIDES)):
            raise DesignError("escape_room: sides are 'N', 'E', 'S', 'W'")
        if not reason:
            raise DesignError('escape_room needs a reason')
        self.intent.setdefault('escape_room', {})[reference] = dict(
            depth_nm=None if depth_mm is None else round(depth_mm * 1e6),
            sides=None if sides is None else [s for s in self.ESCAPE_SIDES if s in sides],
            reason=reason,
        )
        return self

    def escape_rooms(self, *, reason: str, min_pads: int = 8, exclude: Collection[str] = ()) -> Self:
        """Declare pin escape room (see escape_room) for every part with at least min_pads connected pads
        that has none declared, at the default depth.

        A part with a declared fanout gets the depth of its rings if that is deeper. exclude: references left
        without one. For a fixed part, a band that would leave the board or meet another fixed part is dropped
        and listed under 'layout' in the compiler's report (the outward row of an edge connector, a
        protection array placed at its port)."""
        if type(min_pads) is not int or min_pads < 2 or not reason:
            raise DesignError('escape_rooms needs a reason and min_pads >= 2')
        missing = sorted(set(exclude) - set(self.components))
        if missing:
            raise DesignError('escape_rooms: unknown components ' + ', '.join(missing))
        self.intent['escape_room_default'] = dict(min_pads=min_pads, reason=reason, exclude=sorted(exclude))
        return self

    def allow_via_in_pad(self, reference: str, pins: Iterable[str | int], *, treatment: str | None = None) -> Self:
        """Declare that vias of the pad's own net may sit inside these pads of a part (an exposed thermal pad).
        The router and the check of the saved board honour it pad by pad.

        An open via under solder paste drains the solder of the joint, and tenting its far side only slows that. The
        check lists every such via (`paste-vias`) until the vias stand between the paste apertures, or
        treatment='filled-capped' states that they are ordered resin filled and capped; `pcbdc export` then writes that
        into the package as an order instruction."""
        pins = [str(p) for p in pins]
        if treatment not in (None, 'filled-capped'):
            raise DesignError("allow_via_in_pad treatment is 'filled-capped' or None")
        if not pins:
            raise DesignError('allow_via_in_pad needs at least one pin')
        self.intent.setdefault('via_in_pad', {}).setdefault(reference, [])
        self.intent['via_in_pad'][reference] = sorted(set(self.intent['via_in_pad'][reference]) | set(pins))
        if treatment:
            treated = self.intent.setdefault('via_treatment', {}).setdefault(reference, {})
            treated.update(dict.fromkeys(pins, treatment))
        return self

    def link(self, id: str, a: PinRef, b: PinRef, *, layer: Layer = 'F.Cu', reason: str) -> Self:
        """Declare a connection that must stay on one layer: pins 'REF.PIN' a and b of one net are joined by
        tracks on `layer` with no via.

        Links are routed first, on the bare placement (after any cell copper), so high-current runs get their
        space before signals. A link that cannot be made that way is reported and left to ordinary routing."""
        for end in (a, b):
            self._pin(end, 'link')
        self.intent.setdefault('links', []).append(dict(id=id, a=a, b=b, layer=layer, reason=reason))
        return self

    def bus(
        self, name: str, source: str, target: str, *, nets: Iterable[NetRef] | None = None, ladder: Ladder | None = None
    ) -> Self:
        """Declare a bus between two parts: the given nets, each present on both parts, leave the parts as one
        group, with staggered vias as `ladder=Ladder(...)` describes. The compiler requires `nets`."""
        if source not in self.components or target not in self.components:
            raise DesignError('Bus endpoints must be known parts')
        names = [getattr(n, 'name', n) for n in nets] if nets else None
        if names and set(names) - set(self.nets):
            raise DesignError('Unknown bus nets ' + str(sorted(set(names) - set(self.nets))))
        item = {'name': name, 'from': source, 'to': target}
        if names:
            item['nets'] = names
        if ladder:
            item.update(step_mm=ladder.step_mm, lateral_mm=ladder.lateral_mm, base_mm=ladder.base_mm)
        self.intent['buses'].append(item)
        return self

    # ---- Part 5: workflow intent ----

    def requirement(self, id: str, cls: RequirementClass, text: str, *, check: str | None = None) -> Self:
        """Declare a requirement in words, with how binding it is (Hard, Soft, Conditional or Unknown).

        check names the checker that decides it ('netlist', 'power-audit', 'pin-proximity', ...); the checked
        annotations declare theirs this way. A requirement without a checker is left for a person to decide."""
        if cls not in CLASSES:
            raise DesignError('Requirement class must be one of ' + str(CLASSES))
        self.intent['requirements'].append(dict(id=id, cls=cls, text=text, check=check))
        return self

    def permit(self, **freedoms: Any) -> Self:
        """Declare what the workflow may change on its own, for example
        component_movement='within_declared_domains', pin_swaps=False, rule_changes=False."""
        self.intent['permissions'].update(freedoms)
        return self

    def finishing(self, **policy: Any) -> Self:
        """Declare the effort of the final routing passes, for example seconds=300, rounds=6, patience=2."""
        self.intent['finishing'].update(policy)
        return self

    def derive(self, *steps: str) -> Self:
        """Record which derivations the board asks for: 'adjacency', 'organization', 'relationships', 'power'.

        The names are stored with the compiled design. The compiler derives placement relationships and the
        power tree from the declarations whether or not they are named here."""
        known = {'adjacency', 'organization', 'relationships', 'power'}
        if set(steps) - known:
            raise DesignError('Unknown derivation ' + str(sorted(set(steps) - known)))
        self.intent['derive'].extend(steps)
        return self

    def router(self, **settings: Any) -> Self:
        """Declare router settings that belong to this board (names starting with native_, or
        directional_layers), so they travel with the design instead of with a command line."""
        bad = [k for k in settings if not k.startswith('native_') and k not in ('directional_layers',)]
        if bad:
            raise DesignError('Router settings must be native_* options: ' + str(bad))
        self.intent['router'].update(settings)
        return self

    LAYOUT_FIELDS: set[str] = {
        'grid_nm',
        'cluster_gap_nm',
        'cluster_channel_nm',
        'cluster_ring_nm',
        'cluster_uniform_pitch',
        'cluster_stagger',
        'row_penalty_nm',
        'step_penalty_nm',
        'orientation_penalty_nm',
        'weight_wirelength',
        'weight_relationship',
        'weight_cohesion',
        'weight_density',
        'direction_bias',
        'via_cost_scale',
        'pretty',
        'w_grid',
        'w_orientation',
        'w_perpendicular',
        'w_rank',
        'w_chain',
        'w_quiet_top',
        'grid_final_pass',
        'quiet_top_length_nm',
    }

    def layout(self, **fields: float | bool) -> Self:
        """Declare layout profile settings for this board: `pretty` sets how much a tidy layout may cost,
        `w_<factor>` the mix of what counts as tidy, plus any other field in LAYOUT_FIELDS. They are applied
        on top of the profile the run was started with."""
        unknown = set(fields) - self.LAYOUT_FIELDS
        if unknown:
            raise DesignError('Unknown layout fields: ' + ', '.join(sorted(unknown)))
        for key, value in fields.items():
            if isinstance(value, bool):
                continue
            if not isinstance(value, (int, float)) or value < 0:
                raise DesignError(f'Layout field {key} must be a non-negative number or a boolean')
        self.intent.setdefault('layout', {}).update(fields)
        return self

    LAYOUT_STRATEGIES: dict[str, tuple[dict[str, tuple[int, int]], tuple[str, ...]]] = {
        # kind: (allowed parameters with their (low, high) integer range, what the scope may name)
        'fanout-first': ({}, ('parts', 'groups', 'region')),
        'congestion-feedback': ({'rounds': (1, 5)}, ('parts', 'groups', 'region')),
        'power-feedback': ({'rounds': (1, 5)}, ('parts', 'groups', 'region', 'nets')),
        'placement-trials': ({'trials': (2, 16)}, ('parts', 'groups', 'region')),
        'free-module': ({}, ('parts', 'region')),
    }

    def layout_strategy(
        self,
        kind: str,
        *,
        parts: Sequence[str] = (),
        groups: Sequence[str] = (),
        region: Rect | None = None,
        nets: Iterable[NetRef] = (),
        rotations: Iterable[float] | None = None,
        reason: str,
        **params: int,
    ) -> Self:
        """Declare a layout strategy for part of the board. The workflow applies each declared strategy to
        its scope; a command-line flag of the same name still applies to the whole board.

        kind:
          fanout-first         escape the scoped fine-pitch packages before the routing plan
          congestion-feedback  rounds=N re-placements, with extra room only around unrouted connections
                               inside the scope
          power-feedback       rounds=N rebuilds, with stronger placement pull only on scoped power branches
          placement-trials     trials=K placements of the scoped parts (the rest stays where the first
                               placement put it), compared by the planned routing cost of the scoped
                               connections
          free-module          the one scoped part (a module with attached cutouts) is placed by the
                               engine inside region (with rotations); its cutouts follow it
        Scope: parts (references), groups (group names, as declared or without their kind prefix),
        region (x1, y1, x2, y2 in board mm: parts whose placement domain lies inside it), nets (names;
        power-feedback only). An empty scope means the whole board, except for fanout-first and
        free-module, which must name their parts."""
        self._check_strategy(
            kind, dict(parts=parts, groups=groups, region=region, nets=nets), rotations, reason, params
        )
        allowed = self.LAYOUT_STRATEGIES[kind][0]
        refs = self._strategy_parts(kind, parts, groups)
        box = _strategy_region(kind, region)
        if box is not None and kind != 'free-module':
            refs += [r for r, c in self.components.items() if _placed_inside(c.placement, box)]
        names = [self._net_name(net, f'strategy {kind}') for net in nets]
        refs = list(dict.fromkeys(refs))
        if kind in ('fanout-first', 'free-module') and not refs:
            raise DesignError(f'strategy {kind} must name its parts')
        if (parts or groups or region) and kind not in ('free-module',) and not refs and not names:
            raise DesignError(f'strategy {kind}: the scope selects no part')
        record = dict(kind=kind, parts=refs, nets=names, params={k: params[k] for k in allowed}, reason=reason)
        if kind == 'free-module':
            record.update(self._free_module(refs, box, rotations))
        elif box is not None:
            record['region_nm'] = [round(v * 1e6) for v in box]
        if any(
            s['kind'] == kind and set(s['parts']) & set(refs)
            for s in self.intent.get('layout_strategies', [])
            if kind in ('free-module', 'placement-trials')
        ):
            raise DesignError(f'strategy {kind}: a part is already in another {kind} scope')
        self.intent.setdefault('layout_strategies', []).append(record)
        return self

    def _check_strategy(self, kind, scope, rotations, reason, params):
        """Check that a layout strategy is known and that its scope and parameters are ones it takes."""
        if kind not in self.LAYOUT_STRATEGIES:
            raise DesignError(f'Unknown strategy {kind!r}; known: ' + ', '.join(sorted(self.LAYOUT_STRATEGIES)))
        if not reason:
            raise DesignError('layout_strategy needs a reason')
        allowed, scopes = self.LAYOUT_STRATEGIES[kind]
        for name, value in scope.items():
            if value and name not in scopes:
                raise DesignError(f'strategy {kind}: scope {name} is not supported')
        if set(params) - set(allowed):
            raise DesignError(f'strategy {kind}: unknown parameter(s) ' + ', '.join(sorted(set(params) - set(allowed))))
        for name, (lo, hi) in allowed.items():
            value = params.get(name)
            if type(value) is not int or not lo <= value <= hi:
                raise DesignError(f'strategy {kind}: {name} must be an integer {lo}..{hi}')
        if rotations is not None and kind != 'free-module':
            raise DesignError('strategy: rotations apply to free-module only')

    def _strategy_parts(self, kind, parts, groups):
        """The references a strategy scope names directly or through declared groups."""
        refs = []
        for ref in parts:
            if ref not in self.components:
                raise DesignError(f'strategy {kind}: unknown part {ref}')
            refs.append(ref)
        for name in groups:
            found = [
                members
                for gname, members, gkind, _ in self.placement_intent['groups']
                if gname == name or gname.split('/', 1)[-1] == name
            ]
            if not found:
                raise DesignError(f'strategy {kind}: unknown group {name}')
            refs += [r for members in found for r in members]
        return refs

    def _free_module(self, refs, box, rotations):
        """Give the one part of a free-module strategy the region as its placement domain; returns what the
        strategy record says about it."""
        if len(refs) != 1 or box is None:
            raise DesignError('strategy free-module needs exactly one part and a region')
        rot = tuple(rotations) if rotations is not None else (0, 90, 180, 270)
        if not rot or any(r not in (0, 90, 180, 270) for r in rot):
            raise DesignError('strategy free-module: rotations are a subset of 0, 90, 180, 270')
        self.components[refs[0]].placement = InRegion(box, grid_mm=0.5, rotations=rot)
        return dict(region_nm=[round(v * 1e6) for v in box], rotations=list(rot))

    def placement_study(
        self,
        *,
        seeds: Iterable[int] = (0, 1, 2),
        seconds: float = 90,
        regularize: Mapping[str, float] | None = None,
        anneal: Mapping[str, float] | None = None,
    ) -> Self:
        """Declare how placement candidates are made: one search per seed within `seconds`, optionally
        refined by annealing (anneal=dict(seconds=, current_scale=, ...), power nets weighted by their
        branch current) and then tidied (regularize=dict(max_move_mm=, target_gap_mm=))."""
        self.intent['placement_study'] = dict(
            seeds=list(seeds),
            seconds=seconds,
            regularize=dict(regularize) if regularize else None,
            anneal=dict(anneal) if anneal else None,
        )
        return self

    # -- circuit intent --

    @property
    def circuit(self) -> Spec:
        """The board's circuit declarations (`pcbdc.circuit.spec.Spec`): the device models declared here and
        one method per registered extension (board.circuit.NAME).

        Like expect and device(), it can be used at any time, also on the board a build function returned
        (to add declarations to a board that is already routed)."""
        if not hasattr(self, '_circuit'):
            from pcbdc.circuit.spec import Spec

            self._circuit = Spec(self)
        return self._circuit

    @property
    def expect(self) -> Expect:
        """board.expect.CONTRACT(...) declares what the circuit must do: one requirement
        'circuit:CONTRACT:SUBJECT' per call, decided at compile time (contracts: pcbdc/circuit/contracts)."""
        return self.circuit.expect

    def device(self, refs: str | Iterable[str] | Callable[[Component], bool], device: Device) -> Self:
        """Declare the electrical model (a `pcbdc.circuit` device) of parts added without one: a reference,
        several, or a predicate on Component. It takes precedence over the model from the part library."""
        self.circuit.device(refs, device)
        return self

    # ---- Part 6: check() and to_dict() ----

    def check(self, assembly: str | None = None) -> Report:
        """Check what can be checked without a layout and return a short summary.

        Every pin is bound, power pins fit the rail they are on, every rail has one source that can supply
        its loads, populations name known assembly variants, and check_physical() passes. Raises DesignError
        listing every problem found. With assembly variants declared, each one is checked (or the one named).
        This covers declared DC ranges and current budgets only; it is no thermal or transient analysis."""
        if self.assemblies and assembly is None:
            return {
                'status': 'passed',
                'assemblies': {a: self.check(a) for a in self.assemblies},
                'components': len(self.components),
                'nets': len(self.nets),
            }
        if assembly is not None and assembly not in self.assemblies:
            raise DesignError('Unknown controller assembly ' + assembly)
        errors, sources, loads = [], {}, {}
        self._check_pins(assembly, errors, sources, loads)
        self._check_rails(errors, sources, loads)
        for part in self.components.values():
            if part.population is not None and part.population not in self.assemblies:
                errors.append(part.ref + ': unknown population')
        for item in self.physical['overlaps']:
            if not item.get('reason') or len(item['refs']) != 2 or any(r not in self.components for r in item['refs']):
                errors.append('Invalid intentional mechanical overlap')
        if errors:
            raise DesignError('\n'.join(errors))
        self.check_physical()
        return {
            'status': 'passed',
            'components': len(self.components),
            'nets': len(self.nets),
            'power_loads_ma': loads,
            'scope': 'declared DC ranges/budgets and binding contracts; not thermal/transient proof',
        }

    def _check_pins(self, assembly, errors, sources, loads):
        """Every pin bound to a net of this board; power pins of fitted parts against their rail. Collects
        the supplies per net in `sources` and the summed load current per net in `loads`."""
        for ref, part in self.components.items():
            missing = set(part.pin_map) - set(part.connections)
            if missing:
                errors.append(f'{ref}: unbound pins {sorted(missing)}; use None for intentional NC')
            for name, net in part.connections.items():
                if net is None:
                    continue
                if self.nets.get(net.name) is not net:
                    errors.append(f'{ref}.{name}: net is not owned by this design')
                pin = part.pin_map[name]
                if pin.role in {'power_in', 'power_out'} and part.population in (None, assembly):
                    if net.rail is None:
                        errors.append(f'{ref}.{name}: power pin requires a rail annotation')
                    elif pin.minimum_v is None or pin.maximum_v is None:
                        errors.append(f'{ref}.{name}: voltage capability is unknown')
                    elif not (pin.minimum_v <= net.rail.minimum_v <= net.rail.maximum_v <= pin.maximum_v):
                        errors.append(f'{ref}.{name}: entire rail range is not supported')
                    if pin.current_ma is None:
                        errors.append(f'{ref}.{name}: current budget is unknown')
                    elif pin.role == 'power_out':
                        sources.setdefault(net.name, []).append((ref, pin.current_ma))
                    else:
                        loads[net.name] = loads.get(net.name, 0) + pin.current_ma

    def _check_rails(self, errors, sources, loads):
        """Every rail has its reference net and exactly one source that covers the summed load."""
        for net in self.nets.values():
            if net.rail and net.rail.reference not in self.nets:
                errors.append(f'{net.name}: missing reference net {net.rail.reference}')
            if net.rail:
                supplies = sources.get(net.name, [])
                if len(supplies) != 1:
                    errors.append(f'{net.name}: expected one source, found {len(supplies)}')
                elif loads.get(net.name, 0) > supplies[0][1]:
                    errors.append(f'{net.name}: load budget exceeds source capability')

    def check_physical(self) -> None:
        """Check names, placement domains, regions, routing settings and planes against the outline, the
        stackup and the fabrication limits. Raises at the first problem."""
        board = self.board_spec()
        fab = self.fabrication.to_dict()
        copper = board['stackup']['copper_layers']
        self._check_names()
        self._check_placements()
        self._check_regions(copper)
        self._check_routing(board, fab)
        self._check_planes(copper, fab)

    def _check_names(self):
        """The board name and the references are safe as file names."""
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', self.name):
            raise DesignError('Design name must be a safe filename')
        for ref in self.components:
            if not re.fullmatch(r'[A-Za-z0-9_+.-]+', ref):
                raise DesignError('Unsafe component reference ' + ref)

    def _check_placements(self):
        """Every placement domain is well formed and every `Near` anchor exists without a cycle."""
        plans = []
        for c in self.components.values():
            plan = asdict(c.placement)
            plan['kind'] = type(c.placement).__name__
            plans.append(dict(ref=c.ref, placement=plan))
            if isinstance(c.placement, Near) and not c.placement.offsets:
                raise DesignError(c.ref + ': empty placement candidates')
            if isinstance(c.placement, InRegion):
                validate_loop(rectangle(*c.placement.rect))
                if c.placement.grid_mm <= 0 or not c.placement.rotations:
                    raise DesignError('Invalid region placement grid/rotations')
            if isinstance(c.placement, AlongEdge):
                p = c.placement
                if (
                    p.edge not in ('north', 'south', 'east', 'west', 'top', 'bottom', 'left', 'right')
                    or p.pitch_mm <= 0
                    or p.start_mm > p.end_mm
                    or p.inset_mm < 0
                ):
                    raise DesignError('Invalid edge placement')
        placement_order(plans)

    def _check_regions(self, copper):
        """Overhang allowances, package bodies and exclusions name known parts and enabled layers."""
        for item in self.physical['overhangs']:
            if (
                not isinstance(item, dict)
                or item['ref'] not in self.components
                or not item.get('reason')
                or not math.isfinite(item['maximum_mm'])
                or item['maximum_mm'] < 0
            ):
                raise DesignError('Overhang needs a component, bounded allowance and reason')
        for ref in self.physical['packages']:
            if ref not in self.components:
                raise DesignError('Unknown geometry component ' + ref)
        for region in self.physical['exclusions']:
            if region['anchor'] is not None and region['anchor'] not in self.components:
                raise DesignError('Unknown exclusion anchor')
            if not set(region['layers']) <= set(copper):
                raise DesignError('Exclusion on disabled layer')

    def _check_routing(self, board, fab):
        """Search budgets, grids and the per-net routing policies are within what the board allows."""
        if any(self.placement[k] <= 0 for k in ('max_nodes', 'max_solutions', 'timeout_s', 'routing_attempts')):
            raise DesignError('Placement search budgets must be positive')
        if 'same_net_pad_clearance_mm' in self.routing:
            clearance = self.routing['same_net_pad_clearance_mm']
            if (
                isinstance(clearance, bool)
                or not isinstance(clearance, (int, float))
                or not math.isfinite(clearance)
                or clearance <= 0
            ):
                raise DesignError('Same-net pad clearance must be finite and positive; omit to allow via-in-pad')
        for net in self.routing.get('power_nets', []):
            if net not in self.nets:
                raise DesignError('Unknown routing net ' + net)
        try:
            directional_settings(dict(board=board, routing=self.routing))
        except ValueError as error:
            raise DesignError(str(error)) from error
        for net, policy in self.routing.get('net_policies', {}).items():
            if net not in self.nets:
                raise DesignError('Unknown routing-policy net ' + net)
            layers = policy['layers']
            width = policy['width_mm']
            if (
                not layers
                or len(set(layers)) != len(layers)
                or not set(layers) <= set(board['stackup']['routing_layers'])
            ):
                raise DesignError('Net routing layers must be a nonempty subset of board routing layers')
            if not math.isfinite(width) or width < fab['track_width'] or not math.isfinite(policy['priority']):
                raise DesignError('Invalid routing width/priority')
            preferred = policy.get('preferred_width_mm', width)
            if (
                isinstance(preferred, bool)
                or not isinstance(preferred, (int, float))
                or not math.isfinite(preferred)
                or preferred < width
            ):
                raise DesignError('Preferred routing width must be finite and at least the hard minimum')
        for key in ('grid_mm', 'repair_grid_mm'):
            if not math.isfinite(self.routing.get(key, 0.1)) or self.routing.get(key, 0.1) <= 0:
                raise DesignError('Routing grid must be positive')

    def _check_planes(self, copper, fab):
        """Planes name a net of the board and an enabled copper layer."""
        for item in self.physical['planes']:
            if item['net'] not in self.nets or item['layer'] not in copper:
                raise DesignError('Unknown plane net or disabled layer')
            if 'polygon' in item:
                validate_loop(item['polygon'])
            if item.get('clearance', fab['clearance']) < fab['clearance']:
                raise DesignError('Plane clearance below fabrication floor')

    def board_spec(self) -> Report:
        """The board itself as plain data: size, layer count, thickness, stackup and outline."""
        stack = self.stackup.to_dict()
        if self.layers != len(stack['copper_layers']):
            raise DesignError('Set stackup rather than mutating layers independently')
        outline = self.outline or Outline(
            ((0, 0), (self.width_mm, 0), (self.width_mm, self.height_mm), (0, self.height_mm))
        )
        geometry = outline.to_dict()
        return dict(
            width_mm=self.width_mm,
            height_mm=self.height_mm,
            layers=self.layers,
            thickness_mm=stack['thickness_mm'],
            stackup=stack,
            outline=geometry,
        )

    def function_report(self) -> list[Report]:
        """The verdicts on parts with functions and on connect(), computed now from the board's netlist; the
        compiler records the same rows."""
        from pcbdc.functions import findings

        return findings(self)

    def component_report(self) -> list[Report]:
        """The verdicts on integrated components, computed now from the board's netlist; the compiler
        records the same rows."""
        from pcbdc.components import findings

        return findings(self)

    def circuit_report(self) -> list[Report]:
        """The verdicts on the circuit expectations, computed now from the board's netlist; the compiler
        records the same rows."""
        from pcbdc.circuit import findings

        return findings(self)

    def to_dict(self) -> Report:
        """The whole board as plain data, after check(): nets, parts with their bindings and placement, the
        physical declarations and, under 'design_intent', everything declared for the workflow and the
        checkers."""
        pending = [p.ref for p in getattr(self, '_mcu_pins', []) if p.ports is None]
        if pending:
            raise DesignError(f'MCU pin declarations never assigned (call assign()): {pending}')
        replay = getattr(self, '_pin_map_replay', None)
        if replay:
            unused = sorted(set(replay['modules']) - {p.ref for p in getattr(self, '_mcu_pins', [])})
            if unused:
                raise DesignError(f'Replayed pin map names modules without declarations (stale map): {unused}')
        self.check()
        components = []
        for part in self.components.values():
            item = asdict(part)
            item['placement']['kind'] = type(part.placement).__name__
            item['connections'] = {name: net.name if net else None for name, net in part.connections.items()}
            components.append(item)
        if hasattr(self, '_functions'):
            self.intent['functions'] = self._functions.summary()
        if getattr(self, '_component_list', None):
            from pcbdc.components import summary

            self.intent['components'] = summary(self)
        if hasattr(self, '_circuit'):
            self.intent.update(self._circuit.record())
        return {
            'schema': 2,
            'name': self.name,
            'board': self.board_spec(),
            'fabrication': self.fabrication.to_dict(),
            'nets': [asdict(net) for net in self.nets.values()],
            'components': components,
            'physical': self.physical,
            'routing': self.routing,
            'placement': self.placement,
            'assemblies': self.assemblies,
            'footprint_assets': self.footprint_assets,
            'documentation': self.documentation,
            'design_intent': self.intent,
        }

    # ---- Part 7: helpers ----

    def _pin(self, endpoint, what):
        """`endpoint` if it is 'REF.PIN' with a known part and pad number; DesignError naming `what` if not."""
        ref, sep, pin = str(endpoint).rpartition('.')
        if (
            not sep
            or ref not in self.components
            or pin not in {p.number for p in self.components[ref].pin_map.values()}
        ):
            raise DesignError(what + ' needs a known REF.PIN: ' + str(endpoint))
        return endpoint

    def _net_name(self, net, what):
        """The name of a Net or net name known to this board; DesignError naming `what` if not."""
        name = getattr(net, 'name', net)
        if name not in self.nets:
            raise DesignError(what + ': unknown net ' + str(name))
        return name

    def _function_baseline(self):
        """Declare, once, the two requirements every board with functions carries."""
        if not any(r['id'] == 'function:single-driver' for r in self.intent['requirements']):
            self.requirement('function:single-driver', Hard, 'No net carries two push-pull outputs', check='netlist')
            self.requirement(
                'function:part-data-review',
                Unknown,
                'Part pad maps reviewed against manufacturer data',
                check='netlist',
            )

    def _components(self):
        """The integrations made with integrate(), outermost only."""
        if not hasattr(self, '_component_list'):
            self._component_list = []
        return self._component_list

    @staticmethod
    def _endpoint(value):
        """(reference, pins or None) of 'REF', 'REF.PIN' or ('REF', [pins])."""
        if isinstance(value, tuple):
            return value[0], list(value[1])
        ref, _, pin = value.partition('.')
        return ref, [pin] if pin else None


# ---- Part 7, continued: helper functions ----


def normalize_path(path: str) -> str:
    """A functional block path ('power/input') without leading or trailing slashes; rejects empty pieces."""
    if not isinstance(path, str):
        raise ValueError('Functional block must be a string path')
    pieces = path.strip('/').split('/')
    if not all(p.strip() == p and p and p not in ('.', '..') for p in pieces):
        raise ValueError(f'Invalid functional path: {path!r}')
    return '/'.join(pieces)


def _assign_block(board, path, *refs):
    """Record `path` as the functional block of the parts `refs` in board.documentation."""
    path = normalize_path(path)
    unknown = set(refs) - board.components.keys()
    if not refs or unknown:
        raise ValueError(f'Functional block requires known refs: {sorted(unknown)}')
    tags = board.documentation.setdefault('functional_blocks', {})
    for ref in refs:
        tags[ref] = path
    return board


def _extent(place):
    """The bounding rectangle (x1, y1, x2, y2) of the positions a placement allows; None when unknown."""
    if isinstance(place, At):
        return place.x, place.y, place.x, place.y
    if isinstance(place, InRegion):
        return place.rect
    if isinstance(place, OnSegment):
        (x1, y1), (x2, y2) = place.start, place.end
        return min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2)
    return None


def _offset_range(value, slack_mm):
    """(low, high) of a relative_placement offset given as a number or a range, widened by the slack."""
    if value is None:
        return None
    lo, hi = (value, value) if isinstance(value, (int, float)) else value
    if lo > hi:
        raise DesignError('relative_placement: range low > high')
    return lo - slack_mm, hi + slack_mm


def _relative_window(home, dx, dy, reach):
    """Where part b may be, given the rectangle `home` of part a's positions and the allowed offsets: every
    position the offsets allow for some position of a.

    The placer places a before b and holds b's offsets from a's actual pose (native placement, relative
    rules), so b needs no position that suits every pose of a. Clipping b to those (as before 2026-11-29,
    when b was placed first) left a free a with a wide window almost no room: b sat on a's own footprint."""
    big = 1e9
    wx = dx or ((-reach, reach) if reach is not None else (-big, big))
    wy = dy or ((-reach, reach) if reach is not None else (-big, big))
    return home[0] + wx[0], home[1] + wy[0], home[2] + wx[1], home[3] + wy[1]


def _strategy_region(kind, region):
    """The region of a layout strategy as (x1, y1, x2, y2) floats, or None."""
    if region is None:
        return None
    x1, y1, x2, y2 = (float(v) for v in region)
    if not (x1 < x2 and y1 < y2):
        raise DesignError(f'strategy {kind}: region must be (x1, y1, x2, y2) with x1 < x2, y1 < y2')
    return (x1, y1, x2, y2)


def _placed_inside(place, box):
    """Whether every position a placement allows lies inside the rectangle `box`."""
    x1, y1, x2, y2 = box
    if isinstance(place, At):
        return x1 <= place.x <= x2 and y1 <= place.y <= y2
    if isinstance(place, InRegion):
        a = place.rect
        return x1 <= a[0] and y1 <= a[1] and a[2] <= x2 and a[3] <= y2
    return False


def _in_polygon(points, x, y):
    """Whether (x, y) lies inside the polygon (even-odd rule)."""
    hit = False
    for (x1, y1), (x2, y2) in zip(points, points[1:] + points[:1]):
        if (y1 > y) != (y2 > y) and x < x1 + (y - y1) * (x2 - x1) / (y2 - y1):
            hit = not hit
    return hit


def _largest_rectangle(cells):
    """(area, i1, j1, i2, j2) of the largest rectangle of true cells in a grid of rows (histogram method);
    the rectangle spans columns i1..i2 and rows j1..j2, upper bounds excluded. Area 0 when no cell is true."""
    nx = len(cells[0])
    best, height = (0, 0, 0, 0, 0), [0] * nx
    for j, row in enumerate(cells):
        height = [height[i] + 1 if row[i] else 0 for i in range(nx)]
        stack = []
        for i in range(nx + 1):
            h = height[i] if i < nx else 0
            start = i
            while stack and stack[-1][1] >= h:
                start, top = stack.pop()
                if top * (i - start) > best[0]:
                    best = (top * (i - start), start, j - top + 1, i, j + 1)
            stack.append((start, h))
    return best
