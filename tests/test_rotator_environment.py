"""A Hermes PYTHONPATH must never shadow the Vibe worker's own ACP SDK."""
import os
import runpy
import unittest
from pathlib import Path
from unittest.mock import patch


class WorkerEnvironmentTest(unittest.TestCase):
    def test_parent_library_path_is_not_forwarded(self):
        root = Path(__file__).resolve().parents[1]
        for filename in ('scripts/vibe_acp_rotator.py', 'vibe_acp_rotator.py'):
            with self.subTest(filename=filename):
                spawn = runpy.run_path(str(root / filename))['_spawn']
                with patch.dict(os.environ, {'PYTHONPATH': 'hermes-only'}), \
                     patch('subprocess.Popen') as popen:
                    spawn('test-only')
                    env = popen.call_args.kwargs['env']
                    self.assertFalse('PYTHONPATH' in env)
                    self.assertEqual(os.environ['PYTHONPATH'], 'hermes-only')
                    self.assertEqual(env['MISTRAL_API_KEY'], 'test-only')


if __name__ == '__main__':
    unittest.main()
