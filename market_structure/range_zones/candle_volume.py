"""Раздел 3.5 ТЗ: CandleVolumeEvaluator (X-2) — подтверждение свечой и
объёмом, признак истощения (climax). Только чистые функции; без I/O,
системных часов, случайных чисел и глобального config.

Три значения: True / False / None (UNKNOWN — недостаточно данных).
all3 (tri_and): ложь достаточна для отказа, неизвестное сохраняется.
any3 (tri_or): истина достаточна для принятия, неизвестное сохраняется.

Свечи: k — свеча подтверждения, p=k-1 строго предыдущая того же
непрерывного графика.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal as D
from typing import Optional

from .contracts import Bar, RangeZoneConfig, Side

__all__ = ["tri_and", "tri_or", "CandleVolumeEvaluator"]


def tri_and(a: Optional[bool], b: Optional[bool],
            c: Optional[bool]) -> Optional[bool]:
    """all3: любая ложь -> False; иначе любое неизвестное -> None."""
    if a is False or b is False or c is False:
        return False
    if a is None or b is None or c is None:
        return None
    return True


def tri_or(a: Optional[bool], b: Optional[bool],
           c: Optional[bool]) -> Optional[bool]:
    """any3: любая истина -> True; иначе любое неизвестное -> None."""
    if a is True or b is True or c is True:
        return True
    if a is None or b is None or c is None:
        return None
    return False


def _bh(b: Bar) -> D:
    return max(b.o, b.c)


def _bl(b: Bar) -> D:
    return min(b.o, b.c)


class CandleVolumeEvaluator:
    """Оценка подтверждения свечой и объёмом (раздел 3.5).

    Правило wait_one: при неизвестном признаке решение откладывается на
    одно закрытие (трёхзначная логика возвращает None) — без продления
    сроков и без повторного требования противоположности свечей.
    """

    def __init__(self, cfg: RangeZoneConfig) -> None:
        self.cfg = cfg

    # ------------------------------------------------------- геометрия k/p

    @staticmethod
    def polarity(prev: Bar, cur: Bar, side: Side) -> bool:
        """P: доджи даёт False (не неизвестное)."""
        if side is Side.LONG:
            return prev.c < prev.o and cur.c > cur.o
        return prev.c > prev.o and cur.c < cur.o

    @staticmethod
    def body_engulf(prev: Bar, cur: Bar, side: Side,
                    p_ok: Optional[bool]) -> Optional[bool]:
        """body_close -> body_engulf: P and C[k]>O[p] (LONG)."""
        if p_ok is None:
            return None
        if not p_ok:
            return False
        if side is Side.LONG:
            return cur.c > prev.o
        return cur.c < prev.o

    @staticmethod
    def body_cover(prev: Bar, cur: Bar, side: Side,
                   engulf: Optional[bool]) -> Optional[bool]:
        """body_cover: body_engulf and O[k]<=C[p] (LONG)."""
        if engulf is None:
            return None
        if not engulf:
            return False
        if side is Side.LONG:
            return cur.o <= prev.c
        return cur.o >= prev.c

    @staticmethod
    def wick_close(prev: Bar, cur: Bar, side: Side,
                   p_ok: Optional[bool]) -> Optional[bool]:
        """wick_close: P and C[k]>H[p] (LONG)."""
        if p_ok is None:
            return None
        if not p_ok:
            return False
        if side is Side.LONG:
            return cur.c > prev.h
        return cur.c < prev.l

    @staticmethod
    def range_cover(prev: Bar, cur: Bar, side: Side,
                    wick: Optional[bool]) -> Optional[bool]:
        """range_cover: wick_close and L[k]<=L[p] (LONG)."""
        if wick is None:
            return None
        if not wick:
            return False
        if side is Side.LONG:
            return cur.l <= prev.l
        return cur.h >= prev.h

    @staticmethod
    def close_in_third(cur: Bar, side: Side) -> Optional[bool]:
        """R=H[k]-L[k]>0: LONG — 3(C-L)>=2R; SHORT — 3(C-L)<=R."""
        r = cur.h - cur.l
        if r <= 0:
            return None
        x = 3 * (cur.c - cur.l)
        if side is Side.LONG:
            return x >= 2 * r
        return x <= r

    @staticmethod
    def body_ratio(cur: Bar) -> Optional[D]:
        r = cur.h - cur.l
        if r <= 0:
            return None
        return abs(cur.c - cur.o) / r

    @staticmethod
    def wick_ratio(cur: Bar) -> Optional[D]:
        """Доля самой длинной тени: max(H-BH, BL-L)/R."""
        r = cur.h - cur.l
        if r <= 0:
            return None
        return max(cur.h - _bh(cur), _bl(cur) - cur.l) / r

    # ------------------------------------------------------------- объём

    @staticmethod
    def volume_vs_prev(v_cur: Optional[D],
                       v_prev: Optional[D]) -> Optional[D]:
        """V[k]/V[p]; нулевая/неизвестная база -> None (UNKNOWN)."""
        if v_cur is None or v_prev is None or v_prev <= 0:
            return None
        return v_cur / v_prev

    def volume_vs_sma(self, v_cur: Optional[D],
                      base: Optional[D]) -> Optional[D]:
        """V[k]/base, base=sum(V[k-N:k])/N; нужны все N свечей."""
        if v_cur is None or base is None or base <= 0:
            return None
        return v_cur / base

    @staticmethod
    def sma_base(volumes: Optional[list], n: int) -> Optional[D]:
        """Среднее объёмов N свечей, строго предшествующих k."""
        if volumes is None or len(volumes) < n:
            return None
        window = volumes[-n:]
        if any(v is None or not isinstance(v, D) or not v.is_finite()
               for v in window):
            return None
        total = sum(window, D(0))
        if total <= 0:
            return None
        return total / n

    def volume_rule(self, mode: str, vol_vs_prev: Optional[D],
                    vol_vs_sma: Optional[D]) -> Optional[bool]:
        """Строгие превышения: V[k] > vol_mult·база."""
        if mode == "off":
            return None
        mult = self.cfg.vol_mult
        if mode == "previous":
            if vol_vs_prev is None:
                return None
            return vol_vs_prev > mult
        if mode == "sma":
            if vol_vs_sma is None:
                return None
            return vol_vs_sma > mult
        if mode == "both":
            if vol_vs_prev is None or vol_vs_sma is None:
                return None
            return vol_vs_prev > mult and vol_vs_sma > mult
        raise ValueError("RZ_BAD_VOLUME_MODE")

    def exhaustion(self, vol_vs_sma: Optional[D],
                   body_ratio: Optional[D],
                   wick_ratio: Optional[D]) -> Optional[bool]:
        """climax = all3(vol_vs_sma > spike_mult,
                         any3(body_ratio <= small_body,
                              wick_ratio >= long_wick)).

        При volume_mode=off правило кульминации отключено -> None.
        """
        if self.cfg.volume_mode == "off":
            return None
        spike = None if vol_vs_sma is None else vol_vs_sma > self.cfg.spike_mult
        shape = tri_or(
            None if body_ratio is None else body_ratio <= self.cfg.small_body,
            None if wick_ratio is None else wick_ratio >= self.cfg.long_wick,
            False,  # нейтральный элемент для двухоперандного any3
        )
        return tri_and(spike, shape, True)

    # ------------------------------------------------------- объединение

    def shape_evidence(self, prev: Bar, cur: Bar,
                       side: Side) -> tuple:
        """(polarity, body_engulf, body_cover, wick_close, range_cover)
        по engulf_mode-независимым полям — все компоненты сохраняются."""
        p_ok = self.polarity(prev, cur, side)
        engulf = self.body_engulf(prev, cur, side, p_ok)
        cover = self.body_cover(prev, cur, side, engulf)
        wick = self.wick_close(prev, cur, side, p_ok)
        rng = self.range_cover(prev, cur, side, wick)
        return p_ok, engulf, cover, wick, rng

    def evidence_by_mode(self, mode: str, comps: tuple) -> Optional[bool]:
        """shape = evidence_by_mode[cfg.engulf_mode]."""
        _, engulf, cover, wick, rng = comps
        table = {
            "body_close": engulf,
            "body_cover": cover,
            "wick_close": wick,
            "range_cover": rng,
        }
        if mode not in table:
            raise ValueError("RZ_BAD_ENGULF_MODE")
        return table[mode]

    def confirm(self, *, shape: Optional[bool],
                body_ratio: Optional[D],
                close_in_third: Optional[bool],
                volume_ok: Optional[bool]) -> Optional[bool]:
        """geometry = all3(shape, body_ratio >= min_body_ratio,
                           close_in_third если close_third);
        volume_engulf_confirm = all3(geometry, volume_rule)."""
        br_ok = None if body_ratio is None else (
            body_ratio >= self.cfg.min_body_ratio)
        third = close_in_third if self.cfg.close_third else True
        geometry = tri_and(shape, br_ok, third)
        return tri_and(geometry, volume_ok, True)

    # ---------------------------------------------------------- оценка

    def evaluate(self, prev: Bar, cur: Bar, side: Side, *,
                 vol_base_prev: Optional[D] = None,
                 vol_base_sma: Optional[D] = None) -> dict:
        """Полный набор признаков пары (p, k). Сам по себе ничего не
        блокирует; решение об ожидании за вызывающей стороной (wait_one).
        """
        comps = self.shape_evidence(prev, cur, side)
        br = self.body_ratio(cur)
        wr = self.wick_ratio(cur)
        third = self.close_in_third(cur, side)
        vs_prev = self.volume_vs_prev(cur.v, vol_base_prev)
        vs_sma = self.volume_vs_sma(cur.v, vol_base_sma)
        volume_ok = self.volume_rule(self.cfg.volume_mode, vs_prev, vs_sma)
        shape = self.evidence_by_mode(self.cfg.engulf_mode, comps)
        return {
            "polarity": comps[0],
            "body_engulf": comps[1],
            "body_cover": comps[2],
            "wick_close": comps[3],
            "range_cover": comps[4],
            "close_in_third": third,
            "body_ratio": br,
            "wick_ratio": wr,
            "vol_vs_prev": vs_prev,
            "vol_vs_sma": vs_sma,
            "volume_engulf_confirm": self.confirm(
                shape=shape, body_ratio=br, close_in_third=third,
                volume_ok=volume_ok),
            "climax": self.exhaustion(vs_sma, br, wr),
        }

    @staticmethod
    def wait_one(features: dict, key: str) -> Optional[bool]:
        """Правило wait_one: None -> отложить решение на одно закрытие."""
        return features.get(key)
