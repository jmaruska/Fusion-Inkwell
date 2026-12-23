"""Per-pixel numpy work on every CPU core. Numpy lets go of Python's lock while it computes, so plain
threads do; and strips of rows that fit the CPU's cache are quicker than whole images even on one."""
import functools, os, threading
from concurrent.futures import ThreadPoolExecutor

import numpy as np

STRIP = 64                    # rows
_pool = ThreadPoolExecutor(min(16, os.cpu_count() or 4))
_here = threading.local()     # .busy: already on one of the pool's threads


def each(fn, items):
    """[fn(x) for x in items], in parallel. Inside another each() it just loops: waiting for the
    pool from one of its own threads could wait for ever."""
    items = list(items)
    if getattr(_here, 'busy', False) or len(items) < 2:
        return [fn(x) for x in items]

    def job(x):
        _here.busy = True
        try:
            return fn(x)
        finally:
            _here.busy = False
    return list(_pool.map(job, items))


def strips(n, rows=STRIP):
    return [slice(i, min(n, i + rows)) for i in range(0, n, rows)]


def join(parts):
    """The strips' results, one array each or a tuple of arrays, back into whole images."""
    if isinstance(parts[0], tuple):
        return tuple(np.concatenate(p) for p in zip(*parts))
    return np.concatenate(parts)


def by_rows(fn):
    """For a function whose every output pixel depends on the same pixel of its inputs only. Image
    arguments (arrays as tall as the first one) are cut into strips; the others are passed as they are."""
    @functools.wraps(fn)
    def run(*args):
        n = args[0].shape[0]
        is_image = [isinstance(a, np.ndarray) and a.ndim > 1 and a.shape[0] == n for a in args]
        return join(each(lambda s: fn(*[a[s] if im else a for a, im in zip(args, is_image)]), strips(n)))
    return run
