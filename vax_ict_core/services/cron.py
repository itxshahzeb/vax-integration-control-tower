import threading


def commit_progress(env):
    """Commit the work done so far in a cron loop.

    Odoo 16 has no ``ir.cron._commit_progress``: commit directly, except while
    running tests (committing a test cursor is forbidden). Returns the time left
    for the run, which is unbounded in 16.
    """
    if not getattr(threading.current_thread(), 'testing', False):
        env.cr.commit()
    return float('inf')
