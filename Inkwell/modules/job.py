"""Runs headless Blender in a background thread and reports back on Fusion's main thread
through a custom event (Fusion API calls are only safe on the main thread)."""
import os, re, sys, glob, json, subprocess, threading, time

DONE_MARK = 'NPR_RENDER_DONE'
PROGRESS_MARK = 'NPR_PROGRESS '


TIMEOUT = 1800                           # seconds, for a whole render


def _version(path):
    """'Blender 5.10.app' -> [5, 10]; an unnumbered install ('Blender.app') sorts last: it's current."""
    n = re.findall(r'\d+', ' '.join(re.findall(r'Blender[^/\\]*', path)))
    return [int(x) for x in n] if n else [float('inf')]


def find_blender(pref=''):
    """The Blender to run: the setting (the program, or the .app on a Mac), else the newest installed."""
    pref = os.path.expanduser(pref.strip())
    if pref.rstrip('/').endswith('.app'):
        pref = os.path.join(pref, 'Contents', 'MacOS', 'Blender')
    if os.path.isfile(pref):
        return pref
    if sys.platform == 'darwin':
        found = [p for d in ('/Applications', os.path.expanduser('~/Applications'))
                 for p in glob.glob(d + '/Blender*.app/Contents/MacOS/Blender')]
    elif sys.platform == 'win32':
        found = glob.glob(r'C:\Program Files\Blender Foundation\Blender*\blender.exe')
    else:
        found = []
    return max(found, key=lambda p: (_version(p), p), default='')


class Job:
    """One render at a time. The result arrives as JSON in the event event_id: ok, secs, info (what
    Blender reported), or log and stopped ('cancelled' / 'timeout') when there's no image."""
    running = None

    def __init__(self, app, event_id, progress_id, blender, script, job_path, blend=None):
        self.app, self.event_id, self.progress_id = app, event_id, progress_id
        self.cmd = [blender, '-b'] + ([blend] if blend else []) + ['-P', script, '--', '--job', job_path]
        self.proc = None
        self.stopped = None                                # why we ended it
        self.heard, self.told, self.frac = time.time(), False, 0.0      # last progress, for _watch()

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
                                         text=True, encoding='utf-8', errors='replace', bufsize=1)
            if self.stopped:                               # cancelled before Blender was up
                self.proc.kill()
            threading.Thread(target=self._watch, args=(t0,), daemon=True).start()
            lines, last = [], 0.0
            for line in self.proc.stdout:
                line = line.rstrip('\n')
                if line.startswith(PROGRESS_MARK):
                    now = time.time()
                    self.heard, self.told = now, False
                    try:
                        self.frac = json.loads(line[len(PROGRESS_MARK):]).get('frac', self.frac)
                    except ValueError:
                        continue
                    if now - last > 0.15:
                        last = now
                        self.app.fireCustomEvent(self.progress_id, line[len(PROGRESS_MARK):])
                    continue
                lines.append(line)
                if len(lines) > 4000:
                    del lines[:2000]
            self.proc.stdout.close()
            self.proc.wait()
            done = [l for l in lines if l.startswith(DONE_MARK)]
            result = {'ok': bool(done), 'secs': round(time.time() - t0, 1),
                      'info': json.loads(done[-1][len(DONE_MARK):]) if done else None,
                      'log': '' if done else '\n'.join(lines)[-3000:]}
        except Exception as e:
            result = {'ok': False, 'log': repr(e)}
        finally:
            if not result['ok']:
                result['stopped'] = self.stopped
            Job.running = None
            self.app.fireCustomEvent(self.event_id, json.dumps(result))

    def _watch(self, t0):
        """Runs beside Blender: enforces the time limit, and explains a long silence. (The first render
        with a new Blender version compiles its GPU kernels: a minute or more with no progress to
        report, and Blender prints nothing about it in -b mode.)"""
        self.heard = time.time()
        while self.proc.poll() is None:
            time.sleep(1.0)
            if time.time() - t0 > TIMEOUT:
                self.cancel('timeout')
            elif not self.told and time.time() - self.heard > 15:
                self.told = True
                self.app.fireCustomEvent(self.progress_id, json.dumps(
                    {'frac': self.frac, 'label': 'Still working... (the first render with a new '
                     'Blender version compiles its GPU kernels: a few minutes, once)'}))

    def cancel(self, why='cancelled'):
        self.stopped = self.stopped or why
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
