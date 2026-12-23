# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""A pcbdc project: the directory that holds a hardware design, and the purchasing choices saved in it.

A project is a directory with a `pcbdc.toml`. It contains the board definitions (Python files, one module per
board), the shared assets (footprints, 3D models) and `selections.json`, the record of which purchasable part
was chosen for each component. pcbdc itself lives elsewhere and keeps its build and cache directories out of
the project.

    [project]                      # pcbdc.toml; every key is optional
    boards = "boards"              # board definitions (default: boards/, or designs/ when only that exists)
    assets = "assets"              # footprints and models of this project
    selections = "selections.json"
    [assets]
    global = ["/usr/share/kicad"]  # further asset directories, searched after the project's own
    [boards]
    main = "main_r2.py"            # optional short names for board files

    project = Project.open()                  # the active project, $PCBDC_PROJECT, or the pcbdc.toml above the cwd
    with project.activate():                  # Project.open() anywhere below now returns this project
        board = project.module('main').build()
    footprint = project.asset('footprints/Package_SO.pretty/SOIC-8.kicad_mod')

The names a reader needs: `Project` (open, activate, module, asset, sources), `ENGINE_ROOT`, `build_root()` and
`cache_root()` for pcbdc's own directories, and `assignment()` / `set_assignment()` for the selection database.

Parts
  1. Project: open a project, load its boards, find its assets
  2. Steps of opening a project
  3. pcbdc's own directories and version: ENGINE_ROOT, build_root, cache_root, pcbdc_version
  4. The selection database
  5. Content identities: digest, file_digest, canonical, machine_profile
  6. Where a declaration was made: authored_at, authored_frame
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass
import hashlib
import importlib
import importlib.util
import os
from pathlib import Path
import re
import sys
import tomllib
import types
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from pcbdc.board import Report

_CURRENT: ContextVar[Project | None] = ContextVar('pcbdc_project', default=None)


# ---- Part 1: Project ------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class Project:
    """One opened project: its directories and the short board names of pcbdc.toml."""

    root: Path
    designs: Path  # the board-definition directory, whatever it is called in this project
    boards: dict[str, str]  # [boards] of pcbdc.toml: {short name: module name or file}
    assets: Path
    selections: Path
    global_assets: tuple[Path, ...] = ()

    @property
    def definitions(self) -> Path:
        """The board-definition directory."""
        return self.designs

    @classmethod
    def open(cls, path: str | Path | None = None) -> Project:
        """The project at `path` (its directory or its pcbdc.toml). Without a path: the active project, then
        $PCBDC_PROJECT, then the nearest pcbdc.toml at or above the working directory."""
        if path is None:
            active = _CURRENT.get()
            if active is not None:
                return active
        root = _project_root(path)
        data = tomllib.loads((root / 'pcbdc.toml').read_text())
        settings = data.get('project', {})
        default = 'boards' if (root / 'boards').is_dir() else 'designs'
        definitions = _inside(root, settings.get('boards', settings.get('designs', default)))
        if not definitions.is_dir():
            raise ValueError('Missing board definitions directory: ' + str(definitions))
        assets = _inside(root, settings.get('assets', 'assets'))
        # A project that keeps its selections beside the board definitions is read from there.
        beside_boards = root / 'designs/selected_parts.json'
        selections = _inside(
            root,
            settings.get(
                'selections', 'selections.json' if not beside_boards.exists() else 'designs/selected_parts.json'
            ),
        )
        global_assets = _global_asset_directories(root, assets, data.get('assets', {}).get('global', []))
        return cls(root, definitions, data.get('boards', {}), assets, selections, global_assets)

    @contextmanager
    def activate(self) -> Iterator[Project]:
        """Make this the project Project.open() returns inside the `with` block."""
        token = _CURRENT.set(self)
        try:
            yield self
        finally:
            _CURRENT.reset(token)

    # ---- boards ----
    def module(self, name: str) -> types.ModuleType:
        """Import a board definition: a short name from [boards], a dotted module name or a .py file inside
        the definitions directory. The module usually offers build()."""
        target = self.boards.get(name, name)
        if not isinstance(target, str):
            raise ValueError('Board alias must name a Python definition')
        if target.endswith('.py'):
            file = (self.root / target).resolve()
            if not file.is_file():
                file = (self.designs / target).resolve()
            if not file.is_relative_to(self.designs) or not file.is_file():
                raise ValueError('Board file must be inside the definitions directory')
            target = '.'.join(file.relative_to(self.designs).with_suffix('').parts)
        if re.fullmatch(r'[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*', target) is None:
            raise ValueError('Board must identify a module in the project definitions')
        return importlib.import_module(_definitions_package(self.designs) + '.' + target)

    # ---- assets ----
    def asset_candidates(self, relative: str | Path) -> list[Path]:
        """Every place an asset may be: the project's asset directory first, then the global ones."""
        p = Path(relative)
        if p.is_absolute() or '..' in p.parts:
            raise ValueError('Asset names must be relative paths without ..')
        return [(root / p).resolve() for root in (self.assets, *self.global_assets)]

    def asset(self, relative: str | Path) -> Path:
        """The first existing file of that relative name; the project's own copy wins."""
        paths = self.asset_candidates(relative)
        for path in paths:
            if path.is_file():
                return path
        raise FileNotFoundError('Missing shared asset ' + str(relative) + '; searched ' + ', '.join(map(str, paths)))

    def asset_folders(self, relative: str | Path) -> list[Path]:
        """Every existing directory of that relative name (a footprint library may exist in several places)."""
        paths = [p for p in self.asset_candidates(relative) if p.is_dir()]
        if not paths:
            raise FileNotFoundError('Missing shared asset directory: ' + str(relative))
        return paths

    # ---- sources, for provenance records ----
    def source_name(self, path: str | Path) -> str:
        """A source file's name in records: relative to the project, or 'pcbdc/...' for a file of the tool."""
        path = Path(path).resolve()
        if path.is_relative_to(self.root):
            return str(path.relative_to(self.root))
        if path.is_relative_to(ENGINE_ROOT):
            return 'pcbdc/' + str(path.relative_to(ENGINE_ROOT))
        raise ValueError(f'Source lies outside the project and PCBDC: {path}')

    def sources(self) -> dict[str, str]:
        """{source name: sha256} of pcbdc.toml and every Python file in the definitions directory."""
        paths = [self.root / 'pcbdc.toml', *sorted(self.designs.rglob('*.py'))]
        return {self.source_name(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in paths}


def current_project() -> Project | None:
    """The project activated with Project.activate(), or None."""
    return _CURRENT.get()


def project_root() -> Path:
    """The root directory of the project Project.open() finds."""
    return Project.open().root


# ---- Part 2: steps of opening a project -------------------------------------------------------------------------
def _project_root(path) -> Path:
    """The directory holding pcbdc.toml: from `path`, else $PCBDC_PROJECT, else at or above the working directory."""
    if path is None:
        path = os.environ.get('PCBDC_PROJECT')
    if path is None:
        here = Path.cwd().resolve()
        path = next((p for p in (here, *here.parents) if (p / 'pcbdc.toml').is_file()), None)
    if path is None:
        raise ValueError('Select a design project with --project PATH or PCBDC_PROJECT')
    root = Path(path).expanduser().resolve()
    if root.is_file():
        root = root.parent
    config = root / 'pcbdc.toml'
    if not config.is_file():
        raise ValueError(f'Missing project configuration: {config}')
    return root


def _inside(root, value) -> Path:
    """A configured path, which must not leave the project."""
    result = (root / value).resolve()
    if not result.is_relative_to(root):
        raise ValueError('Project paths must stay inside the project')
    return result


def _global_asset_directories(root, assets, configured) -> tuple:
    """Asset directories outside the project, in search order: [assets] global of pcbdc.toml, $PCBDC_ASSET_PATH,
    then the user's data directory. Relative entries are taken from the project root."""
    if not isinstance(configured, list) or any(not isinstance(p, str) for p in configured):
        raise ValueError('assets.global must be a list of directories')
    paths = [
        *configured,
        *filter(None, os.environ.get('PCBDC_ASSET_PATH', '').split(os.pathsep)),
        str(Path(os.environ.get('XDG_DATA_HOME', str(Path.home() / '.local/share'))) / 'pcbdc/assets'),
    ]
    found = []
    for value in paths:
        p = Path(os.path.expandvars(value)).expanduser()
        p = (root / p).resolve() if not p.is_absolute() else p.resolve()
        if p not in found and p != assets:
            found.append(p)
    return tuple(found)


def _definitions_package(directory) -> str:
    """Name of the Python package that stands for a definitions directory, created on first use. The name
    depends on the directory, so boards of two projects with the same file names do not collide."""
    prefix = '_pcbdc_project_' + hashlib.sha256(str(directory).encode()).hexdigest()[:20]
    if prefix in sys.modules:
        return prefix
    init = directory / '__init__.py'
    if init.is_file():
        spec = importlib.util.spec_from_file_location(prefix, init, submodule_search_locations=[str(directory)])
        package = importlib.util.module_from_spec(spec)
        sys.modules[prefix] = package
        try:
            spec.loader.exec_module(package)
        except BaseException:
            sys.modules.pop(prefix, None)
            raise
    else:
        package = types.ModuleType(prefix)
        package.__path__ = [str(directory)]
        package.__package__ = prefix
        package.__spec__ = importlib.machinery.ModuleSpec(prefix, loader=None, is_package=True)
        package.__spec__.submodule_search_locations = [str(directory)]
        sys.modules[prefix] = package
    return prefix


# ---- Part 3: pcbdc's own directories ----------------------------------------------------------------------------
# The tool's files are found from its own checkout or from the environment, never through a project.
ENGINE_ROOT = Path(__file__).resolve().parents[2]


def build_root() -> Path:
    """Where the native library is built: $PCBDC_BUILD_DIR, else build/ in the pcbdc checkout."""
    return Path(os.environ.get('PCBDC_BUILD_DIR', ENGINE_ROOT / 'build')).expanduser().resolve()


def cache_root() -> Path:
    """Where pcbdc caches derived files: $PCBDC_CACHE_DIR, else .cache/ in the pcbdc checkout."""
    return Path(os.environ.get('PCBDC_CACHE_DIR', ENGINE_ROOT / '.cache')).expanduser().resolve()


def pcbdc_version() -> str:
    """The version stated once in pyproject.toml: from the installed metadata, else from a source checkout."""
    import importlib.metadata

    try:
        return importlib.metadata.version('pcbdc')
    except importlib.metadata.PackageNotFoundError:
        return tomllib.loads((ENGINE_ROOT / 'pyproject.toml').read_text())['project']['version']


# ---- Part 4: the selection database -----------------------------------------------------------------------------
# selections.json holds a catalogue of purchasable parts and, per board, which catalogue part each component
# reference uses: {'schema_version': 2, 'parts': {...}, 'assignments': {board: {reference: row}}}. Each row
# names its board. Schema 1 kept one flat {reference: row} table for all boards; it is still read.
_MISSING = object()


def assignment(data: Report, board: str, ref: str, default: Any = _MISSING) -> Any:
    """The purchasing row of one component of one board; KeyError without a default when there is none."""
    version = data.get('schema_version')
    if version == 2:
        row = data.get('assignments', {}).get(board, {}).get(ref, _MISSING)
    elif version == 1:
        row = data.get('assignments', {}).get(ref, _MISSING)
        if row is not _MISSING and row['board'] != board:
            row = _MISSING
    else:
        raise ValueError('Unsupported selection database')
    if row is _MISSING:
        if default is _MISSING:
            raise KeyError('Missing purchasing assignment: ' + board + '/' + ref)
        return default
    return row


def set_assignment(data: Report, board: str, ref: str, row: Report) -> None:
    """Store the purchasing row of one component; the row must name the same board."""
    if row.get('board') != board:
        raise ValueError('Selection board identity mismatch')
    if data.get('schema_version') == 2:
        data['assignments'].setdefault(board, {})[ref] = row
    elif data.get('schema_version') == 1:
        old = data['assignments'].get(ref)
        if old and old['board'] != board:
            raise ValueError('Upgrade selections to schema 2 before reusing references across boards')
        data['assignments'][ref] = row
    else:
        raise ValueError('Unsupported selection database')


def upgrade(data: Report) -> Report:
    """A copy of the selection database in schema 2 (assignments grouped by board)."""
    result = deepcopy(data)
    if result.get('schema_version') == 2:
        return result
    if result.get('schema_version') != 1:
        raise ValueError('Unsupported selection database')
    grouped = {}
    for ref, row in result['assignments'].items():
        grouped.setdefault(row['board'], {})[ref] = row
    result.update(schema_version=2, assignments=grouped)
    return result


def clone_board(data: Report, source: str, target: str) -> Report:
    """A copy of the database in which a new board revision starts with the choices of an existing one.

    Qualification is copied with the choices, so an exporter must still compare value, footprint and
    procurement with each compiled component of the new board: a component that changed in the new revision
    does not inherit approval silently.
    """
    result = upgrade(data)
    if target in result['assignments']:
        raise ValueError('Board already has purchasing assignments: ' + target)
    result['assignments'][target] = {
        ref: dict(deepcopy(row), board=target) for ref, row in result['assignments'][source].items()
    }
    result.setdefault('initialized_from', {})[target] = dict(
        board=source, note='Copied choices; changed source assignments require explicit reconciliation'
    )
    return result


# ---- Part 5: content identities ----
#
# The names every layer uses to identify its inputs and results. Pure functions of their argument (or of the
# machine), so the compiler, the engine and the circuit report can use them without the results layer.


def canonical(value) -> str:
    """The one JSON text of a value: sorted keys, no spaces. Hashes are taken over this text."""
    import json

    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False)


def digest(value) -> str:
    """SHA-256 of a JSON value in canonical form (sorted keys, no spaces)."""
    import json

    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()
    ).hexdigest()


def file_digest(path) -> str:
    """SHA-256 of a file's bytes."""
    h = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()


def machine_profile() -> dict:
    """The machine a measurement ran on: platform, Python, and on macOS the hardware model. Measured once per
    process; every call returns the same dict."""
    import platform
    import subprocess

    if _MACHINE_PROFILE:
        return _MACHINE_PROFILE[0]
    profile = dict(platform=platform.platform(), architecture=platform.machine(), python=sys.version, worker_count=1)
    if sys.platform == 'darwin':
        for key in ('hw.model', 'hw.memsize', 'hw.physicalcpu', 'machdep.cpu.brand_string'):
            result = subprocess.run(['sysctl', '-n', key], capture_output=True, text=True, check=False)
            profile[key] = result.stdout.strip() if result.returncode == 0 else 'unavailable'
    _MACHINE_PROFILE.append(profile)
    return profile


_MACHINE_PROFILE = []  # the one profile machine_profile() measured


# ---- Part 6: where a declaration was made ----
#
# Declarations a board makes (a placement intent, a circuit expectation, a part) record the line of the board
# source that made them, so reports can point the author there. The line is that of the nearest caller outside
# the pcbdc package: a declaration made through further pcbdc code still names the board file, and edits to
# pcbdc itself never change what a board records.


def authored_frame() -> types.FrameType:
    """The stack frame of the nearest caller outside the pcbdc package (the outermost frame if there is none)."""
    frame = sys._getframe(1)
    while frame.f_back is not None and frame.f_globals.get('__name__', '').partition('.')[0] == 'pcbdc':
        frame = frame.f_back
    return frame


def authored_at() -> str:
    """'<file name>:<line>' of the board source line making the current declaration (see authored_frame)."""
    frame = authored_frame()
    return f'{Path(frame.f_code.co_filename).name}:{frame.f_lineno}'
