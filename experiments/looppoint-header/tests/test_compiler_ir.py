"""Real GCC integration: source spelling is interpreted by the compiler."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

HERE=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(HERE))
INCLUDE=Path(os.environ.get('LOOPPOINT_GCC_PLUGIN_INCLUDE',subprocess.check_output(['riscv64-linux-gnu-gcc','-print-file-name=plugin'],text=True).strip()+'/include'))

@unittest.skipUnless((INCLUDE/'gcc-plugin.h').exists(),'GCC plugin headers required')
class CompilerIRIntegration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp=tempfile.TemporaryDirectory();cls.root=Path(cls.tmp.name);cls.plugin=cls.root/'looppoint_ir.so'
        subprocess.run(['g++','-std=c++17','-shared','-fPIC','-fno-rtti','-Wall','-Wextra','-Werror','-I'+str(INCLUDE),str(HERE/'compiler/poll_ir.cc'),'-o',str(cls.plugin)],check=True,capture_output=True,text=True)

    @classmethod
    def tearDownClass(cls):cls.tmp.cleanup()

    def compile(self,source,suffix='.c'):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);src=root/('input'+suffix);src.write_text(source);out=root/'ir.jsonl'
            command=['riscv64-linux-gnu-gcc','-x','c','-O3','-g','-c',str(src),'-o',str(root/'a.o'),'-fplugin='+str(self.plugin),'-fplugin-arg-looppoint_ir-output='+str(out)]
            subprocess.run(command,check=True,capture_output=True,text=True)
            return [json.loads(l) for l in out.read_text().splitlines()]

    def test_equivalent_null_bodies_and_arbitrary_file_suffix(self):
        for suffix,body in [('.c',';'),('.C','{}'),('.anything','{ /* wait */; ; }')]:
            with self.subTest(suffix=suffix,body=body):
                rows=self.compile('void wait(volatile int *p) { while (*p == 0) '+body+' }',suffix)
                candidates=[r for r in rows if r.get('candidate')]
                self.assertEqual(len(candidates),1)
                self.assertEqual(candidates[0]['predicates'][0]['comparison'],'eq_expr')
                self.assertEqual(candidates[0]['predicates'][0]['rhs']['kind'],'constant')

    def test_loop_external_target_def_is_exported(self):
        rows=self.compile('struct B { volatile int done; int n; }; void wait(struct B *b) { while(b->done != b->n) { ; } }')
        poll=next(r for r in rows if r.get('candidate'))
        self.assertEqual(poll['predicates'][0]['comparison'],'ne_expr')
        operand=poll['predicates'][0]['rhs']
        self.assertEqual(operand['kind'],'ssa')
        self.assertFalse(operand['defined_in_loop'])
        self.assertIn('n',operand['definition'])

    def test_final_elf_join_uses_ir_and_rejects_tampering_and_ambiguity(self):
        from unittest.mock import patch
        from lp_pipeline.legacy.compiler_ir import sha,dump
        from lp_pipeline.legacy.compiler_candidates import discover_compiler
        from lp_pipeline.graphs.scfg import export
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);src=root/'generated.strange';obj=root/'wait.o';ir=root/'loops.jsonl';binary=root/'wait.elf'
            src.write_text('struct B { volatile int done; int n; }; void wait(struct B *b) { while(b->done != b->n) { /* syntax belongs to GCC */; } }')
            subprocess.run(['riscv64-linux-gnu-gcc','-x','c','-O3','-g','-c',str(src),'-o',str(obj),'-fplugin='+str(self.plugin),'-fplugin-arg-looppoint_ir-output='+str(ir)],check=True,capture_output=True)
            subprocess.run(['riscv64-linux-gnu-gcc','-nostdlib','-static','-Wl,-e,wait',str(obj),'-o',str(binary)],check=True,capture_output=True)
            asm=root/'asm.txt';asm.write_text(subprocess.check_output(['riscv64-linux-gnu-objdump','-d',str(binary)],text=True))
            export(binary,root/'scfg',asm)
            build=root/'build.json';dump(build,{'purpose':'test exact compiler/ELF join'})
            manifest=root/'manifest.json'
            artifact={'ir':str(ir),'sha256':sha(ir),'source':str(src),'source_sha256':sha(src),
                'original_object':str(obj),'original_object_sha256':sha(obj),'recompiled_object':str(obj),'recompiled_object_sha256':sha(obj),
                'executable_data_relocations_symbols_equal':True}
            meta={'status':'COMPILER_IR_OBJECT_EQUIVALENCE_PASS','binary_sha256':sha(binary),'plugin':str(self.plugin),'plugin_sha256':sha(self.plugin),
                'original_build_manifest':str(build),'original_build_manifest_sha256':sha(build),'artifacts':[artifact]}
            dump(manifest,meta)
            with patch('lp_pipeline.legacy.poll_candidates.empty_wait_conditions',side_effect=AssertionError('source parser invoked')):
                result=discover_compiler(manifest,root/'scfg/scfg.json',asm)
            self.assertEqual(len(result['candidates']),1)
            self.assertEqual(result['candidates'][0]['runtime_predicate']['target_kind'],'loop_invariant')
            from lp_pipeline.validation.audit import attach_compiler_conclusions
            static_report={'loops':[{'header':result['candidates'][0]['header_pc'],'function':'wait'}]}
            attach_compiler_conclusions(static_report,json.loads((root/'scfg/scfg.json').read_text()),manifest)
            self.assertEqual(static_report['loops'][0]['static_conclusion'],'COMPILER_LOOP_RECORDED')
            self.assertTrue(static_report['loops'][0]['static_compiler_conclusions'][0]['static_poll_candidate'])
            original=ir.read_text();ir.write_text(original+'\n')
            with self.assertRaisesRegex(ValueError,'compiler evidence changed'):
                discover_compiler(manifest,root/'scfg/scfg.json',asm)
            ir.write_text(original+original);artifact['sha256']=sha(ir);dump(manifest,meta)
            result=discover_compiler(manifest,root/'scfg/scfg.json',asm)
            self.assertEqual(result['candidates'],[])
            self.assertTrue(any(x.get('matches')==2 for x in result['rejected']))

    def test_compute_store_and_call_loops_are_rejected(self):
        for source in ['int work(int n) { int s=0; while(n--) s+=n; return s; }',
                       'void work(volatile int *p) { while(*p) { *p=1; } }',
                       'extern void f(void); void work(volatile int *p) { while(*p) f(); }']:
            with self.subTest(source=source):
                self.assertFalse(any(r.get('candidate') for r in self.compile(source)))

class DefaultCompilerBackend(unittest.TestCase):
    def test_default_discovery_requires_ir_and_never_opens_source(self):
        from lp_pipeline.legacy.poll_candidates import discover
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(FileNotFoundError,'compiler IR evidence required'):
                discover(Path(tmp),'case')

    def test_machine_code_mutation_is_detected_by_object_equivalence(self):
        from lp_pipeline.legacy.compiler_ir import allocated_sections
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);src=root/'work.c';a=root/'a.o';b=root/'b.o'
            src.write_text('int f(void) { return 1; }')
            subprocess.run(['riscv64-linux-gnu-gcc','-c',str(src),'-o',str(a)],check=True,capture_output=True)
            src.write_text('int f(void) { return 2; }')
            subprocess.run(['riscv64-linux-gnu-gcc','-c',str(src),'-o',str(b)],check=True,capture_output=True)
            self.assertNotEqual(allocated_sections(a),allocated_sections(b))

if __name__=='__main__':unittest.main()
