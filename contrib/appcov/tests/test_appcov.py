# SPDX-License-Identifier: GPL-2.0-or-later
import argparse
import hashlib
import importlib.machinery
import importlib.util
import json
from pathlib import Path
import struct
import subprocess
import tempfile
import unittest

loader = importlib.machinery.SourceFileLoader(
    'appcov', str(Path(__file__).parents[1] / 'appcov'))
spec = importlib.util.spec_from_loader(loader.name, loader)
appcov = importlib.util.module_from_spec(spec)
loader.exec_module(appcov)


class Decoder(unittest.TestCase):
    def test_branch_displacements(self):
        self.assertEqual(appcov.control(0x00628663, 4, 0x10114),
                         ('conditional', 0x10120))
        self.assertEqual(appcov.control(0x0080006f, 4, 0x1011c),
                         ('jump', 0x10124))
        self.assertEqual(appcov.control(0xfe031ee3, 4, 0x100),
                         ('conditional', 0xfc))

    def test_compressed_control(self):
        self.assertEqual(appcov.control(0xc011, 2, 0x100),
                         ('conditional', 0x104))
        self.assertEqual(appcov.control(0xe011, 2, 0x100),
                         ('conditional', 0x104))
        self.assertEqual(appcov.control(0xa011, 2, 0x100), ('jump', 0x104))
        self.assertEqual(appcov.control(0x8082, 2, 0x100), ('indirect', None))
        self.assertEqual(appcov.control(0x9002, 2, 0x100), ('trap', None))

    def test_bit_directions(self):
        self.assertFalse(appcov.bit(b'\x02', 0))
        self.assertTrue(appcov.bit(b'\x02', 1))

    def test_empty_metrics_are_unavailable(self):
        self.assertIsNone(appcov.metric(0, 0)['percent'])


class Identity(unittest.TestCase):
    def test_reject_changed_index(self):
        with tempfile.TemporaryDirectory() as path:
            model = dict(version=1, binary_sha256='bad', instruction_count=1)
            model['index_id'] = 'bad'
            (Path(path) / 'index.json').write_text(json.dumps(model))
            with self.assertRaisesRegex(ValueError, 'identity'):
                appcov.load_index(path)

    def test_truncated_result(self):
        with tempfile.TemporaryDirectory() as path:
            p = Path(path)
            model = dict(index_id='a', elf_sha256='b', instruction_count=10)
            (p / 'result.json').write_text(json.dumps(
                dict(version=1, index_id='a', elf_sha256='b')))
            (p / 'instructions.bits').write_bytes(b'\0')
            (p / 'branches.bits').write_bytes(b'\0')
            with self.assertRaisesRegex(ValueError, 'truncated'):
                appcov.load_run(p, model)

    def test_wrong_target_rejected(self):
        with tempfile.TemporaryDirectory() as path:
            (Path(path) / 'result.json').write_text(json.dumps(
                dict(version=1, index_id='wrong', elf_sha256='b')))
            with self.assertRaisesRegex(ValueError, 'identity'):
                appcov.load_run(path, dict(index_id='a', elf_sha256='b'))


class Union(unittest.TestCase):
    def test_union_of_unions_and_corruption(self):
        with tempfile.TemporaryDirectory() as path:
            root = Path(path)
            blob = (appcov.RECORD.pack(0x1000, 0x13, 4) +
                    appcov.RECORD.pack(0x1004, 0x13, 4))
            model = dict(version=1, elf_sha256='a' * 64, instruction_count=2,
                         binary_sha256=hashlib.sha256(blob).hexdigest())
            model['index_id'] = hashlib.sha256(
                appcov.canonical(model)).hexdigest()
            (root / 'index.json').write_text(json.dumps(model))
            (root / 'instructions.bin').write_bytes(blob)
            runs = []
            for name, hits in [('left', b'\x01'), ('right', b'\x02')]:
                run = root / name
                run.mkdir()
                (run / 'instructions.bits').write_bytes(hits)
                (run / 'branches.bits').write_bytes(b'\0')
                (run / 'result.json').write_text(json.dumps(dict(version=1,
                    index_id=model['index_id'], elf_sha256=model['elf_sha256'],
                    status='complete', run_id=name,
                    instructions_sha256=hashlib.sha256(hits).hexdigest(),
                    branches_sha256=hashlib.sha256(b'\0').hexdigest())))
                runs.append(run)
            union = root / 'union'
            appcov.merge(argparse.Namespace(index=root, runs=runs, out=union))
            combined = root / 'combined'
            appcov.merge(argparse.Namespace(
                index=root, runs=[union, runs[0]], out=combined))
            self.assertEqual((combined / 'instructions.bits').read_bytes(),
                             b'\x03')
            (combined / 'instructions.bits').write_bytes(b'\x02')
            with self.assertRaisesRegex(ValueError, 'checksum'):
                appcov.load_run(combined, model)
            changed = json.loads((runs[0] / 'result.json').read_text())
            changed['status'] = 'incomplete'
            (runs[0] / 'result.json').write_text(json.dumps(changed))
            with self.assertRaisesRegex(ValueError, 'incomplete'):
                appcov.merge(argparse.Namespace(
                    index=root, runs=[runs[0]], out=root / 'bad-union'))


class DwarfIndexes(unittest.TestCase):
    def test_kernel_half_elf_rejected(self):
        import shutil
        from elftools.elf.elffile import ELFFile
        cc = shutil.which('riscv64-linux-gnu-gcc')
        if not cc:
            self.skipTest('RISC-V cross compiler unavailable')
        with tempfile.TemporaryDirectory() as path:
            root = Path(path)
            src = root / 'main.c'
            src.write_text('int main(void) { return 0; }\n')
            exe = root / 'main'
            subprocess.run([cc, '-nostdlib', '-static', '-Wl,-e,main',
                            str(src), '-o', str(exe)], check=True)
            with exe.open('rb') as stream:
                elf = ELFFile(stream)
                section_index = next(
                    i for i, sec in enumerate(elf.iter_sections())
                    if sec.name == '.text')
                offset = (elf['e_shoff'] +
                          section_index * elf['e_shentsize'] + 16)
            blob = bytearray(exe.read_bytes())
            struct.pack_into('<Q', blob, offset, (1 << 63) + 0x1000)
            exe.write_bytes(blob)
            with self.assertRaisesRegex(ValueError, 'lower-half'):
                appcov.make_index(argparse.Namespace(
                    elf=str(exe), debug_file=None, out=str(root / 'index'),
                    objdump='riscv64-linux-gnu-objdump'))

    def test_dwarf4_5_and_external_debug(self):
        import argparse
        import shutil
        import subprocess
        cc = shutil.which('riscv64-linux-gnu-gcc')
        objcopy = shutil.which('riscv64-linux-gnu-objcopy')
        if not cc or not objcopy:
            self.skipTest('RISC-V binutils/cross compiler unavailable')
        with tempfile.TemporaryDirectory() as path:
            root = Path(path)
            src = root / 'source.c'
            src.write_text('int f(int x) { return x ? 3 : 7; }\n'
                           'int main(void) { return f(0); }\n')
            for version in [4, 5]:
                elf = root / f'program{version}'
                subprocess.run(
                    [cc, '-g', f'-gdwarf-{version}', '-O2', '-static',
                     '-nostdlib', '-Wl,-e,main,--build-id', str(src),
                     '-o', str(elf)], check=True)
                debug = root / f'debug{version}'
                runtime = root / f'runtime{version}'
                subprocess.run([objcopy, '--only-keep-debug', str(elf),
                                str(debug)], check=True)
                subprocess.run([objcopy, '--strip-all', str(elf),
                                str(runtime)], check=True)
                dest = root / f'index{version}'
                appcov.make_index(argparse.Namespace(
                    elf=str(runtime), debug_file=str(debug), out=str(dest),
                    objdump='riscv64-linux-gnu-objdump'))
                _, model, records = appcov.load_index(dest)
                self.assertTrue(model['lines'])
                self.assertTrue(all(Path(file) == src
                                    for file, line in model['lines']))
                self.assertEqual({n for lo, hi, names in model['functions']
                                  for n in names}, {'f', 'main'})
                self.assertTrue(records)
                ini = appcov.configparser.ConfigParser()
                ini.read(dest / 'runtime.ini')
                self.assertTrue(ini.getboolean('index', 'single_exec_segment'))
            with open(root / 'runtime4', 'rb') as first, \
                    open(root / 'debug5', 'rb') as other:
                from elftools.elf.elffile import ELFFile
                with self.assertRaisesRegex(ValueError, 'Build ID'):
                    appcov.debug_file_matches(ELFFile(first), ELFFile(other))

if __name__ == '__main__':
    unittest.main()
