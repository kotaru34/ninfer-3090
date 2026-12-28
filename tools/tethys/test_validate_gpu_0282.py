#!/usr/bin/env python3
"""Host-only lifecycle tests; no systemd, CUDA or production API access."""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch, call
import validate_gpu_0282 as v


class Validation(unittest.TestCase):
    def test_strict_idle(self):
        base = {key:0 for key in v.COUNTS}
        self.assertTrue(v.idle({'requests':base}))
        for k in base:
            self.assertFalse(v.idle({'requests':dict(base, **{k:1})}))
            self.assertFalse(v.idle({'requests':{a:b for a,b in base.items() if a!=k}}))
        self.assertFalse(v.idle({'requests':dict(base, running=False)}))

    def test_test_matrix(self):
        self.assertEqual(len(v.TESTS), 5)
        self.assertEqual([x[2] for x in v.TESTS if x[0].endswith('nvme_tier_test')], [False, True])
        self.assertLess(sum(x[1] for x in v.TESTS)+900+300+300, 55*60)
        owner=SimpleNamespace(pw_name='tester', pw_dir='/live/home')
        env=v.test_env(owner, Path('/test/scratch'), True)
        self.assertEqual(env['HOME'], '/test/scratch')
        self.assertEqual(env['NINFER_TETHYS_REGISTERED_HOST'], '1')

    def test_restore_refuses_occupied_gpu(self):
        with tempfile.TemporaryDirectory() as d:
            state=Path(d); (state/'pause-until').touch()
            with patch.object(v, 'STATE', state), patch.object(v, 'stopped', return_value=True), \
                 patch.object(v, 'empty_gpu', side_effect=RuntimeError('busy')), \
                 patch.object(v, 'control') as ctrl, patch.object(v, 'resume') as resume:
                with self.assertRaisesRegex(RuntimeError,'busy'):
                    v.restore(Path('/old'))
                ctrl.assert_not_called(); resume.assert_called_once()

    def test_restore_recovery_not_cleared(self):
        with tempfile.TemporaryDirectory() as d:
            state=Path(d); (state/'recovery.json').touch(); (state/'pause-until').touch()
            with patch.object(v, 'STATE', state), patch.object(v, 'control') as ctrl:
                with self.assertRaisesRegex(RuntimeError, 'recovery/latch'):
                    v.restore(Path('/old'))
                ctrl.assert_not_called()

    def test_restore_success_and_resume(self):
        with tempfile.TemporaryDirectory() as d:
            state=Path(d); (state/'pause-until').touch()
            with patch.object(v, 'STATE', state), patch.object(v, 'stopped', return_value=True), \
                 patch.object(v, 'empty_gpu'), patch.object(v, 'kernel_safe'), \
                 patch.object(v, 'control') as ctrl, patch.object(v, 'wait_old') as wait:
                v.restore(Path('/old'))
                self.assertEqual(ctrl.call_args_list, [call('systemctl','start',*v.STACK),
                    call('python3',str(v.GUARD),'--resume', timeout=45)])
                wait.assert_called_once_with(Path('/old'))

    def test_test_failure_restores_old(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d); owner=SimpleNamespace(pw_uid=1000,pw_gid=1000)
            with patch.object(v.os, 'chown'), patch.object(v,'idle',return_value=True), \
                 patch.object(v,'ready'), patch.object(v,'api'), patch.object(v,'prop',return_value='inv'), \
                 patch.object(v,'pause'), patch.object(v,'control'), patch.object(v,'stopped',return_value=True), \
                 patch.object(v,'empty_gpu'), patch.object(v,'run_test',side_effect=RuntimeError('test failed')), \
                 patch.object(v,'restore') as restore:
                with self.assertRaisesRegex(RuntimeError,'test failed'):
                    v.execute(root,owner,root/'build',Path('/old'),'inv')
                restore.assert_called_once_with(Path('/old'))


if __name__ == '__main__':
    unittest.main()
