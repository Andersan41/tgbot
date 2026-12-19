"""Independent P0.1 review probes. Writes only under this audit directory.

Imports the actual uncommitted implementation; never starts the bot. All
exchange/notifications are mocked and every database is isolated in runtime/.
"""
from __future__ import annotations

import asyncio
import faulthandler
import json
import os
import pathlib
import sys
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

OUT = pathlib.Path(__file__).resolve().parent
WT = pathlib.Path(r"C:\Users\Scanters\.local\share\opencode\worktree\474e51\codex\p0-1-outcome-events")
RUN = OUT / "runtime"
RUN.mkdir(exist_ok=True)
sys.dont_write_bytecode = True
sys.stdout.reconfigure(encoding="utf-8")
sys.path.insert(0, str(WT))
os.environ.update({
    "NUMBA_DISABLE_JIT": "1", "PYTHONDONTWRITEBYTECODE": "1",
    "NUMBA_CACHE_DIR": str(RUN / "numba"),
    "LOG_DIR": str(RUN), "LOG_FILE": str(RUN / "test-only.log"),
    "DATABASE_URL": "sqlite+aiosqlite:///" + (RUN / "unused.db").as_posix(),
    "TELEGRAM_BOT_TOKEN": "0:offline-test", "TELEGRAM_CHANNEL_ID": "0",
    "TELEGRAM_ERROR_CHANNEL_ID": "0", "TELEGRAM_ADMIN_IDS": "0",
    "EXCHANGE_API_KEY": "offline-test", "EXCHANGE_API_SECRET": "offline-test",
    "OMP_NUM_THREADS": "1", "OPENBLAS_NUM_THREADS": "1", "MKL_NUM_THREADS": "1",
    "NUMEXPR_NUM_THREADS": "1", "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
})
from offline_loop import PollingPolicy
asyncio.set_event_loop_policy(PollingPolicy())

from execution.exits import Observation, OutcomeState, TradeSpec, WalkPolicy, walk_outcome_events
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker
import storage.database as storage
import scheduler.outcome_tracker as tracker
from loguru import logger
logger.remove()

BASE = datetime(2026, 6, 1, tzinfo=timezone.utc)
M = timedelta(minutes=1)
results = {}


def spec(**changes):
    fields = dict(direction="BUY", entry=100.0, entry_at=BASE, sl=95.0,
                  tp1=105.0, tp2=110.0, partial_share=0.5)
    fields.update(changes)
    return TradeSpec(**fields)


def quiet(i):
    return Observation.candle(BASE+i*M, 101.0, 102.0, 100.5, 101.5)


def run_walk(trade, observations, state=None):
    return walk_outcome_events(trade, state or OutcomeState(), observations,
                               WalkPolicy(observed_at=BASE+10*M))


def events(result):
    return [dict(kind=e.kind, price=e.price, effective_at=str(e.effective_at),
                 ambiguous=e.ambiguous, key=e.event_key()) for e in result.events]


def pure_probes():
    opened_above_tp = Observation.candle(BASE, 111.0, 112.0, 94.0, 98.0)
    r = run_walk(spec(tp1=None), [opened_above_tp])
    results["known_open_full_tp_overwritten_by_later_sl"] = {
        "ohlc": [111,112,94,98], "expected": ["TP2"], "observed": events(r)}
    r = run_walk(spec(), [opened_above_tp], OutcomeState(phase="AFTER_PARTIAL"))
    results["known_open_tp2_overwritten_by_later_be"] = {
        "expected": ["TP2"], "observed": events(r)}
    r = run_walk(spec(), [quiet(0), quiet(1), quiet(0)])
    results["unsorted_window_accepted_cursor_regresses"] = {
        "expected": "ValueError", "observed_cursor": str(r.processed_through),
        "max_processed_bar_end": str(BASE+2*M)}
    bars = [Observation.candle(BASE, 101, 106, 101, 105),
            Observation.candle(BASE, 101, 106, 99, 101)]
    r = run_walk(spec(), bars)
    results["conflicting_duplicate_bar_accepted"] = {
        "expected": "ValueError", "observed": events(r)}
    r = run_walk(spec(partial_share=1.5), [bars[0]])
    results["partial_share_above_one_accepted"] = {
        "expected": "ValueError", "partial_shares": [e.share for e in r.events if e.kind=="PARTIAL"]}
    r = run_walk(spec(), [Observation.ticker(BASE+20*M,106)])
    results["future_ticker_accepted"] = {
        "observed_at": str(BASE+10*M), "events": events(r), "expected": "reject future observation"}


async def new_db(name):
    # A unique name avoids rewriting evidence from an earlier invocation.
    target = RUN / (name + "_" + datetime.now().strftime("%H%M%S%f") + ".db")
    engine = create_async_engine("sqlite+aiosqlite:///" + target.as_posix())
    storage.db._engine = engine
    storage.db._session_factory = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(storage.Base.metadata.create_all)
    tracker._window_failures.clear()
    tracker._symbol_cooldown_until.clear()
    tracker._symbol_fail_count.clear()
    return engine


async def seed(created=BASE, cursor=BASE):
    async with storage.db._session_factory() as session:
        signal = storage.Signal(symbol="TEST/USDT",timeframe="1m",signal_type="BUY",
                                close_price=100,sl=95,tp=110,tp1=105,created_at=created)
        session.add(signal)
        await session.flush()
        outcome = storage.SignalOutcome(signal_id=signal.id,status="OPEN",risk_pct=.5,
                                        checked_at=created,processed_through=cursor)
        session.add(outcome)
        await session.commit()
        return signal.id, outcome.id


async def reload(oid):
    async with storage.db._session_factory() as session:
        return (await session.execute(select(storage.SignalOutcome).where(storage.SignalOutcome.id==oid))).scalar_one()


class Clock(datetime):
    value = BASE
    @classmethod
    def now(cls, tz=None):
        return cls.value


async def concurrent_different_batches():
    engine = await new_db("race")
    _, oid = await seed()
    arrived = 0
    rendezvous = asyncio.Event()
    class SynchronizedRead(AsyncSession):
        async def execute(self, statement, *args, **kwargs):
            nonlocal arrived
            result = await super().execute(statement,*args,**kwargs)
            if getattr(statement,"is_select",False):
                arrived += 1
                if arrived == 2:
                    rendezvous.set()
                await rendezvous.wait()
            return result
    normal = storage.db._session_factory
    storage.db._session_factory = sessionmaker(engine,class_=SynchronizedRead,expire_on_commit=False)
    async def writer(i):
        at = BASE+i*M
        event = dict(event_key=f"{oid}:PARTIAL:ticker:{i}",kind="PARTIAL",price=105,
                     share=.5,source="ticker",effective_at=at,observed_at=at,
                     ambiguous=False,reason="probe")
        return await storage.db.apply_outcome_events(
            oid,[event],dict(partial_at=at,partial_effective_at=at,partial_price=105,
                            partial_share=.5,partial_pnl_pct=2.4,processed_through=at),
            expected_status="OPEN",expected_has_partial=False,expected_processed_through=BASE)
    applied = await asyncio.wait_for(asyncio.gather(writer(1),writer(2)),timeout=8)
    storage.db._session_factory = normal
    async with normal() as session:
        journal = list((await session.execute(select(storage.OutcomeEvent))).scalars().all())
    results["different_concurrent_batches_both_commit"] = {
        "expected_successes":1,"apply_results":applied,
        "partial_event_count":len(journal),"shares":[e.share for e in journal]}
    await engine.dispose()


async def early_ttl():
    engine = await new_db("ttl")
    created = BASE+timedelta(seconds=30)
    deadline = created+timedelta(days=1)
    boundary = BASE+timedelta(days=1,minutes=1)
    _,oid=await seed(created=created,cursor=BASE+timedelta(days=1))
    Clock.value = deadline+timedelta(seconds=15)
    bars = [(BASE+timedelta(days=1),dict(open=100,high=101,low=99,close=100))]
    with patch.object(tracker,"datetime",Clock), patch.object(tracker,"OUTCOME_TTL_DAYS",1), \
         patch.object(tracker,"load_outcome_window",AsyncMock(return_value=bars)), \
         patch.object(tracker.exchange_client,"fetch_ticker_price",AsyncMock(return_value=100)), \
         patch.object(tracker,"_send_partial_notification",AsyncMock()), \
         patch.object(tracker,"_send_close_notification",AsyncMock()):
        await tracker.check_open_outcomes()
    row=await reload(oid)
    results["ttl_adapter_expires_before_rounded_boundary"]={
        "now":str(Clock.value),"deadline":str(deadline),"boundary":str(boundary),
        "expected":"OPEN until boundary", "observed_status":row.status,
        "closed_effective_at":str(row.closed_effective_at),"quality":row.execution_quality}
    await engine.dispose()


async def production_creation_and_crash():
    engine=await new_db("creation")
    Clock.value=BASE+timedelta(seconds=10)
    with patch.object(storage,"datetime",Clock):
        sig,error=await storage.db.save_signal_with_risk(
            risk_pct=.5,symbol="TEST/USDT",timeframe="1m",signal_type="BUY",
            close_price=100,sl=95,tp=110,tp1=105,score=5,reasons=["review"],created_at=Clock.value)
    assert error is None
    async with storage.db._session_factory() as session:
        before=(await session.execute(select(storage.SignalOutcome))).scalar_one()
    tracker._window_failures[before.id]=tracker.WINDOW_FAILURE_LIMIT-1
    Clock.value=BASE+5*M+timedelta(seconds=10)
    with patch.object(tracker,"datetime",Clock), \
         patch.object(tracker,"load_outcome_window",AsyncMock(side_effect=ValueError("history unavailable"))), \
         patch.object(tracker.exchange_client,"fetch_ticker_price",AsyncMock(return_value=101)), \
         patch.object(storage.db,"apply_outcome_events",AsyncMock(side_effect=RuntimeError("crash before batch commit"))), \
         patch.object(tracker,"_send_partial_notification",AsyncMock()), \
         patch.object(tracker,"_send_close_notification",AsyncMock()):
        try:
            await tracker.check_open_outcomes()
        except RuntimeError as exc:
            assert "crash" in str(exc)
    after=await reload(before.id)
    restored,legacy=tracker._state_from_outcome(after,BASE+timedelta(seconds=10))
    results["production_creation_missing_cursor_and_nonatomic_fallback"]={
        "created_by":"save_signal_with_risk", "initial_cursor":str(before.processed_through),
        "checked_before":str(before.checked_at),"checked_after_failed_batch":str(after.checked_at),
        "persisted_cursor_after_failed_batch":str(after.processed_through),
        "restart_cursor":str(restored.processed_through),"legacy":legacy,
        "expected_restart_cursor":str(BASE+M),"expected_checked_unchanged":True}
    await engine.dispose()


async def main():
    pure_probes()
    await concurrent_different_batches()
    await early_ttl()
    await production_creation_and_crash()


if __name__ == "__main__":
    faulthandler.dump_traceback_later(50,exit=True)
    if "--existing-tests" in sys.argv:
        import pytest
        args=[str(WT/"tests/test_outcome_events.py"),"-q","-p","pytest_asyncio.plugin",
              "-p","no:cacheprovider","--basetemp",str(RUN/"pytest_tmp")]
        raise SystemExit(pytest.main(args))
    asyncio.run(main())
    faulthandler.cancel_dump_traceback_later()
    (OUT/"reproductions.json").write_text(json.dumps(results,indent=2,ensure_ascii=False,default=str)+"\n",encoding="utf-8")
    print(json.dumps(results,indent=2,ensure_ascii=False,default=str))
