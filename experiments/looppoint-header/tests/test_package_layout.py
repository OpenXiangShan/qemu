"""The visible layout must match the five responsibilities the user reviews."""
import ast
import importlib
from pathlib import Path
import subprocess
import sys
import unittest

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))

class PackageLayout(unittest.TestCase):
    def test_five_groups_contain_real_algorithm_implementations(self):
        modules={'source':'analysis','graphs':'cfg','validation':'candidates','maps':'compose','execution':'stages'}
        for group,name in modules.items():
            module=importlib.import_module(f'lp_pipeline.{group}.{name}')
            self.assertEqual(Path(module.__file__).parent.name,group)
            functions=[n for n in ast.parse(Path(module.__file__).read_text()).body if isinstance(n,ast.FunctionDef)]
            self.assertTrue(functions,group)
    def test_main_only_dispatches_and_has_no_algorithm_or_capture_loops(self):
        entry=ROOT/'looppoint.py'
        self.assertTrue(entry.is_file())
        self.assertLessEqual(len(entry.read_text().splitlines()),25)
        cli=importlib.import_module('lp_pipeline.cli')
        self.assertLessEqual(len(Path(cli.__file__).read_text().splitlines()),100)
        workflow=importlib.import_module('lp_pipeline.workflow')
        self.assertLessEqual(len(Path(workflow.__file__).read_text().splitlines()),70)
        self.assertFalse((ROOT/'run_loop_pipeline.py').exists())
    def test_stage_interfaces_are_named_by_their_responsibility(self):
        for name,func in [('source.stage','prepare_source'),('graphs.stage','discover_loops'),
                          ('validation.stage','validate_loops'),('maps.stage','generate_maps'),
                          ('execution.stages','continue_pipeline')]:
            self.assertTrue(callable(getattr(importlib.import_module('lp_pipeline.'+name),func)))
    def test_existing_region_checkpoint_implementation_is_reused(self):
        import pipeline_resume
        stage=importlib.import_module('lp_pipeline.execution.stages')
        self.assertIs(stage.profile,pipeline_resume.profile)
        self.assertIs(stage.complete_from_profiles,pipeline_resume.complete_from_profiles)
    def test_old_analysis_commands_have_no_forwarding_shims(self):
        for name in ['run_static_maps','scfg','loop_inventory','poll_wait_candidates',
                     'classify_loop_paths','make_loop_maps','run_scfg_dcfg','run_four_layer_batch']:
            self.assertFalse((ROOT/(name+'.py')).exists(),name)

    def test_current_candidate_and_classifier_do_not_expose_legacy_paths(self):
        candidates=importlib.import_module('lp_pipeline.validation.candidates')
        classifier=importlib.import_module('lp_pipeline.validation.classify')
        for name in ['empty_wait_conditions','source_wait_records','discover_legacy','discover']:
            self.assertFalse(hasattr(candidates,name),name)
        for name in ['classify_paths','predicate_kind','validate_poll_episodes']:
            self.assertFalse(hasattr(classifier,name),name)

    def test_pure_map_review_does_not_import_execution_scheduler(self):
        module=importlib.import_module('lp_pipeline.maps.review')
        imports=[n.module for n in ast.walk(ast.parse(Path(module.__file__).read_text())) if isinstance(n,ast.ImportFrom)]
        self.assertNotIn('pipeline_resume',imports)

    def test_default_analysis_has_no_legacy_imports(self):
        for group in ['source','graphs','validation','maps','execution']:
            for file in (ROOT/'lp_pipeline'/group).glob('*.py'):
                for node in ast.walk(ast.parse(file.read_text())):
                    if isinstance(node,ast.ImportFrom):
                        self.assertFalse((node.module or '').startswith('lp_pipeline.legacy'),str(file))

    def test_loading_current_workflow_does_not_load_legacy_modules(self):
        command=[sys.executable,'-c',
                 "import sys; import lp_pipeline.workflow; "
                 "assert not [name for name in sys.modules if name.startswith('lp_pipeline.legacy')]"]
        result=subprocess.run(command,cwd=ROOT,capture_output=True,text=True)
        self.assertEqual(result.returncode,0,result.stderr)

    def test_help_is_a_single_entry_without_starting_qemu(self):
        result=subprocess.run([sys.executable,str(ROOT/'looppoint.py'),'--help'],capture_output=True,text=True)
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertIn('--loop-method',result.stdout)
        self.assertIn('--through',result.stdout)

if __name__=='__main__':unittest.main()
