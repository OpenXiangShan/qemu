import sys
from pathlib import Path
import unittest

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from lp_pipeline.source.filters import build_static_filter_map
from lp_pipeline.maps.audit import audit_dynamic_maps
from lp_pipeline.maps.finalize import finalize_maps
from lp_pipeline.files import load


def decide(name,catalog):
    # Synthetic RV64 addition, not a lock. Simulate a consistent U-mode PC receipt
    # with no compute_context field, as in real targeted validation.
    ident={'binary_sha256':'b'*64}
    static=build_static_filter_map(**ident,binary='fixture',rules=catalog,
        symbols_text=f'00000100 00000008 T {name}',
        disassembly_text=f'00000100 <{name}>:\n 100: 00b50533 add a0,a0,a1\n 104: 00008067 ret\n')
    counts=[dict(pc='0x100',executions=20,roi_privilege={'U':20},roi_pc_filtered=20)]
    audit=audit_dynamic_maps(static,ident,[dict(**ident,run_id='test',pc_counts=counts)])
    return finalize_maps(static,audit,ident,ident)['filter_ranges']


class SyncCatalog(unittest.TestCase):
    def test_similar_name_not_sufficient(self):
        for name in ['futex_compute','__futex_statistics','__lll_lock_and_compute']:
            with self.subTest(name=name):
                self.assertFalse(decide(name,load(ROOT/'map_rules.json')))

    def test_no_catalog_has_no_sync_functions(self):
        from lp_pipeline.source.catalog import resolve_catalog
        empty=resolve_catalog('none',None)
        for name in ('pthread_mutex_lock','___pthread_cond_wait','__futex_abstimed_wait_common','__lp_sync_barrier_abcdef'):
            self.assertFalse(decide(name,empty))

    def test_explicit_never_merges(self):
        from lp_pipeline.source.catalog import resolve_catalog
        custom=resolve_catalog('replace',{'pure_sync_symbols':['my_sync']})
        self.assertTrue(decide('my_sync',custom))
        self.assertFalse(decide('pthread_mutex_lock',custom))
        explicit=resolve_catalog('replace',load(ROOT/'map_rules.json'))
        self.assertTrue(decide('pthread_mutex_lock',explicit))

    def test_resume_requires_same_explicit_selection(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from lp_pipeline.source.catalog import bind_catalog
        args=SimpleNamespace(rules=None,sync_rules=None,sync_rules_mode=None)
        with patch('lp_pipeline.source.catalog.sha',side_effect=AssertionError('implicit file read')):
            bind_catalog(args)
        self.assertEqual(args.sync_inputs,{})
        self.assertEqual(args.sync_rules_mode,'none')
        with self.assertRaises(ValueError):
            bind_catalog(SimpleNamespace(rules=None,sync_rules=None,sync_rules_mode=None),
                         dict(sync_rules_mode='replace',sync_rules=str(ROOT/'map_rules.json'),sync_inputs={}))

    def test_cond_wait_requires_explicit_call_sites(self):
        from test_behavior import COND, HASH
        from lp_pipeline.graphs.scfg import build_scfg
        from lp_pipeline.graphs.inventory import discover_static
        from lp_pipeline.validation.candidates import discover_machine
        inv=discover_static(build_scfg(COND,HASH))
        self.assertFalse(discover_machine(inv,COND)['behavior_plans'])
        self.assertFalse(discover_machine(inv,COND)['behavior_sites'])
        self.assertEqual(discover_machine(inv,COND,sync_calls={'0x108'})['behavior_plans'][0]['kind'],'COND_WAIT')

    def test_bad_config_not_silently_ignored(self):
        from lp_pipeline.source.catalog import resolve_catalog
        base=load(ROOT/'map_rules.json')
        clash=dict(base['symbol_rules'][0],pattern='.*')
        for mode,custom in [('extend',base),('default',None),('none',base),('replace',None),
                            ('replace',{'symbol_rules':[base['symbol_rules'][0],clash]}),
                            ('replace',{'pure_sync_symbol':['foo']}),('replace',{})]:
            with self.assertRaises(ValueError):resolve_catalog(mode,custom)
