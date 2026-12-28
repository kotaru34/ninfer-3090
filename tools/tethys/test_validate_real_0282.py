#!/usr/bin/env python3
"""Host-only checks of the exact real-model maintenance plan."""
import os
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch, call
import validate_real_0282 as r

v = r.v

class Validation(unittest.TestCase):
    def test_matrix(self):
        self.assertIn('--graph-oom-recovery', r.TESTS[0][2])
        self.assertIn('--mtp', r.TESTS[0][2])
        self.assertEqual(r.TESTS[1][2], ('--exact','--mtp','7','--cache','--max-context','16384','--generate','96'))
        self.assertLess(sum(c[3] for c in r.TESTS)+900+600+180, r.PAUSE_MINUTES*60)
        self.assertLessEqual(r.PAUSE_MINUTES, 120)

    def test_readonly_required(self):
        p = Path('/model')
        with patch.object(r.os,'statvfs',return_value=SimpleNamespace(f_flag=0)):
            with self.assertRaisesRegex(RuntimeError,'read-only'):
                r.verify_readonly([p])
        with patch.object(r.os,'statvfs',return_value=SimpleNamespace(f_flag=os.ST_RDONLY)):
            r.verify_readonly([p])

    def test_staged_paths_and_environment(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            owner = SimpleNamespace(pw_uid=os.getuid(),pw_gid=os.getgid(),pw_name='tester')
            assets = [root/(r.MODEL+s) for s in r.SUFFIXES]
            for p in assets:
                p.write_bytes(b'immutable')
            scratch, model = r.setup(root,owner,assets)
            for p,s in zip(assets,r.SUFFIXES):
                self.assertEqual(Path(str(model)+s).resolve(),p)
            env=r.test_args(owner,scratch,model,True,root)
            self.assertEqual(env['HOME'],str(scratch))
            self.assertEqual(env['NINFER_TEST_QWEN4EXP_ARTIFACT'],str(model))
            self.assertEqual(env['NINFER_TETHYS_YARN_FACTOR'],'2')
            self.assertEqual(env['NINFER_TETHYS_REGISTERED_HOST'],'1')
            self.assertNotIn('NINFER_TEST_QWEN4EXP_PARTIAL_RAM',env)
            self.assertFalse(Path(str(model)+'.expert-state').exists())

    def test_no_stop_without_readonly(self):
        with patch.object(r,'verify_readonly',side_effect=RuntimeError('not ro')), patch.object(v,'control') as ctrl:
            with self.assertRaisesRegex(RuntimeError,'not ro'):
                r.execute(Path('/checkout'),None,None,None,None,[],False)
            ctrl.assert_not_called()

    def test_failure_restores_old_and_stops_matrix(self):
        root=Path('/checkout')
        with patch.object(r,'verify_readonly'), patch.object(r,'setup',return_value=(root,root/r.MODEL)), \
             patch.object(r,'test_args',return_value={}), patch.object(v,'prop',return_value='inv'), \
             patch.object(v,'idle',return_value=True), patch.object(v,'ready'), patch.object(v,'api'), \
             patch.object(v,'control') as ctrl, patch.object(v,'stopped',return_value=True), \
             patch.object(v,'empty_gpu'), patch.object(r,'run_test',side_effect=RuntimeError('GPU failure')) as run, \
             patch.object(v,'restore') as restore:
            with self.assertRaisesRegex(RuntimeError,'GPU failure'):
                r.execute(root,None,root,Path('/old'),'inv',[],False)
            self.assertEqual(ctrl.call_args_list, [call('python3',str(v.GUARD),'--pause-minutes',str(r.PAUSE_MINUTES),timeout=45),
                call('systemctl','stop',*v.STACK)])
            run.assert_called_once()
            restore.assert_called_once_with(Path('/old'))

    def test_busy_recheck_never_stops_production(self):
        root=Path('/checkout')
        with tempfile.TemporaryDirectory() as d:
            state=Path(d); (state/'pause-until').touch()
            with patch.object(r,'verify_readonly'), patch.object(r,'setup',return_value=(root,root/r.MODEL)), \
                 patch.object(r,'test_args',return_value={}), patch.object(v,'prop',return_value='inv'), \
                 patch.object(v,'idle',side_effect=[True,True,False]), patch.object(v,'ready'), patch.object(v,'api'), \
                 patch.object(v,'control') as ctrl, patch.object(v,'STATE',state), patch.object(v,'resume') as resume, \
                 patch.object(v,'restore') as restore:
                with self.assertRaisesRegex(RuntimeError,'new request'):
                    r.execute(root,None,root,Path('/old'),'inv',[],False)
                ctrl.assert_called_once()
                resume.assert_called_once()
                restore.assert_not_called()

if __name__ == '__main__':
    unittest.main()
