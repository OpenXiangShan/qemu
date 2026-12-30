import json,sys,tempfile,unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from pipeline_resume import checkpoint_command,normalize_oracle,compare_oracle,next_phase

class PipelineResumeTests(unittest.TestCase):
    def test_explicit_generation_command_preserves_marker_target(self):
        command=checkpoint_command(Path('/qemu'),Path('/firmware'),Path('/targets'),Path('/out'),'fft',Path('/uart'))
        self.assertIn('tcg,thread=single',command)
        self.assertIn('nemu,workload=splash2-fft,output-base-dir=/out,config-name=looppoint,checkpoint-mode=LoopPointCheckpoint,looppoint-targets=/targets',command)
        self.assertEqual(command[-2:],['-bios','/firmware'])

    def test_timing_output_never_counts_as_numeric_oracle(self):
        a='SPLASH_START workload=fft harts=2\nStart time : 12\nTotal time : 3\nSPLASH_EXIT workload=fft wait_status=0\n'
        report=compare_oracle(a,a,'fft')
        self.assertEqual(report['numeric_correctness'],'NOT_VALIDATED')
        self.assertFalse(report['numeric_oracle_present'])

    def test_explicit_self_check_pass_and_fail_are_distinguished(self):
        self.assertEqual(compare_oracle('PASSED: All keys in place.','PASSED: All keys in place.','radix')['numeric_correctness'],'PASS')
        self.assertEqual(compare_oracle('PASSED: All keys in place.','FAILED: keys differ','radix')['numeric_correctness'],'FAIL')

    def test_completed_stage_progresses_without_batch_barrier(self):
        self.assertEqual(next_phase({'profile':'PASS','review':'PASS','cluster':'PASS'}),'CHECKPOINT')
        self.assertEqual(next_phase({'profile':'PASS','review':'PASS','cluster':'PASS','checkpoint':'PASS'}),'REPLAY')
        self.assertEqual(next_phase({'profile':'PASS','review':'PASS','cluster':'PASS','checkpoint':'PASS','replay':'PASS'}),'PERFORMANCE_PREFLIGHT')

if __name__=='__main__':unittest.main()
