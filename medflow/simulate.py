"""Stock simulation (FEFO) and per-cell analysis using binary-indexed expiry queues."""

import bisect
import math
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from .config import HORIZON, REVIEW_DAYS, RISK_CRITICAL, RISK_WARNING, RISK_WATCH

BatchTuple = Tuple[float, int, str]
ArrivalTuple = Tuple[int, float, int, str]


def phi_cdf(z: float) -> float:
    """Standard normal cumulative distribution function."""
    return 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))


def path_demand(
    cum: Sequence[float],
    csd: Sequence[float],
    z: float,
    T: int,
) -> List[float]:
    """Cumulative demand along the z-percentile path (monotone, non-negative)."""
    out: List[float] = [0.0]
    run = 0.0
    limit = min(T, len(cum) - 1, len(csd) - 1)
    for t in range(1, limit + 1):
        val = max(0.0, cum[t] + z * csd[t], run)
        run = val
        out.append(val)
    return out


def _insert_sorted_batch(
    batches: List[List[Any]],
    exp_keys: List[int],
    qty: float,
    exp: int,
    batch_id: str,
) -> None:
    idx = bisect.bisect_right(exp_keys, exp)
    exp_keys.insert(idx, exp)
    batches.insert(idx, [qty, exp, batch_id])


def _expire_old_batches(
    batches: List[List[Any]],
    exp_keys: List[int],
    day_offset: int,
    wasted: Dict[str, float],
) -> Tuple[float, float]:
    if not batches or batches[0][1] >= day_offset:
        return 0.0, 0.0
    cut = bisect.bisect_left(exp_keys, day_offset)
    expired_units = 0.0
    for batch in batches[:cut]:
        batch_id, qty = batch[2], batch[0]
        wasted[batch_id] = wasted.get(batch_id, 0.0) + qty
        expired_units += qty
    del batches[:cut]
    del exp_keys[:cut]
    return expired_units, expired_units


def _consume_fefo(
    batches: List[List[Any]],
    exp_keys: List[int],
    demand: float,
) -> Tuple[float, float]:
    need = demand
    consumed = 0.0
    depleted = 0
    for batch in batches:
        if need <= 1e-9:
            break
        take = min(batch[0], need)
        batch[0] -= take
        need -= take
        consumed += take
        if batch[0] <= 1e-9:
            depleted += 1
    if depleted:
        del batches[:depleted]
        del exp_keys[:depleted]
    return consumed, max(0.0, need)


def simulate(
    batches: Sequence[BatchTuple],
    arrivals: Sequence[ArrivalTuple],
    cumd: Sequence[float],
    T: int,
) -> Dict[str, Any]:
    """Simulate FEFO inventory over T days."""
    bl: List[List[Any]] = sorted(
        ([float(q), int(e), str(i)] for q, e, i in batches if q > 0),
        key=lambda b: b[1],
    )
    exp_keys: List[int] = [b[1] for b in bl]
    arr = sorted(arrivals, key=lambda a: a[0])
    arr_idx = 0
    stockout: Optional[int] = None
    wasted: Dict[str, float] = {}
    wasted_total = 0.0
    unmet = 0.0
    total_stock = sum(b[0] for b in bl)
    series: List[float] = [total_stock]
    limit = min(T, len(cumd) - 1)

    for t in range(1, limit + 1):
        off = t - 1
        while arr_idx < len(arr) and arr[arr_idx][0] <= off:
            _, q, e, i = arr[arr_idx]
            arr_idx += 1
            if q > 0:
                qf = float(q)
                _insert_sorted_batch(bl, exp_keys, qf, int(e), str(i))
                total_stock += qf

        expired_qty, expired_waste = _expire_old_batches(bl, exp_keys, off, wasted)
        total_stock -= expired_qty
        wasted_total += expired_waste

        consumed, shortfall = _consume_fefo(bl, exp_keys, cumd[t] - cumd[t - 1])
        total_stock -= consumed
        if shortfall > 1e-6:
            unmet += shortfall
            if stockout is None:
                stockout = off

        series.append(max(0.0, total_stock))

    return {
        "stockout": stockout,
        "wasted_total": wasted_total,
        "wasted_by": wasted,
        "unmet": unmet,
        "series": series,
    }


def prob_within(
    batches: Sequence[BatchTuple],
    arrivals: Sequence[ArrivalTuple],
    cum: Sequence[float],
    csd: Sequence[float],
    T: int,
) -> float:
    """Probability that the first unmet demand occurs before day T."""
    horizon = max(1, min(int(T), len(cum) - 1))

    def hits_stockout(z: float) -> bool:
        sim_res = simulate(batches, arrivals, path_demand(cum, csd, z, horizon), horizon)
        return sim_res["stockout"] is not None

    lo, hi = -3.5, 4.0
    if hits_stockout(lo):
        return 0.999
    if not hits_stockout(hi):
        return 0.001

    for _ in range(9):
        mid = (lo + hi) / 2.0
        if hits_stockout(mid):
            hi = mid
        else:
            lo = mid
    return 1.0 - phi_cdf(hi)


def status_of(risk: float) -> str:
    """Map numeric risk score (0..100) to a severity label."""
    if risk >= RISK_CRITICAL:
        return "critical"
    if risk >= RISK_WARNING:
        return "warning"
    if risk >= RISK_WATCH:
        return "watch"
    return "ok"


def analyze_cell(
    batches: Sequence[BatchTuple],
    arrivals: Sequence[ArrivalTuple],
    fc: Dict[str, Any],
    L: int,
    z: float,
) -> Dict[str, Any]:
    """Full risk and stockout picture of one medicine at one facility."""
    horizon = HORIZON
    cum, csd = fc["cum"], fc["csd"]
    lead = max(1, min(int(L), horizon - REVIEW_DAYS))
    lead_review = min(horizon, lead + REVIEW_DAYS)

    run_path: Callable[[float], Dict[str, Any]] = lambda zz: simulate(
        batches, arrivals, path_demand(cum, csd, zz, horizon), horizon
    )

    p50 = run_path(0.0)
    early = run_path(1.28)
    late = run_path(-1.28)

    p7 = prob_within(batches, arrivals, cum, csd, 7)
    pL = p7 if lead == 7 else prob_within(batches, arrivals, cum, csd, lead)
    pW = prob_within(batches, arrivals, cum, csd, min(horizon, lead + 7))
    risk = 100.0 * max(p7, 0.9 * pL, 0.45 * pW)

    on_hand = sum(q for q, _, _ in batches)
    incoming = sum(q for _, q, _, _ in arrivals)
    inc_lr = sum(q for a, q, _, _ in arrivals if a <= lead_review)
    rop = cum[lead] + z * csd[lead]
    target_s = cum[lead_review] + z * csd[lead_review]
    wasted = p50["wasted_total"]
    beyond = min(max(0.0, on_hand - wasted), max(0.0, on_hand + inc_lr - wasted - target_s))

    return {
        "on_hand": on_hand,
        "incoming": incoming,
        "stockout": p50["stockout"],
        "stockout_early": early["stockout"],
        "stockout_late": late["stockout"],
        "p7": p7,
        "pL": pL,
        "pW": pW,
        "risk": risk,
        "status": status_of(risk),
        "wasted": wasted,
        "wasted_by": p50["wasted_by"],
        "wasted_hi": late["wasted_total"],
        "unmet": p50["unmet"],
        "rop": rop,
        "S": target_s,
        "L": lead,
        "LR": lead_review,
        "rate": fc["rate"],
        "beyond": beyond,
        "donatable": wasted + beyond,
    }


def stock_paths(
    batches: Sequence[BatchTuple],
    arrivals: Sequence[ArrivalTuple],
    fc: Dict[str, Any],
    T: int = 45,
) -> Dict[str, List[float]]:
    """p10 / p50 / p90 stock trajectories for the detail chart."""
    cum, csd = fc["cum"], fc["csd"]
    out: Dict[str, List[float]] = {}
    for name, z in (("pess", 1.28), ("exp", 0.0), ("opt", -1.28)):
        out[name] = simulate(batches, arrivals, path_demand(cum, csd, z, T), T)["series"]
    return out
