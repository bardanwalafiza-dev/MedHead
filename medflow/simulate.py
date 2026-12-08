"""Stock simulation (FEFO) and per-cell analysis using binary-indexed expiry queues."""
import bisect
import math
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .config import HORIZON, REVIEW_DAYS, RISK_CRITICAL, RISK_WARNING, RISK_WATCH

BatchTuple = Tuple[float, int, str]
ArrivalTuple = Tuple[int, float, int, str]


def phi_cdf(z: float) -> float:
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
        v = cum[t] + z * csd[t]
        if v < 0.0:
            v = 0.0
        if v < run:
            v = run
        run = v
        out.append(v)
    return out


def simulate(
    batches: Sequence[BatchTuple],
    arrivals: Sequence[ArrivalTuple],
    cumd: Sequence[float],
    T: int,
) -> Dict[str, Any]:
    """Simulate FEFO inventory over T days."""
    bl: List[List[Any]] = sorted(([float(q), int(e), str(i)] for q, e, i in batches if q > 0), key=lambda b: b[1])
    exp_keys: List[int] = [b[1] for b in bl]
    arr = sorted(arrivals, key=lambda a: a[0])
    ai = 0
    stockout: Optional[int] = None
    wasted: Dict[str, float] = {}
    wasted_total = 0.0
    unmet = 0.0
    total_stock = sum(b[0] for b in bl)
    series: List[float] = [total_stock]
    limit = min(T, len(cumd) - 1)

    for t in range(1, limit + 1):
        off = t - 1
        while ai < len(arr) and arr[ai][0] <= off:
            _, q, e, i = arr[ai]
            ai += 1
            if q > 0:
                idx = bisect.bisect_right(exp_keys, int(e))
                exp_keys.insert(idx, int(e))
                bl.insert(idx, [float(q), int(e), str(i)])
                total_stock += float(q)

        if bl and bl[0][1] < off:
            cut = bisect.bisect_left(exp_keys, off)
            for b in bl[:cut]:
                wasted[b[2]] = wasted.get(b[2], 0.0) + b[0]
                wasted_total += b[0]
                total_stock -= b[0]
            del bl[:cut]
            del exp_keys[:cut]

        need = cumd[t] - cumd[t - 1]
        depleted = 0
        for b in bl:
            if need <= 1e-9:
                break
            take = b[0] if b[0] < need else need
            b[0] -= take
            need -= take
            total_stock -= take
            if b[0] <= 1e-9:
                depleted += 1
        if depleted:
            del bl[:depleted]
            del exp_keys[:depleted]

        if need > 1e-6:
            unmet += need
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
    """P(first unmet demand happens before day T)."""
    T = max(1, min(int(T), len(cum) - 1))

    def hit(z: float) -> bool:
        r = simulate(batches, arrivals, path_demand(cum, csd, z, T), T)
        return r["stockout"] is not None

    lo, hi = -3.5, 4.0
    if hit(lo):
        return 0.999
    if not hit(hi):
        return 0.001
    for _ in range(9):
        mid = (lo + hi) / 2.0
        if hit(mid):
            hi = mid
        else:
            lo = mid
    return 1.0 - phi_cdf(hi)


def status_of(risk: float) -> str:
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
    """Full risk picture of one medicine at one facility."""
    H = HORIZON
    cum, csd = fc["cum"], fc["csd"]
    L = max(1, min(int(L), H - REVIEW_DAYS))
    LR = min(H, L + REVIEW_DAYS)

    def run(zz: float) -> Dict[str, Any]:
        return simulate(batches, arrivals, path_demand(cum, csd, zz, H), H)

    p50 = run(0.0)
    early = run(1.28)
    late = run(-1.28)
    p7 = prob_within(batches, arrivals, cum, csd, 7)
    pL = p7 if L == 7 else prob_within(batches, arrivals, cum, csd, L)
    pW = prob_within(batches, arrivals, cum, csd, min(H, L + 7))
    risk = 100.0 * max(p7, 0.9 * pL, 0.45 * pW)
    on_hand = sum(q for q, _, _ in batches)
    incoming = sum(q for _, q, _, _ in arrivals)
    inc_lr = sum(q for a, q, _, _ in arrivals if a <= LR)
    rop = cum[L] + z * csd[L]
    S = cum[LR] + z * csd[LR]
    wasted = p50["wasted_total"]
    beyond = min(max(0.0, on_hand - wasted), max(0.0, on_hand + inc_lr - wasted - S))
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
        "S": S,
        "L": L,
        "LR": LR,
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
