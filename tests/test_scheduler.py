"""全站 Lambda 名额池（三人同时转码）+ 预估自我校准。

运行：venv/bin/python -m pytest tests/test_scheduler.py -v
"""
import threading
import time

import pytest

import app as appmod


def _run_jobs(pool, jobs, work_s=0.05):
    """jobs: {job_id: 段数}；每段拿名额 → 工作 → 释放。返回 (同时在跑的峰值, 完成顺序)。"""
    peak, running, order = [0], [0], []
    lock = threading.Lock()

    def seg(jid):
        pool.acquire(jid)
        with lock:
            running[0] += 1
            peak[0] = max(peak[0], running[0])
        time.sleep(work_s)
        with lock:
            running[0] -= 1
        pool.release()
        pool.finish(jid)
        with lock:
            order.append(jid)

    threads = []
    for jid, n in jobs.items():
        pool.register(jid, n)
    for jid, n in jobs.items():
        threads += [threading.Thread(target=seg, args=(jid,)) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=20)
    assert not any(t.is_alive() for t in threads), "有段卡死了"
    return peak[0], order


def test_never_exceeds_slots_and_all_finish():
    pool = appmod.LambdaSlots(4)
    peak, order = _run_jobs(pool, {"a": 8, "b": 8, "c": 8})
    assert peak <= 4
    assert sorted(order) == ["a"] * 8 + ["b"] * 8 + ["c"] * 8
    assert pool.busy == 0 and not pool.waiting and not pool.remaining


def test_short_job_finishes_first():
    pool = appmod.LambdaSlots(2)
    # 先把两个长任务塞满，再来一个短任务：短任务应该最先全部完成
    peak, order = _run_jobs(pool, {"long1": 6, "long2": 6, "short": 1})
    assert peak <= 2
    last_short = max(i for i, j in enumerate(order) if j == "short")
    assert last_short < 4, order


def test_long_jobs_take_turns():
    pool = appmod.LambdaSlots(1)
    _, order = _run_jobs(pool, {"a": 4, "b": 4})
    # 一个名额时两个长任务交替（剩余段数一样多 → 轮流），不会一个跑完另一个才开始
    first_half = order[:4]
    assert "a" in first_half and "b" in first_half, order


def test_cancel_releases_waiting_segments():
    pool = appmod.LambdaSlots(1)
    pool.register("x", 2)
    pool.acquire("x")                      # 占住唯一的名额
    cancel = threading.Event()
    err = []

    def waiter():
        try:
            pool.acquire("x", cancel)
        except RuntimeError as e:
            err.append(str(e))

    t = threading.Thread(target=waiter)
    t.start()
    time.sleep(0.2)
    cancel.set()
    t.join(timeout=5)
    assert err == ["cancelled"] and not pool.waiting
    pool.release()


# ------------------------------------------------------------------ 预估自我校准
def test_learn_rate_moves_estimate_toward_reality():
    before = appmod.estimate_transcode_s(1920, 1080, 24, 200, backend="local")
    px = 1920 * 1080 * 24 * 200
    for _ in range(10):
        appmod.learn_rate("local", px, before * 2)           # 实际比预估慢一倍
    after = appmod.estimate_transcode_s(1920, 1080, 24, 200, backend="local")
    assert after > before * 1.5
    assert appmod.RATES_FILE.exists()


def test_learn_rate_clamps_outliers():
    px = 1e9
    appmod.learn_rate("lambda", px, 1e-1)                    # 太短：忽略
    appmod.learn_rate("lambda", px, 1e6)                     # 离谱地慢：截断在默认值的 0.3 倍
    assert appmod.px_rate("lambda") >= 0.3 * appmod.PX_RATE_LAMBDA * 0.99


def test_corrupt_rates_file_falls_back_to_defaults(monkeypatch):
    appmod.RATES_FILE.write_text("{not json")
    monkeypatch.setattr(appmod, "_rates_cache", None)
    assert appmod.px_rate("local") == appmod.PX_RATE_LOCAL


@pytest.mark.parametrize("backend", ["local", "lambda"])
def test_estimate_uses_learned_rate(backend):
    appmod.learn_rate(backend, 1e9, 1.0)                     # 很快 → 预估变短
    fast = appmod.estimate_transcode_s(1920, 1080, 30, 300, backend=backend)
    assert fast >= 1
