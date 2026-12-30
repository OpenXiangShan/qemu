import sys,unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from qemu_stability import summarize_workload

class QemuStabilityTests(unittest.TestCase):
 def test_work_reconstruction_and_timing_have_distinct_claims(self):
  records=[]
  for rep in range(3):
   for arm,rid,work,ns in [('full_roi',None,100,1000),('in_place','0',50,500),('checkpoint','0',50,550)]:
    records.append({'arm':arm,'representative':rid,'repetition':rep,'status':'ENDPOINT_EXIT_PASS','numeric_correctness':'NOT_VALIDATED','work':[work,0],'raw_work':[work,0],'bbv':{'hart0:0x100':work},'global_bbv':{'0x100':work},'host_timing':{'available':True,'wall_ns':ns,'process_cpu_ns':ns},'host_wall_seconds':1})
  d=summarize_workload({'0':{'multiplier':2}},records,9)
  self.assertEqual(d['status'],'QEMU_MEASURED')
  self.assertFalse(d['target_cycle_performance_validated'])
  self.assertAlmostEqual(d['host_timing']['process_cpu_ns']['combined_error_percent'],10)
  self.assertEqual(d['effective_work_extrapolation_error_percent'],0)
  self.assertEqual(d['representatives']['0']['pairwise_global_bbv_l1_max'],0)
 def test_incomplete_and_failed_runs_cannot_pass(self):
  self.assertEqual(summarize_workload({'0':{'multiplier':1}},[],9)['status'],'RUNNING')
  self.assertEqual(summarize_workload({'0':{'multiplier':1}},[{'status':'FAIL'}],1)['status'],'FAIL')
if __name__=='__main__':unittest.main()
