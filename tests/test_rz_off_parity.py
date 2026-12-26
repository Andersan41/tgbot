from scripts.compare_rz_shadow import runtime,shadow


def test_off_no_access_or_copy(tmp_path):
    worker=shadow.ShadowWorker(runtime.ShadowProfile())
    original=(b"base",b"risk",b"swept",b"cooldown",b"trace",b"notify")
    assert worker.observe(original,object()) is original
    worker.drain(None)
    assert worker.queue is None and not worker.counts and not list(tmp_path.iterdir())
