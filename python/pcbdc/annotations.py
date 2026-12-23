# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Checked annotations: facts a board declares, each with a requirement that an independent checker decides.

A checked annotation is one method call that does two things. It records a fact about the design (this pin
needs a pull-up, this regulator has that thermal resistance, these two nets are a pair) and it declares a
requirement with an id. The board file never decides the requirement itself: either the compiler does, from
the netlist and the power forest it derives, or a checker that measures the saved KiCad board after routing.
A Hard requirement that does not pass blocks release.

    board.power_source('J1.1', volts=5.0, capacity_a=3.0, name='usb')
    board.power_convert('U2', '1', '5', volts=3.3, linear=True)
    board.power_load('U1.8', 0.12)
    board.power_capacity_margin(20, reason='USB port budget')
    board.pulled('U2.3', 'up', reason='Regulator enabled without firmware')
    board.decouple('U1.8', 'C3', maximum_mm=3, reason='Datasheet layout')

Pins are named 'REF.PIN' with the pad number of the footprint; the power declarations also take the logical
pin name.

    annotation                               check                 decided
    power_capacity_margin, pulled,           netlist               at compile time, from the netlist and the
      limit_resistor, rated, dissipation                           power forest (Part 3)
    risk                                     netlist               at compile time, from its severity: a critical or
                                                                   major fault nobody accepted fails
    ampacity                                 power-audit           on the saved board: copper against current
    load_tolerance                           power-audit           on the saved board: voltage drop; declare its
                                                                   requirement with Board.requirement(...,
                                                                   check='power-audit')
    power_width                              power-width           on the saved board: track widths
    power_width_current                      power-width-current   on the saved board: width against current
    pin_proximity, decouple                  pin-proximity         on the saved board: pad distance; at compile
                                                                   time too where fixed geometry bounds it
                                                                   (intent.proximity_bounds)
    diff_pair                                diff-pair             on the saved board: skew, uncoupled length
    net_class                                net-class             on the saved board: length, area, vias, layers
                                                                   and distances of a critical net's tracks
    signal_path                              signal-path           on the saved board: length, vias, stubs and
                                                                   layers of a signal through its series parts
    plane_path                               plane-path            on the saved board: how many vias take a pad to
                                                                   its plane, through copper wide enough
    sense_tap                                sense-tap             on the saved board: a sense pin joins its net at
                                                                   the pad named, not on the way
    keep_nets_out                            net-keepout           on the saved board: no copper of the nets in the
                                                                   region; the router keeps out as well
    reference_continuity                     plane-reference       on the saved board: tracks over a plane
    impedance                                impedance             at compile time, from the stackup and the
                                                                   declared width and gap (Part 3); on the
                                                                   saved board: actual widths over the planes
    Board.relative_placement                 relative-placement    on the saved board: part positions
    Board.add, connect, integrate, expect    netlist               at compile time, by functions.py,
                                                                   components.py and the circuit package

The power declarations (power_source, power_convert, power_series, power_load, power_environment, power_trunk)
are not requirements; they are the facts the power checks work from. via_current_table and heat_spreader
ask for copper and are not checked either.

Parts:
  1. Annotations: the annotation methods of Board (power declarations, compile-time checks, saved-board checks)
  2. The derived power forest: derive, load_modes
  3. Compile-time netlist verdicts: findings, NETLIST_CHECKS, parse_ohms
  4. Power-budget minima the compiler writes into the design: trunk_minimums, branch_currents, branch_fields
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
import math
import re
from typing import TYPE_CHECKING, Self, TypeAlias

from pcbdc.board import CLASSES, DesignError, Hard, Soft

if TYPE_CHECKING:
    from pcbdc.board import Board, Layer, NetRef, PinRef, Report, RequirementClass

# A `sources=` argument: one power source name, several, or None for every source.
Sources: TypeAlias = str | Iterable[str] | None

# The classes of critical nets (Annotations.net_class). A kind names the class; the limits are stated per net.
NET_CLASS_KINDS = (
    'switch_node', 'hot_loop', 'boot', 'feedback', 'crystal', 'clock', 'decoupling', 'diff_pair', 'analog',
    'sense', 'high_current', 'antenna', 'signal',
)  # fmt: skip

# How bad a known fault is if it happens (Annotations.risk), worst first.
SEVERITIES = ('critical', 'major', 'moderate', 'minor')
# An accepted_by that names an agent, not a person (a person may be called Claude).
AGENT_NAME = re.compile(
    r'(the\s+)?((ai|agent|assistant|codex|gpt)\b|claude\s*(,|$|(code|opus|sonnet|haiku|fable)\b))', re.I
)


# ---- Part 1: the annotation methods of Board ----


class Annotations:
    """The annotation methods of `Board`, kept in their own file. Not a class to use on its own: the methods
    work on the board's state (intent, components, nets, routing) and call its requirement(), relate() and
    owns()."""

    # -- power tree declarations --

    def power_source(
        self, pin: PinRef, *, volts: float, capacity_a: float | dict[str, float], name: str | None = None
    ) -> Self:
        """Declare where power enters the board: the pin 'REF.PIN', its voltage and the current it can supply.

        capacity_a: amps, or {mode: amps} where the state decides (a USB port gives 0.1 A before it is enumerated and
        0.5 A after); the modes are those the loads of its tree name, all of them.
        Each source starts one tree of the derived power forest; `name` (default: the pin) names that tree."""
        per_mode = {}
        try:
            if isinstance(capacity_a, dict):
                per_mode = {str(mode): _finite(amps, f'source capacity in {mode}') for mode, amps in capacity_a.items()}
                if not per_mode or ALL in per_mode:
                    raise PowerError('Source capacity by mode needs named modes')
                capacity_a = max(per_mode.values())
            volts, capacity_a = _finite(volts, 'source volts'), _finite(capacity_a, 'source capacity')
        except PowerError as error:
            raise DesignError(str(error)) from error
        if not isinstance(pin, str) or '.' not in pin:
            raise DesignError("power_source needs a 'REF.PIN' pin")
        source = dict(pin=pin, volts=volts, capacity_a=capacity_a, name=name or pin)
        self._power()['sources'].append(dict(source, capacity_by_mode=per_mode) if per_mode else source)
        return self

    def power_convert(
        self,
        ref: str,
        input: str | int,
        output: str | int,
        *,
        volts: float | None = None,
        efficiency: float | dict[str, float] = 1.0,
        linear: bool = False,
        sources: Sources = None,
        input_limit_a: float | None = None,
    ) -> Self:
        """Declare that current passes through a part from its input pin to its output pin (inside the part,
        not through copper).

        volts: the output voltage of a regulator; None passes the input voltage through (switch, FET, diode,
        fuse, inductor). linear=True sets the efficiency to output/input voltage (a linear regulator draws
        its output current). efficiency may be a {source name: value} table. sources restricts the converter
        to the trees of those sources. input_limit_a caps the current the part draws (a charger's input
        current limit)."""
        try:
            if volts is not None:
                volts = _finite(volts, 'converter volts')
            effs = efficiency.values() if isinstance(efficiency, dict) else [efficiency]
            for e in effs:
                if _finite(e, 'efficiency') > 1:
                    raise PowerError('Efficiency above 1')
        except PowerError as error:
            raise DesignError(str(error)) from error
        self._power()['converters'].append(
            dict(
                ref=ref,
                input=str(input),
                output=str(output),
                volts=volts,
                efficiency=dict(efficiency) if isinstance(efficiency, dict) else float(efficiency),
                linear=bool(linear),
                sources=self._power_sources(sources),
                input_limit_a=None if input_limit_a is None else float(input_limit_a),
            )
        )
        return self

    def power_series(
        self, ref: str, input: str | int = '1', output: str | int = '2', *, sources: Sources = None
    ) -> Self:
        """Declare a two-terminal part in a power path (fuse, inductor, ferrite, shunt): current passes from
        pin `input` to pin `output` at the same voltage."""
        return self.power_convert(ref, input, output, sources=sources)

    def power_load(
        self,
        pin: PinRef,
        amps: float | dict[str, float | tuple[float, float]],
        *,
        peak_a: float | None = None,
        sources: Sources = None,
    ) -> Self:
        """Declare the current drawn at 'REF.PIN': a number of amps (with peak_a if the peak is higher), or
        {mode: amps} or {mode: (continuous, peak)} for loads that differ between operating modes.

        sources restricts the load to the trees of those sources."""
        if not isinstance(pin, str) or '.' not in pin:
            raise DesignError("power_load needs a 'REF.PIN' pin")
        try:
            modes = load_modes(amps, peak_a)
        except PowerError as error:
            raise DesignError(str(error)) from error
        self._power()['loads'].append(dict(pin=pin, modes=modes, sources=self._power_sources(sources)))
        return self

    def power_environment(self, **environment: float) -> Self:
        """Declare the thermal conditions for the copper checks: ambient_c (air inside the enclosure), rise_c
        (allowed copper temperature rise), max_c (copper temperature used for its resistance; also caps the
        rise at max_c - ambient_c), via_plating_mm and margin (fraction of the allowed current kept in
        reserve, e.g. 0.25). Defaults: DEFAULT_ENVIRONMENT."""
        bad = set(environment) - {'ambient_c', 'rise_c', 'max_c', 'via_plating_mm', 'margin'}
        if bad:
            raise DesignError('Unknown power environment fields ' + str(sorted(bad)))
        if not 0 <= environment.get('margin', 0) < 1:
            raise DesignError('Power environment margin must be a fraction in [0, 1)')
        if 'ambient_c' in environment and 'max_c' in environment and environment['max_c'] <= environment['ambient_c']:
            raise DesignError('Power environment max_c must exceed ambient_c')
        self._power()['environment'] = dict(environment)
        return self

    def power_trunk(
        self, net: NetRef, *, amps: float | None = None, diversity: float | None = None, reason: str
    ) -> Self:
        """Declare the current in copper of a power net that several branches share (its trunk).

        Without a declaration the trunk is rated (ampacity, power_width_current) for the sum of the branch
        currents in each mode. amps states the trunk current outright; diversity (0 < d <= 1) scales the sum.
        Neither goes below the largest single branch through that copper. The saved-board check reports when
        a declaration, not the plain sum, decided a result."""
        name = self._net_name(net, 'power_trunk')
        if (amps is None) == (diversity is None) or not reason:
            raise DesignError('power_trunk needs exactly one of amps or diversity and a reason')
        value = amps if amps is not None else diversity
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
            or value <= 0
            or (diversity is not None and value > 1)
        ):
            raise DesignError('power_trunk amps must be positive; diversity must be in (0, 1]')
        trunks = self.intent.setdefault('power_trunks', [])
        if any(t['net'] == name for t in trunks):
            raise DesignError('power_trunk declared twice for ' + name)
        trunks.append(
            dict(
                net=name,
                reason=reason,
                **({'amps': float(amps)} if amps is not None else {'diversity': float(diversity)}),
            )
        )
        return self

    def load_tolerance(
        self,
        pin: PinRef | None = None,
        *,
        net: NetRef | None = None,
        loads_at_v: float | None = None,
        max_drop_v: float,
        reason: str,
        requirement: str | None = None,
        sources: Sources = None,
    ) -> Self:
        """Declare how much voltage the copper from the source may drop, for exactly one of: a pin
        ('REF.PIN'), every power-tree pin on a net, or every load at a nominal voltage.

        The first matching declaration wins; a junction takes the tightest limit of what it feeds. sources
        restricts the limit to the trees of those sources (for example the battery path only). requirement
        names the requirement (declared with check='power-audit') that this limit belongs to. The drop is
        measured on the saved board."""
        if sum(x is not None for x in (pin, net, loads_at_v)) != 1 or not reason or not max_drop_v > 0:
            raise DesignError('load_tolerance needs exactly one selector, a positive limit and a reason')
        entry = dict(
            pin=pin, net=getattr(net, 'name', net), loads_at_v=loads_at_v, max_drop_v=max_drop_v, reason=reason
        )
        if requirement is not None:
            entry['requirement'] = requirement
        if sources is not None:
            entry['sources'] = self._power_sources(sources)
        self.intent['load_tolerances'].append(entry)
        return self

    def power_tree(self) -> Report | None:
        """The power forest derived from the declarations ({'trees': ...}, see derive), or None for a board
        without a power source. Raises DesignError when the declarations do not fit the netlist."""
        try:
            return derive(self)
        except PowerError as error:
            raise DesignError(str(error)) from error

    # -- checks decided at compile time from the netlist --

    def power_capacity_margin(
        self, min_percent: float, *, reason: str, id: str = 'source-capacity', cls: RequirementClass = Hard
    ) -> Self:
        """Require that every power source keeps at least min_percent of its capacity_a spare in every mode."""
        if not 0 <= min_percent < 100:
            raise DesignError('Capacity margin must be a percentage in [0, 100)')
        return self._checked(
            'capacity_margins',
            id,
            cls,
            f'Source demand <= {100 - min_percent:g} % of capacity in every mode',
            'netlist',
            min_percent=float(min_percent),
            reason=reason,
        )

    def pulled(
        self,
        pin: PinRef,
        direction: str,
        *,
        reason: str,
        id: str | None = None,
        cls: RequirementClass = Hard,
        max_ohm: float | None = None,
    ) -> Self:
        """Require a resistor from the net at 'REF.PIN' to a supply ('up') or to ground ('down'), of at most
        max_ohm if given. Supplies and grounds are recognised by the power tree and by net name."""
        if direction not in ('up', 'down'):
            raise DesignError("pulled direction must be 'up' or 'down'")
        self._pin(pin, 'pulled')
        return self._checked(
            'pulled',
            id or f'pulled-{direction}:{pin}',
            cls,
            f'{pin} pulled {direction}: {reason}',
            'netlist',
            pin=pin,
            direction=direction,
            max_ohm=max_ohm,
            reason=reason,
        )

    def limit_resistor(
        self,
        ref: str,
        formula: Callable[[float], float],
        *,
        reason: str,
        load: PinRef | None = None,
        amps: float | None = None,
        tolerance: float = 0.1,
        id: str | None = None,
        cls: RequirementClass = Hard,
    ) -> Self:
        """Require that a current-setting resistor has the right value: formula(ohms) -> amps, applied to the
        value of `ref`, matches the power_load declared at `load` ('REF.PIN'), or the given amps, within
        tolerance (a fraction)."""
        if ref not in self.components:
            raise DesignError('limit_resistor: unknown part ' + ref)
        if (load is None) == (amps is None):
            raise DesignError('limit_resistor needs exactly one of load= (REF.PIN) or amps=')
        if load is not None:
            self._pin(load, 'limit_resistor load')
        ohms = parse_ohms(self.components[ref].value)
        if ohms is None:
            raise DesignError(f'limit_resistor: {ref} value {self.components[ref].value!r} is not a resistance')
        computed = float(formula(ohms))
        return self._checked(
            'limit_resistors',
            id or f'limit:{ref}',
            cls,
            f'{ref} sets the declared current: {reason}',
            'netlist',
            ref=ref,
            ohms=ohms,
            computed_a=computed,
            load=load,
            amps=amps,
            tolerance=float(tolerance),
            reason=reason,
        )

    def rated(
        self,
        pin: PinRef,
        *,
        minimum_v: float,
        maximum_v: float,
        reason: str,
        id: str | None = None,
        cls: RequirementClass = Hard,
    ) -> Self:
        """Require that the power-tree voltage at 'REF.PIN' lies within the part's rated range in every tree."""
        if not minimum_v < maximum_v:
            raise DesignError('rated needs minimum_v < maximum_v')
        self._pin(pin, 'rated')
        return self._checked(
            'rated_pins',
            id or f'rated:{pin}',
            cls,
            f'{pin} within {minimum_v:g}-{maximum_v:g} V: {reason}',
            'netlist',
            pin=pin,
            minimum_v=float(minimum_v),
            maximum_v=float(maximum_v),
            reason=reason,
        )

    def dissipation(
        self,
        ref: str,
        *,
        theta_ja_c_per_w: float,
        max_c: float,
        reason: str,
        id: str | None = None,
        cls: RequirementClass = Hard,
    ) -> Self:
        """Require that a converter stays cool enough: its loss from the power tree (worst mode) times
        theta_ja_c_per_w, added to ambient_c, stays at or below max_c."""
        if ref not in self.components or not theta_ja_c_per_w > 0 or not max_c > 0:
            raise DesignError('dissipation needs a known part, positive theta_ja and max_c')
        return self._checked(
            'dissipation',
            id or f'dissipation:{ref}',
            cls,
            f'{ref} junction <= {max_c:g} C: {reason}',
            'netlist',
            ref=ref,
            theta_ja_c_per_w=float(theta_ja_c_per_w),
            max_c=float(max_c),
            reason=reason,
        )

    # -- checks measured on the saved KiCad board --

    def ampacity(
        self,
        *,
        reason: str,
        id: str = 'ampacity',
        rise_c: float | None = None,
        margin: float | None = None,
        cls: RequirementClass = Hard,
    ) -> Self:
        """Require that every copper branch of the power tree can carry its peak current: track widths and
        vias within the IPC-2221 bound (inner layers carry half the current of outer ones) for the allowed
        rise min(rise_c, max_c - ambient_c), less the margin. Defaults come from power_environment.

        Measured on the saved board; each branch reports the object that limits it, its layer and the
        estimated copper temperature rise at the branch current."""
        if rise_c is not None and not rise_c > 0:
            raise DesignError('ampacity rise_c must be positive')
        if margin is not None and not 0 <= margin < 1:
            raise DesignError('ampacity margin must be a fraction in [0, 1)')
        return self._checked(
            'ampacity',
            id,
            cls,
            f'Power copper within IPC-2221 ampacity: {reason}',
            'power-audit',
            rise_c=rise_c,
            margin=margin,
            reason=reason,
        )

    def power_width(
        self, net: NetRef, min_fraction: float, *, reason: str, id: str | None = None, cls: RequirementClass = Hard
    ) -> Self:
        """Require that at least min_fraction of the net's track length on the saved board is as wide as the
        preferred_width_mm of its route_net declaration."""
        name = self._net_name(net, 'power_width')
        policy = self.routing.get('net_policies', {}).get(name, {})
        if 'preferred_width_mm' not in policy or not 0 < min_fraction <= 1:
            raise DesignError('power_width needs a net with preferred_width_mm and a fraction in (0, 1]')
        return self._checked(
            'power_widths',
            id or f'width:{name}',
            cls,
            f'{name} >= {min_fraction:.0%} of length at {policy["preferred_width_mm"]:g} mm',
            'power-width',
            net=name,
            min_fraction=float(min_fraction),
            reason=reason,
        )

    def power_width_current(
        self,
        net: NetRef,
        min_fraction: float = 0.8,
        *,
        reason: str,
        id: str | None = None,
        cls: RequirementClass = Soft,
    ) -> Self:
        """Require that at least min_fraction of the net's track length that carries power-tree current is
        as wide as that current needs on its layer (IPC-2221 at the ampacity rise and margin; shared trunk
        copper carries the summed branch current). Tracks that carry no branch current are reported, not
        counted. Measured on the saved board."""
        name = self._net_name(net, 'power_width_current')
        if not 0 < min_fraction <= 1:
            raise DesignError('power_width_current needs a fraction in (0, 1]')
        return self._checked(
            'power_width_currents',
            id or f'width-current:{name}',
            cls,
            f'{name} >= {min_fraction:.0%} of on-path length at its current-required width',
            'power-width-current',
            net=name,
            min_fraction=float(min_fraction),
            reason=reason,
        )

    def pin_proximity(
        self,
        id: str,
        a: PinRef,
        b: PinRef,
        *,
        maximum_mm: float,
        target_mm: float = 1.2,
        kind: str = 'decouples',
        weight: float | None = None,
        reason: str,
        cls: RequirementClass = Hard,
    ) -> Self:
        """Require that two pins ('REF.PIN') end up at most maximum_mm apart, and pull them together during
        placement (toward target_mm, as a relate() of the given kind). cls: Hard by default; a datasheet
        recommendation (circuit/support.py, level 'should') declares Soft.

        The pad-centre distance is measured on the saved board; it says nothing about the routed loop
        between the pins. A hard requirement: a board that misses it is still kept for diagnosis."""
        # Default weight 120 / limit in mm: tighter limits pull harder. The placer reads the limit back from
        # the weight (limit = 120 / weight) when it chooses a position for the part.
        if weight is None:
            weight = min(120.0, 120.0 / maximum_mm) if maximum_mm and maximum_mm > 0 else 40
        if (
            not id
            or any(r['id'] == id for r in self.intent['requirements'])
            or not all(math.isfinite(v) for v in (maximum_mm, target_mm, weight))
            or not 0 < target_mm <= maximum_mm
            or weight <= 0
        ):
            raise DesignError('Pin proximity needs a unique id and finite positive distances/weight')
        for endpoint in (a, b):
            ref, sep, pin = endpoint.rpartition('.')
            if (
                not sep
                or ref not in self.components
                or pin not in {p.number for p in self.components[ref].pin_map.values()}
            ):
                raise DesignError('Pin proximity needs explicit known REF.PIN endpoints: ' + endpoint)
        self.relate(kind, a, b, target_mm=target_mm, weight=weight, reason=reason)
        self.intent.setdefault('pin_proximity', []).append(
            dict(id=id, a=a, b=b, maximum_nm=round(maximum_mm * 1e6), reason=reason)
        )
        self.requirement(id, cls, reason, check='pin-proximity')
        return self

    def decouple(
        self,
        pin: PinRef,
        cap: str,
        *,
        maximum_mm: float,
        reason: str,
        id: str | None = None,
        target_mm: float | None = None,
        weight: float | None = None,
    ) -> Self:
        """Require that a decoupling capacitor sits within maximum_mm of the supply pin 'REF.PIN' it serves:
        a pin_proximity between that pin and the capacitor pin on the same net. The capacitor also becomes
        a part owned by the pin's part."""
        ref, _, number = self._pin(pin, 'decouple').rpartition('.')
        if cap not in self.components:
            raise DesignError('decouple: unknown capacitor ' + cap)
        part, net = self.components[ref], None
        for name, p in part.pin_map.items():
            if p.number == number:
                net = part.connections.get(name)
        other = [
            p.number
            for name, p in self.components[cap].pin_map.items()
            if net is not None and self.components[cap].connections.get(name) is net
        ]
        if not other:
            raise DesignError(f'decouple: {cap} shares no net with {pin}')
        # On a shared rail the netlist cannot tell which device a capacitor serves; the declaration can.
        if not any(cap in members for _, members, _ in self.placement_intent['ownership']):
            self.owns(ref, cap)
        kwargs = {} if target_mm is None else dict(target_mm=target_mm)
        # Tighter limits pull harder and get the nearer position (a 3 mm limit gives the default weight 40).
        kwargs['weight'] = weight if weight is not None else min(120.0, 120.0 / maximum_mm)
        return self.pin_proximity(
            id or f'decouple:{pin}',
            pin,
            f'{cap}.{other[0]}',
            maximum_mm=maximum_mm,
            kind='decouples',
            reason=reason,
            **kwargs,
        )

    def diff_pair(
        self,
        a: NetRef,
        b: NetRef,
        *,
        gap_mm: float,
        max_skew_mm: float,
        max_uncoupled_mm: float,
        reason: str,
        id: str | None = None,
        cls: RequirementClass = Hard,
    ) -> Self:
        """Require that two nets are routed as a pair: their length difference stays within max_skew_mm and
        the length where they run apart (farther than 1.5 x gap_mm from the partner on the same layer)
        within max_uncoupled_mm. Measured on the saved board. Also gives both nets the role 'diff_pair'."""
        a, b = self._net_name(a, 'diff_pair'), self._net_name(b, 'diff_pair')
        if a == b or not gap_mm > 0 or not max_skew_mm >= 0 or not max_uncoupled_mm >= 0:
            raise DesignError('diff_pair needs two distinct nets, a positive gap and non-negative limits')
        policies = self.routing.setdefault('net_policies', {})
        for net, partner in ((a, b), (b, a)):
            policy = policies.setdefault(
                net,
                dict(
                    layers=list(self.stackup.to_dict()['routing_layers']),
                    width_mm=self.fabrication.track_width,
                    priority=0,
                ),
            )
            if policy.get('role') not in (None, 'diff_pair') or policy.get('pair') not in (None, partner):
                raise DesignError(f'diff_pair: {net} already has a different role or partner')
            policy.update(role='diff_pair', pair=partner)
        return self._checked(
            'diff_pairs',
            id or f'pair:{a}',
            cls,
            f'{a}/{b} pair: skew <= {max_skew_mm:g} mm, uncoupled <= {max_uncoupled_mm:g} mm',
            'diff-pair',
            a=a,
            b=b,
            gap_nm=round(gap_mm * 1e6),
            max_skew_nm=round(max_skew_mm * 1e6),
            max_uncoupled_nm=round(max_uncoupled_mm * 1e6),
            reason=reason,
        )

    def reference_continuity(
        self,
        nets: NetRef | Iterable[NetRef],
        *,
        max_uncovered_mm: float,
        reason: str,
        id: str | None = None,
        cls: RequirementClass = Hard,
        max_distance_mm: float | None = None,
    ) -> Self:
        """Require that the tracks of these nets run over a filled reference plane on a neighbouring layer,
        except for at most max_uncovered_mm per net (plane splits, cutouts, holes). Measured on the saved
        board.

        max_distance_mm: with a stackup that declares its dielectric thicknesses, only a plane within this
        distance counts (the nearest plane on either side, neighbouring layer or not). In a 1.6 mm 4-layer
        build the two inner layers are about 1 mm apart, the outer layers 0.2 mm from their inner
        neighbour."""
        names = [
            self._net_name(n, 'reference_continuity')
            for n in ([nets] if isinstance(nets, str) or hasattr(nets, 'name') else nets)
        ]
        if not names or not max_uncovered_mm >= 0 or (max_distance_mm is not None and not max_distance_mm > 0):
            raise DesignError(
                'reference_continuity needs nets, a non-negative limit and a positive distance if one is given'
            )
        if max_distance_mm is not None and not self.stackup.to_dict().get('dielectric_mm'):
            raise DesignError('reference_continuity max_distance_mm needs Stackup(dielectric_mm=...)')
        within = '' if max_distance_mm is None else f' within {max_distance_mm:g} mm'
        return self._checked(
            'reference_continuity',
            id or 'reference:' + names[0],
            cls,
            f'{", ".join(names)} over a reference plane{within} (<= {max_uncovered_mm:g} mm uncovered)',
            'plane-reference',
            nets=names,
            max_uncovered_nm=round(max_uncovered_mm * 1e6),
            reason=reason,
            **({} if max_distance_mm is None else dict(max_distance_nm=round(max_distance_mm * 1e6))),
        )

    def impedance(
        self,
        net: NetRef | tuple[NetRef, NetRef],
        *,
        ohms: float,
        tolerance_pct: float = 10.0,
        reason: str,
        min_fraction: float = 0.9,
        id: str | None = None,
        cls: RequirementClass = Hard,
    ) -> Self:
        """Require a characteristic impedance: of a net's tracks, or (net given as (a, b), a pair already
        declared with diff_pair) the differential impedance of the pair, ohms +- tolerance_pct.

        Decided twice. At compile time, from the stackup and the routing rules: on every layer the net may be
        routed on, does the declared width (preferred_width_mm, else width_mm) and, for a pair, its gap give the
        target? A finding that misses states the width that would meet it on each layer. On the saved board: the
        share of the routed length, per layer, whose actual width and spacing over the plane actually under it
        give an impedance in the window must reach min_fraction. Needs Stackup(dielectric_mm=, dielectric_er=);
        without them the rows are unverified and say which field to set."""
        pair = isinstance(net, tuple)
        names = [self._net_name(n, 'impedance') for n in (net if pair else (net,))]
        if pair and (len(names) != 2 or names[0] == names[1]):
            raise DesignError('impedance of a pair takes two distinct nets (a, b)')
        if not (ohms > 0 and 0 < tolerance_pct < 100 and 0 < min_fraction <= 1):
            raise DesignError('impedance needs ohms > 0, tolerance_pct in (0, 100) and min_fraction in (0, 1]')
        if pair and not any({d['a'], d['b']} == set(names) for d in self.intent.get('diff_pairs', [])):
            raise DesignError(f'impedance of {names[0]}/{names[1]}: declare the pair with diff_pair(...) first')
        low, high = ohms * (1 - tolerance_pct / 100), ohms * (1 + tolerance_pct / 100)
        return self._checked(
            'impedances',
            id or 'impedance:' + '/'.join(names),
            cls,
            f'{"/".join(names)} {"differential " if pair else ""}impedance {ohms:g} ohm +- {tolerance_pct:g} % '
            f'({low:.1f}..{high:.1f} ohm) over >= {min_fraction:.0%} of length',
            'impedance',
            nets=names,
            ohms=float(ohms),
            tolerance_pct=float(tolerance_pct),
            min_fraction=float(min_fraction),
            reason=reason,
        )

    def net_class(
        self,
        net: NetRef,
        kind: str,
        *,
        reason: str,
        max_length_mm: float | None = None,
        max_area_mm2: float | None = None,
        max_vias: int | None = None,
        layers: Iterable[Layer] | None = None,
        away_from: dict[NetRef, float] | None = None,
        pair: NetRef | None = None,
        id: str | None = None,
        cls: RequirementClass = Hard,
    ) -> Self:
        """Classify a critical net and limit its routed copper: a switch node, a crystal line, a feedback trace.
        Measured on the saved board (audits.audit_net_classes) and decided in the KiCad check.

        kind: one of NET_CLASS_KINDS; it names the class in reports and in the coverage of classified nets, and
          sets no limit by itself: every limit is stated, from the part's datasheet or reference layout (reason).
        max_length_mm: total track length of the net. max_area_mm2: track copper area (length x width, joints
          counted twice, so it errs large). max_vias: vias on the net. layers: the copper layers its tracks may
          use. away_from: {net: mm}, the least edge-to-edge distance between this net's tracks and that net's on
          the same layer. pair: the partner of a pair; the two nets must have the same number of vias.

        Copper in a filled zone of the net is not measured: a row whose measured copper already exceeds a limit
        fails, otherwise it stays unverified. The router is not told; steer it with route_net (layers, priority)
        and cells."""
        name = self._net_name(net, 'net_class')
        if kind not in NET_CLASS_KINDS:
            raise DesignError(f'net_class kind is one of {", ".join(NET_CLASS_KINDS)}, not {kind!r}')
        limits = dict(max_length_mm=max_length_mm, max_area_mm2=max_area_mm2)
        if any(v is not None and not (math.isfinite(v) and v >= 0) for v in limits.values()) or (
            max_vias is not None and (type(max_vias) is not int or max_vias < 0)
        ):
            raise DesignError('net_class limits are non-negative numbers; max_vias an integer')
        copper = self.stackup.to_dict()['copper_layers']
        allowed = None if layers is None else list(layers)
        if allowed is not None and (not allowed or not set(allowed) <= set(copper)):
            raise DesignError(f'net_class layers are among {", ".join(copper)}')
        distances = {}
        for other, mm in (away_from or {}).items():
            other = self._net_name(other, 'net_class away_from')
            if other == name or not (math.isfinite(mm) and mm > 0):
                raise DesignError('net_class away_from names other nets with positive distances')
            distances[other] = round(mm * 1e6)
        partner = None if pair is None else self._net_name(pair, 'net_class pair')
        if partner == name:
            raise DesignError('net_class pair names another net')
        if all(v is None for v in limits.values()) and max_vias is None and allowed is None and not distances \
                and partner is None:  # fmt: skip
            raise DesignError('net_class needs at least one limit')
        stated = [
            f'length <= {max_length_mm:g} mm' if max_length_mm is not None else '',
            f'area <= {max_area_mm2:g} mm2' if max_area_mm2 is not None else '',
            f'vias <= {max_vias}' if max_vias is not None else '',
            f'on {",".join(allowed)}' if allowed is not None else '',
            *(f'>= {mm / 1e6:g} mm from {n}' for n, mm in distances.items()),
            f'vias as {partner}' if partner else '',
        ]
        return self._checked(
            'critical_nets',
            id or 'net-class:' + name,
            cls,
            f'{name} ({kind}): ' + ', '.join(s for s in stated if s),
            'net-class',
            net=name,
            kind=kind,
            reason=reason,
            **({} if max_length_mm is None else dict(max_length_nm=round(max_length_mm * 1e6))),
            **({} if max_area_mm2 is None else dict(max_area_mm2=float(max_area_mm2))),
            **({} if max_vias is None else dict(max_vias=max_vias)),
            **({} if allowed is None else dict(layers=allowed)),
            **({} if not distances else dict(away_from_nm=distances)),
            **({} if partner is None else dict(pair=partner)),
        )

    def signal_path(
        self,
        name: str,
        a: PinRef,
        b: PinRef,
        *,
        through: Iterable[str] = (),
        reason: str,
        max_length_mm: float | None = None,
        max_vias: int | None = None,
        layers: Iterable[Layer] | None = None,
        source_within_mm: float | None = None,
        sink_within_mm: float | None = None,
        pair: str | None = None,
        max_skew_mm: float | None = None,
        id: str | None = None,
        cls: RequirementClass = Hard,
    ) -> Self:
        """Limit a signal from its driver to its receiver as one path, through the series parts that split it into
        several nets: a termination resistor, a filter, a coupling capacitor. net_class and diff_pair see one net.

        a, b: the driver's and the receiver's pin 'REF.PIN' (for a bidirectional line, a is the end its termination
          belongs to). through: the series parts from a to b, each with pads on exactly two nets; the pins are bound
          before this call.
        max_length_mm, max_vias, layers: of the copper of every net on the path together. All of a net's track
          counts, branches to other pads too, so it errs long.
        source_within_mm: the first series part sits this close to a (a source termination at its driver);
          sink_within_mm: the last one to b (a filter at the input it serves). Each is a pin_proximity, so the placer
          pulls the pair together: rows `<id>:source` and `<id>:sink`.
        pair: the name of the other path of a pair, declared before; both must have the same number of vias, and
          lengths within max_skew_mm where that is given.

        Measured on the saved board (audits.audit_signal_paths). A track end that touches nothing is a stub and
        fails the row whatever the limits. Copper in a filled zone of a net on the path is not measured: the row is
        unverified unless a measured limit already fails."""
        parts, rid = [through] if isinstance(through, str) else list(through), id or f'signal-path:{name}'
        nets, joints = self._series_nets(name, a, b, parts)
        lengths = dict(max_length=max_length_mm, max_skew=max_skew_mm)
        distances = (source_within_mm, sink_within_mm)
        if any(v is not None and not (math.isfinite(v) and v >= 0) for v in lengths.values()) or any(
            v is not None and not (math.isfinite(v) and v > 0) for v in distances
        ) or (max_vias is not None and (type(max_vias) is not int or max_vias < 0)):  # fmt: skip
            raise DesignError('signal_path limits are non-negative numbers, distances positive; max_vias an integer')
        if distances != (None, None) and not parts:
            raise DesignError(f'signal_path {name}: source_within_mm and sink_within_mm place a part of through=')
        copper = self.stackup.to_dict()['copper_layers']
        allowed = None if layers is None else list(layers)
        if allowed is not None and (not allowed or not set(allowed) <= set(copper)):
            raise DesignError(f'signal_path layers are among {", ".join(copper)}')
        declared = [item['name'] for item in self.intent.get('signal_paths', ())]
        if name in declared:
            raise DesignError(f'signal_path {name} is declared twice')
        if pair is not None and pair not in declared:
            raise DesignError(f'signal_path {name}: declare the path {pair!r} before the one that names it as its pair')
        if max_skew_mm is not None and pair is None:
            raise DesignError(f'signal_path {name}: max_skew_mm needs pair=')
        if (max_length_mm, max_vias, allowed, pair, *distances) == (None,) * 6:
            raise DesignError('signal_path needs at least one limit')
        stated = [
            f'length <= {max_length_mm:g} mm' if max_length_mm is not None else '',
            f'vias <= {max_vias}' if max_vias is not None else '',
            f'on {",".join(allowed)}' if allowed is not None else '',
            f'vias as {pair}' if pair else '',
            f'skew <= {max_skew_mm:g} mm' if max_skew_mm is not None else '',
        ]
        self._checked(
            'signal_paths',
            rid,
            cls,
            f'{name}: {a} to {b}'
            + (f' through {", ".join(parts)}' if parts else '')
            + ': '
            + ', '.join([*(s for s in stated if s), 'no stub']),
            'signal-path',
            name=name,
            a=a,
            b=b,
            through=parts,
            nets=nets,
            reason=reason,
            **({} if max_length_mm is None else dict(max_length_nm=round(max_length_mm * 1e6))),
            **({} if max_vias is None else dict(max_vias=max_vias)),
            **({} if allowed is None else dict(layers=allowed)),
            **({} if pair is None else dict(pair=pair)),
            **({} if max_skew_mm is None else dict(max_skew_nm=round(max_skew_mm * 1e6))),
        )
        ends = (
            (('source', a, joints[0][0], source_within_mm), ('sink', b, joints[-1][1], sink_within_mm)) if parts else ()
        )
        for end, pin, joint, mm in ends:
            if mm is not None:
                self.pin_proximity(f'{rid}:{end}', pin, joint, maximum_mm=mm, target_mm=min(1.2, mm), kind='terminates',
                                   reason=f'{name}: {joint} within {mm:g} mm of {pin} ({reason})', cls=cls)  # fmt: skip
        return self

    def plane_path(
        self,
        pins: PinRef | Iterable[PinRef],
        *,
        min_vias: int,
        min_width_mm: float,
        within_mm: float = 2.0,
        reason: str,
        cls: RequirementClass = Hard,
    ) -> Self:
        """Require that each pad reaches the plane of its net through enough copper: the ground pad of a chip or a
        converter, a TVS or a catch diode. A pad on one thin track to one via is connected, so neither KiCad nor the
        audits of rails and signals object to it.

        pins: 'REF.PIN', bound before this call; each gets its own row `plane-path:REF.PIN`.
        min_vias: vias that join a filled zone of the net on another layer; a plated hole of the pad itself counts.
        min_width_mm: of every track and pour strip between the pad and such a via. A via in the pad needs none.
        within_mm: that copper and the via lie this close to the pad's edge.

        Take the numbers from the part's layout section (reason). Measured on the saved board
        (audits.audit_plane_paths); without a filled zone of the net on another layer the row is unverified. The
        router is not told: lay the vias with cell(vias=...) and allow_via_in_pad, or widen the net with route_net."""
        listed = [pins] if isinstance(pins, str) else list(pins)
        if not listed:
            raise DesignError('plane_path needs at least one pin')
        if type(min_vias) is not int or min_vias < 1:
            raise DesignError('plane_path min_vias is an integer of at least 1')
        if not all(math.isfinite(v) and v > 0 for v in (min_width_mm, within_mm)):
            raise DesignError('plane_path min_width_mm and within_mm are positive numbers')
        for pin in listed:
            ref, _, number = self._pin(pin, 'plane_path').rpartition('.')
            part = self.components[ref]
            net = next((part.connections.get(n) for n, p in part.pin_map.items() if p.number == number), None)
            if net is None:
                raise DesignError(f'plane_path: {pin} is on no net: bind the pins of the part first')
            self._checked(
                'plane_paths',
                f'plane-path:{pin}',
                cls,
                f'{pin} reaches the {net.name} plane through at least {min_vias} vias within {within_mm:g} mm, '
                f'on copper at least {min_width_mm:g} mm wide',
                'plane-path',
                pin=pin,
                net=net.name,
                min_vias=min_vias,
                min_width_nm=round(min_width_mm * 1e6),
                within_nm=round(within_mm * 1e6),
                reason=reason,
            )
        return self

    def sense_tap(
        self, pin: PinRef, at: PinRef, *, within_mm: float = 0.5, also: Iterable[PinRef] = (), reason: str,
        cls: RequirementClass = Hard,
    ) -> Self:  # fmt: skip
        """Require that a sense pin has its own copper to the pad where the voltage is to be measured: the feedback pin
        of a converter to its output capacitor, a Kelvin line to its shunt. A track that joins the supply copper earlier
        measures a voltage somewhere else, and carries the current of the others.

        pin: the sense pin; at: the pad it is to join, both on one net. within_mm: copper this close to that pad is the
        joint. also: pins that belong to the sense line (the resistor or capacitor at the sense pin).

        Measured on the saved board (audits.audit_sense_taps): without the joint, the sense pin reaches no other pad of
        the net. The router is not told: lay the track with cell(...) or give the sense line a net of its own, joined
        by a net_tie at the pad."""
        ends = [self._pin(p, 'sense_tap') for p in (pin, at, *also)]
        nets = set()
        for end in ends:
            ref, _, number = end.rpartition('.')
            part = self.components[ref]
            nets.add(next((part.connections.get(n) for n, p in part.pin_map.items() if p.number == number), None))
        if len(nets) != 1 or None in nets or len(set(ends)) != len(ends):
            raise DesignError(f'sense_tap: {", ".join(ends)} are different pins of one net, bound before this call')
        if not (math.isfinite(within_mm) and within_mm > 0):
            raise DesignError('sense_tap within_mm is a positive number')
        net = nets.pop().name
        return self._checked(
            'sense_taps',
            f'sense-tap:{pin}',
            cls,
            f'{pin} has its own copper to {at} on {net}',
            'sense-tap',
            pin=pin,
            at=at,
            also=ends[2:],
            net=net,
            within_nm=round(within_mm * 1e6),
            reason=reason,
        )

    def keep_nets_out(
        self,
        where: str | Sequence[tuple[float, float]],
        nets: Iterable[NetRef],
        *,
        margin_mm: float = 0.0,
        layers: Sequence[Layer] = (),
        reason: str,
        cls: RequirementClass = Hard,
    ) -> Self:
        """Keep the copper of chosen nets out of a region: a switching or battery net from under a sensor, a noisy one
        from an antenna's surroundings. Other nets, a ground plane among them, may cross it.

        where: a part, for the rectangle around its courtyard, which moves with it; or a polygon in board coordinates.
        margin_mm: added around the part. layers: default every copper layer.

        The router lays no track or via of these nets there, and the saved board is checked with its filled zones
        (audits.audit_net_keepouts). The placer is not told: a pad of such a net inside the region is an error of the
        check, not an exception."""
        names = sorted({self._net_name(net, 'keep_nets_out') for net in ([nets] if isinstance(nets, str) else nets)})
        if not names or not reason:
            raise DesignError('keep_nets_out needs nets and reason=')
        if not math.isfinite(margin_mm) or margin_mm < 0:
            raise DesignError('keep_nets_out margin_mm is a number of at least 0')
        regions = sum(item['anchor'] is None for item in self.intent.get('net_keepouts', ()))
        name = where if isinstance(where, str) else f'region-{regions + 1}'
        if isinstance(where, str):
            if where not in self.components:
                raise DesignError(f'keep_nets_out: unknown part {where}')
            part = self.components[where]
            own = sorted({net.name for net in part.connections.values() if net is not None} & set(names))
            if own:
                raise DesignError(f'keep_nets_out: {where} has pads on {", ".join(own)}')
        elif len(where) < 3 or margin_mm:
            raise DesignError('keep_nets_out: a polygon has at least three points and takes no margin')
        id = f'net-keepout:{name}'
        if any(r['id'] == id for r in self.intent['requirements']):
            id += ':' + ','.join(names)
        return self._checked(
            'net_keepouts',
            id,
            cls,
            f'No copper of {", ".join(names)} '
            + (f'under or beside {where}' if isinstance(where, str) else f'in {name}'),
            'net-keepout',
            nets=names,
            anchor=where if isinstance(where, str) else None,
            polygon=None if isinstance(where, str) else [list(map(float, p)) for p in where],
            margin_mm=float(margin_mm),
            layers=list(layers),
            reason=reason,
        )

    # -- faults the designer knows about --

    def risk(
        self,
        id: str,
        severity: str,
        text: str,
        *,
        basis: str = '',
        alternatives: Iterable[str] = (),
        accepted_by: str | None = None,
    ) -> Self:
        """Declare a fault the design is known to have: what happens, in which state, and how bad it is.

        severity: 'critical' (damages the board, what it connects to or a person), 'major' (likely functional failure),
          'moderate' or 'minor'. basis: the calculation or datasheet line behind the grade, required for 'moderate'
          and for an accepted 'major'. alternatives: the designs that would remove the fault, and why each was not
          taken. accepted_by: who decided to live with a 'major' fault.

        A critical fault fails until the design no longer has it. So does a major one, unless a person accepts it with
        a basis and at least one alternative; an agent accepts none. What remains is a Soft row that never passes, so
        every report lists it. A fact nobody has checked yet is a requirement(), not a risk."""
        if severity not in SEVERITIES:
            raise DesignError(f'risk {id}: severity is one of {", ".join(SEVERITIES)}, not {severity!r}')
        others, who = (
            [alternatives] if isinstance(alternatives, str) else list(alternatives),
            (accepted_by or '').strip(),
        )
        if who and severity == 'critical':
            raise DesignError(f'risk {id}: a critical fault is designed out, not accepted')
        if AGENT_NAME.match(who):
            raise DesignError(f'risk {id}: an agent does not accept a fault: change the design, or ask the user')
        if who and severity == 'major' and not (basis and others):
            raise DesignError(f'risk {id}: accepting a major fault takes a basis and the alternatives not taken')
        if severity == 'moderate' and not basis:
            raise DesignError(f'risk {id}: a moderate fault takes a basis: the numbers that keep it from being major')
        return self._checked(
            'risks',
            id,
            Hard if severity == 'critical' or (severity == 'major' and not who) else Soft,
            f'[{severity.capitalize()}] {text}',
            'netlist',
            severity=severity,
            basis=basis,
            alternatives=others,
            accepted_by=who or None,
        )

    # -- copper asked for by current or heat (not checked) --

    def via_current_table(self, rows: Iterable[tuple[float, float, float]], *, reason: str) -> Self:
        """Declare the via size by current, as rows (from_amps, drill_mm, diameter_mm), e.g. [(1.0, 0.4, 0.8)].

        A net whose peak branch current in the power tree is at least from_amps is routed with that via; the
        highest matching row wins and nets below every row keep the board's ordinary via. The current a via
        carries follows its drill, so the drill must grow, not only the pad."""
        table = []
        for amps, drill, diameter in rows:
            if not (math.isfinite(amps) and amps >= 0 and 0 < drill < diameter):
                raise DesignError('via_current_table rows are (from_amps >= 0, drill_mm, diameter_mm > drill_mm)')
            table.append(dict(from_a=float(amps), drill_nm=round(drill * 1e6), diameter_nm=round(diameter * 1e6)))
        self.intent['via_current_table'] = dict(rows=sorted(table, key=lambda r: r['from_a']), reason=reason)
        return self

    def heat_spreader(
        self, ref: str, pin: str | int, *, size_mm: float, layers: Sequence[Layer] = ('F.Cu',), reason: str
    ) -> Self:
        """Declare heat-spreading copper for a part: a filled zone on the net of `pin`, a square of size_mm
        centred on the part wherever it is placed, on the given layers, connected solidly to its pads.

        Best effort: it is added when the board is exported and filled by KiCad around the copper that is
        already there, so it never blocks routing and gets whatever area is left."""
        self._pin(f'{ref}.{pin}', 'heat_spreader')
        if not size_mm > 0 or not layers:
            raise DesignError('heat_spreader needs a positive size and at least one layer')
        self.intent.setdefault('heat_spreaders', []).append(
            dict(ref=ref, pin=str(pin), half_nm=round(size_mm * 5e5), layers=list(layers), reason=reason)
        )
        return self

    # -- helpers --

    def _checked(self, key, id, cls, text, check, **params):
        """Record a checked annotation: its parameters under intent[key] and its requirement with the
        checker that decides it."""
        if not id or any(r['id'] == id for r in self.intent['requirements']):
            raise DesignError('Checked annotation needs a unique requirement id: ' + str(id))
        if cls not in CLASSES:
            raise DesignError('Requirement class must be one of ' + str(CLASSES))
        self.intent.setdefault(key, []).append(dict(id=id, **params))
        self.requirement(id, cls, text, check=check)
        return self

    def _series_nets(self, name, a, b, parts):
        """([net], [(pad towards a, pad towards b) per part]) from pin a to pin b through the series parts."""

        def net_of(pin):
            ref, _, number = self._pin(pin, 'signal_path').rpartition('.')
            part = self.components[ref]
            found = next((part.connections.get(n) for n, p in part.pin_map.items() if p.number == number), None)
            if found is None:
                raise DesignError(f'signal_path {name}: {pin} is on no net: bind the pins of the path first')
            return found.name

        nets, joints = [net_of(a)], []
        for ref in parts:
            if ref not in self.components:
                raise DesignError(f'signal_path {name}: unknown part {ref}')
            part, on = self.components[ref], defaultdict(list)
            for pin, net in part.connections.items():
                if net is not None:
                    on[net.name].append(part.pin_map[pin].number)
            if len(on) != 2 or nets[-1] not in on:
                raise DesignError(f'signal_path {name}: {ref} is on {", ".join(sorted(on)) or "no net"}: a series part '
                                  f'joins {nets[-1]} to one other net')  # fmt: skip
            far = next(net for net in on if net != nets[-1])
            joints.append((f'{ref}.{on[nets[-1]][0]}', f'{ref}.{on[far][0]}'))
            nets.append(far)
        if net_of(b) != nets[-1]:
            raise DesignError(f'signal_path {name}: {b} is on {net_of(b)}, and the path from {a} ends on {nets[-1]}: '
                              'name every series part in through=, in order')  # fmt: skip
        return nets, joints

    def _power(self):
        """The power declarations of the board, created on first use."""
        return self.intent.setdefault('power', dict(sources=[], converters=[], loads=[], environment=None))

    @staticmethod
    def _power_sources(sources):
        """A `sources=` argument as a list of source names, or None for every source."""
        if sources is None:
            return None
        sources = [sources] if isinstance(sources, str) else list(sources)
        if not sources or not all(isinstance(s, str) and s for s in sources):
            raise DesignError('sources must name declared power sources')
        return sources


# ---- Part 2: the derived power forest ----
#
# Each power source starts one tree. From a pad the walk takes the pad's net and adds a copper branch to every
# pad on it that matters: pads with a load, inputs of converters active in this tree, and further pads of those
# parts (and of the part the walk came from) on the same net, such as the four supply pins of a USB-C
# receptacle or paired pins of an IC. Decoupling capacitors and pull-ups carry no load current and are left
# out. A converter input continues through a converter branch (inside the part, not copper) to the net of its
# output. Voltages follow the walk: a converter without volts passes its input voltage through.
#
# The result has the same {'trees': {...}} shape as a recorded power-tree file (Board.frozen, section
# 'routing'), so the router (branch currents for copper sizing) and the saved-board checks (voltage drop,
# ampacity) read either one. Everything is checked while deriving: unknown pins, unconnected pins, a net
# reached twice in one tree (a loop), and declarations that no tree reaches.

ALL = '*'  # a load declared without modes applies to every mode of its tree
DEFAULT_ENVIRONMENT: dict[str, float] = dict(ambient_c=40, rise_c=20, max_c=60, via_plating_mm=0.012, margin=0.0)


class PowerError(ValueError):
    """Power declarations that are invalid or do not fit the netlist; Board methods re-raise it as DesignError."""


def derive(board: Board) -> Report | None:
    """{'trees': {source name: {modes, nominal_v, environment, nodes, branches}}} from the power declarations
    of a board and its netlist, or None when the board declares no power source."""
    power = board.intent.get('power')
    if not power or not power.get('sources'):
        return None
    _check_source_names(power)
    pad_net, net_pads = _pad_nets(board)
    sources, converters, loads = _resolve_power(board, power, pad_net)
    layers_for = _layer_lookup(board)
    environment = dict(DEFAULT_ENVIRONMENT, **(power.get('environment') or {}))
    reached_loads, reached_converters = set(), set()
    trees = {}
    for source in sources:
        walk = _TreeWalk(source['name'], loads, converters, pad_net, net_pads, layers_for)
        by_mode = {k: source[k] for k in ('capacity_by_mode',) if k in source}
        walk.add_node(source['key'], 'source', capacity_a=source['capacity_a'], **by_mode)
        walk.expand(source['key'], source['volts'])
        trees[source['name']] = walk.tree(source['volts'], environment, by_mode.get('capacity_by_mode', ()))
        reached_loads |= walk.reached_loads
        reached_converters |= walk.reached_converters
    missing = [loads[i]['pin'] for i in range(len(loads)) if i not in reached_loads]
    if missing:
        raise PowerError('Power loads not reached by any source: ' + ', '.join(missing))
    missing = [f'{c["ref"]}.{c["input"]}' for i, c in enumerate(converters) if i not in reached_converters]
    if missing:
        raise PowerError('Power converters not reached by any source: ' + ', '.join(missing))
    return dict(trees=trees)


def load_modes(
    amps: float | dict[str, float | tuple[float, float]], peak_a: float | None = None
) -> dict[str, dict[str, float]]:
    """The current of a power_load as {mode: {continuous_a, peak_a}}.

    amps: a number (every mode; stored under the key ALL), or {mode: number | (continuous, peak)}."""
    if isinstance(amps, dict):
        if not amps:
            raise PowerError('Empty load mode table')
        out = {}
        for mode, value in amps.items():
            if not isinstance(mode, str) or not mode or mode == ALL:
                raise PowerError('Load modes must be named')
            cont, peak = value if isinstance(value, (tuple, list)) else (value, value)
            cont, peak = _finite(cont, 'load current', False), _finite(peak, 'peak current', False)
            if peak < cont:
                raise PowerError('Peak load current below continuous')
            out[mode] = dict(continuous_a=cont, peak_a=peak)
        if peak_a is not None:
            raise PowerError('peak_a applies only to a single-mode load')
        return out
    cont = _finite(amps, 'load current', False)
    peak = cont if peak_a is None else _finite(peak_a, 'peak current', False)
    if peak < cont:
        raise PowerError('Peak load current below continuous')
    return {ALL: dict(continuous_a=cont, peak_a=peak)}


def _check_source_names(power):
    """Source names are unique, and every `sources=` restriction names a declared source."""
    names = [s['name'] for s in power['sources']]
    if len(set(names)) != len(names):
        raise PowerError('Duplicate power source name')
    known = set(names)
    for kind in ('converters', 'loads'):
        for item in power.get(kind, []):
            unknown = set(item['sources'] or ()) - known
            if unknown:
                raise PowerError(
                    f'{item["pin"] if kind == "loads" else item["ref"]}: unknown power sources {sorted(unknown)}'
                )


def _pad_nets(board):
    """({(ref, pad number): net name}, {net name: [(ref, pad number), ...]}) of the bound pins; a pad that
    several logical pins share is listed once, with its first binding."""
    net_pads = defaultdict(list)
    pad_net = {}
    for ref, part in board.components.items():
        for name, net in part.connections.items():
            if net is None:
                continue
            number = part.pin_map[name].number
            key = (ref, number)
            if key not in pad_net:
                pad_net[key] = net.name
                net_pads[net.name].append(key)
    return pad_net, net_pads


def _resolve_power(board, power, pad_net):
    """The declared sources, converters and loads with their pins resolved to connected pads (ref, number)."""

    def resolve(ref, pin, what):
        if ref not in board.components:
            raise PowerError(f'{what}: unknown part {ref}')
        part = board.components[ref]
        numbers = {p.number for p in part.pin_map.values()}
        if pin in part.pin_map:
            pin = part.pin_map[pin].number
        if pin not in numbers:
            raise PowerError(f'{what}: unknown pin {ref}.{pin}')
        if (ref, pin) not in pad_net:
            raise PowerError(f'{what}: {ref}.{pin} is not connected to a net')
        return (ref, pin)

    sources = [dict(s, key=resolve(*s['pin'].rsplit('.', 1), 'power source')) for s in power['sources']]
    converters = [
        dict(
            c,
            input_key=resolve(c['ref'], c['input'], 'power converter'),
            output_key=resolve(c['ref'], c['output'], 'power converter'),
        )
        for c in power.get('converters', [])
    ]
    loads = [dict(l, key=resolve(*l['pin'].rsplit('.', 1), 'power load')) for l in power.get('loads', [])]
    for c in converters:
        if c['input_key'] == c['output_key'] or pad_net[c['input_key']] == pad_net[c['output_key']]:
            raise PowerError(f'{c["ref"]}: converter input and output must be on different nets')
    return sources, converters, loads


def _layer_lookup(board):
    """A function net name -> the layers its copper may use (its route_net layers, else every routing layer)."""
    policies = board.routing.get('net_policies', {})
    all_layers = list(board.stackup.to_dict()['routing_layers'])

    def layers_for(net):
        if net in policies and policies[net].get('layers'):
            return list(policies[net]['layers'])
        return all_layers

    return layers_for


class _TreeWalk:
    """The walk of one source through the netlist, collecting the nodes and branches of its tree."""

    def __init__(self, name, loads, converters, pad_net, net_pads, layers_for):
        """Select the loads and converters that take part in the tree of the source `name`."""
        self.name, self.loads, self.converters = name, loads, converters
        self.pad_net, self.net_pads, self.layers_for = pad_net, net_pads, layers_for
        self.my_loads = defaultdict(list)  # pad -> indexes of the loads there that are active in this tree
        for i, load in enumerate(loads):
            if _active(load, name):
                self.my_loads[load['key']].append(i)
        self.my_inputs = {}  # converter input pad -> index of the converter active in this tree
        for i, c in enumerate(converters):
            if _active(c, name):
                if c['input_key'] in self.my_inputs:
                    raise PowerError(f'{name}: two converters share input {c["ref"]}.{c["input"]}')
                self.my_inputs[c['input_key']] = i
        self.nodes, self.branches, self.visited_nets = {}, [], set()
        self.reached_loads, self.reached_converters = set(), set()

    def add_node(self, key, kind, **extra):
        """Add the pad `key` as a node, with the summed loads declared at it."""
        nid = _node_id(key)
        if nid in self.nodes:
            raise PowerError(f'{self.name}: pad {nid} reached twice (power loop or shared node)')
        node = dict(id=nid, kind=kind, pin=dict(ref=key[0], pin=key[1]), **extra)
        if key in self.my_loads:
            modes = {}
            for i in self.my_loads[key]:
                for mode, value in self.loads[i]['modes'].items():
                    cur = modes.setdefault(mode, dict(continuous_a=0.0, peak_a=0.0))
                    cur['continuous_a'] += value['continuous_a']
                    cur['peak_a'] += value['peak_a']
                self.reached_loads.add(i)
            if kind != 'source':
                node['kind'] = 'load'
            node['loads'] = modes
        self.nodes[nid] = node

    def expand(self, entry, volts):
        """Follow the net of the pad `entry`, which is already a node: add the pads on it that matter, each
        with a copper branch, and continue through every converter whose input is among them."""
        net = self.pad_net[entry]
        if net in self.visited_nets:
            raise PowerError(f'{self.name}: net {net} reached twice (power loop)')
        self.visited_nets.add(net)
        members = self.net_pads[net]
        wanted = lambda k: k in self.my_loads or k in self.my_inputs
        parts_here = {entry[0]} | {k[0] for k in members if wanted(k)}
        relevant = [k for k in members if k != entry and (wanted(k) or k[0] in parts_here)]
        # Further pads of a part hang off that part's first pad here (or off the entry, for the entry's part).
        anchor = {entry[0]: entry}
        ordered = sorted(relevant, key=lambda k: (not wanted(k), k))
        for key in ordered:
            parent = anchor.get(key[0], entry)
            self.add_node(key, 'junction')
            self.branches.append(
                dict(
                    id=f'{_node_id(parent)}->{_node_id(key)}',
                    **{'from': _node_id(parent), 'to': _node_id(key)},
                    layers=self.layers_for(self.pad_net[parent]),
                )
            )
            anchor.setdefault(key[0], key)
        for key in [entry] + ordered:
            if key in self.my_inputs:
                self.convert(key, volts)

    def convert(self, key, volts):
        """Cross the converter whose input is the pad `key` and follow the net of its output."""
        index = self.my_inputs[key]
        c = self.converters[index]
        self.reached_converters.add(index)
        vin = volts
        vout = vin if c['volts'] is None else c['volts']
        eff = c['efficiency']
        if isinstance(eff, dict):
            if self.name not in eff:
                raise PowerError(f'{c["ref"]}: no efficiency for source {self.name}')
            eff = eff[self.name]
        if c['linear']:
            eff = vout / vin
        out = c['output_key']
        self.add_node(out, 'junction')
        self.branches.append(
            dict(
                id=f'{_node_id(key)}=>{_node_id(out)}',
                **{'from': _node_id(key), 'to': _node_id(out)},
                kind='converter',
                input_v=vin,
                output_v=vout,
                efficiency=eff,
                **({'input_limit_a': c['input_limit_a']} if c.get('input_limit_a') is not None else {}),
            )
        )
        self.expand(out, vout)

    def tree(self, volts, environment, capacity_modes=()):
        """The finished tree. Loads declared without modes are added to every mode ('rated' if none is named, or the
        modes the capacity of the source names)."""
        named = {m for n in self.nodes.values() for m in n.get('loads', {})} - {ALL}
        if capacity_modes and named and named != set(capacity_modes):
            raise PowerError(f'Source {self.name}: capacity_a is given for {", ".join(sorted(capacity_modes))}, but its '
                             f'loads name {", ".join(sorted(named))}')  # fmt: skip
        modes = sorted(named or capacity_modes) or ['rated']
        for n in self.nodes.values():
            if 'loads' in n:
                every = n['loads'].pop(ALL, dict(continuous_a=0.0, peak_a=0.0))
                for m in modes:
                    cur = n['loads'].setdefault(m, dict(continuous_a=0.0, peak_a=0.0))
                    cur['continuous_a'] += every['continuous_a']
                    cur['peak_a'] += every['peak_a']
        return dict(
            modes=modes,
            nominal_v=volts,
            environment=environment,
            nodes=list(self.nodes.values()),
            branches=self.branches,
        )


def _node_id(key):
    """'REF.PIN' of a pad (ref, pad number): the id of its node."""
    return f'{key[0]}.{key[1]}'


def _active(item, source):
    """Whether a load or converter takes part in the tree of this source."""
    return item['sources'] is None or source in item['sources']


def _finite(value, name, positive=True):
    """`value` as a float if it is a finite number that is positive (or, with positive=False, not negative)."""
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value < 0
        or (positive and value == 0)
    ):
        raise PowerError(f'Invalid {name}: {value!r}')
    return float(value)


# ---- Part 3: compile-time netlist verdicts ----
#
# The compiler calls findings() and records its rows; a requirement with check='netlist' takes its verdict from
# the row with its id. Each row is {id, status, reason, evidence} with status 'pass', 'fail' or 'unverified'
# (the facts needed for a verdict are missing, for example no power tree). NETLIST_CHECKS, below the verdict
# functions, lists which function decides which annotation.


def findings(board: Board, tree: Report | None) -> list[Report]:
    """The verdict rows of everything decided from the netlist: parts with functions, integrated components
    and circuit expectations (computed by their own modules), then the annotations in NETLIST_CHECKS.

    tree: the derived power forest (Board.power_tree()) or None."""
    from pcbdc.functions import findings as function_findings

    rows = function_findings(board)
    from pcbdc.components import findings as component_findings

    rows += component_findings(board)
    from pcbdc.circuit import findings as circuit_findings

    rows += circuit_findings(board)
    facts = _facts(board, tree)
    for key, verdict in NETLIST_CHECKS:
        for item in board.intent.get(key, []):
            status, reason, evidence = verdict(item, facts)
            rows.append(dict(id=item['id'], status=status, reason=reason, evidence=evidence))
    return rows


def parse_ohms(value: object) -> float | None:
    """'22k' -> 22000.0, '4R7' -> 4.7, '0R' -> 0.0, '1M' -> 1e6; None for values that are no resistance
    ('100nF')."""
    text = str(value).split()[0].replace('Ω', 'R').replace('ohm', 'R').upper() if str(value).strip() else ''
    m = re.fullmatch(r'(\d+(?:\.\d+)?)([RKMG]?)(\d*)', text)
    if not m or (m.group(3) and m.group(2) == ''):
        return None
    whole, unit, frac = m.groups()
    number = float(whole + ('.' + frac if frac else ''))
    return number * _UNITS[unit]


_UNITS = {'': 1.0, 'R': 1.0, 'K': 1e3, 'M': 1e6, 'G': 1e9}
# Net names that pulled() takes for a supply or for ground when the power tree does not say.
_SUPPLY = re.compile(r'(^|[:_])(\d+V\d*|3V3\w*|5V\w*|VCC\w*|VDD\w*|VSYS\w*|\w*VBUS\w*|\w*_AON)$', re.I)
_GROUND = re.compile(r'(^|[:_])(A|P|D)?GND\d*$', re.I)


@dataclass
class _Facts:
    """What the verdict functions read: the board, its netlist and the power forest with its currents."""

    board: object
    pad_net: dict  # (ref, pad number) -> net name
    members: dict  # net name -> [(ref, pad number)]
    trees: dict  # source name -> tree of the power forest
    flows: dict  # source name -> (nodes, incoming, voltage, currents per mode), see _forest_flows
    tree_nets: set  # names of the nets that carry a power-tree node


def _facts(board, tree):
    """The netlist of the board and the currents of its power forest (`tree`, or None), read once."""
    pad_net, members = _netlist(board)
    trees = (tree or {}).get('trees', {})
    tree_nets = {
        pad_net[(n['pin']['ref'], n['pin']['pin'])]
        for forest in trees.values()
        for n in forest['nodes']
        if (n['pin']['ref'], n['pin']['pin']) in pad_net
    }
    flows = {name: _forest_flows(forest) for name, forest in trees.items()}
    return _Facts(board, pad_net, members, trees, flows, tree_nets)


def _capacity_margin(item, f):
    """power_capacity_margin: the demand at every source in every mode against its capacity."""
    worst = []
    for name in f.trees:
        nodes, _, _, modes = f.flows[name]
        root = next(k for k, n in nodes.items() if n['kind'] == 'source')
        for mode, current in modes.items():
            cap = nodes[root].get('capacity_by_mode', {}).get(mode, nodes[root]['capacity_a'])
            worst.append(
                dict(
                    tree=name,
                    mode=mode,
                    demand_a=round(current[root], 3),
                    capacity_a=cap,
                    margin_percent=round(100 * (1 - current[root] / cap), 1),
                )
            )
    if not worst:
        return 'unverified', 'No derived power tree', dict(cases=[])
    low = [w for w in worst if w['margin_percent'] < item['min_percent']]
    return (
        'fail' if low else 'pass',
        f'Minimum margin {min(w["margin_percent"] for w in worst):g} % vs {item["min_percent"]:g} % required',
        dict(cases=worst),
    )


def _pulled(item, f):
    """pulled: a two-pin resistor from the pin's net to a supply (up) or to ground (down)."""
    ref, _, number = item['pin'].rpartition('.')
    net = f.pad_net.get((ref, number))
    found = []
    if net is not None:
        for other_ref, other_pin in f.members[net]:
            part = f.board.components[other_ref]
            ohms = parse_ohms(part.value)
            if ohms is None or len(part.pin_map) != 2:
                continue
            far = [f.pad_net.get((other_ref, p.number)) for p in part.pin_map.values() if p.number != other_pin]
            target = far[0] if far else None
            if target is None:
                continue
            is_ground = bool(_GROUND.search(target))
            is_supply = target in f.tree_nets and not is_ground or bool(_SUPPLY.search(target))
            if (item['direction'] == 'down' and is_ground) or (item['direction'] == 'up' and is_supply):
                if item.get('max_ohm') is None or ohms <= item['max_ohm']:
                    found.append(dict(ref=other_ref, ohms=ohms, to=target))
    return (
        'pass' if found else ('unverified' if net is None else 'fail'),
        f'{item["pin"]} on {net}: '
        + (
            ', '.join(f'{r["ref"]} {r["ohms"]:g} R to {r["to"]}' for r in found)
            or f'no pull-{item["direction"]} resistor found'
        ),
        dict(net=net, resistors=found),
    )


def _limit_resistor(item, f):
    """limit_resistor: the current the resistor sets against the declared load current (or the given amps)."""
    declared = item.get('amps')
    if item.get('load') is not None:
        declared = max(
            (
                max(v['continuous_a'], v['peak_a'])
                for l in f.board.intent.get('power', {}).get('loads', [])
                if l['pin'] == item['load']
                for v in l['modes'].values()
            ),
            default=None,
        )
    if declared is None:
        return 'unverified', f'No power_load declared at {item["load"]}', dict(computed_a=item['computed_a'])
    error = abs(item['computed_a'] - declared) / declared if declared else abs(item['computed_a'])
    return (
        'pass' if error <= item['tolerance'] else 'fail',
        f'{item["ref"]} {item["ohms"]:g} R -> {item["computed_a"]:.3g} A vs declared {declared:.3g} A ({error:.1%})',
        dict(ohms=item['ohms'], computed_a=item['computed_a'], declared_a=declared, error=error),
    )


def _rated(item, f):
    """rated: the voltage of the pin in every power tree against its rated range."""
    ref, _, number = item['pin'].rpartition('.')
    seen = []
    for name, (nodes, _, voltage, _) in f.flows.items():
        key = f'{ref}.{number}'
        if key in nodes:
            seen.append(dict(tree=name, volts=voltage[key]))
        else:  # not a node itself: any node on the same net gives the voltage of the net
            net = f.pad_net.get((ref, number))
            for k, n in nodes.items():
                if f.pad_net.get((n['pin']['ref'], n['pin']['pin'])) == net:
                    seen.append(dict(tree=name, volts=voltage[k]))
                    break
    if not seen:
        return 'unverified', f'{item["pin"]} is not on any power-tree net', dict(trees=[])
    bad = [s for s in seen if not item['minimum_v'] <= s['volts'] <= item['maximum_v']]
    return (
        'fail' if bad else 'pass',
        f'{item["pin"]} sees '
        + ', '.join(f'{s["volts"]:g} V ({s["tree"]})' for s in seen)
        + f' vs rated {item["minimum_v"]:g}-{item["maximum_v"]:g} V',
        dict(trees=seen),
    )


def _dissipation(item, f):
    """dissipation: the loss of the converter in every tree and mode, as a junction temperature."""
    cases = []
    for name, forest in f.trees.items():
        nodes, incoming, voltage, modes = f.flows[name]
        ambient = forest.get('environment', {}).get('ambient_c', 40)
        for b in forest['branches']:
            if b.get('kind') != 'converter' or nodes[b['to']]['pin']['ref'] != item['ref']:
                continue
            for mode, current in modes.items():
                out = current[b['to']]
                loss = out * b['output_v'] * (1 / b.get('efficiency', 1) - 1)
                cases.append(
                    dict(
                        tree=name,
                        mode=mode,
                        output_a=round(out, 3),
                        loss_w=round(loss, 3),
                        junction_c=round(ambient + loss * item['theta_ja_c_per_w'], 1),
                    )
                )
    if not cases:
        return 'unverified', f'{item["ref"]} is not a power-tree converter', dict(cases=[])
    worst = max(cases, key=lambda c: c['junction_c'])
    return (
        'fail' if worst['junction_c'] > item['max_c'] else 'pass',
        f'{item["ref"]} worst {worst["loss_w"]:g} W -> {worst["junction_c"]:g} C ({worst["tree"]}/{worst["mode"]})'
        f' vs {item["max_c"]:g} C',
        dict(cases=cases),
    )


def _impedance(item, f):
    """impedance: on every layer the net may use, the line its declared width (and pair gap) forms with the
    nearest declared planes, against the window; a miss names the width that meets the target on each layer."""
    from pcbdc.transmission import line_on, missing, stack_of, width_for

    board = f.board
    stack = stack_of(board.stackup.to_dict())
    lacking = missing(stack)
    if lacking:
        return 'unverified', f'{"/".join(item["nets"])}: {lacking}', dict(layers=[])
    net = item['nets'][0]
    policy = board.routing.get('net_policies', {}).get(net, {})
    width = policy.get('preferred_width_mm') or policy.get('width_mm') or board.fabrication.track_width
    gap = None
    if len(item['nets']) == 2:
        pair = next(d for d in board.intent['diff_pairs'] if {d['a'], d['b']} == set(item['nets']))
        gap = pair['gap_nm'] / 1e6
    low, high = item['ohms'] * (1 - item['tolerance_pct'] / 100), item['ohms'] * (1 + item['tolerance_pct'] / 100)
    names, planes = stack['layers'], board.physical.get('planes', [])
    reserved = {p['layer'] for p in planes if p.get('reserve_layer', True)}
    plane_layers = sorted({names.index(p['layer']) for p in planes})
    routed = board.stackup.to_dict()['routing_layers']
    layers = [l for l in policy.get('layers', routed) if l in routed and l not in reserved]
    cases = []
    for layer in layers:
        i = names.index(layer)
        above = max((j for j in plane_layers if j < i), default=None)
        below = min((j for j in plane_layers if j > i), default=None)
        line = line_on(stack, i, above, below, width, gap)
        status = _window(line, low, high)
        case = dict(layer=layer, status=status, width_mm=width, gap_mm=gap, **_line_words(line))
        if status != 'pass':
            case['width_for_target_mm'] = width_for(
                item['ohms'], stack, i, above, below, gap=gap, low=board.fabrication.track_width
            )
        cases.append(case)
    if not cases:
        return 'unverified', f'{net}: no routing layer left for it', dict(layers=[])
    status = 'fail' if any(c['status'] == 'fail' for c in cases) else (
        'unverified' if any(c['status'] != 'pass' for c in cases) else 'pass'
    )  # fmt: skip
    words = '; '.join(_impedance_words(c, gap, board.fabrication.track_width) for c in cases)
    target = f'{item["ohms"]:g} ohm ({low:.1f}..{high:.1f})'
    return status, f'{"/".join(item["nets"])} target {target}: {words}', dict(layers=cases, window=[low, high])


def _window(line, low, high):
    """pass when the line's whole range lies in low..high, fail when none of it does, else unverified."""
    if not line.valid:
        return 'unverified'
    if low <= line.low and line.high <= high:
        return 'pass'
    return 'fail' if line.high < low or line.low > high else 'unverified'


def _line_words(line):
    if not line.valid:
        return dict(reason=line.reason, model=line.model)
    return dict(
        z0=round(line.z0, 2),
        range=[round(line.low, 2), round(line.high, 2)],
        er_eff=round(line.er_eff, 3),
        delay_ps_per_mm=round(line.delay_s_per_m * 1e9, 3),
        model=line.model,
        notes=list(line.notes),
    )


def _impedance_words(case, gap, minimum):
    at = f'{case["layer"]} at {case["width_mm"]:g} mm' + (f' / gap {gap:g} mm' if gap else '')
    if 'z0' not in case:
        return f'{at}: {case["reason"]}'
    said = f'{at}: {case["z0"]:.1f} ohm ({case["range"][0]:.1f}..{case["range"][1]:.1f}, {case["model"]})'
    if case['status'] == 'pass':
        return said
    if case['status'] == 'unverified':
        said += ' straddles the window edge'
    found = case.get('width_for_target_mm')
    if found is None:
        return said + f'; no width from {minimum:g} mm' + (f' at gap {gap:g} mm' if gap else '') + ' gives the target'
    return said + f'; {found:.3g} mm would give the target' + (f' at gap {gap:g} mm' if gap else '')


def _risk(item, f):
    """risk: a fault stays open until the design loses it; a person may accept a major one (Annotations.risk)."""
    evidence = {k: item[k] for k in ('severity', 'basis', 'alternatives', 'accepted_by')}
    considered = f'; not taken: {"; ".join(item["alternatives"])}' if item['alternatives'] else ''
    if item['accepted_by']:
        return 'unverified', f'accepted by {item["accepted_by"]}: {item["basis"]}{considered}', evidence
    if item['severity'] in ('critical', 'major'):
        remedy = 'change the design so that it cannot happen' + (
            ''
            if item['severity'] == 'critical'
            else ', or have the user accept it (accepted_by=, basis=, alternatives=)'
        )
        return 'fail', f'a known {item["severity"]} fault is open: {remedy}{considered}', evidence
    return 'unverified', f'a known {item["severity"]} fault: {item["basis"] or "recorded"}{considered}', evidence


# (key of the annotation's parameters in board.intent, the function that decides it), in the order of the rows.
NETLIST_CHECKS: list[tuple[str, Callable[[Report, _Facts], tuple[str, str, Report]]]] = [
    ('capacity_margins', _capacity_margin),
    ('pulled', _pulled),
    ('limit_resistors', _limit_resistor),
    ('rated_pins', _rated),
    ('dissipation', _dissipation),
    ('impedances', _impedance),
    ('risks', _risk),
]


def _netlist(board):
    """({(ref, pad number): net name}, {net name: [(ref, pad number), ...]}) of the bound pins; where two
    logical pins share a pad number the last binding counts."""
    pad_net, members = {}, defaultdict(list)
    for ref, part in board.components.items():
        for name, net in part.connections.items():
            if net is None:
                continue
            number = part.pin_map[name].number
            pad_net[(ref, number)] = net.name
            members[net.name].append((ref, number))
    return pad_net, members


def _forest_flows(forest):
    """(nodes by id, incoming branch by node, voltage by node, {mode: current by node}) of one power tree.

    The current of a node is the peak demand at and below it, in amps, as the saved-board check computes it."""
    nodes = {n['id']: n for n in forest['nodes']}
    children, incoming = defaultdict(list), {}
    for b in forest['branches']:
        children[b['from']].append(b)
        incoming[b['to']] = b
    voltage = {}

    def volts(key):
        if key not in voltage:
            b = incoming.get(key)
            voltage[key] = (
                forest['nominal_v']
                if b is None
                else (b['output_v'] if b.get('kind') == 'converter' else volts(b['from']))
            )
        return voltage[key]

    for key in nodes:
        volts(key)
    flows = {}
    for mode in forest['modes']:
        memo = {}

        def demand(key):
            if key not in memo:
                load = nodes[key].get('loads', {}).get(mode, {})
                total = max(load.get('peak_a', 0), load.get('continuous_a', 0))
                for b in children[key]:
                    value = demand(b['to'])
                    if b.get('kind') == 'converter':
                        value *= b['output_v'] / (b['input_v'] * b.get('efficiency', 1))
                        # A converter with an input current limit (a charger) draws no more than that; the
                        # rest of its load is supplied elsewhere or throttled.
                        if b.get('input_limit_a') is not None:
                            value = min(value, b['input_limit_a'])
                    total += value
                memo[key] = total
            return memo[key]

        for key in nodes:
            demand(key)
        flows[mode] = dict(memo)
    return nodes, incoming, voltage, flows


# ---- Part 4: power-budget minima the compiler writes into the design ----
#
# Pure functions of the compiled design: the compiler (set_trunk_minimums, set_branch_currents) writes their
# results into the design, and the run report repeats them as tables.


def _design(design):
    import json
    from pathlib import Path

    return design if isinstance(design, dict) else json.loads((Path(design) / 'design.json').read_text())


def _intent(design):
    import json

    return json.loads(_design(design)['intent_json'])


TRUNK_MIN_STEP_NM = 10_000  # derived minima are rounded up to 0.01 mm


def trunk_minimums(design, explicit=None):
    """Per-net, per-allowed-layer minimum width for copper outside pad necks, derived from the power budget.

    For every net carrying budgeted current (all trees, all modes of the declared power forest):
      branch_a  the largest single wire branch into a node of the net (max over trees and modes);
      trunk_a   the net's simultaneous total at its entry: per mode the sum of the top-level branches (those
                leaving an entry node, a source or a converter output), as trunk_flows charges the copper at
                the source; a board.power_trunk override replaces it (amps) or scales it (diversity), never
                below the largest of those branches; max over trees and modes.
    Widths come from ipc2221_width (the ampacity audit's inverse) with each tree's ampacity ratings and the
    layer's copper (outer layers external). Policy per allowed layer:
      minimum = branch width: every piece of the net's copper carries at least one branch;
      raised to the trunk width where the copper is necessarily shared (the net has one loaded branch, or the
      designer declared board.power_trunk for it) and the trunk width is practical (not wider than the
      net's preferred width);
      branch_only marks a layer whose trunk width is wider than the preferred width: the summed current
      should not run there (reported, not enforced by the router).
    explicit {net: {layer: mm}} (route_net trunk_min_mm) replaces the derived value per layer; 0 = none.
    Returns [dict(net, branch_a, trunk_a, shared, override, layers={layer: dict(branch_mm, trunk_mm,
    derived_mm, explicit_mm, applied_mm, basis, branch_only, effective)})], one row per budgeted or explicit
    net; effective = the applied minimum is above the net's declared width (it changes routing)."""
    from collections import defaultdict

    from pcbdc.physical import ipc2221_width, mode_flows, power_forests, rating, storage_sinks, trunk_overrides

    design = _design(design)
    explicit = explicit or {}
    layers = design['layers']
    names = [n['name'] for n in design['nets']]
    try:
        (_, forest), intent = power_forests(design)
    except ValueError:  # no power budget: only explicit values
        forest, intent = {'trees': {}}, _intent(design)
    overrides = trunk_overrides(intent)
    sinks = storage_sinks(forest)
    net_of = {}
    for pad in design['pads']:
        if pad['net'] >= 0:
            net_of[(design['components'][pad['component']]['reference'], pad['number'])] = names[pad['net']]
    last = len(layers) - 1
    # per net: {tree: max branch A}, {tree: max trunk A}, loaded branch targets; per tree: ratings
    branch, trunk, loaded, ratings = defaultdict(dict), defaultdict(dict), defaultdict(set), {}
    for tree_name, tree in sorted(forest['trees'].items()):
        env = tree['environment']
        ratings[tree_name] = [rating(env, item)[1:] for item in intent.get('ampacity', [])] or [rating(env, {})[1:]]
        nodes = {n['id']: n for n in tree['nodes']}
        node_net = {k: net_of.get((n['pin']['ref'], n['pin']['pin'])) for k, n in nodes.items() if n.get('pin')}
        incoming = {b['to']: b for b in tree['branches']}
        entry = {k for k in nodes if k not in incoming or incoming[k].get('kind') == 'converter'}
        for mode in tree['modes']:
            supply = {}
            currents = mode_flows(tree, mode, sinks.get(tree_name), supply)[3]
            # Load excess over a capped entry (charger input limit) enters at the storage sink's input pins.
            shortfall = {k: v['shortfall_a'] for k, v in supply['storage'].items() if v['shortfall_a'] > 1e-12}
            top = defaultdict(list)
            for b in tree['branches']:
                net = node_net.get(b['to'])
                if b.get('kind') not in (None, 'wire') or net is None:
                    continue
                amps = currents.get(b['to'], 0.0) + shortfall.get(b['to'], 0.0)
                if amps > 1e-9:
                    loaded[net].add(b['to'])
                branch[net][tree_name] = max(branch[net].get(tree_name, 0.0), amps)
                if b['from'] in entry and node_net.get(b['from']) == net:
                    top[net].append(amps)
            for net, amounts in top.items():
                total, single = sum(amounts), max(amounts)
                heads = [k for k in entry if node_net.get(k) == net]
                if heads and all(k in supply['caps'] for k in heads):  # energy conservation at a capped entry
                    total = min(
                        total,
                        sum(supply['caps'][k] for k in heads)
                        + sum(v for k, v in shortfall.items() if node_net.get(k) == net),
                    )
                o = overrides.get(net)
                if o and len(amounts) >= 2:
                    total = (
                        (max(o['amps'], single) if total > 0 else 0.0)
                        if o.get('amps') is not None
                        else max(o['diversity'] * total, single)
                    )
                trunk[net][tree_name] = max(trunk[net].get(tree_name, 0.0), total)
    index_of = {n: i for i, n in enumerate(names)}
    rows = []
    for net in sorted(set(branch) | set(explicit)):
        if net not in index_of:
            continue
        row_net = design['nets'][index_of[net]]
        preferred = max(row_net['preferred_width_nm'], row_net['width_nm'])
        single_load = len(loaded[net]) == 1
        shared = single_load or net in overrides

        def need(by_tree, i):
            return max(
                (
                    max(
                        ipc2221_width(a, rise, layers[i]['copper_thickness_nm'] * 1e-9, i in (0, last), margin)
                        for rise, margin in ratings[t]
                    )
                    for t, a in by_tree.items()
                    if a > 0
                ),
                default=0.0,
            )

        out = {}
        for i, layer in enumerate(layers):
            if not row_net['allowed_layers'] >> i & 1:
                continue
            b_nm = need(branch.get(net, {}), i)
            t_nm = max(need(trunk.get(net, {}), i), b_nm)
            branch_only = t_nm > preferred
            raw = t_nm if shared and not branch_only else b_nm
            derived = math.ceil(raw / TRUNK_MIN_STEP_NM - 1e-9) * TRUNK_MIN_STEP_NM if raw > 0 else 0
            given = explicit.get(net, {}).get(layer['name'])
            applied = round(given * 1e6) if given is not None else derived
            basis = (
                'explicit'
                if given is not None
                else ('single branch' if single_load else 'power_trunk')
                if shared and not branch_only
                else 'largest branch'
            )
            out[layer['name']] = dict(
                branch_mm=round(b_nm / 1e6, 3),
                trunk_mm=round(t_nm / 1e6, 3),
                derived_mm=derived / 1e6,
                explicit_mm=given,
                applied_mm=applied / 1e6,
                basis=basis,
                branch_only=branch_only,
                effective=applied > row_net['width_nm'],
            )
        rows.append(
            dict(
                net=net,
                branch_a=round(max(branch[net].values(), default=0.0), 3),
                trunk_a=round(max(trunk[net].values(), default=0.0), 3),
                shared=shared,
                override=overrides.get(net),
                layers=out,
            )
        )
    return rows


def branch_currents(design, explicit=None, trunk_rows=None):
    """Per-pin branch currents of every budgeted net, for the router's per-branch (rooted, heaviest-first) backbone.

    Same source of truth as trunk_minimums and the ampacity audit (power_forests, mode_flows, storage
    sinks): for each node of a declared power tree whose pin is a pad of the net, per (tree, mode)
      load pin   the current of the wire branch into it (plus the shortfall a capped entry leaves to it);
      entry pin  (no incoming branch, or a converter output) the sum of the net's top-level branches leaving
                 it, capped by the entry's supply cap.
    min_mm per allowed layer: IPC-2221 width (each tree's ampacity ratings, layer copper) of the pin's
    largest current, rounded up to 0.01 mm; an explicit trunk_min_mm layer value replaces it (override).
    amp_nm per layer: width for 1 A (IPC-2221 is a power law, width(I) = amp_nm * I ** (1 / 0.725)), the router's
    sum check. branch_only: layers trunk_rows marks branch-only for the net. root: the entry with the largest
    current. Pads of the net that are no tree node carry no budgeted current and are absent (0 A).
    Returns [dict(net, modes=[tree/mode], root=(ref, pin), branch_only=[layer], amp_nm={layer: nm},
    pins=[dict(ref, pin, pad, entry, amps=[per mode], peak_a, min_mm={layer: mm})])], heaviest pin first."""
    from collections import defaultdict

    from pcbdc.physical import ipc2221_width, mode_flows, power_forests, rating, storage_sinks

    design = _design(design)
    explicit = explicit or {}
    layers = design['layers']
    names = [n['name'] for n in design['nets']]
    try:
        (_, forest), intent = power_forests(design)
    except ValueError:
        return []
    sinks = storage_sinks(forest)
    pad_of, net_of = {}, {}
    for i, pad in enumerate(design['pads']):
        if pad['net'] >= 0:
            key = (design['components'][pad['component']]['reference'], pad['number'])
            pad_of.setdefault(key, i)
            net_of[key] = names[pad['net']]
    last = len(layers) - 1
    amps = defaultdict(lambda: defaultdict(dict))  # net -> pin -> {tree/mode: A}
    entries, trees_of, ratings = defaultdict(set), defaultdict(set), {}
    for tree_name, tree in sorted(forest['trees'].items()):
        env = tree['environment']
        ratings[tree_name] = [rating(env, item)[1:] for item in intent.get('ampacity', [])] or [rating(env, {})[1:]]
        nodes = {n['id']: n for n in tree['nodes']}
        node_pin = {k: (n['pin']['ref'], n['pin']['pin']) for k, n in nodes.items() if n.get('pin')}
        node_net = {k: net_of.get(p) for k, p in node_pin.items()}
        incoming = {b['to']: b for b in tree['branches']}
        entry = {k for k in nodes if k not in incoming or incoming[k].get('kind') == 'converter'}
        for mode in tree['modes']:
            supply = {}
            currents = mode_flows(tree, mode, sinks.get(tree_name), supply)[3]
            shortfall = {k: v['shortfall_a'] for k, v in supply['storage'].items() if v['shortfall_a'] > 1e-12}
            column = tree_name + '/' + mode
            top = defaultdict(float)
            for b in tree['branches']:
                net = node_net.get(b['to'])
                if b.get('kind') not in (None, 'wire') or net is None:
                    continue
                a = currents.get(b['to'], 0.0) + shortfall.get(b['to'], 0.0)
                amps[net][node_pin[b['to']]][column] = a
                trees_of[net].add(tree_name)
                if b['from'] in entry and node_net.get(b['from']) == net:
                    top[b['from']] += a
            for k in entry:
                net = node_net.get(k)
                if net is None or k not in top:
                    continue
                a = top[k] if k not in supply['caps'] else min(top[k], supply['caps'][k])
                amps[net][node_pin[k]][column] = a
                entries[net].add(node_pin[k])
                trees_of[net].add(tree_name)
    index_of = {n: i for i, n in enumerate(names)}
    only = {r['net']: [l for l, v in r['layers'].items() if v['branch_only']] for r in trunk_rows or []}
    rows = []
    for net in sorted(amps):
        if net not in index_of or not any(a > 1e-9 for pin in amps[net].values() for a in pin.values()):
            continue
        row_net = design['nets'][index_of[net]]
        modes = sorted({m for pin in amps[net].values() for m in pin})
        allowed = [i for i in range(len(layers)) if row_net['allowed_layers'] >> i & 1]

        def width(a, i):
            return max(
                (
                    ipc2221_width(a, rise, layers[i]['copper_thickness_nm'] * 1e-9, i in (0, last), margin)
                    for t in trees_of[net]
                    for rise, margin in ratings[t]
                ),
                default=0.0,
            )

        pins = []
        for (ref, pin), by_mode in amps[net].items():
            if (ref, pin) not in pad_of:
                continue
            series = [round(by_mode.get(m, 0.0), 6) for m in modes]
            peak = max(series, default=0.0)
            minimum = {}
            for i in allowed:
                given = explicit.get(net, {}).get(layers[i]['name'])
                raw = given * 1e6 if given is not None else width(peak, i)
                minimum[layers[i]['name']] = (
                    math.ceil(raw / TRUNK_MIN_STEP_NM - 1e-9) * TRUNK_MIN_STEP_NM / 1e6 if raw > 0 else 0.0
                )
            pins.append(
                dict(
                    ref=ref,
                    pin=pin,
                    pad=pad_of[(ref, pin)],
                    entry=(ref, pin) in entries[net],
                    amps=series,
                    peak_a=round(peak, 3),
                    min_mm=minimum,
                )
            )
        pins.sort(key=lambda p: (-p['peak_a'], not p['entry'], p['pad']))
        heads = [p for p in pins if p['entry']]
        rows.append(
            dict(
                net=net,
                modes=modes,
                root=[heads[0]['ref'], heads[0]['pin']] if heads else None,
                branch_only=only.get(net, []),
                amp_nm={layers[i]['name']: round(width(1.0, i)) for i in allowed},
                pins=pins,
            )
        )
    return rows


def branch_fields(rows, layers, via_rows=None):
    """Net fields of the physical IR for branch_currents rows: {net: dict(branches, branch_amp_nm,
    branch_only_layers, branch_root, branch_via_rows)} (pads as design indices, widths per design layer in nm,
    0 = none; branch_via_rows: the board's via_current_table as flat (from_a, diameter_nm, drill_nm) triples, so the
    router sizes a via by the current of the branch or planned edge that creates it)."""
    out = {}
    for r in rows:
        root = next((p['pad'] for p in r['pins'] if p['entry']), -1)
        branches = []
        for p in r['pins']:
            item = dict(pad=p['pad'], amps=p['amps'], min_nm=[round(p['min_mm'].get(l, 0.0) * 1e6) for l in layers])
            if p['entry']:
                item['entry'] = True
            branches.append(item)
        fields = dict(branches=branches, branch_amp_nm=[float(r['amp_nm'].get(l, 0)) for l in layers], branch_root=root)
        if via_rows:
            fields['branch_via_rows'] = [
                float(v)
                for row in sorted(via_rows, key=lambda x: x['from_a'])
                for v in (row['from_a'], row['diameter_nm'], row['drill_nm'])
            ]
        mask = sum(1 << i for i, l in enumerate(layers) if l in r['branch_only'])
        if mask:
            fields['branch_only_layers'] = mask
        out[r['net']] = fields
    return out
