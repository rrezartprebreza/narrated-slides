import threading

from app.jobs import JobManager


def test_only_one_active_job_per_key():
    m = JobManager(workers=2)
    gate = threading.Event()
    job = m.submit("render", lambda j: gate.wait(5) and {}, key="deck1")
    assert m.active("render", "deck1") is job
    assert m.active("render", "deck2") is None
    assert m.active("notes", "deck1") is None
    gate.set()
    for _ in range(100):
        if job.status == "done":
            break
        threading.Event().wait(0.02)
    assert job.status == "done" and m.active("render", "deck1") is None
