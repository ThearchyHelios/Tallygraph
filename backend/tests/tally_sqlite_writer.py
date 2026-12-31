"""Hold a real SQLite spill lock in a separate process for Tally read tests."""
import multiprocessing
import os
import sqlite3
from contextlib import closing, contextmanager


def _spill(path, journal, update, ready, release):
    with closing(sqlite3.connect(path, isolation_level=None, timeout=0)) as db:
        mode = db.execute(f"PRAGMA journal_mode={journal}").fetchone()
        assert mode == (journal.lower(),)
        db.executescript("""
            PRAGMA cache_size=2;
            PRAGMA cache_spill=1;
            BEGIN IMMEDIATE;
        """)
        changed = db.execute(update).rowcount
        assert changed == 1
        db.execute("INSERT INTO padding VALUES (zeroblob(131072))")
        if ready is None:
            os._exit(0)  # No rollback or SQLite cleanup. Leave the journal hot.
        ready.set()
        if not release.wait(30):
            raise TimeoutError("test did not release the writer")
        db.rollback()


def crash_control(path, update):
    ctx = multiprocessing.get_context("spawn")
    writer = ctx.Process(target=_spill, args=(path, "DELETE", update, None, None))
    writer.start()
    writer.join(10)
    if writer.is_alive():
        writer.terminate()
        writer.join()
    assert writer.exitcode == 0
    assert os.stat(str(path) + "-journal").st_size > 512


@contextmanager
def spilled_control(path, journal, update):
    # SQLite's POSIX file locks are per process. Hold them until the test
    # finishes reading, then roll back even when a test assertion fails.
    ctx = multiprocessing.get_context("spawn")
    ready, release = ctx.Event(), ctx.Event()
    writer = ctx.Process(target=_spill, args=(path, journal, update, ready, release))
    writer.start()
    try:
        if not ready.wait(10):
            raise TimeoutError("writer did not spill the transaction")
        yield
    finally:
        release.set()
        writer.join(5)
        if writer.is_alive():
            writer.terminate()
            writer.join()
        assert writer.exitcode == 0
