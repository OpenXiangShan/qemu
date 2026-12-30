import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from semantics import SSA, intrinsic_work

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from lp_pipeline.legacy.compiler_ir import allocated_sections


class ExporterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory(prefix='ir-semantic-plugin-')
        cls.plugin = Path(cls.temporary.name) / 'full_ir.so'
        gcc = os.environ.get('RISCV64_GCC', '/usr/bin/riscv64-linux-gnu-gcc')
        plugin_root = subprocess.check_output([gcc, '-print-file-name=plugin'], text=True).strip()
        include = Path(os.environ.get('LOOPPOINT_GCC_PLUGIN_INCLUDE', str(Path(plugin_root) / 'include')))
        subprocess.run(['g++', '-std=c++17', '-O2', '-shared', '-fPIC', '-fno-rtti',
            '-Wall', '-Wextra', '-Werror', '-I' + str(include), str(HERE / 'full_ir.cc'),
            '-o', str(cls.plugin)], check=True, capture_output=True)

    @classmethod
    def tearDownClass(cls):
        cls.temporary.cleanup()

    def test_real_gcc_export_is_read_only_and_preserves_operands(self):
        with tempfile.TemporaryDirectory(prefix='ir-semantic-test-') as temporary:
            directory = Path(temporary)
            original, observed = directory / 'original.o', directory / 'observed.o'
            program = directory / 'program.jsonl'
            gcc = os.environ.get('RISCV64_GCC', '/usr/bin/riscv64-linux-gnu-gcc')
            command = [gcc, '-O2', '-g', '-c', str(HERE / 'fixture.c')]
            subprocess.run(command + ['-o', str(original)], check=True, capture_output=True)
            subprocess.run(command + ['-o', str(observed), '-fplugin=' + str(self.plugin),
                '-fplugin-arg-full_ir-output=' + str(program)], check=True, capture_output=True)
            self.assertEqual(allocated_sections(original), allocated_sections(observed))
            functions = [json.loads(line) for line in program.read_text().splitlines()]
            rows = [s for f in functions for b in f['blocks'] for s in b['statements']]
            self.assertTrue(any(s.get('is_load') and s.get('volatile') for s in rows))
            self.assertTrue(any(s.get('is_store') and s['value_uses'] and s['address_uses'] for s in rows))
            self.assertTrue(any(s.get('operation') == 'constructor' and len(s['value_uses']) == 2 for s in rows))
            self.assertEqual({s['callee'] for s in rows if s['kind'] == 'gimple_call'}, {'query', 'wait_fn'})
            numerical = []
            for function in functions:
                body = [s for b in function['blocks'] for s in b['statements']]
                numerical.extend(intrinsic_work(body, SSA(body)))
            self.assertTrue(any(e['rule'] == 'NUMERICAL_VALUE_REACHES_RESULT' for e in numerical))


if __name__ == '__main__':
    unittest.main()
