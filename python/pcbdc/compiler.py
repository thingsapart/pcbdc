# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Compile a board into a bundle the engine can place and route.

A board source is a Python module whose `build()` returns a board. Compiling runs it, reads every footprint and
writes down what the native engine needs as plain tables in integer nanometres: components, pads, nets, rules,
planes, keep-out areas and typed intent. Nothing is placed or routed here.

Two entry points:

    data, report = compile_design('main_board')       # the design dictionary and a report, in memory
    report = write_bundle('main_board', 'out/main')   # the same, written to a directory as a bundle

A bundle is a directory with `design.json` (the design dictionary), `design.pcir` (the same design as
FlatBuffers, which the engine reads), `inventory.json` and `intent-report.json` (the report), the footprints
and 3D models the design names, and `bundle.json`, a manifest of hashes that is written last.

The compilation itself is the list returned by `passes()`: one function per row, run in order. Every pass takes
the `Compilation` (the board, the design dictionary as it grows, the intent, the report and the lookup tables
the passes share) and its docstring says what it reads and what it adds.

Parts:
  1. The two entry points, the pass table and the Compilation
  2. The passes, in table order (a helper follows the pass that uses it)
  3. Units and geometry: nm, angle, point, polygon, mask, atomic_write
  4. S-expression reader for KiCad footprints: parse, children, child
  5. Assets shared by content: intern_bytes, publish_asset, copy_trial_file
  6. Electrical rule report: erc_report
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import time
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from decimal import ROUND_HALF_EVEN, Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeAlias

from pcbdc import intent as typed_intent
from pcbdc.board import At
from pcbdc.physical import Exclusion, Outline, Plane, neck_minimums
from pcbdc.physical import trunk_minimums as trunk_policy
from pcbdc.project import ENGINE_ROOT as ROOT
from pcbdc.project import Project, cache_root, canonical, pcbdc_version

if TYPE_CHECKING:
    from pcbdc.board import Board, Net, Placement, Polygon, Report

Design: TypeAlias = dict[str, Any]  # a compiled design: the content of a bundle's design.json
SExpr: TypeAlias = list[Any]  # a parsed S-expression: ['pad', '1', 'smd', [...], ...]

LIMIT_NM = 10**12


# ---- Part 1: the two entry points, the pass table and the Compilation ----


def compile_design(
    name: str, build_args: dict | None = None, *, project: Path | str | None = None, poses: dict | None = None
) -> tuple[dict, dict]:
    """Compile the board module `name` of a project; return (design dictionary, report).

    build_args are passed to the board's build(). poses, {ref: (x_mm, y_mm, rotation_deg)}, fixes those parts
    after the build (Board.pin_poses): the flow uses it for its second build, after free modules were placed."""
    ctx = Compilation(name=name, build_args=build_args, project=Project.open(project), poses=poses)
    for step in passes():
        step(ctx)
    return ctx.design, ctx.report


def passes() -> list[Callable[[Compilation], None]]:
    """The whole compilation, in order. Each row is a function in Part 2."""
    return [
        load_board,  # run the board's build() in the project
        reject_unsupported,  # authored features the engine cannot realise
        close_outline,  # default rectangle, cutouts that travel with a part
        index_board,  # stackup, fabrication, sorted components and nets
        record_settings,  # tuning settings passed on unchecked
        read_footprints,  # parse every .kicad_mod once
        compile_nets,  # widths, clearance, allowed layers per net
        collect_models,  # 3D models, stored by content
        compile_components,  # components and their pads, initial poses
        check_pad_options,  # fanout and via-in-pad declarations name real pads
        check_net_ties,  # net-tie parts use a net-tie footprint joining their two pads
        settle_anchored_poses,  # preview pose of parts placed relative to another
        bind_support,  # providers of datasheet needs paired with their pads, as pin proximities
        list_planes,  # declared planes plus reference planes from routing settings
        compile_rules,  # fabrication rules in nanometres
        compile_planes,  # copper planes with their clearances and thermals
        compile_exclusions,  # keep-out areas declared by the board
        check_layout,  # cell areas, pin escape room, what is wrong before placement
        freeze_inputs,  # frozen guidance files and the derived power tree
        gather_intent,  # the board's intent plus function, component and circuit records
        classify_nets,  # routing roles and differential pairs
        prefer_layers,  # stackup distances and per-net layer costs
        price_plane_areas,  # routing cost inside guarded planes
        state_requirements,  # explicit-copper nets; every requirement still to be checked
        group_components,  # functional blocks and modules
        compile_interfaces,  # buses between two components
        finish_design,  # outline, layers, capabilities and the JSON records
        set_trunk_minimums,  # minimum track width of power nets, per layer
        set_branch_currents,  # per-pin branch currents of power nets
        add_typed_intent,  # relationships, ownership, groups, power trees; hash the design
        write_report,  # toolchain identity, counts, findings
    ]


def write_bundle(
    name: str,
    output: Path | str,
    build_args: dict | None = None,
    *,
    shared_assets: bool = True,
    transform: Callable[[dict], dict] | None = None,
    project: Path | str | None = None,
    poses: dict | None = None,
    seed: int | None = None,
) -> dict:
    """Compile a board, then write design.json, the FlatBuffers IR and the assets to `output`; return the report.

    transform(data) may rewrite the compiled design before it is written; it must keep the design consistent
    and recompute semantic_hash (see pin_plan.apply). shared_assets=False copies footprints and models into
    the bundle instead of linking them from the shared store. Boards with MCU pin declarations also get
    pin-map.csv and pin-map.json (seed is recorded there, nothing else)."""
    output = Path(output).resolve()
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.compile-', dir=output) as staging:
        data, inventory = compile_design(name, build_args, project=project, poses=poses)
        if transform is not None:
            data = transform(data)
            inventory['semantic_hash'] = data['semantic_hash']
        source = encode_design(data, Path(staging))
        publish_assets(data, output, shared_assets)
        binary = source.with_name('design.pcir').read_bytes()
        atomic_write(output / 'design.json', source.read_bytes())
        atomic_write(output / 'design.pcir', binary)
        inventory['binary_sha256'] = hashlib.sha256(binary).hexdigest()
        atomic_write(output / 'inventory.json', (json.dumps(inventory, indent=2) + '\n').encode())
        atomic_write(output / 'intent-report.json', (json.dumps(inventory['intent'], indent=2) + '\n').encode())
        write_pin_map(name, output, data, inventory, project, seed)
        write_manifest(output, data, inventory, source)
    return inventory


def encode_design(data: Design, staging: Path) -> Path:
    """Write design.json into the staging directory and let flatc encode it as design.pcir beside it."""
    source = staging / 'design.json'
    source.write_text(canonical(data) + '\n')
    subprocess.run(
        ['flatc', '--binary', '--strict-json', '-o', str(staging), str(ROOT / 'schema/physical.fbs'), str(source)],
        check=True,
        capture_output=True,
    )
    return source


def publish_assets(data: Design, output: Path, shared_assets: bool) -> None:
    """Put every footprint and model the design names at its path inside the bundle."""
    for asset in data['assets']:
        destination = output / asset['path']
        original = (
            intern_bytes(asset['text'].encode(), asset['sha256'])
            if asset.get('text') is not None
            else asset_object(asset['sha256'])
        )
        publish_asset(original, destination, asset['sha256'], shared=shared_assets)


def write_pin_map(
    name: str, output: Path, data: Design, inventory: Report, project: Path | str | None, seed: int | None
) -> None:
    """pin-map.csv and pin-map.json for a board that declares MCU pin functions."""
    if json.loads(data.get('intent_json') or '{}').get('placement_guidance', {}).get('mcu_pin_functions'):
        from pcbdc import pin_plan

        opened = Project.open(project)
        with opened.activate():
            pin_plan.write(
                output,
                data,
                board=name,
                seed=seed,
                toolchain=inventory.get('toolchain'),
                tables=lambda table: opened.module('mcu.' + table),
            )


def write_manifest(output: Path, data: Design, inventory: Report, source: Path) -> None:
    """bundle.json, written last: readers verify this manifest before they accept a bundle."""
    atomic_write(
        output / 'bundle.json',
        (
            canonical(
                dict(
                    major=1,
                    design='design.pcir',
                    sha256=inventory['binary_sha256'],
                    json_sha256=hashlib.sha256(source.read_bytes()).hexdigest(),
                    semantic_hash=data['semantic_hash'],
                    assets=[{k: a[k] for k in ('identity', 'path', 'sha256')} for a in data['assets']],
                )
            )
            + '\n'
        ).encode(),
    )


def empty_design() -> dict:
    """The design dictionary before any pass has run, its keys in the order they are written.

    add_typed_intent raises minor to 3 and appends relationships, ownership, placement_groups and power_trees."""
    return dict(
        major=1,
        minor=2,
        name='',
        semantic_hash='',
        required_capabilities=[],
        outline=None,
        cutouts=[],
        layers=[],
        rules={},
        assets=[],
        components=[],
        pads=[],
        nets=[],
        exclusions=[],
        planes=[],
        functional_groups=[],
        interfaces=[],
        allowed_overlaps=[],
        physical_json='',
        intent_json='',
        compatibility_json='',
        provenance_json='',
    )


def no_compatibility_notes() -> dict:
    """Settings and features that pass through compilation without being checked (see record_settings)."""
    return dict(legacy_tuning=[], preserved_unverified=[], issues=[], heuristic_steering_enabled=False)


@dataclass
class Compilation:
    """What the passes share while one board is compiled. Each field is filled by the pass named beside it."""

    # What was asked for.
    name: str
    build_args: dict | None
    project: Project
    poses: dict | None

    # The board and the results that grow pass by pass.
    board: Any = None  # load_board
    started: float = 0.0  # load_board: compilation time is counted from the end of the build
    design: dict = field(default_factory=empty_design)  # the compiled design, one key per table
    intent: dict = field(default_factory=dict)  # gather_intent; later passes add what they derive
    report: dict = field(default_factory=dict)  # write_report
    compatibility: dict = field(default_factory=no_compatibility_notes)

    # Lookup tables (index_board).
    stack: dict = field(default_factory=dict)  # board.stackup.to_dict()
    fabrication: dict = field(default_factory=dict)  # board.fabrication.to_dict()
    layers: list = field(default_factory=list)  # copper layer names, front to back
    refs: list = field(default_factory=list)  # component references, sorted: the order of design['components']
    names: list = field(default_factory=list)  # net names, sorted: the order of design['nets']
    component_index: dict = field(default_factory=dict)  # reference -> index
    net_index: dict = field(default_factory=dict)  # net name -> index
    sources: Any = None  # the project's source files with their hashes

    # Footprints and models (read_footprints, collect_models).
    trees: dict = field(default_factory=dict)  # footprint identity -> parsed S-expression
    footprint_index: dict = field(default_factory=dict)  # footprint identity -> index in design['assets']
    model_assets: dict = field(default_factory=dict)  # model file path -> its asset row
    explicit_models: dict = field(default_factory=dict)  # reference -> models declared by the board
    stock_models: dict = field(default_factory=dict)  # footprint identity -> models named by the footprint

    # Nets and planes (compile_nets, list_planes, compile_planes).
    policies: dict = field(default_factory=dict)  # net name -> routing policy declared by the board
    explicit_trunk: dict = field(default_factory=dict)  # net name -> declared minimum trunk width per layer
    plane_declarations: list = field(default_factory=list)
    reserved: set = field(default_factory=set)  # names of layers reserved for planes
    references: dict = field(default_factory=dict)  # reserved layer name -> index of its one plane net

    # Findings and derived inputs (check_layout, freeze_inputs, set_trunk_minimums, add_typed_intent).
    layout_findings: list = field(default_factory=list)
    frozen: list = field(default_factory=list)  # frozen guidance files as read, plus the derived power tree
    derived_power: Any = None  # board.power_tree(), or None
    trunk_rows: list = field(default_factory=list)
    relationships: list = field(default_factory=list)
    intent_report: dict = field(default_factory=dict)


# ---- Part 2: the passes, in table order ----


def load_board(ctx: Compilation) -> None:
    """Run the board's build() inside the project.

    Reads the project module `ctx.name`, `ctx.build_args` and `ctx.poses`; adds `ctx.board`."""
    with ctx.project.activate():
        ctx.board = ctx.project.module(ctx.name).build(**(ctx.build_args or {}))
    if ctx.poses:
        ctx.board.pin_poses(ctx.poses)
    ctx.started = time.perf_counter()


def reject_unsupported(ctx: Compilation) -> None:
    """Stop when the board uses an authored feature the engine cannot realise: it must never vanish silently.

    Reads board.physical and the board's strategies, footprints and models; adds nothing."""
    board = ctx.board
    unsupported = [key for key in ('recipes', 'vias', 'markings', 'drawings', 'keepouts') if board.physical.get(key)]
    unsupported += [key for key in ('strategies', 'footprints', 'models') if getattr(board, key, None)]
    if unsupported:
        raise ValueError('Native compilation does not yet support these authored features: ' + ', '.join(unsupported))


def close_outline(ctx: Compilation) -> None:
    """Give the board an outline and settle the cutouts that are attached to a part.

    Reads board.outline, the board size and board.physical['attached_cutouts']; rewrites board.outline and may
    add exclusions to the board."""
    board = ctx.board
    if board.outline is None:
        board.outline = Outline(((0, 0), (board.width_mm, 0), (board.width_mm, board.height_mm), (0, board.height_mm)))
    resolve_attached_cutouts(board)


def resolve_attached_cutouts(board: Board) -> None:
    """Attached cutouts (Board.attached_cutout): real outline cutouts for parts at a fixed pose,
    anchored part and copper keep-outs on every layer for parts that are still free."""
    items = board.physical.get('attached_cutouts') or []
    if not items:
        return
    holes = list(board.outline.cutouts)
    layers = board.stackup.to_dict()['copper_layers']
    for item in items:
        at = board.components[item['ref']].placement
        if isinstance(at, At):
            a = math.radians(at.rotation)
            holes.append(
                tuple(
                    (
                        round(at.x + x * math.cos(a) + y * math.sin(a), 4),
                        round(at.y - x * math.sin(a) + y * math.cos(a), 4),
                    )
                    for x, y in item['polygon']
                )
            )
        else:
            reason = item['reason'] + ' (cutout travels with ' + item['ref'] + ')'
            board.exclude(
                Exclusion(tuple(item['polygon']), kind='component', side='both', reason=reason), anchor=item['ref']
            )
            board.exclude(
                Exclusion(tuple(item['polygon']), kind='copper', side='both', layers=tuple(layers), reason=reason),
                anchor=item['ref'],
            )
    board.outline = Outline(board.outline.outer, tuple(holes), rounding=board.outline.rounding)
    board.outline.to_dict()  # holes inside the outline and apart from each other
    board.physical['attached_cutouts'] = []


def index_board(ctx: Compilation) -> None:
    """Fix the order of components and nets and look up the stackup.

    Reads the board's stackup, fabrication, components and nets and the project's sources; adds `ctx.stack`,
    `ctx.fabrication`, `ctx.layers`, `ctx.refs`, `ctx.names`, `ctx.component_index`, `ctx.net_index` and
    `ctx.sources`."""
    board = ctx.board
    ctx.stack, ctx.fabrication = board.stackup.to_dict(), board.fabrication.to_dict()
    ctx.layers = ctx.stack['copper_layers']
    ctx.refs, ctx.names = sorted(board.components), sorted(board.nets)
    ctx.component_index = {r: i for i, r in enumerate(ctx.refs)}
    ctx.net_index = {n: i for i, n in enumerate(ctx.names)}
    ctx.sources = ctx.project.sources()


def record_settings(ctx: Compilation) -> None:
    """Note every placement and routing setting that is passed on without being checked here.

    Reads board.placement, board.routing and board.intent['router']; adds one row per setting to
    `ctx.compatibility`, which is published in the report and as the design's compatibility_json."""
    board, compatibility = ctx.board, ctx.compatibility
    for section, settings in [
        ('placement', board.placement),
        ('routing', board.routing),
        ('intent.router', board.intent['router']),
    ]:
        for key, value in sorted(settings.items()):
            target = (
                'preserved_unverified'
                if key in ('net_policies', 'reference_planes', 'same_net_pad_clearance_mm', 'directional_layers')
                else 'legacy_tuning'
            )
            compatibility[target].append(dict(path=section + '.' + key, value=value))


def read_footprints(ctx: Compilation) -> None:
    """Parse every footprint the board uses, once.

    Reads the board's footprint files; adds one asset row per footprint to design['assets'], and
    `ctx.trees` and `ctx.footprint_index` for the passes that read pads, courtyards and models."""
    board, project = ctx.board, ctx.project
    assets, footprint_index, trees = ctx.design['assets'], ctx.footprint_index, ctx.trees
    used = sorted({c.footprint for c in board.components.values()})
    for identity in used:
        if identity not in board.footprint_assets:
            raise ValueError('Unresolved footprint: ' + identity)
        path = board.footprint_paths[identity]
        text = path.read_text()
        tree = parse(text)
        if tree[0] not in ('footprint', 'module'):
            raise ValueError('Invalid footprint root')
        footprint_index[identity] = len(assets)
        assets.append(
            dict(
                identity=identity,
                path=('assets/footprints/' + identity.replace(':', '/') + '.kicad_mod')
                if board._project_assets
                else str(path.relative_to(project.root)),
                sha256=hashlib.sha256(text.encode()).hexdigest(),
                text=text,
            )
        )
        trees[identity] = tree


def compile_nets(ctx: Compilation) -> None:
    """One row per net: track widths, clearance, allowed layers, priority.

    Reads board.nets, the net policies in board.routing and the fabrication floor; adds design['nets'],
    `ctx.policies` and `ctx.explicit_trunk` (declared minimum trunk widths, used by set_trunk_minimums)."""
    board, fabrication, stack, layers, ni = ctx.board, ctx.fabrication, ctx.stack, ctx.layers, ctx.net_index
    nets = ctx.design['nets']
    ctx.policies = policies = board.routing.get('net_policies', {})
    if any(name not in ni for name, p in policies.items() if p.get('require_explicit_copper')):
        raise ValueError('Explicit copper requires a known net')
    for name_ in ctx.names:
        policy = policies.get(name_, {})
        width = nm(policy.get('width_mm', fabrication['track_width']))
        preferred = nm(policy.get('preferred_width_mm', policy.get('width_mm', fabrication['track_width'])))
        if min(width, preferred) < nm(fabrication['track_width']):
            raise ValueError('Net width below fabrication floor: ' + name_)
        nets.append(
            dict(
                name=name_,
                width_nm=width,
                preferred_width_nm=preferred,
                clearance_nm=nm(fabrication['clearance']),
                allowed_layers=mask(policy.get('layers', stack['routing_layers']), layers),
                priority=policy.get('priority', 0),
                metadata_json=canonical(asdict(board.nets[name_])),
            )
        )
        if policy.get('require_explicit_copper', False):
            if policy['require_explicit_copper'] is not True:
                raise ValueError('Explicit copper requirement must be boolean')
            nets[-1]['require_explicit_copper'] = True
        if 'neck_min_mm' in policy:  # absent: no per-layer minimum and no field
            necks = neck_minimums(policy['neck_min_mm'], layers)
            nets[-1]['neck_min_nm'] = [nm(necks[l]) if l in necks else 0 for l in layers]
    ctx.explicit_trunk = {
        n: trunk_policy(p['trunk_min_mm'], layers) for n, p in policies.items() if 'trunk_min_mm' in p
    }


def collect_models(ctx: Compilation) -> None:
    """Find the 3D model files and store each by its content.

    Reads the models the board declares (board.intent['step_models']) and the `model` entries of every
    footprint; adds model rows to design['assets'], `ctx.explicit_models` (per component) and
    `ctx.stock_models` (per footprint). A library model that is not installed is kept as a reference and
    noted in `ctx.compatibility`; it is never dropped silently."""
    board, compatibility = ctx.board, ctx.compatibility
    explicit_models, stock_models = ctx.explicit_models, ctx.stock_models
    for item in board.intent.get('step_models', []):
        path = board.asset(('models/' if board._project_assets else 'assets/models/') + item['file'])
        asset = model_asset(ctx, path, 'model/' + item['file'])
        explicit_models.setdefault(item['ref'], []).append(
            dict(asset=asset['identity'], offset=item['offset'], rotation=item['rotation'], scale=[1, 1, 1])
        )
    for identity, tree in ctx.trees.items():
        stock_models[identity] = []
        if all(c.ref in explicit_models for c in board.components.values() if c.footprint == identity):
            continue
        for item in children(tree, 'model'):
            raw = item[1]
            path = Path(re.sub(r'\$\{([^}]+)\}', library_variable, raw))
            if not path.is_absolute():
                path = board.footprint_paths[identity].parent / path
            asset = model_asset(ctx, path) if path.is_file() else None
            if asset is None:
                compatibility['issues'].append(
                    dict(
                        footprint=identity,
                        feature='unavailable-library-model',
                        uri=raw,
                        status='original reference preserved; assembly review unverified',
                    )
                )
            transform = {}
            for field_, key, default in [
                ('offset', 'offset', [0, 0, 0]),
                ('rotate', 'rotation', [0, 0, 0]),
                ('scale', 'scale', [1, 1, 1]),
            ]:
                value = child(item, field_, [])
                transform[key] = [float(v) for v in value[0][1:]] if value else default
                if len(transform[key]) != 3 or any(not math.isfinite(v) for v in transform[key]):
                    raise ValueError('Invalid footprint model transform')
            stock_models[identity].append(dict(asset=asset['identity'] if asset else None, uri=raw, **transform))
    # Two files with the same content are one model, however many components use them.
    ctx.design['assets'] = list({a['identity']: a for a in ctx.design['assets']}.values())


def model_asset(ctx: Compilation, path: Path | str, identity: str | None = None) -> Report:
    """The asset row of a model file, read and stored once per source file."""
    path = Path(path)
    if path not in ctx.model_assets:
        raw = path.read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        target = 'libraries/Models3d/' + digest + path.suffix.lower()
        intern_bytes(raw, digest)
        result = dict(identity=identity or 'stock-model/' + digest, path=target, sha256=digest)
        ctx.model_assets[path] = result
        ctx.design['assets'].append(result)
    return ctx.model_assets[path]


def library_variable(match: re.Match[str]) -> str:
    """Value of a ${VARIABLE} in a footprint's model path: the environment, else KiCad's usual model folders."""
    key = match[1]
    if key in os.environ:
        return os.environ[key]
    if key in ('KICAD10_3DMODEL_DIR', 'KISYS3DMOD'):
        for location in (
            '/Applications/KiCad/KiCad.app/Contents/SharedSupport/3dmodels',
            '/usr/share/kicad/3dmodels',
        ):
            if Path(location).is_dir():
                return location
    raise ValueError('Unresolved model library variable ' + key)


def compile_components(ctx: Compilation) -> None:
    """One row per component and one per pad, component after component.

    Reads the board's components, their footprints (`ctx.trees`) and models; adds design['components'] and
    design['pads'] (a component's pads are consecutive: first_pad, pad_count). Checks that every logical pin
    has a net or an explicit no-connect and that every connected pin exists in the footprint."""
    board, compatibility = ctx.board, ctx.compatibility
    components, pads = ctx.design['components'], ctx.design['pads']
    overhangs = {item['ref']: nm(item['maximum_mm']) for item in board.physical['overhangs']}
    for ref in ctx.refs:
        c = board.components[ref]
        bindings = pin_bindings(board, ref)
        contours, issue = courtyard(ctx.trees[c.footprint])
        if issue:
            compatibility['issues'].append(
                dict(ref=ref, feature=issue, status='exact source retained; placement checker not implemented')
            )
        first = len(pads)
        compile_pads(ctx, ref, bindings)
        components.append(component_row(ctx, ref, contours, first, overhangs))
        fanout = getattr(board, 'intent', {}).get('fanout', {}).get(ref)
        if fanout:
            components[-1]['fanout'] = dict(fanout)


def pin_bindings(board: Board, ref: str) -> dict[str, Net | None]:
    """{pad number: net or None} of one component, after checking its connections are complete."""
    c = board.components[ref]
    if c.connections.keys() != c.pin_map.keys():
        raise ValueError(ref + ': every logical pin needs an explicit net or no-connect')
    for net in c.connections.values():
        if net is not None and board.nets.get(net.name) is not net:
            raise ValueError(ref + ': foreign net object')
    return {str(c.pin_map[a].number): n for a, n in c.connections.items()}


PAD_SHAPES = {
    'rect': 'Rect',
    'circle': 'Circle',
    'oval': 'Oval',
    'roundrect': 'RoundRect',
    'trapezoid': 'Trapezoid',
    'custom': 'Custom',
}
PAD_KINDS = {'smd': 'Smd', 'thru_hole': 'ThroughHole', 'np_thru_hole': 'NonPlated', 'connect': 'Connect'}


def compile_pads(ctx: Compilation, ref: str, bindings: Mapping[str, Net | None]) -> None:
    """Append the pads of one component to design['pads'], in footprint order and in the footprint's frame."""
    board, layers, ci, ni = ctx.board, ctx.layers, ctx.component_index, ctx.net_index
    compatibility, pads = ctx.compatibility, ctx.design['pads']
    c = board.components[ref]
    seen_numbers = set()
    for ordinal, pad in enumerate(children(ctx.trees[c.footprint], 'pad')):
        number, kind, shape = pad[1:4]
        position = child(pad, 'at', ['0', '0'])
        drill = child(pad, 'drill', [])
        drill_offset = next((v[1:] for v in drill if isinstance(v, list) and v[0] == 'offset'), ['0', '0'])
        dimensions = [v for v in drill if not isinstance(v, list) and v != 'oval']
        dimensions = dimensions if len(dimensions) == 2 else dimensions * 2 if dimensions else ['0', '0']
        net = bindings.get(number)
        if number and number not in bindings and kind != 'np_thru_hole':
            compatibility['issues'].append(
                dict(ref=ref, pad=number, feature='unbound physical pad', status='isolated obstacle')
            )
        if net is not None:
            seen_numbers.add(number)
        shape_ = PAD_SHAPES.get(shape)
        if shape_ is None:
            raise ValueError(f'{ref}.{number}: unsupported pad shape {shape}')
        if child(pad, 'chamfer') is not None:
            shape_ = 'ChamferedRect'
        layer_names = child(pad, 'layers', [])
        if c.side == 'B':
            layer_names = [{'F.Cu': 'B.Cu', 'B.Cu': 'F.Cu'}.get(v, v) for v in layer_names]
        pads.append(
            dict(
                identity=f'{ref}/pad/{ordinal}/{number}',
                component=ci[ref],
                number=number,
                net=ni[net.name] if net else -1,
                local=point(position[:2]),
                angle_udeg=angle(position[2] if len(position) > 2 else 0),
                size=point(child(pad, 'size')),
                drill=point(dimensions),
                drill_offset=point(drill_offset),
                copper_offset=point(child(pad, 'offset', ['0', '0'])),
                shape=shape_,
                kind=PAD_KINDS[kind],
                copper_layers=mask(layer_names, layers),
                roundrect_ratio=float(child(pad, 'roundrect_rratio', ['0'])[0]),
                source_json=canonical(pad),
                via_in_pad=number in getattr(board, 'intent', {}).get('via_in_pad', {}).get(ref, []),
            )
        )
    if {n for n, v in bindings.items() if v is not None} - seen_numbers:
        raise ValueError(ref + ': connected logical pin absent from footprint')


def component_row(
    ctx: Compilation, ref: str, contours: Sequence[Report], first: int, overhangs: Mapping[str, int]
) -> Report:
    """The design row of one component: placement domain, a first pose inside it, courtyard and metadata."""
    board, pads = ctx.board, ctx.design['pads']
    c = board.components[ref]
    placement = domain(c.placement, ctx.component_index, board.outline.outer)
    ps = placement['points']
    initial = dict(
        x=sum(p['x'] for p in ps) // len(ps),
        y=sum(p['y'] for p in ps) // len(ps),
        angle_udeg=placement['rotations_udeg'][0],
        bottom=c.side == 'B',
    )
    source = dict(c.source)
    source['path'] = ctx.project.source_name(source['path'])
    metadata = dict(
        source=source,
        pins={a: asdict(p) for a, p in c.pin_map.items()},
        procurement=c.procurement,
        population=c.population,
        exclude_from_bom=c.exclude_from_bom,
        exclude_from_position_files=c.exclude_from_position_files,
        models=ctx.explicit_models.get(ref, ctx.stock_models[c.footprint]),
    )
    return dict(
        reference=ref,
        value=c.value,
        footprint=c.footprint,
        module=c.module,
        asset=ctx.footprint_index[c.footprint],
        pose=initial,
        domain=placement,
        first_pad=first,
        pad_count=len(pads) - first,
        courtyard=contours,
        metadata_json=canonical(metadata),
        overhang_nm=overhangs.get(ref, 0),
    )


def courtyard(tree: SExpr) -> tuple[list[Report], str | None]:
    """(closed courtyard contours of a footprint, issue or None). Line segments are chained into contours;
    no bounding rectangle is invented for a courtyard that is open or curved."""
    segments = []
    for item in children(tree, 'fp_line'):
        if child(item, 'layer', [''])[0].endswith('CrtYd'):
            segments.append((tuple(child(item, 'start')), tuple(child(item, 'end'))))
    contours = []
    for item in children(tree, 'fp_rect'):
        if child(item, 'layer', [''])[0].endswith('CrtYd'):
            a, b = child(item, 'start'), child(item, 'end')
            contours.append(polygon([a, [b[0], a[1]], b, [a[0], b[1]]]))
    for item in children(tree, 'fp_poly'):
        if child(item, 'layer', [''])[0].endswith('CrtYd'):
            contours.append(polygon([p[1:] for p in child(item, 'pts') if p[0] == 'xy']))
    while segments:
        first, last = segments.pop()
        chain = [first, last]
        while chain[-1] != chain[0]:
            for i, (a, b) in enumerate(segments):
                if a == chain[-1] or b == chain[-1]:
                    chain.append(b if a == chain[-1] else a)
                    segments.pop(i)
                    break
            else:
                # The exact footprint file stays the source for a curved courtyard. This incomplete
                # contour is not offered as a placement polygon.
                return [], 'curved-or-open-courtyard'
        contours.append(polygon(chain[:-1]))
    curved = any(
        child(item, 'layer', [''])[0].endswith('CrtYd')
        for key in ('fp_arc', 'fp_circle')
        for item in children(tree, key)
    )
    return contours, 'curved-courtyard' if curved else ('missing-courtyard' if not contours else None)


def domain(spec: Placement, index: Mapping[str, int], outline: Polygon) -> Report:
    """Where a component may be placed: a placement spec of the board (At, InRegion, Near, OnSegment,
    AlongEdge) as points in nanometres, allowed rotations and, for Near, the index of its anchor."""
    raw = asdict(spec)
    kind = type(spec).__name__
    rotations = raw.get('rotations', [raw.get('rotation', 0)])
    result = dict(
        kind={'At': 'Fixed', 'InRegion': 'Region', 'Near': 'Near', 'OnSegment': 'Segment', 'AlongEdge': 'Edge'}[kind],
        points=[],
        rotations_udeg=[angle(r) for r in rotations],
        anchor=-1,
        grid_nm=nm(raw.get('grid_mm', raw.get('pitch_mm', 0))),
        source_json=canonical(dict(kind=kind, **raw)),
    )
    if not rotations:
        raise ValueError('Placement domain has no orientations')
    if kind == 'At':
        result['points'] = [point((spec.x, spec.y))]
    elif kind == 'InRegion':
        x1, y1, x2, y2 = spec.rect
        if x1 > x2 or y1 > y2 or result['grid_nm'] <= 0:
            raise ValueError('Invalid region domain')
        result['points'] = [point((x1, y1)), point((x2, y2))]
        if spec.preferred is not None:
            result['preferred'] = point(spec.preferred)
    elif kind == 'Near':
        result['anchor'] = index[spec.anchor]
        result['points'] = [point(offset) for offset in spec.offsets]
    elif kind == 'OnSegment':
        result['points'] = [point(spec.start), point(spec.end)]
        if result['grid_nm'] <= 0:
            raise ValueError('Invalid segment grid')
    else:
        xs, ys = [p[0] for p in outline], [p[1] for p in outline]
        x1, x2, y1, y2 = min(xs), max(xs), min(ys), max(ys)
        a, b = spec.start_mm, spec.end_mm
        endpoints = {
            'top': ((a, y1 + spec.inset_mm), (b, y1 + spec.inset_mm)),
            'bottom': ((a, y2 - spec.inset_mm), (b, y2 - spec.inset_mm)),
            'left': ((x1 + spec.inset_mm, a), (x1 + spec.inset_mm, b)),
            'right': ((x2 - spec.inset_mm, a), (x2 - spec.inset_mm, b)),
        }
        result['points'] = [
            point(p)
            for p in endpoints[
                {'north': 'top', 'south': 'bottom', 'east': 'right', 'west': 'left'}.get(spec.edge, spec.edge)
            ]
        ]
    if not result['points']:
        raise ValueError('Placement domain has no positions')
    return result


def check_pad_options(ctx: Compilation) -> None:
    """Check that fanout and via-in-pad declarations name components and SMD pads that exist.

    Reads board.intent['fanout'] and ['via_in_pad'], design['components'] and design['pads']; adds nothing."""
    board, ci = ctx.board, ctx.component_index
    components, pads = ctx.design['components'], ctx.design['pads']
    unknown = set(getattr(board, 'intent', {}).get('fanout', {})) - {c['reference'] for c in components}
    if unknown:
        raise ValueError('Fanout declared for unknown components: ' + ', '.join(sorted(unknown)))
    for ref, pins in getattr(board, 'intent', {}).get('via_in_pad', {}).items():
        declared = {p['number'] for p in pads if p['component'] == ci.get(ref, -1) and p['kind'] == 'Smd'}
        missing = set(pins) - declared
        if ref not in ci or missing:
            raise ValueError(f'allow_via_in_pad({ref}): unknown component or non-SMD/unknown pins {sorted(missing)}')


def check_net_ties(ctx: Compilation) -> None:
    """Every Board.net_tie part has a KiCad net-tie footprint whose net_tie_pad_groups put its pads 1 and 2 in
    one group (KiCad's check then accepts the copper that joins two nets there).

    Reads board.intent['net_ties'] and the footprints; raises ValueError otherwise."""
    for tie in getattr(ctx.board, 'intent', {}).get('net_ties', []):
        footprint = ctx.board.components[tie['ref']].footprint
        groups = child(ctx.trees[footprint], 'net_tie_pad_groups') or []
        if not any({'1', '2'} <= {p.strip() for p in g.split(',')} for g in groups):
            raise ValueError(
                f'{tie["ref"]}: net tie footprint {footprint} has no net_tie_pad_groups joining pads 1 and 2'
            )


def settle_anchored_poses(ctx: Compilation) -> None:
    """Turn the first pose of a part placed near another into board coordinates, anchors first.

    Reads and rewrites the pose of each component in design['components']. These poses are previews of an
    unplaced board, never a claim that the placement is legal."""
    components = ctx.design['components']
    pending, resolved = set(range(len(components))), set()
    while pending:
        ready = [
            i
            for i in sorted(pending)
            if components[i]['domain']['anchor'] < 0 or components[i]['domain']['anchor'] in resolved
        ]
        if not ready:
            raise ValueError('Cycle in placement anchor dependencies')
        for i in ready:
            anchor = components[i]['domain']['anchor']
            if anchor >= 0:
                for axis in ('x', 'y'):
                    components[i]['pose'][axis] += components[anchor]['pose'][axis]
            resolved.add(i)
            pending.remove(i)


def bind_support(ctx: Compilation) -> None:
    """Pair the pads of each datasheet need that asks for a nearby provider (pcbdc.circuit.support) with a provider,
    preferring the pairs the board relates and the nearest by cell slot, and declare each pair a pin proximity.

    Reads board.intent['circuit_support'], the components and pads; adds pin_proximity requirements to the board
    and the pairing to each need (its 'bound'); a need with a routed-copper limit (path_mm, loop_nh) is paired too
    and declares its routed-path requirements. A board without such needs is left as it is."""
    needs = getattr(ctx.board, 'intent', {}).get('circuit_support', ())
    if not any(item.get('within_mm') or 'path_mm' in item or 'loop_nh' in item for item in needs):
        return
    from pcbdc.circuit import support

    components, pads, cells = ctx.design['components'], ctx.design['pads'], ctx.board.intent.get('cells', [])
    support.bind(ctx.board, lambda a, b: typed_intent.slot_distance(a, b, cells, components, pads))


def list_planes(ctx: Compilation) -> None:
    """List the planes to compile: those the board declares, then reference planes from the routing settings.

    Reads board.physical['planes'] and board.routing['reference_planes']; adds `ctx.plane_declarations`."""
    board = ctx.board
    ctx.plane_declarations = plane_declarations = [Plane(**p).to_dict() for p in board.physical['planes']]
    for p in board.routing.get('reference_planes', []):
        if not any(x['net'] == p['net'] and x['layer'] == p['layer'] for x in plane_declarations):
            plane_declarations.append(Plane(**p).to_dict())


def compile_rules(ctx: Compilation) -> None:
    """The fabrication rules in nanometres.

    Reads `ctx.fabrication`, the board thickness and the same-net pad clearance; adds design['rules']."""
    fabrication = ctx.fabrication
    rules_map = dict(
        clearance='clearance_nm',
        track_width='track_width_nm',
        via_diameter='via_diameter_nm',
        via_drill='via_drill_nm',
        minimum_hole='min_hole_nm',
        hole_to_hole='hole_clearance_nm',
        pad_hole_to_hole='pad_hole_clearance_nm',
        annular='annular_nm',
        board_edge='edge_nm',
        zone_min_thickness='zone_min_thickness_nm',
    )
    rules = {target: nm(fabrication[source]) for source, target in rules_map.items()}
    rules.update(
        board_thickness_nm=nm(ctx.stack['thickness_mm']),
        same_net_pad_clearance_nm=nm(ctx.board.routing.get('same_net_pad_clearance_mm', 0)),
    )
    ctx.design['rules'] = rules


def compile_planes(ctx: Compilation) -> None:
    """One row per copper plane, with clearance, minimum thickness and thermal relief filled in from the rules.

    Reads `ctx.plane_declarations`, design['rules'] and design['nets']; adds design['planes'], `ctx.reserved`
    (layers given over to planes) and `ctx.references` (the net of a reserved layer that carries one net)."""
    board, layers, ni = ctx.board, ctx.layers, ctx.net_index
    plane_declarations, reserved, references = ctx.plane_declarations, ctx.reserved, ctx.references
    nets, rules, planes = ctx.design['nets'], ctx.design['rules'], ctx.design['planes']
    for index, p in enumerate(plane_declarations):
        if p['net'] not in ni or p['layer'] not in layers:
            raise ValueError('Plane references unknown net or copper layer')
        net = ni[p['net']]
        clearance = (
            nm(p['clearance_mm'])
            if p['clearance_mm'] is not None
            else max(rules['clearance_nm'], nets[net]['clearance_nm'])
        )
        thickness = nm(p['min_thickness_mm']) if p['min_thickness_mm'] is not None else rules['zone_min_thickness_nm']
        gap = nm(p['thermal_gap_mm']) if p['thermal_gap_mm'] is not None else clearance
        spoke = nm(p['thermal_spoke_width_mm']) if p['thermal_spoke_width_mm'] is not None else max(thickness, 500000)
        if (
            clearance < max(rules['clearance_nm'], nets[net]['clearance_nm'])
            or thickness < rules['zone_min_thickness_nm']
            or gap < rules['clearance_nm']
            or spoke < max(thickness, rules['track_width_nm'])
        ):
            raise ValueError('Plane dimensions violate fabrication or net rules')
        planes.append(
            dict(
                name=p['name'] or f'{p["net"]}@{p["layer"]}/{index}',
                net=net,
                layer=layers.index(p['layer']),
                outline=polygon(p['outline'] if p['outline'] is not None else board.outline.outer),
                holes=[polygon(h) for h in p['holes']],
                clearance_nm=clearance,
                min_thickness_nm=thickness,
                thermal=p['connection'] == 'thermal',
                thermal_gap_nm=gap,
                thermal_spoke_width_nm=spoke,
                remove_islands=p['island_policy'] == 'remove_unconnected',
                priority=p['priority'],
                reserve_layer=p['reserve_layer'],
                requires_fill_verification=True,
            )
        )
        if p.get('prefer_access_vias', False):
            if not any(q['net'] == p['net'] and q['layer'] != p['layer'] for q in plane_declarations):
                raise ValueError('Plane access-via preference requires another same-net plane layer')
            planes[-1]['prefer_access_vias'] = True
        if nets[net].get('require_explicit_copper') and p['outline'] is not None and not p['reserve_layer']:
            # A regional, non-reserving pour of an explicit-copper net is part of that net's explicit tree
            # (trunk): the backbone routes far terminals into it and the KiCad audit counts its filled islands.
            # Whole-layer or reserving planes stay outside the explicit contract.
            planes[-1]['trunk'] = True
        if p['reserve_layer']:
            reserved.add(p['layer'])
    for layer in reserved:
        candidates = {p['net'] for p in planes if p['layer'] == layers.index(layer)}
        if len(candidates) == 1:
            references[layer] = next(iter(candidates))


def compile_exclusions(ctx: Compilation) -> None:
    """The keep-out areas the board declares, fixed on the board or anchored to a component.

    Reads board.physical['exclusions']; adds design['exclusions']."""
    board, layers, ci = ctx.board, ctx.layers, ctx.component_index
    exclusions = ctx.design['exclusions']
    for item in board.physical['exclusions']:
        exclusions.append(
            dict(
                kind=item['kind'],
                anchor=ci[item['anchor']] if item['anchor'] else -1,
                polygon=polygon(item['polygon']),
                layer_mask=mask(item['layers'] or layers, layers),
                side=item['side'],
                reason=item['reason'],
                height_nm=nm(item['maximum_height_mm']) if item['maximum_height_mm'] is not None else -1,
            )
        )
    for item in board.intent.get('net_keepouts', ()):
        exclusions.append(net_keepout(ctx, item))
    for ref in ctx.refs:
        exclusions += footprint_rule_areas(ctx, ref)


def net_keepout(ctx: Compilation, item: Mapping[str, Any]) -> Report:
    """The exclusion of one Board.keep_nets_out: kind 'net-copper' with the nets it holds for. Around a part it is the
    rectangle around the courtyard, or around the pads where the footprint has no closed courtyard, plus the margin."""
    ref, layers = item['anchor'], ctx.layers
    if set(item['layers']) - set(layers):
        raise ValueError(f'{item["id"]}: unknown layers {sorted(set(item["layers"]) - set(layers))}')
    if ref is None:
        outline = polygon(item['polygon'])
    else:
        component = ctx.design['components'][ctx.component_index[ref]]
        points = [(p['x'], p['y']) for contour in component['courtyard'] for p in contour['vertices']]
        for pad in ctx.design['pads'][component['first_pad'] :][: component['pad_count']] if not points else ():
            reach = math.hypot(pad['size']['x'], pad['size']['y']) / 2
            at = pad['local']
            points += [(at['x'] - reach, at['y'] - reach), (at['x'] + reach, at['y'] + reach)]
        margin = item['margin_mm']
        x1, x2 = (f(p[0] for p in points) / 1e6 for f in (min, max))
        y1, y2 = (f(p[1] for p in points) / 1e6 for f in (min, max))
        x1, y1, x2, y2 = x1 - margin, y1 - margin, x2 + margin, y2 + margin
        outline = polygon([(x1, y1), (x2, y1), (x2, y2), (x1, y2)])
    index = {net['name']: i for i, net in enumerate(ctx.design['nets'])}
    return dict(
        kind='net-copper',
        anchor=-1 if ref is None else ctx.component_index[ref],
        polygon=outline,
        layer_mask=mask(item['layers'] or layers, layers),
        side='both',
        reason=item['id'],
        height_nm=-1,
        nets=sorted(index[name] for name in item['nets'] if name in index),
    )


def footprint_rule_areas(ctx: Compilation, ref: str) -> list[Report]:
    """The rule areas (keep-out zones) drawn inside a component's footprint, as exclusions anchored to it, so the
    placer and router honour what KiCad's own check enforces. A rule area forbidding tracks or vias becomes a
    copper exclusion on its layers; one forbidding footprints a component exclusion on its sides. A rule area that
    forbids neither stays in the footprint for KiCad and is noted. Layers follow the part to the bottom side."""
    c, layers = ctx.board.components[ref], ctx.layers
    flip = {name: layers[len(layers) - 1 - i] for i, name in enumerate(layers)} if c.side == 'B' else {}
    rows = []
    for zone in children(ctx.trees[c.footprint], 'zone'):
        keepout = child(zone, 'keepout')
        if keepout is None:
            continue
        forbidden = {item[0] for item in keepout if isinstance(item, list) and item[1:] == ['not_allowed']}
        names = child(zone, 'layers') or child(zone, 'layer') or []
        names = [flip.get(n, n) for n in names]
        outline = child(zone, 'polygon')
        points = [(float(p[1]), float(p[2])) for p in (child(outline, 'pts', []) if outline else []) if p[0] == 'xy']
        if len(points) < 3:
            ctx.compatibility['issues'].append(
                dict(ref=ref, feature='footprint rule area without a polygon', status='retained for KiCad only')
            )
            continue
        name = (child(zone, 'name') or ['rule area'])[0]
        base = dict(
            anchor=ctx.component_index[ref],
            polygon=polygon(points),
            height_nm=-1,
            reason=f'{ref}: {name}, in footprint {c.footprint}',
        )
        copper_mask = mask(names, layers)
        if forbidden & {'tracks', 'vias'} and copper_mask:
            rows.append(dict(base, kind='copper', layer_mask=copper_mask, side='both'))
        if 'footprints' in forbidden:
            sides = {'F' if n.startswith('F.') else 'B' if n.startswith('B.') else 'both' for n in names}
            side = sides.pop() if len(sides) == 1 else 'both'
            rows.append(dict(base, kind='component', layer_mask=mask(layers, layers), side=side))
        if not forbidden & {'tracks', 'vias', 'footprints'}:
            ctx.compatibility['issues'].append(
                dict(
                    ref=ref,
                    feature=f'footprint rule area {name!r} forbids only {sorted(forbidden)}',
                    status='retained for KiCad only',
                )
            )
    return rows


def check_layout(ctx: Compilation) -> None:
    """Layout that follows from the footprints: areas of cells declared with area='auto', pin escape room,
    and what is already wrong before any placement (pcbdc.intent, layout checks).

    Reads board.intent['cells'], ['escape_room'] and ['escape_room_default'], the components, pads and rules;
    appends the derived areas to design['exclusions'] and adds `ctx.layout_findings` for the report."""
    board, layers = ctx.board, ctx.layers
    components, pads = ctx.design['components'], ctx.design['pads']
    exclusions, rules = ctx.design['exclusions'], ctx.design['rules']
    board_intent = getattr(board, 'intent', {})
    cell_areas, layout_findings = typed_intent.cells(
        board_intent.get('cells', []),
        components,
        pads,
        exclusions,
        rules,
        polygon(board.outline.outer),
        [item['refs'] for item in board.physical['overlaps']],
    )
    rooms, room_findings = typed_intent.escape_rooms(
        board_intent.get('escape_room', {}),
        components,
        pads,
        rules,
        mask(layers, layers),
        board_intent.get('escape_room_default'),
        polygon(board.outline.outer),
    )
    for item in cell_areas:
        item['layer_mask'] = mask(layers, layers)
    exclusions += cell_areas + rooms
    layout_findings += room_findings
    ctx.layout_findings = layout_findings


def freeze_inputs(ctx: Compilation) -> None:
    """Read the frozen guidance files the board names and derive its power tree.

    Reads board.intent['frozen'] (JSON files in the project's assets) and board.power_tree(); adds
    `ctx.frozen`, one row per input with its hash and value, and `ctx.derived_power`. A board declares its
    power tree either by annotations or as a frozen file, not both."""
    board, frozen = ctx.board, ctx.frozen
    for item in board.intent.get('frozen', []):
        path = board.asset(item['path'])
        value = json.loads(path.read_text())
        if item.get('pin_map'):
            value = typed_intent.remap_frozen_pins(value, item['pin_map'])
        frozen.append(
            dict(
                declaration=item,
                sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
                value=value,
                status='preserved input; no inherited placement or routing execution',
            )
        )
    ctx.derived_power = derived_power = board.power_tree() if hasattr(board, 'power_tree') else None
    if derived_power is not None:
        if any(f['value'].get('routing', {}).get('power_tree') for f in frozen):
            raise ValueError('Power annotations and a frozen power tree are both declared; keep one')
        value = {'routing': {'power_tree': derived_power}}
        power_bytes = json.dumps(value, sort_keys=True, separators=(',', ':')).encode()
        frozen.append(
            dict(
                declaration=dict(path='derived:power-annotations', section='routing'),
                sha256=hashlib.sha256(power_bytes).hexdigest(),
                value=value,
                status='derived from power annotations and the netlist (pcbdc.power_tree)',
            )
        )


def gather_intent(ctx: Compilation) -> None:
    """Start the intent record: what the board declares, plus the summaries of its functions, components and
    circuit, and the findings of the annotation checks.

    Reads board.intent, `ctx.frozen` and the board's function, component and circuit records; adds
    `ctx.intent`, which later passes extend and finish_design publishes as intent_json."""
    board = ctx.board
    ctx.intent = intent = dict(board.intent, frozen_inputs=ctx.frozen)
    if hasattr(board, '_functions'):
        intent['functions'] = board._functions.summary()
    if getattr(board, '_component_list', None):
        from pcbdc.components import summary as component_summary

        intent['components'] = component_summary(board)
    from pcbdc.circuit import spec as circuit_plugins

    intent.update(board.circuit.record())
    if any(
        k in intent
        for k in (
            'capacity_margins',
            'pulled',
            'limit_resistors',
            'rated_pins',
            'dissipation',
            'impedances',
            'functions',
            'components',
            *circuit_plugins.EVALUATORS,
        )
    ):
        from pcbdc.annotations import findings

        intent['annotation_findings'] = findings(board, ctx.derived_power)


def fixed_distances(board: Board, components: Sequence[Report], pads: Sequence[Report]) -> list[Report]:
    """The pin_proximity (decouple) rows that fixed geometry decides before placement (intent.proximity_bounds),
    from a built board and its compiled components and pads (geometry_of). The design does not store them: they
    follow from it, and decided_distances(design) gives the same rows from a bundle."""
    items = board.intent.get('pin_proximity', [])
    if not items:
        return []
    return typed_intent.proximity_bounds(
        items,
        board.intent.get('cells', []),
        board.intent.get('relative_placement', []),
        components,
        pads,
        polygon(board.outline.outer),
        [item['refs'] for item in board.physical['overlaps']],
    )


def decided_distances(design: Design) -> list[Report]:
    """fixed_distances from a compiled design (a bundle's design.json): what `pcbdc compile` reports."""
    intent = json.loads(design.get('intent_json') or '{}')
    if not intent.get('pin_proximity'):
        return []
    refs = [c['reference'] for c in design['components']]
    return typed_intent.proximity_bounds(
        intent['pin_proximity'],
        intent.get('cells', []),
        intent.get('relative_placement', []),
        design['components'],
        design['pads'],
        design.get('outline'),
        [(refs[o['a']], refs[o['b']]) for o in design.get('allowed_overlaps', [])],
    )


def geometry_of(board: Board, project: Project) -> tuple[list[Report], list[Report]]:
    """(components, pads) of a built board as the compiler writes them, without compiling the rest: what
    `pcbdc check` needs to decide distances from fixed geometry. Models are not read."""
    ctx = Compilation(name=board.name, build_args=None, project=project, poses=None)
    ctx.board = board
    ctx.stock_models = defaultdict(list)
    for step in (close_outline, index_board, read_footprints, compile_nets, compile_components, settle_anchored_poses):
        step(ctx)
    return ctx.design['components'], ctx.design['pads']


def classify_nets(ctx: Compilation) -> None:
    """Record the routing role of each net that has one, and check that differential pairs name each other.

    Reads `ctx.policies`; adds intent['routing_net_roles'] and intent['net_classes'] when there are any."""
    policies, ni, intent = ctx.policies, ctx.net_index, ctx.intent
    roles = {name: p['role'] for name, p in policies.items() if p.get('role') is not None}
    if any(role not in ('signal', 'power', 'diff_pair', 'clock', 'analog') for role in roles.values()):
        raise ValueError('Unknown routing net role')
    if roles:
        intent['routing_net_roles'] = roles
    classes = {
        name: dict(role=p['role'], **({'pair': p['pair']} if p.get('pair') else {}))
        for name, p in policies.items()
        if p.get('role') not in (None, 'signal', 'power')
    }
    for name, c in classes.items():
        if c.get('pair') is not None and (c['pair'] not in ni or classes.get(c['pair'], {}).get('pair') != name):
            raise ValueError('diff_pair nets must name each other: ' + name)
    if classes:
        intent['net_classes'] = classes


def prefer_layers(ctx: Compilation) -> None:
    """Stackup dielectrics (for the plane-reference check) and per-net layer preferences (for the router).

    A net gets layer costs from an explicit route_net(prefer_layers=) order; else, for the nets of pair and
    plane-reference requirements, the allowed layer nearest a reserved plane costs 100 % and the others 300 %
    (at 150 % long runs stayed on the far layer and walled in neighbouring nets).

    Reads `ctx.stack`, `ctx.policies`, `ctx.reserved`, `ctx.references` and the pair and reference-continuity
    requirements in the intent; adds intent['stackup'] and intent['layer_costs'] when there are any, and
    intent['cross_section'] (pcbdc.transmission.stack_of) for a board with impedance or analysis declarations."""
    stack, layers, policies, intent = ctx.stack, ctx.layers, ctx.policies, ctx.intent
    reserved, references = ctx.reserved, ctx.references
    gaps = [nm(g) for g in stack.get('dielectric_mm') or []]
    metal = [nm(stack['copper_thickness_mm'].get(l, 0.035)) for l in layers]
    if gaps:
        intent['stackup'] = dict(dielectric_nm=gaps, copper_nm=metal)
    if intent.get('impedances') or intent.get('circuit_analyses'):
        from pcbdc.transmission import stack_of

        intent['cross_section'] = stack_of(stack)  # materials for the impedance audit and the layout simulation
    critical = [n for item in intent.get('diff_pairs', []) for n in (item['a'], item['b'])] + [
        n for item in intent.get('reference_continuity', []) for n in item['nets']
    ]
    layer_costs = {}
    for name in dict.fromkeys(list(policies) + critical):
        policy = policies.get(name, {})
        allowed = [
            l
            for l in policy.get('layers', stack['routing_layers'])
            if l in stack['routing_layers'] and l not in reserved
        ]
        if policy.get('prefer_layers'):
            order = [l for l in policy['prefer_layers'] if l in allowed]
            cost = {l: 100 + 100 * order.index(l) if l in order else 100 + 100 * len(order) for l in allowed}
        elif name in critical and gaps and references:
            distance = {l: plane_distance(l, layers, references, gaps, metal) for l in allowed}
            nearest = min((v for v in distance.values() if v is not None), default=None)
            cost = {l: 100 if distance[l] == nearest else 300 for l in allowed} if nearest is not None else {}
        else:
            continue
        cost = {str(layers.index(l)): pct for l, pct in cost.items() if pct > 100}
        if cost:
            layer_costs[name] = cost
    if layer_costs:
        intent['layer_costs'] = layer_costs


def plane_distance(
    layer: str, layers: Sequence[str], references: Iterable[str], gaps: Sequence[int], metal: Sequence[int]
) -> int | None:
    """Distance in nm through dielectric and copper from a layer to the nearest reserved plane layer."""
    i = layers.index(layer)
    best = None
    for other in references:
        j = layers.index(other)
        lo, hi = sorted((i, j))
        distance = sum(gaps[lo:hi]) + sum(metal[lo + 1 : hi])
        if i != j and (best is None or distance < best):
            best = distance
    return best


def price_plane_areas(ctx: Compilation) -> None:
    """Guarded patches: planes declared with route_cost_pct, as layer index, bounding box (nm), percentage
    and own net.

    Reads `ctx.plane_declarations` and design['planes']; adds intent['area_costs'] when there are any."""
    nets = ctx.design['nets']
    area_costs = []
    for p, q in zip(ctx.plane_declarations, ctx.design['planes']):
        if p.get('route_cost_pct'):
            xs = [v['x'] for v in q['outline']['vertices']]
            ys = [v['y'] for v in q['outline']['vertices']]
            area_costs.append(
                dict(
                    layer=q['layer'],
                    box_nm=[min(xs), min(ys), max(xs), max(ys)],
                    pct=p['route_cost_pct'],
                    net=nets[q['net']]['name'],
                )
            )
    if area_costs:
        ctx.intent['area_costs'] = area_costs


def state_requirements(ctx: Compilation) -> None:
    """Add one requirement per explicit-copper net and note that no requirement is checked at compilation.

    Reads design['nets'], design['planes'] and intent['requirements']; appends to intent['requirements'] and
    lists every requirement in `ctx.compatibility` as still to be verified by an independent checker."""
    intent, compatibility = ctx.intent, ctx.compatibility
    nets, planes = ctx.design['nets'], ctx.design['planes']
    if any(n.get('require_explicit_copper') for n in nets):
        intent['requirements'] = list(intent['requirements'])
        for n in nets:
            if n.get('require_explicit_copper'):
                trunks = [q['name'] for q in planes if q.get('trunk') and nets[q['net']] is n]
                text = (
                    'All terminals of '
                    + n['name']
                    + ' connected by tracks/vias and the filled islands of its trunk pour(s) '
                    + ', '.join(trunks)
                    + '; no other pours'
                    if trunks
                    else 'All terminals of ' + n['name'] + ' connected by tracks/vias without relying on pours'
                )
                intent['requirements'].append(
                    dict(id='explicit-copper:' + n['name'], cls='hard', text=text, check='explicit-copper-net')
                )
    for item in intent['requirements']:
        compatibility['preserved_unverified'].append(
            dict(
                path='requirements/' + item['id'],
                value=item,
                status='independent checker required; no result at compilation',
            )
        )


def group_components(ctx: Compilation) -> None:
    """Group the components: each functional block the board declares, then one group per module for the rest.

    Reads board.functional_groups and each component's module; adds design['functional_groups']."""
    board, ci = ctx.board, ctx.component_index
    components, groups = ctx.design['components'], ctx.design['functional_groups']
    owned = set()
    for name, refs in board.functional_groups.items():
        if len(set(refs)) != len(refs) or any(ref not in ci or ref in owned for ref in refs):
            raise ValueError('Unknown or duplicate functional owner in ' + name)
        owned.update(refs)
        groups.append(dict(name=name, components=[ci[ref] for ref in refs], source='functional_block'))
    modules = {}
    for i, c in enumerate(components):
        if c['reference'] not in owned:
            modules.setdefault(c['module'], []).append(i)
    groups.extend(
        dict(name='module/' + name, components=members, source='authored module; may be generic')
        for name, members in sorted(modules.items())
    )


def compile_interfaces(ctx: Compilation) -> None:
    """One row per bus between two components, after checking that both ends carry every net of the bus.

    Reads board.intent['buses'] and design['pads']; adds design['interfaces']."""
    board, ci, names = ctx.board, ctx.component_index, ctx.names
    pads, interfaces = ctx.design['pads'], ctx.design['interfaces']
    for bus in board.intent.get('buses', []):
        if bus['from'] not in ci or bus['to'] not in ci or bus['from'] == bus['to']:
            raise ValueError('Invalid interface endpoints: ' + bus['name'])
        if not bus.get('nets'):
            raise ValueError('Interface needs explicit net membership: ' + bus['name'])
        members = bus['nets']
        if not members or len(set(members)) != len(members) or any(n not in names for n in members):
            raise ValueError('Invalid interface membership: ' + bus['name'])
        ids = [names.index(n) for n in members]
        for endpoint in (ci[bus['from']], ci[bus['to']]):
            if any(not any(p['component'] == endpoint and p['net'] == n for p in pads) for n in ids):
                raise ValueError('Interface net missing from endpoint: ' + bus['name'])
        interfaces.append(
            dict(
                name=bus['name'],
                source=ci[bus['from']],
                destination=ci[bus['to']],
                nets=ids,
                source_json=canonical(bus),
            )
        )
    if len({i['name'] for i in interfaces}) != len(interfaces):
        raise ValueError('Duplicate interface name')


def finish_design(ctx: Compilation) -> None:
    """Fill in the rest of the design: name, outline, layers, the capabilities a reader needs, and the
    physical, intent, compatibility and provenance records as canonical JSON.

    Reads the board outline, the stackup and everything compiled so far; after this pass every key of
    empty_design() is set."""
    board, stack, layers, ci = ctx.board, ctx.stack, ctx.layers, ctx.component_index
    reserved, references = ctx.reserved, ctx.references
    nets, planes, interfaces = ctx.design['nets'], ctx.design['planes'], ctx.design['interfaces']
    ctx.design.update(
        name=board.name,
        required_capabilities=['physical-ir-v1']
        + (['physical-planes-v1'] if planes else [])
        + (['physical-interfaces-v1'] if interfaces else [])
        + (['physical-plane-access-v1'] if any(p.get('prefer_access_vias') for p in planes) else [])
        + (['physical-explicit-copper-v1'] if any(n.get('require_explicit_copper') for n in nets) else [])
        + (['physical-trunk-pours-v1'] if any(p.get('trunk') for p in planes) else []),
        outline=polygon(board.outline.outer),
        cutouts=[polygon(p) for p in board.outline.cutouts],
        layers=[
            dict(
                name=l,
                routing=l in stack['routing_layers'] and l not in reserved,
                reference_net=references.get(l, -1),
                copper_thickness_nm=nm(stack['copper_thickness_mm'].get(l, 0.035)),
            )
            for l in layers
        ],
        allowed_overlaps=[
            dict(a=ci[item['refs'][0]], b=ci[item['refs'][1]], reason=item['reason'])
            for item in board.physical['overlaps']
        ],
        physical_json=canonical(board.physical),
        intent_json=canonical(ctx.intent),
        compatibility_json=canonical(ctx.compatibility),
        provenance_json=canonical(
            dict(sources=ctx.sources, compiler='pcbdc/frontend-v1', build_args=ctx.build_args or {})
        ),
    )


def set_trunk_minimums(ctx: Compilation) -> None:
    """Per-layer minimum width outside pad necks (route_net trunk_min_mm, else derived from the power budget
    by pcbdc.annotations.trunk_minimums). Written only to nets where it exceeds the declared width; the full
    derivation table is recorded in the intent (trunk_minimums) for reports and checks.

    Reads the finished design and `ctx.explicit_trunk`; adds trunk_min_nm to those nets,
    intent['trunk_minimums'] and `ctx.trunk_rows`."""
    from pcbdc.annotations import trunk_minimums as derive_trunk_minimums

    data, intent, layers, nets = ctx.design, ctx.intent, ctx.layers, ctx.design['nets']
    ctx.trunk_rows = trunk_rows = derive_trunk_minimums(data, ctx.explicit_trunk)
    if trunk_rows:
        index = {n['name']: n for n in nets}
        for row in trunk_rows:
            values = [
                round(row['layers'][l]['applied_mm'] * 1e6)
                if l in row['layers'] and row['layers'][l]['effective']
                else 0
                for l in layers
            ]
            if any(values):
                index[row['net']]['trunk_min_nm'] = values
        intent['trunk_minimums'] = dict(
            method='pcbdc.flow.trunk_minimums: largest branch per layer (IPC-2221, ampacity ratings); '
            'trunk where the copper is necessarily shared; explicit trunk_min_mm wins',
            nets=trunk_rows,
        )
        data['intent_json'] = canonical(intent)


def set_branch_currents(ctx: Compilation) -> None:
    """Per-pin branch currents (pcbdc.annotations.branch_currents): the router's per-branch backbone attaches pads
    heaviest first from the strongest entry and holds each branch to its own width; recorded in the intent
    like the trunk minima. Nets without budgeted current get no fields.

    Reads the finished design, `ctx.explicit_trunk` and `ctx.trunk_rows`; adds the branch fields to those
    nets and intent['branch_currents']."""
    from pcbdc.annotations import branch_currents, branch_fields

    data, intent, layers, nets, policies = ctx.design, ctx.intent, ctx.layers, ctx.design['nets'], ctx.policies
    branch_rows = branch_currents(data, ctx.explicit_trunk, ctx.trunk_rows)
    if branch_rows:
        index = {n['name']: n for n in nets}
        for name_, fields in branch_fields(
            branch_rows, layers, (intent.get('via_current_table') or {}).get('rows')
        ).items():
            index[name_].update(fields)
            if policies.get(name_, {}).get('branch_only_strict'):  # absent: no field
                if policies[name_]['branch_only_strict'] is not True:
                    raise ValueError('branch_only_strict must be boolean')
                index[name_]['branch_only_strict'] = True
        intent['branch_currents'] = dict(
            method='pcbdc.flow.branch_currents: per-pin branch current per tree/mode (max over modes '
            "sets the pin's own width, IPC-2221, ampacity ratings); explicit trunk_min_mm wins",
            nets=branch_rows,
        )
        data['intent_json'] = canonical(intent)


def add_typed_intent(ctx: Compilation) -> None:
    """Typed placement intent (authored > frozen > default): the engine reads these tables, the report
    explains every default and ambiguity. The design is complete after this pass and gets its hash.

    Reads the design, the intent and board.placement_intent; adds design['relationships'], ['ownership'],
    ['placement_groups'], ['power_trees'] and ['semantic_hash'], and `ctx.relationships` and
    `ctx.intent_report` for the report."""
    data, intent = ctx.design, ctx.intent
    relationships, ownership, placement_groups, intent_report = typed_intent.derive(
        data, intent, ctx.board.placement_intent
    )
    data.update(
        minor=3,
        relationships=[{k: v for k, v in r.items() if v is not None} for r in relationships],
        ownership=ownership,
        placement_groups=placement_groups,
        power_trees=typed_intent.power_model(data, intent),
    )
    data['semantic_hash'] = hashlib.sha256(canonical(data).encode()).hexdigest()
    ctx.relationships, ctx.intent_report = relationships, intent_report


def write_report(ctx: Compilation) -> None:
    """The report returned beside the design: toolchain identity, the intent and layout findings, the
    electrical rule report, counts and what passed through unchecked.

    Reads the finished design; adds `ctx.report`."""
    board, data, compatibility = ctx.board, ctx.design, ctx.compatibility
    components, pads, nets, layers = data['components'], data['pads'], data['nets'], ctx.layers
    revision = subprocess.run(
        ['git', '-C', str(ROOT), 'rev-parse', 'HEAD'], capture_output=True, text=True, check=False
    )
    ctx.report = dict(
        toolchain=dict(
            policy='the installed pcbdc, not pinned',
            version=pcbdc_version(),
            revision=revision.stdout.strip() if revision.returncode == 0 else None,
        ),
        intent=ctx.intent_report,
        layout=ctx.layout_findings,
        erc=erc_report(data, ctx.relationships),
        board=board.name,
        components=len(components),
        pads=len(pads),
        nets=len(nets),
        layers=len(layers),
        shapes={s: sum(p['shape'] == s for p in pads) for s in sorted({p['shape'] for p in pads})},
        placement_domains={
            s: sum(c['domain']['kind'] == s for c in components)
            for s in sorted({c['domain']['kind'] for c in components})
        },
        compilation_s=time.perf_counter() - ctx.started,
        semantic_hash=data['semantic_hash'],
        compatibility=compatibility,
        status='compiled-unplaced-unrouted',
        heuristic_steering_enabled=False,
    )


# ---- Part 3: units and geometry ----
#
# Lengths are integer nanometres and angles integer microdegrees, both rounded half to even from the decimal
# text of the authored value, so the same board source gives the same numbers on every machine.


def nm(value: float | str | Decimal) -> int:
    """Millimetres to integer nanometres."""
    value = Decimal(str(value))
    if not value.is_finite() or abs(value) > Decimal(LIMIT_NM) / 1_000_000:
        raise ValueError('Coordinate outside supported finite range')
    return int((value * 1_000_000).to_integral_value(rounding=ROUND_HALF_EVEN))


def angle(value: float | str | Decimal) -> int:
    """Degrees to integer microdegrees in [0, 360)."""
    return nm(Decimal(str(value)) % 360) % 360_000_000


def point(values: Sequence[float]) -> dict[str, int]:
    """An (x, y) pair in millimetres as {x, y} in nanometres."""
    if len(values) != 2:
        raise ValueError('Expected an XY pair')
    return dict(x=nm(values[0]), y=nm(values[1]))


def polygon(points: Iterable[Sequence[float]]) -> Report:
    """A list of (x, y) in millimetres as {vertices: [...]} in nanometres."""
    result = [point(p) for p in points]
    if len(result) < 3 or len({(p['x'], p['y']) for p in result}) != len(result):
        raise ValueError('Polygon requires three or more distinct vertices')
    return dict(vertices=result)


def mask(names: Iterable[str], layers: Sequence[str]) -> int:
    """Copper layer names (also '*.Cu' and 'F&B.Cu') as a bit mask over the board's layers; other layers are
    ignored."""
    result = 0
    for name in names:
        if name == '*.Cu':
            result |= (1 << len(layers)) - 1
        elif name == 'F&B.Cu':
            result |= 1 | (1 << (len(layers) - 1))
        elif name in layers:
            result |= 1 << layers.index(name)
        elif name.endswith('.Cu'):
            raise ValueError('Unknown copper layer ' + name)
    return result


def atomic_write(path: Path | str, data: bytes) -> None:
    """Write bytes to a file so that a reader sees the old content or the new, never a part of it."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix='.' + path.name, dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as output:
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


# ---- Part 4: S-expression reader for KiCad footprints ----
#
# Reads the text into nested lists of strings. Nothing is evaluated, quoted atoms keep their content, and the
# number of tokens and the nesting depth are bounded.

TOKEN = re.compile(r'\s*(?:(\()|(\))|("(?:[^"\\]|\\.)*")|([^\s()"]+))')


def parse(text: str) -> SExpr:
    """A footprint file as nested lists: '(pad "1" smd)' becomes ['pad', '1', 'smd']."""
    stack, root, position, tokens = [], None, 0, 0
    while position < len(text):
        match = TOKEN.match(text, position)
        if not match:
            if not text[position:].strip():
                break
            raise ValueError(f'Invalid footprint syntax at byte {position}')
        position = match.end()
        tokens += 1
        if tokens > 2_000_000 or len(stack) > 128:
            raise ValueError('Footprint exceeds parser resource limits')
        opening, closing, quoted, atom = match.groups()
        if opening:
            node = []
            if stack:
                stack[-1].append(node)
            elif root is not None:
                raise ValueError('Multiple footprint roots')
            else:
                root = node
            stack.append(node)
        elif closing:
            if not stack:
                raise ValueError('Unmatched footprint closing parenthesis')
            stack.pop()
        else:
            if not stack:
                raise ValueError('Footprint atom outside root')
            stack[-1].append(json.loads(quoted) if quoted else atom)
    if stack or root is None:
        raise ValueError('Truncated or empty footprint')
    return root


def children(node: SExpr, key: str) -> list[SExpr]:
    """Every sub-list of a node that starts with `key`."""
    return [item for item in node if isinstance(item, list) and item and item[0] == key]


def child(node: SExpr, key: str, default: Any = None) -> Any:
    """The content (without the key) of the one sub-list that starts with `key`, else `default`."""
    found = children(node, key)
    if len(found) > 1:
        raise ValueError('Duplicate footprint field: ' + key)
    return found[0][1:] if found else default


# ---- Part 5: assets shared by content ----
#
# Footprints, 3D models and engine libraries never change once written, so one copy per content hash is kept
# in a store (PCBDC_ASSET_STORE, else the cache directory) and bundles link to it. Board state that a run
# generates is not an asset and stays in its own directory.


def default_store() -> Path:
    """The directory of the shared store."""
    override = os.environ.get('PCBDC_ASSET_STORE')
    if override:
        return Path(override).expanduser().resolve()
    return cache_root() / 'assets' / 'sha256'


STORE = default_store()
ASSET_SUFFIXES = {'.step', '.stp', '.wrl', '.kicad_mod', '.dylib', '.so', '.dll'}


def file_sha256(path: Path | str) -> str:
    """SHA-256 of a file's content, as hex."""
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def asset_object(sha256: str, *, store: Path | str | None = None) -> Path:
    """Path of the stored object with this hash (whether or not it exists yet)."""
    if not re.fullmatch(r'[0-9a-f]{64}', sha256):
        raise ValueError('Invalid shared asset SHA-256')
    return Path(store or STORE).resolve() / sha256[:2] / sha256


def intern_bytes(raw: bytes, sha256: str | None = None, *, store: Path | str | None = None) -> Path:
    """Put bytes into the store under their hash and return the object's path. An object that exists is
    verified and kept."""
    actual = hashlib.sha256(raw).hexdigest()
    if sha256 is not None and actual != sha256:
        raise ValueError('Asset changed before publication')
    target = asset_object(actual, store=store)
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        if file_sha256(target) != actual:
            raise ValueError('Corrupt immutable shared asset: ' + str(target))
        return target
    # Publish exclusively, so concurrent compilers never replace a live object.
    descriptor, temporary = tempfile.mkstemp(prefix='.asset-', dir=target.parent)
    temporary = Path(temporary)
    try:
        with os.fdopen(descriptor, 'wb') as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.chmod(0o444)
        try:
            os.link(temporary, target)
        except FileExistsError:
            if file_sha256(target) != actual:
                raise ValueError('Corrupt concurrently published asset: ' + str(target))
    finally:
        temporary.unlink(missing_ok=True)
    return target


def publish_asset(
    source: Path | str,
    destination: Path | str,
    sha256: str | None = None,
    *,
    store: Path | str | None = None,
    shared: bool = True,
) -> str:
    """Put a verified asset at `destination` as a link into the store, never rewriting a file that exists.

    shared=False writes a regular copy instead, for a bundle that is handed to another machine. A
    destination that already holds the same content is left as it is; one that holds other content is an
    error.
    """
    source, destination = Path(source), Path(destination)
    raw = source.read_bytes()
    actual = hashlib.sha256(raw).hexdigest()
    if sha256 is not None and actual != sha256:
        raise ValueError('Asset digest mismatch: ' + str(source))
    destination.parent.mkdir(parents=True, exist_ok=True)
    # macOS aliases /var to /private/var. Relative links must count the real
    # parent's components, without resolving an existing destination symlink.
    destination = destination.parent.resolve() / destination.name
    if os.path.lexists(destination):
        if destination.is_file() and file_sha256(destination) == actual:
            return str(destination)
        raise ValueError('Refusing to change existing trial asset: ' + str(destination))
    if shared:
        stored = intern_bytes(raw, actual, store=store)
        destination.symlink_to(os.path.relpath(stored, destination.parent))
    else:
        # Exclusive creation also protects a destination published concurrently.
        with destination.open('xb') as stream:
            stream.write(raw)
    return str(destination)


def copy_trial_file(source: Path | str, destination: Path | str, *, follow_symlinks: bool = True) -> str | Path:
    """Copy function for shutil.copytree: assets become links into the store, every other file is copied.

    An asset link is made anew relative to its new parent, because a relative symlink copied as it is into
    a deeper directory would break. Assets are verified by content.
    """
    if Path(destination).is_dir():
        destination = Path(destination) / Path(source).name
    if Path(source).suffix.lower() in ASSET_SUFFIXES:
        return publish_asset(source, destination)
    return shutil.copy2(source, destination, follow_symlinks=follow_symlinks)


# ---- Part 6: electrical rule report ----
#
# Pin roles come from the board source (Pin(role=...)). A board that declares every pin passive gets a report
# that says so; nothing here invents roles from reference designators or values. The report is advisory: its
# findings are data for the designer and for placement and routing intent, not an acceptance gate.

DRIVERS = ('output', 'power_out', 'bidirectional', 'open_collector')


def erc_report(data: Design, relationships: Iterable[Mapping[str, Any]] = ()) -> Report:
    """Findings from pin roles on a compiled design: nets with several drivers, inputs without a driver,
    power pins without a decoupling relationship, and typed pins left unconnected."""
    components, pads, nets = data['components'], data['pads'], data['nets']
    roles = {}
    typed_parts = 0
    for i, c in enumerate(components):
        pins = _pin_roles(c)
        if any(r != 'passive' for r in pins.values()):
            typed_parts += 1
        for number, role in pins.items():
            roles[(i, number)] = role
    by_net = defaultdict(list)
    for p in pads:
        if p['net'] >= 0:
            by_net[p['net']].append((p['component'], p['number'], roles.get((p['component'], p['number']), 'passive')))
    findings = []
    for net, members in by_net.items():
        drivers = [(c, n) for c, n, r in members if r in ('output', 'power_out')]
        if len(drivers) > 1:
            findings.append(
                dict(
                    kind='multiple-drivers',
                    net=nets[net]['name'],
                    pins=[components[c]['reference'] + '.' + n for c, n in drivers],
                )
            )
        inputs = [(c, n) for c, n, r in members if r == 'input']
        if (
            inputs
            and not any(r in DRIVERS for _, _, r in members)
            and len(members) > 1
            and all(r != 'passive' for _, _, r in members)
        ):
            findings.append(
                dict(
                    kind='input-without-driver',
                    net=nets[net]['name'],
                    pins=[components[c]['reference'] + '.' + n for c, n in inputs],
                )
            )
    decoupled = defaultdict(set)
    for rel in relationships:
        if rel.get('kind') == 'decouples' and rel.get('b') and rel['b'].get('component', -1) >= 0:
            for pad in rel['b']['pads']:
                decoupled[rel['b']['component']].add(pads[pad]['number'])
    for (i, number), role in roles.items():
        if role == 'power_in' and number not in decoupled[i]:
            findings.append(dict(kind='power-pin-without-decoupling', pin=components[i]['reference'] + '.' + number))
    unbound = sum(
        1 for p in pads if p['net'] < 0 and roles.get((p['component'], p['number']), 'passive') in ('input', 'power_in')
    )
    return dict(
        scope='advisory; authored pin roles only',
        typed_parts=typed_parts,
        parts=len(components),
        findings=findings,
        unbound_typed_pins=unbound,
        by_kind={k: sum(1 for f in findings if f['kind'] == k) for k in sorted({f['kind'] for f in findings})},
    )


def _pin_roles(component):
    """{pad number: role} from a component's metadata; a pin without a role is passive."""
    try:
        meta = json.loads(component.get('metadata_json') or '{}')
    except ValueError:
        return {}
    return {
        str((pin or {}).get('number', number)): (pin or {}).get('role', 'passive')
        for number, pin in (meta.get('pins') or {}).items()
    }
