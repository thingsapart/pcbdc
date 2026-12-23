# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Skip decorators for tests that need optional tools, so a fresh clone tests clean.

Some tests need the built native library, the FlatBuffers compiler `flatc` (to write a bundle), KiCad (for the
independent check), ngspice (simulation: KiCad's libngspice or the program) or the optional SMAC package
(parameter search). Without one of them those tests skip with a
reason that says what is missing and how to get it; with all of them they run unchanged.

    from tests.support import requires_engine, requires_kicad

    @requires_engine
    @requires_kicad
    class RoutingContracts(unittest.TestCase): ...

Names: `requires(*tools)` and the shorthands `requires_native`, `requires_flatc`, `requires_kicad`,
`requires_ngspice`, `requires_smac`, `requires_psutil`, `requires_engine` (flatc and the native library: write a bundle and load it). Each works on a
test method or a whole class. `need(test, *tools)` skips from inside `setUp` or a test.

On a machine that should have everything (CI on a full build), set PCBDC_TEST_REQUIRE_ALL=1: a missing native
library, flatc, KiCad or ngspice then fails the test instead of skipping it. SMAC and psutil always stay optional.

Parts: 1 the tools and how each is found; 2 the decorators.
"""

import functools
import importlib.util
import os
import shutil
import subprocess
import unittest
from pathlib import Path

# ---- Part 1: the tools and how each is found ----------------------------------------------------------------------


def native_found() -> bool:
    """True when the native library is built where pcbdc.engine looks for it."""
    from pcbdc.project import build_root

    from pcbdc.engine import LIBRARY_NAME

    return (build_root() / LIBRARY_NAME).is_file()


def flatc_found() -> bool:
    """True when the FlatBuffers compiler is on PATH."""
    return shutil.which('flatc') is not None


@functools.cache
def kicad_found() -> bool:
    """True when `kicad-cli` and KiCad's Python (both as pcbdc.check finds them) are there and pcbnew imports."""
    from pcbdc.check import find_kicad_cli, kicad_python

    if find_kicad_cli() is None or not Path(kicad_python()).is_file():
        return False
    try:
        probe = subprocess.run([kicad_python(), '-c', 'import pcbnew'], capture_output=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return probe.returncode == 0


def ngspice_found() -> bool:
    """True when pcbdc.sim finds ngspice the way its runner does: $PCBDC_NGSPICE, the program, KiCad's library."""
    from pcbdc.sim.spice import find

    return find() is not None


def smac_found() -> bool:
    """True when the optional SMAC package is installed."""
    return importlib.util.find_spec('smac') is not None


def psutil_found() -> bool:
    """True when the optional psutil package (used by the parallel evaluator pool) is installed."""
    return importlib.util.find_spec('psutil') is not None


# name: (probe, reason when missing, may it be required by PCBDC_TEST_REQUIRE_ALL)
TOOLS = {
    'native': (native_found, 'native library not built: run `pcbdc build`', True),
    'flatc': (flatc_found, 'flatc not found: install FlatBuffers', True),
    'kicad': (kicad_found, 'KiCad not found: install KiCad (kicad-cli and pcbnew)', True),
    'ngspice': (
        ngspice_found,
        'ngspice not found: install KiCad (its libngspice) or ngspice, or set PCBDC_NGSPICE',
        True,
    ),
    'smac': (smac_found, 'SMAC not installed: pip install "pcbdc[search]"', False),
    'psutil': (psutil_found, 'psutil not installed: pip install "pcbdc[search]"', False),
}


def missing(*tools: str) -> list[str]:
    """Reasons for each of `tools` that is absent, in the order given."""
    return [TOOLS[name][1] for name in tools if not TOOLS[name][0]()]


def _strict(*tools: str) -> bool:
    """True when PCBDC_TEST_REQUIRE_ALL=1 and one of the missing `tools` may be required."""
    if os.environ.get('PCBDC_TEST_REQUIRE_ALL') != '1':
        return False
    return any(TOOLS[name][2] and not TOOLS[name][0]() for name in tools)


# ---- Part 2: the decorators ---------------------------------------------------------------------------------------


def need(test: unittest.TestCase, *tools: str) -> None:
    """Skips `test` (or fails it under PCBDC_TEST_REQUIRE_ALL=1) when one of `tools` is absent."""
    reasons = missing(*tools)
    if reasons:
        if _strict(*tools):
            test.fail('; '.join(reasons))
        test.skipTest('; '.join(reasons))


def requires(*tools: str):
    """Decorator for a test method or class that needs every one of `tools` ('native', 'flatc', 'kicad', 'smac', 'psutil').

    Decided once at import: with every tool present the target is returned unchanged; otherwise it is skipped
    (unittest.skip, so setUp and setUpClass never run), or made to fail under PCBDC_TEST_REQUIRE_ALL=1.
    """
    for name in tools:
        if name not in TOOLS:
            raise ValueError(f'unknown tool {name!r}')

    def decorate(target):
        reasons = missing(*tools)
        if not reasons:
            return target
        reason = '; '.join(reasons)
        if not _strict(*tools):
            return unittest.skip(reason)(target)
        if isinstance(target, type):
            return _failing_class(target, reason)

        @functools.wraps(target)
        def fail(self, *args, **kwargs):
            self.fail(reason)

        return fail

    return decorate


def _failing_class(cls, reason):
    """Makes every test of `cls` fail with `reason`, before its fixtures run."""

    @classmethod
    def setUpClass(klass):
        raise AssertionError(reason)

    cls.setUpClass = setUpClass
    return cls


requires_native = requires('native')
requires_flatc = requires('flatc')
requires_kicad = requires('kicad')
requires_smac = requires('smac')
requires_psutil = requires('psutil')
requires_ngspice = requires('ngspice')
requires_engine = requires('flatc', 'native')
