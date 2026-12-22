"""The background Blender job (modules/job.py), with a shell script standing in for Blender.
Run from the repo root:  python3 -m unittest discover tests      (Mac / Linux)"""
import json, os, stat, sys, tempfile, time, unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'Inkwell', 'modules'))
import job


class App:
    """Fusion's side: collects the custom events."""
    def __init__(self):
        self.events = []

    def fireCustomEvent(self, name, info):
        self.events.append((name, json.loads(info)))


@unittest.skipIf(sys.platform == 'win32', 'needs a shell')
class Job(unittest.TestCase):
    def run_blender(self, script, during=None):
        path = os.path.join(tempfile.mkdtemp(), 'blender')
        with open(path, 'w') as f:
            f.write('#!/bin/sh\n' + script)
        os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR)
        app = App()
        j = job.Job(app, 'done', 'progress', path, 'render.py', 'job.json')
        self.assertTrue(j.start())
        if during:
            during(j)
        end = time.time() + 10
        while not any(n == 'done' for n, _ in app.events) and time.time() < end:
            time.sleep(0.02)
        self.assertIsNone(job.Job.running)
        return app.events[-1][1], [d for n, d in app.events if n == 'progress']

    def test_success(self):
        res, progress = self.run_blender('echo \'NPR_PROGRESS {"frac": 0.5, "label": "half"}\'\n'
                                         'echo \'NPR_RENDER_DONE{"out": "a.png"}\'\n')
        self.assertTrue(res['ok'])
        self.assertEqual(res['info'], {'out': 'a.png'})
        self.assertEqual(progress, [{'frac': 0.5, 'label': 'half'}])

    def test_failure_keeps_the_log(self):
        res, _ = self.run_blender('printf "it broke \\377\\n"; exit 1\n')          # not UTF-8, on purpose
        self.assertFalse(res['ok'])
        self.assertIsNone(res['stopped'])
        self.assertIn('it broke', res['log'])

    def test_cancel(self):
        def cancel(j):
            time.sleep(0.3); j.cancel()
        res, _ = self.run_blender('exec sleep 30\n', cancel)
        self.assertEqual((res['ok'], res['stopped']), (False, 'cancelled'))

    def test_timeout_when_blender_goes_silent(self):
        before, job.TIMEOUT = job.TIMEOUT, 1
        try:
            res, _ = self.run_blender('exec sleep 30\n')
        finally:
            job.TIMEOUT = before
        self.assertEqual(res['stopped'], 'timeout')


class FindBlender(unittest.TestCase):
    def test_versions_sort_as_numbers(self):
        p = '/Applications/Blender %s.app/Contents/MacOS/Blender'
        w = 'C:\\Program Files\\Blender Foundation\\Blender %s\\blender.exe'
        for path in (p, w):
            self.assertGreater(job._version(path % '5.10'), job._version(path % '5.2'))
        self.assertGreater(job._version('/Applications/Blender.app/Contents/MacOS/Blender'), job._version(p % '5.10'))

    def test_app_bundle_as_the_setting(self):
        app = os.path.join(tempfile.mkdtemp(), 'Blender.app')
        exe = os.path.join(app, 'Contents', 'MacOS', 'Blender')
        os.makedirs(os.path.dirname(exe)); open(exe, 'w').close()
        self.assertEqual(job.find_blender(app), exe)
        self.assertEqual(job.find_blender(exe), exe)


if __name__ == '__main__':
    unittest.main()
