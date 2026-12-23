# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Engine options (pcbdc/engine.py): the Python side, and the native registry when a library is built."""

import unittest

from pcbdc import engine
from tests.support import requires_native


class Recorder:
    """Stands in for a native library: accepts two names."""

    _name = 'recorder'

    def __init__(self):
        self.values = {}

    def pcbdc_set_option(self, name, value):
        if name not in (b'ROUTE_LAYER', b'POLISH', b'CELLS'):
            return -1
        if value is None:
            self.values.pop(name, None)
        else:
            self.values[name] = value
        return 0


class EngineOptions(unittest.TestCase):
    def setUp(self):
        self.saved_values, self.saved_libraries = dict(engine.options._values), dict(engine.options._libraries)
        engine.options._values.clear()
        engine.options._libraries.clear()

    def tearDown(self):
        engine.options._values.clear()
        engine.options._values.update(self.saved_values)
        engine.options._libraries.clear()
        engine.options._libraries.update(self.saved_libraries)

    def test_set_scoped_snapshot_restore(self):
        engine.options.set(route_layer='F.Cu', polish=True)
        self.assertEqual(engine.options.snapshot(), dict(polish='1', route_layer='F.Cu'))
        self.assertTrue(engine.options.enabled('polish'))
        with self.assertRaises(ZeroDivisionError):
            with engine.options.scoped(route_layer='B.Cu', cells='A|B|0|0|0'):
                self.assertEqual(engine.options.get('route_layer'), 'B.Cu')
                1 / 0
        self.assertEqual(
            engine.options.snapshot(), dict(polish='1', route_layer='F.Cu')
        )  # put back, also after an error
        engine.options.set(polish=None)
        self.assertFalse(engine.options.enabled('polish'))
        engine.options.restore(dict(cells=''))
        self.assertEqual(engine.options.snapshot(), dict(cells=''))  # empty is set, not absent
        with self.assertRaises(TypeError):
            engine.options.set(cells=[1])

    def test_a_library_receives_earlier_and_later_options(self):
        engine.options.set(route_layer='F.Cu')
        lib = Recorder()
        engine.options.register(lib)
        self.assertEqual(lib.values, {b'ROUTE_LAYER': b'F.Cu'})
        engine.options.set(polish=1, route_layer=None)
        self.assertEqual(lib.values, {b'POLISH': b'1'})
        with self.assertRaises(KeyError):
            engine.options.set(no_such_option=1)
        self.assertNotIn('NO_SUCH_OPTION', engine.options._values)

    @requires_native
    def test_native_registry(self):
        from pcbdc.engine import library

        lib = library()
        names = {row['name'] for row in engine.options.known()}
        self.assertTrue({'CELLS', 'RELATIVE', 'ROUTE_LAYER', 'HARD_WIDTH_FLOOR_PCT', 'POLISH'} <= names)
        engine.options.set(route_layer='B.Cu')
        import json

        self.assertEqual(json.loads(lib.pcbdc_options().decode())['set'].get('ROUTE_LAYER'), 'B.Cu')
        engine.options.set(route_layer=None)
        self.assertNotIn('ROUTE_LAYER', json.loads(lib.pcbdc_options().decode())['set'])
        with self.assertRaises(KeyError):
            engine.options.set(environment_variable=1)


if __name__ == '__main__':
    unittest.main()
