import copy
import sys
import unittest
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from lp_pipeline.source.barrier_returns import discover_barrier_returns


def jal(rd, offset):
    value = offset & ((1 << 21) - 1)
    return (((value >> 20) & 1) << 31 | ((value >> 1) & 0x3ff) << 21 |
            ((value >> 11) & 1) << 20 | ((value >> 12) & 0xff) << 12 | rd << 7 | 0x6f)


def function(name, pc, instructions):
    lines = [f'{pc:016x} <{name}>:']
    for code, text, size in instructions:
        lines.append(f' {pc:x}: {code:0{size*2}x} {text}')
        pc += size
    return '\n'.join(lines) + '\n'


def call(pc, target, name, rd=1):
    return jal(rd, target-pc), f'jal x{rd},{target:x} <{name}>', 4


def jump(pc, target, name):
    return jal(0, target-pc), f'j {target:x} <{name}>', 4

RET = (0x00008067, 'ret', 4)
NOP = (0x00000013, 'nop', 4)
OP = {'symbol':'barrier','begin':'0x700','end':'0x704','kind':'BARRIER'}


class BarrierTailReturns(unittest.TestCase):
    def analyze(self, text, operations=None):
        with patch('lp_pipeline.graphs.scfg.build_scfg', side_effect=AssertionError('no SCFG allowed')):
            return discover_barrier_returns(text, operations or [OP], 'a'*64)

    def test_direct_call_keeps_return_pc_and_requires_dynamic_validation(self):
        text=function('worker',0x100,[call(0x100,0x700,'barrier'),RET])+function('barrier',0x700,[RET])
        r=self.analyze(text);self.assertEqual(len(r['markers']),1)
        m=r['markers'][0];self.assertEqual(m['return_pc'],'0x104')
        self.assertTrue(m['runtime_validation_required']);self.assertEqual(m['tail_call_chain'],[])
        self.assertEqual(r['binary_sha256'],'a'*64)

    def test_tail_does_not_use_jump_next_pc_and_follows_caller_return(self):
        text=(function('worker',0x100,[call(0x100,0x300,'slave2'),RET])+
              function('slave2',0x300,[NOP,jump(0x304,0x700,'barrier')])+function('barrier',0x700,[RET]))
        m=self.analyze(text)['markers'];self.assertEqual([x['return_pc'] for x in m],['0x104'])
        self.assertEqual(m[0]['operation'],'barrier');self.assertEqual(m[0]['callee'],'slave2')
        self.assertEqual(m[0]['tail_call_chain'][0]['transfer_pc'],'0x304')
        self.assertNotIn('0x308',[x['return_pc'] for x in m])

    def test_transitive_tail_chain(self):
        text=(function('worker',0x100,[call(0x100,0x300,'outer'),RET])+
              function('outer',0x300,[jump(0x300,0x500,'inner')])+
              function('inner',0x500,[jump(0x500,0x700,'barrier')])+function('barrier',0x700,[RET]))
        m=self.analyze(text)['markers'];self.assertEqual(len(m),1)
        self.assertEqual([x['function'] for x in m[0]['tail_call_chain']],['outer','inner'])

    def test_ordinary_calling_wrapper_is_not_treated_as_tail_wrapper(self):
        text=(function('worker',0x100,[call(0x100,0x300,'compute_wrapper'),RET])+
              function('compute_wrapper',0x300,[call(0x300,0x700,'barrier'),NOP,RET])+
              function('barrier',0x700,[RET]))
        m=self.analyze(text)['markers'];self.assertEqual([x['return_pc'] for x in m],['0x304'])

    def test_nonbarrier_operation_does_not_create_barrier_mark(self):
        op={**OP,'kind':'MUTEX'}
        text=function('worker',0x100,[call(0x100,0x700,'barrier'),RET])+function('barrier',0x700,[RET])
        self.assertEqual(self.analyze(text,[op])['markers'],[])

    def test_store_with_symbol_comment_is_not_call(self):
        text=function('worker',0x100,[(0x00f3b823,'sd a5,16(t2) # 700 <barrier>',4),RET])+function('barrier',0x700,[RET])
        self.assertEqual(self.analyze(text)['markers'],[])

    def test_branch_to_barrier_is_not_a_tail_call_summary(self):
        text=(function('worker',0x100,[call(0x100,0x300,'odd'),RET])+
              function('odd',0x300,[(0x00000063,'beq zero,zero,700 <barrier>',4),RET])+
              function('barrier',0x700,[RET]))
        self.assertEqual(self.analyze(text)['markers'],[])

    def test_jump_to_interior_and_local_loop_do_not_propagate(self):
        text=(function('worker',0x100,[call(0x100,0x300,'odd'),RET])+
              function('odd',0x300,[jump(0x300,0x704,'barrier+0x4')])+
              function('barrier',0x700,[NOP,RET]))
        r=self.analyze(text);self.assertEqual(r['markers'],[])
        self.assertTrue(any(x['reason']=='TARGET_NOT_FUNCTION_ENTRY' for x in r['unresolved']))
        loop=function('worker',0x100,[call(0x100,0x300,'spin'),RET])+function('spin',0x300,[jump(0x300,0x300,'spin')])+function('barrier',0x700,[RET])
        self.assertEqual(self.analyze(loop)['markers'],[])

    def test_cycle_terminates_and_reachable_barrier_summary_has_simple_path(self):
        text=(function('worker',0x100,[call(0x100,0x300,'a'),RET])+
              function('a',0x300,[jump(0x300,0x500,'b')])+
              function('b',0x500,[jump(0x500,0x300,'a'),jump(0x504,0x700,'barrier')])+
              function('barrier',0x700,[RET]))
        r=self.analyze(text);self.assertEqual(len(r['markers']),1)
        chain=r['markers'][0]['tail_call_chain'];self.assertEqual(len(chain),2)
        self.assertEqual(len({x['function_entry_pc'] for x in chain}),2)

    def test_adjacent_auipc_jalr_tail_resolved(self):
        text=(function('worker',0x100,[call(0x100,0x300,'tailer'),RET])+
              function('tailer',0x300,[(0x00000317,'auipc t1,0x0',4),
                                      (0x40030067,'jr 1024(t1) # 700 <barrier>',4)])+
              function('barrier',0x700,[RET]))
        r=self.analyze(text);self.assertEqual([m['return_pc'] for m in r['markers']],['0x104'])
        self.assertEqual(r['markers'][0]['tail_call_chain'][0]['transfer_pc'],'0x304')

    def test_unresolved_indirect_jump_is_recorded_not_guessed(self):
        text=function('worker',0x100,[call(0x100,0x300,'unknown'),RET])+function('unknown',0x300,[(0x00030067,'jr t1',4)])+function('barrier',0x700,[RET])
        r=self.analyze(text);self.assertEqual(r['markers'],[])
        self.assertTrue(any(x['reason']=='UNRESOLVED_INDIRECT_TRANSFER' for x in r['unresolved']))

    def test_auipc_jalr_call_continuation_is_after_jalr(self):
        text=(function('worker',0x100,[(0x00000317,'auipc t1,0x0',4),
                                     (0x600300e7,'jalr 1536(t1) # 700 <barrier>',4),RET])+
              function('barrier',0x700,[RET]))
        self.assertEqual([m['return_pc'] for m in self.analyze(text)['markers']],['0x108'])

    def test_known_barrier_alias_resolves_by_entry_address(self):
        text=function('worker',0x100,[call(0x100,0x700,'barrier_alias'),RET])+function('barrier_alias',0x700,[RET])
        self.assertEqual(self.analyze(text)['markers'][0]['operation'],'barrier')

    def test_missing_next_instruction_not_invented(self):
        text=function('worker',0x100,[call(0x100,0x700,'barrier')])+function('barrier',0x700,[RET])
        r=self.analyze(text);self.assertEqual(r['markers'],[])
        self.assertTrue(any(x['reason']=='CALL_CONTINUATION_NOT_IN_FUNCTION' for x in r['unresolved']))

    def test_alternate_link_register_not_mistaken_for_ra_contract(self):
        text=function('worker',0x100,[call(0x100,0x700,'barrier',rd=5),RET])+function('barrier',0x700,[RET])
        r=self.analyze(text);self.assertEqual(r['markers'],[])
        self.assertTrue(any(x['reason']=='UNSUPPORTED_LINK_REGISTER' for x in r['unresolved']))

    def test_compressed_tail_jump_uses_caller_continuation(self):
        text=(function('worker',0x100,[call(0x100,0x300,'tailer'),RET])+
              function('tailer',0x300,[(0xa001,'c.j 700 <barrier>',2)])+
              function('barrier',0x700,[RET]))
        r=self.analyze(text);self.assertEqual([x['return_pc'] for x in r['markers']],['0x104'])
        self.assertEqual(r['markers'][0]['tail_call_chain'][0]['transfer_pc'],'0x300')

    def test_one_caller_can_have_different_candidate_barrier_operations(self):
        second={'symbol':'barrier2','begin':'0x800','end':'0x804','kind':'BARRIER'}
        text=(function('worker',0x100,[call(0x100,0x300,'wrapper'),RET])+
              function('wrapper',0x300,[jump(0x300,0x700,'barrier'),jump(0x304,0x800,'barrier2')])+
              function('barrier',0x700,[RET])+function('barrier2',0x800,[RET]))
        r=self.analyze(text,[OP,second]);self.assertEqual(len(r['markers']),2)
        self.assertEqual({x['operation'] for x in r['markers']},{'barrier','barrier2'})
        self.assertTrue(all(x['runtime_validation_required'] for x in r['markers']))

    def test_deterministic_and_does_not_mutate_operations(self):
        text=function('worker',0x100,[call(0x100,0x700,'barrier'),RET])+function('barrier',0x700,[RET])
        operations=[copy.deepcopy(OP)];before=copy.deepcopy(operations)
        self.assertEqual(self.analyze(text,operations),self.analyze(text,operations))
        self.assertEqual(operations,before)


class StaticStageTailIntegration(unittest.TestCase):
    def test_generate_workload_exports_tail_candidate_and_manifest_evidence(self):
        import tempfile
        import json
        import hashlib
        from lp_pipeline.source import analysis
        text=(function('worker',0x100,[call(0x100,0x300,'slave2'),RET])+
              function('slave2',0x300,[jump(0x300,0x700,'barrier')])+
              function('barrier',0x700,[RET]))
        with tempfile.TemporaryDirectory() as directory:
            base=Path(directory);source=base/'source'/'case';binary=source/'build/rv64/profiling/bin/case'
            binary.parent.mkdir(parents=True);binary.write_bytes(b'elf-identity')
            identity=hashlib.sha256(binary.read_bytes()).hexdigest()
            evidence=base/'build-evidence/case/manifest.json';evidence.parent.mkdir(parents=True)
            evidence.write_text(json.dumps({'binary_sha256':identity,'operations':[OP]}))
            output=base/'out'
            filters={'candidates':[], 'proposed_filter_ranges':[], 'unresolved':[]}
            with patch.object(analysis,'audit_barriers',return_value={}), \
                 patch.object(analysis.subprocess,'check_output',side_effect=[text,'',text]), \
                 patch.object(analysis,'derive_runtime_artifacts',return_value=({},[])), \
                 patch.object(analysis,'build_static_filter_map',return_value=filters), \
                 patch('lp_pipeline.graphs.scfg.build_scfg',side_effect=AssertionError('no SCFG')):
                manifest=analysis.generate_workload(None,source,{},output,workload='case',
                                                    discover_loopheads=False,bbv_source='tcg-tb')
            marks=json.loads((output/'static-mark-map.json').read_text())['candidates']
            self.assertEqual([m['pc'] for m in marks if m['type']=='BARRIER_COMPLETE'],['0x104'])
            artifact=output/'operation-return-candidates.json'
            self.assertTrue(artifact.is_file())
            self.assertEqual(manifest['operation_return_candidates_sha256'],hashlib.sha256(artifact.read_bytes()).hexdigest())
            self.assertEqual(manifest['barrier_tail_return_candidate_count'],1)
            self.assertFalse((output/'static-blocks.tsv').exists())


if __name__=='__main__':unittest.main()
