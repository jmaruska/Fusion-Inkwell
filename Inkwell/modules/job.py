"""Runs headless Blender in a background thread and reports back on Fusion's main thread
through a custom event (Fusion API calls are only safe on the main thread)."""
import os, sys, glob, json, subprocess, threading, time

DONE_MARK = 'NPR_RENDER_DONE'
PROGRESS_MARK = 'NPR_PROGRESS '


def find_blender(pref=''):
    if pref and os.path.exists(pref):
        return pref
    if sys.platform == 'darwin':
        c = sorted(glob.glob('/Applications/Blender*.app/Contents/MacOS/Blender') +
                   glob.glob(os.path.expanduser('~/Applications/Blender*.app/Contents/MacOS/Blender')))
    elif sys.platform == 'win32':
        c = sorted(glob.glob(r'C:\Program Files\Blender Foundation\Blender*\blender.exe'))
    else:
        c = []
    return c[-1] if c else ''


class Job:
    """One render at a time. on_done(result_dict) is delivered via app.fireCustomEvent."""
    running = None

    def __init__(self, app, event_id, blender, script, job_path, blend=None, progress_id=None):
        self.app, self.event_id, self.progress_id = app, event_id, progress_id
        self.cmd = [blender, '-b'] + ([blend] if blend else []) + ['-P', script, '--', '--job', job_path]
        self.proc = None

    def start(self):
        if Job.running:
            return False
        Job.running = self
        threading.Thread(target=self._run, daemon=True).start()
        return True

    def _run(self):
        t0 = time.time()
        result = {'ok': False}
        try:
            # stdout and stderr merged and read line by line, so progress arrives while Blender runs
            self.proc = subprocess.Popen(self.cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                         text=True, bufsize=1)
            lines, last = [], 0.0

            # The first render with a new Blender version compiles its GPU (Metal) kernels: a minute
            # or more with no progress to report, and Blender prints nothing about it in -b mode.
            # A watchdog: if no progress arrives for 15 s, say what's probably going on.
            beat = {'t': time.time(), 'frac': 0.0, 'said': False}

            def watchdog(proc):
                while proc.poll() is None:
                    time.sleep(1.0)
                    if self.progress_id and not beat['said'] and time.time() - beat['t'] > 15:
                        beat['said'] = True
                        self.app.fireCustomEvent(self.progress_id, json.dumps(
                            {'frac': beat['frac'], 'label': 'Still working... (the first render with a new '
                             'Blender version compiles its GPU kernels: a few minutes, once)'}))
            threading.Thread(target=watchdog, args=(self.proc,), daemon=True).start()
            for line in self.proc.stdout:
                line = line.rstrip('\n')
                if line.startswith(PROGRESS_MARK):
                    now = time.time()
                    beat['t'], beat['said'] = now, False
                    try:
                        beat['frac'] = json.loads(line[len(PROGRESS_MARK):]).get('frac', beat['frac'])
                    except Exception:
                        pass
                    if self.progress_id and now - last > 0.15:
                        last = now
                        self.app.fireCustomEvent(self.progress_id, line[len(PROGRESS_MARK):])
                    continue
                lines.append(line)
                if len(lines) > 4000:
                    del lines[:2000]
                if time.time() - t0 > 1800:
                    self.proc.kill()
            self.proc.wait()
            out = '\n'.join(lines)
            done = [l for l in lines if l.startswith(DONE_MARK)]
            result = {'ok': bool(done), 'secs': round(time.time() - t0, 1),
                      'info': json.loads(done[-1][len(DONE_MARK):]) if done else None,
                      'log': out[-3000:] if not done else ''}
        except Exception as e:
            result = {'ok': False, 'log': repr(e)}
        finally:
            Job.running = None
            self.app.fireCustomEvent(self.event_id, json.dumps(result))

    def cancel(self):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
