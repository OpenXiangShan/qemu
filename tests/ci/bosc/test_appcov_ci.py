"""Appcov CI rejection tests. SPDX-License-Identifier: GPL-2.0-or-later."""
import hashlib
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import appcov_checks as ac
import build
from common import HERE, read_json, sha256, write_json
from lint_ci import validate_cases
from report import aggregate
from selection import choose, select


class AppcovTests(unittest.TestCase):
    case = next(c for c in read_json(HERE / 'cases.json')['cases'] if c['kind'] == 'appcov')

    def test_selection_and_case_contract(self):
        specs = read_json(HERE / 'images.lock.json')['assets']
        validate_cases([self.case], specs)
        for name in ('contrib/plugins/appcov.c', 'contrib/appcov/appcov',
                     'tests/ci/bosc/appcov_checks.py', 'tests/ci/bosc/appcov/fixture.S',
                     'target/riscv/translate.c', 'plugins/api.c'):
            self.assertIn(self.case['id'], choose([name])['selected'])
        self.assertNotIn(self.case['id'], choose(['hw/riscv/kmh_bosc_soc.c'])['selected'])
        for changes in ({'cpus': 2}, {'assets': ['kernel']}, {'tier': 'manual'}, {'timeout': 10}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                validate_cases([dict(self.case, **changes)], specs)
        self.assertIn('contrib/plugins/libappcov.so', build.case_targets(self.case))

    def test_actual_guest_markers_required(self):
        good = 'boot\necho APPCOV_CI_PASS\nAPPCOV_CI_PASS\nTEST DONE\n'
        ac.guest_assertions(good)
        for bad in (good.replace('\nAPPCOV_CI_PASS\n', '\n'), good + 'Kernel panic',
                    good.replace('TEST DONE', 'TEST FAIL'), good + 'TEST DONE\n',
                    'TEST DONE\nAPPCOV_CI_PASS\n'):
            with self.subTest(bad=bad), self.assertRaises(AssertionError):
                ac.guest_assertions(bad)

    def fixture(self, directory):
        identity, elf = 'a' * 64, 'b' * 64
        write_json(directory / 'index/index.json', dict(index_id=identity, elf_sha256=elf,
                   instruction_count=10, functions=[0, 1], blocks=list(range(5)),
                   branches=[0], lines=list(range(10)), analysis=dict(unrecognized_addresses=[])))
        for name in (*ac.RUNS, 'union'):
            folder = directory / ('union' if name == 'union' else 'coverage/' + name)
            folder.mkdir(parents=True)
            data = ac.bitmap(ac.HITS[name], 10)
            branches = ac.bitmap([4, 5] if name == 'union' else [4 if name == 'asm-right' else 5], 20)
            (folder / 'instructions.bits').write_bytes(data)
            (folder / 'branches.bits').write_bytes(branches)
            write_json(folder / 'result.json', dict(run_id=name, status='complete', bound=True,
                       wait_status=0, index_id=identity, elf_sha256=elf, members=list(ac.RUNS),
                       instructions_sha256=hashlib.sha256(data).hexdigest(),
                       branches_sha256=hashlib.sha256(branches).hexdigest()))
            report = directory / ('report-' + name)
            report.mkdir()
            for filename in ('index.html', 'disassembly.html'):
                (report / filename).write_text('html')
            (report / 'coverage.info').write_text(''.join('DA:' + str(i) + ',1\n' for i in range(10)) +
                                                 f'LF:10\nLH:{ac.EXPECTED[name][-1]}\n')
            write_json(report / 'summary.json', dict(collection_status='complete', index_id=identity,
                       elf_sha256=elf, **{key: dict(hit=hit, total=total, percent=round(hit * 100 / total, 4))
                       for key, hit, total in zip(ac.METRICS, ac.EXPECTED[name], ac.TOTALS)}))
        return elf

    def test_wrong_bits_even_with_updated_checksum_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            elf = self.fixture(directory)
            ac.coverage_assertions(directory, elf)
            file = directory / 'coverage/asm-repeat/instructions.bits'
            file.write_bytes(ac.bitmap(ac.HITS['asm-right'], 10))
            run = read_json(file.parent / 'result.json')
            run['instructions_sha256'] = sha256(file)
            write_json(file.parent / 'result.json', run)
            with self.assertRaisesRegex(AssertionError, 'wrong coverage bits'):
                ac.coverage_assertions(directory, elf)

    def test_incomplete_unbound_failed_target_and_wrong_metrics_rejected(self):
        for changes in ({'status': 'incomplete'}, {'bound': False}, {'wait_status': 256}, {'index_id': 'c' * 64}):
            with self.subTest(changes=changes), tempfile.TemporaryDirectory() as tmp:
                directory = Path(tmp)
                elf = self.fixture(directory)
                file = directory / 'coverage/asm-left/result.json'
                write_json(file, dict(read_json(file), **changes))
                with self.assertRaises(AssertionError):
                    ac.coverage_assertions(directory, elf)
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            elf = self.fixture(directory)
            file = directory / 'report-union/summary.json'
            summary = read_json(file)
            summary['source_lines']['hit'] = 9
            write_json(file, summary)
            with self.assertRaisesRegex(AssertionError, 'incorrect coverage metrics'):
                ac.coverage_assertions(directory, elf)

    def test_aggregation_requires_complete_acceptance(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {}, clear=True):
            work = Path(tmp)
            selection = select(work, case_ids=[self.case['id']])
            directory = work / 'oracle'
            evidence = ac.coverage_assertions(directory, self.fixture(directory))
            evidence.update(guest_complete=True, exitcode=0, qemu_sha256='c' * 64,
                            plugin_sha256='d' * 64, logs={'uart0.log': 'e' * 64},
                            input_sha256={name: spec['sha256'] for name, spec in
                                read_json(HERE / 'images.lock.json')['assets'].items() if name in self.case['assets']})
            checks = [dict(id=name, status='PASS') for name in ac.CHECKS]
            result = dict(id=self.case['id'], status='PASS', checks=checks, evidence=evidence,
                          run_id=selection['run_id'], selection_sha256=selection['config_sha256'])
            file = work / 'results' / self.case['id'] / 'result.json'
            write_json(file, result)
            self.assertEqual(aggregate(work, 'appcov')['status'], 'PASS')
            for edits in ({'metrics': {}}, {'input_sha256': {}}, {'exitcode': -15}, {'guest_complete': False}):
                write_json(file, dict(result, evidence=dict(evidence, **edits)))
                self.assertEqual(aggregate(work, 'appcov')['status'], 'FAIL')
            write_json(file, dict(result, checks=checks[:-1]))
            self.assertEqual(aggregate(work, 'appcov')['status'], 'FAIL')

    def test_bundle_requires_plugin_support_and_checks_plugin_hash(self):
        identity = dict(revision='head', tracked_diff_sha256='diff', untracked_sources={})
        with tempfile.TemporaryDirectory() as tmp, patch('build.source_identity', return_value=identity):
            work = Path(tmp)
            bundle = build.bundle_dir(work, self.case)
            files = {}
            for name in build.case_targets(self.case):
                file = bundle / name
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_bytes(b'binary')
                files[name] = sha256(file)
            manifest = dict(status='PASS', profile='system', source=identity, files=files,
                            configure=[*build.CONFIGURE, '--enable-plugins'])
            write_json(bundle / 'build.json', manifest)
            with patch('build.subprocess.run', return_value=subprocess.CompletedProcess([], 0, 'libc')):
                build.verify_bundle(work, self.case)
                (bundle / 'contrib/plugins/libappcov.so').write_bytes(b'changed')
                with self.assertRaisesRegex(ValueError, 'artifact hash mismatch'):
                    build.verify_bundle(work, self.case)
            write_json(bundle / 'build.json', dict(manifest, configure=build.CONFIGURE))
            with self.assertRaisesRegex(ValueError, 'plugin-enabled'):
                build.verify_bundle(work, self.case)
