"""Queue boundary only. Drain and resolve on a dedicated offline worker."""
from collections import Counter
from datetime import datetime
from decimal import Decimal
import json
from queue import Empty, Full, Queue


class ShadowWorker:
    def __init__(self, profile):
        self.profile = profile
        self.queue = Queue(maxsize=profile.capacity) if profile.enabled else None
        self.counts = Counter()
        self.halted = False
        self.recovery_from = None

    def _miss(self, when, reason):
        self.counts[reason] += 1
        if self.recovery_from is None or when < self.recovery_from:
            self.recovery_from = when

    def observe(self, original, event):
        """Pass the original object through, even on failure. No I/O or waiting."""
        if self.queue is None or self.halted:
            return original
        try:
            self.queue.put_nowait((self.profile.version,event.available_utc,event.payload))
        except Full:
            self._miss(event.available_utc,"dropped")
        except Exception:
            self.halted = True
            self.counts["queue_error"] += 1
        return original

    def drain(self, store):
        if self.queue is None or self.halted:
            return
        while True:
            try:
                version,when,payload = self.queue.get_nowait()
            except Empty:
                break
            try:
                if self.profile.version != version or not self.profile.enabled:
                    raise ValueError("RZ_STALE")
                store.append(json.loads(payload),self.profile)
                self.counts["processed"] += 1
            except Exception:
                self.halted = True
                self._miss(when,"storage_error")
                break
            finally:
                self.queue.task_done()

    def recover(self, store, complete_tape):
        """Caller supplies the authoritative closed prefix, including missed events."""
        for event in complete_tape:
            if self.recovery_from is None or event.available_utc >= self.recovery_from:
                store.append(event.as_dict(),self.profile)
        self.recovery_from = None
        self.halted = False


# A2 (R2): известные варианты решения Range Zones (сценарии/ветви).
# Отсутствующая, пустая, неизвестная или противоречащая источнику ветка
# не считается «не trend»: правило середины требуется как для trend,
# пока ветка не подтверждена; корректные counter и иные поддерживаемые
# сценарии trend-правилом не подменяются.
_KNOWN_VARIANTS = frozenset({
    "reversal", "reclaim_window", "immediate", "retest_close",
    "trend/direct", "trend/h1_edge", "trend/h1_quarter",
    "trend/h1_ce", "trend/h1_close", "trend/h1_zone",
    "counter/fib_only", "counter/ob_only", "counter/ob_first",
    "counter/best_known_rr",
})
_TREND_VARIANTS = frozenset(v for v in _KNOWN_VARIANTS
                            if v.startswith("trend/"))


def _record_meta(store, ref, p):
    """A2 (R1/R2): явный разбор правила, варианта и midpoint записи плана.

    Возвращает (scenario, branch, midpoint, error). Ветка записи
    принимается, только если это известный вариант и он не противоречит
    проверяемому источнику (событие-кандидат того же кандидата: identity,
    профиль, инструмент, сторона, версия и план — см. `event_for`).
    Отсутствующая, пустая, нераспознанная или противоречащая ветка
    восстанавливается из проверяемого источника (вместе с midpoint для
    trend) либо остаётся недоказанной: произвольная строка не снимает
    trend-фильтр, правило середины требуется как для trend. Trend-запись
    без midpoint (и не восстановленного из источника) получает
    диагностируемый отказ RZ_MISSING_MID без исполнения. Корректные
    counter и иные поддерживаемые варианты остаются собой (не trend).
    Неизвестный сценарий не ослабляет strict_net — его разбирает
    execution_gates."""
    scenario = p.get("scenario")
    branch = p.get("branch")
    midpoint = p.get("midpoint")
    ev = store.event_for(ref)
    d = (ev or {}).get("decision") or {}
    src_branch = d.get("branch")
    src_known = isinstance(src_branch, str) and src_branch in _KNOWN_VARIANTS
    known = isinstance(branch, str) and branch in _KNOWN_VARIANTS
    conflict = (ev is not None and known and src_known
                and src_branch != branch)
    if not known or conflict:
        if src_known:
            branch = src_branch
            if scenario is None:
                scenario = d.get("scenario")
            if midpoint is None and branch in _TREND_VARIANTS:
                midpoint = (ev.get("dr") or {}).get("eq")
        elif ev is not None and scenario is None:
            scenario = d.get("scenario")
    elif scenario is None and ev is not None:
        scenario = d.get("scenario")
    confirmed = isinstance(branch, str) and branch in _KNOWN_VARIANTS
    trend = (branch in _TREND_VARIANTS) if confirmed else True
    if trend and midpoint is None:
        return scenario, branch, midpoint, "RZ_MISSING_MID"
    return scenario, branch, midpoint, None


def resolve_pending(store, history, *, as_of, costs, cancellations=None, tick_at=None):
    """Restart deterministically from the frozen plan and its full closed prefix.

    A2: применяет те же правила исполнения, что и первый запуск
    (``execution_gates`` по сценарию из записи); снимок без данных
    о сценарии или с неизвестным сценарием получает строжайшую
    комбинацию — не мягче (strict_net не ослабляется). Неполный формат
    записи восстанавливает сценарий/вариант/midpoint из проверяемого
    источника (``_record_meta``); trend-снимок, у которого не доказана
    середина (нет midpoint), получает диагностируемый REJECTED
    ``RZ_MISSING_MID`` вместо молчаливого исполнения.
    """
    from scripts.rz_replay import rz, replay, Outcome, execution_gates
    rows = []
    for ref,payload,model in store.pending():
        p = json.loads(payload)
        raw = dict(p["plan"])
        for key in ("reference_entry","limit_price","sl_raw","atr_4h","structural_target",
                    "sl","tp1","tp2","partial_share","min_rr","max_rr_cap"):
            if raw[key] is not None:
                raw[key] = Decimal(raw[key])
        for key in ("earliest_open_utc","limit_deadline_utc"):
            if raw[key]:
                raw[key] = datetime.fromisoformat(raw[key])
        raw["entry_kind"] = rz.Entry(raw["entry_kind"])
        plan = rz.Plan(**raw)
        if as_of < plan.earliest_open_utc:
            continue
        bars = tuple(b for b in history[p["symbol"]] if b.open_ts < as_of)
        if any(b.symbol != p["symbol"] or b.tf != rz.TF.M15 for b in bars):
            raise ValueError("RZ_HISTORY")
        cancelled = store.cancelled_at(ref)
        supplied = (cancellations or {}).get(ref)
        if supplied is not None:
            cancelled = min(supplied, cancelled) if cancelled is not None else supplied
        scenario, branch, midpoint, meta_error = _record_meta(store, ref, p)
        if meta_error is not None:
            result = Outcome("REJECTED", meta_error)
        else:
            result = replay(plan,rz.Side(p["side"]),bars,tick=tick_at or Decimal(p["tick"]),
                        signal_close=Decimal(p["signal_close"]) if p.get("signal_close") else None,
                        midpoint=Decimal(midpoint) if midpoint is not None else None,
                        costs=costs,as_of=as_of,cancel_at=cancelled,
                        **execution_gates(scenario))
        data = json.loads(rz.canonical_json(result))
        if data["observed_at"] is None:
            if result.status != "REJECTED":
                raise ValueError("RZ_OUTCOME_TIME")
            data["observed_at"] = plan.earliest_open_utc.isoformat().replace("+00:00","Z")
        store.save_outcome(ref,model,data)
        rows.append(data)
    return rows
