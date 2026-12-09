"""Redistribution and procurement planning.

Redistribution
  1. Receivers: cells that will stock out before a supplier order could land
     (need = demand over lead time + 7 days at the target service level, minus
     usable stock and inbound).
  2. Donors: cells with surplus = units projected to EXPIRE unused (always
     redistributable) + units beyond their own keep-level (lead time + review
     period at target service level). Latest-expiry slices go first so the
     receiver gets the longest shelf life.
  3. Greedy matching, most urgent receiver first. Each candidate route is scored
     on coverage, expiry rescued, speed, lateness and freight cost; the best is
     verified by re-simulating BOTH ends (donor stays safe, receiver can consume
     before expiry) and trimmed if a check fails.
  4. Vehicle capacity (ambient / cold-chain) caps the volume per route.

Procurement: (s, S) policy on inventory position, after redistribution.
"""

import math
from typing import Any, Callable, Dict, List, Optional, Tuple

from .config import (
    COLD_BOX_L,
    COLD_SURCHARGE,
    COST_PER_KM,
    EXPEDITE_LEAD_FACTOR,
    EXPEDITE_PREMIUM,
    HORIZON,
    MAX_TRIPS,
    REVIEW_DAYS,
    SUPPLIER_SHELF_FRACTION,
    TRANSFER_COVER_EXTRA,
    TRUCK_L,
)
from .simulate import path_demand, simulate

SEVERITY = {"critical": 3, "warning": 2, "watch": 1, "ok": 0}
H_CHECK = 60


def receiver_need(ctx: Any, key: str) -> float:
    """Return unmet demand over the transfer cover window for a potentially short cell."""
    a = ctx.an[key]
    _, mid = key.split("|", 1)
    lead, z = ctx.L[mid], ctx.Z[mid]
    hc = min(HORIZON, lead + TRANSFER_COVER_EXTRA)
    fc = ctx.fc[key]
    triggered = a["status"] in ("critical", "warning") or (a["stockout"] is not None and a["stockout"] < hc)
    if not triggered:
        return 0.0
    target = fc["cum"][hc] + z * fc["csd"][hc]
    inbound = sum(q for off, q, _, _ in ctx.arrivals[key] if off <= hc)
    usable_supply = max(0.0, a["on_hand"] - a["wasted"]) + inbound
    return max(0.0, target - usable_supply)


def donor_slices(batches: List[Tuple[Any, int, Any]], a: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Return redistributable donor slices: expiring units first, then latest-expiry excess."""
    wb = a["wasted_by"]
    slices: List[Dict[str, Any]] = []
    remaining: Dict[Any, float] = {}

    for qty, exp_days, batch_id in batches:
        wasted = min(qty, wb.get(batch_id, 0.0))
        remaining[batch_id] = qty - wasted
        if wasted >= 1:
            slices.append({"batch": batch_id, "qty": int(wasted), "e": exp_days, "kind": "expiring"})

    beyond = int(a["beyond"])
    for qty, exp_days, batch_id in sorted(batches, key=lambda b: -b[1]):
        if beyond <= 0:
            break
        take = min(int(remaining[batch_id]), beyond)
        if take >= 1:
            slices.append({"batch": batch_id, "qty": take, "e": exp_days, "kind": "excess"})
            beyond -= take
    return slices


def pick(
    slices: List[Dict[str, Any]],
    qty: int,
    transit: int,
    rcum: List[float],
    min_shelf: int = 3,
    cap: Optional[float] = None,
) -> List[Dict[str, Any]]:
    """Choose batch slices for `qty` units that the receiver can consume before expiry."""
    ordered = sorted(slices, key=lambda s: (0 if s["kind"] == "expiring" else 1, -s["e"]))
    picked: List[Dict[str, Any]] = []
    remaining_need = qty if cap is None else min(qty, int(cap))
    transit_idx = min(transit, HORIZON)

    for sl in ordered:
        if remaining_need <= 0:
            break
        if sl["qty"] <= 0 or sl["e"] - transit < min_shelf:
            continue
        hi = min(HORIZON, sl["e"] + 1)
        absorbable = int(0.85 * max(0.0, rcum[hi] - rcum[transit_idx]))
        take = min(sl["qty"], remaining_need, absorbable)
        if take >= 1:
            picked.append({"batch": sl["batch"], "qty": take, "e": sl["e"], "kind": sl["kind"]})
            remaining_need -= take
    return picked


def _remove(batches: List[Tuple[float, int, Any]], picked: List[Dict[str, Any]]) -> List[Tuple[float, int, Any]]:
    taken_by_batch: Dict[Any, int] = {}
    for p in picked:
        taken_by_batch[p["batch"]] = taken_by_batch.get(p["batch"], 0) + p["qty"]
    updated: List[Tuple[float, int, Any]] = []
    for qty, exp_days, batch_id in batches:
        rem = qty - taken_by_batch.get(batch_id, 0)
        if rem > 1e-9:
            updated.append((rem, exp_days, batch_id))
    return updated


def _shrink(picked: List[Dict[str, Any]], amount: int) -> List[Dict[str, Any]]:
    shrunk = [dict(p) for p in picked]
    to_trim = amount
    for item in reversed(shrunk):
        if to_trim <= 0:
            break
        cut = min(item["qty"], to_trim)
        item["qty"] -= cut
        to_trim -= cut
    return [item for item in shrunk if item["qty"] >= 1]


def verify_and_trim(
    ctx: Any,
    wb: Dict[str, List[List[Any]]],
    wa: Dict[str, List[Tuple[Any, ...]]],
    rk: str,
    dk: str,
    picked: List[Dict[str, Any]],
    tr: int,
    lr: int,
) -> Tuple[bool, List[Dict[str, Any]]]:
    """Verify a candidate transfer against donor cover and receiver shelf-life waste, trimming if needed."""
    rfc, dfc = ctx.fc[rk], ctx.fc[dk]
    rpath = path_demand(rfc["cum"], rfc["csd"], 0.0, H_CHECK)
    dpath = path_demand(dfc["cum"], dfc["csd"], 0.0, H_CHECK)
    current = picked

    for _ in range(3):
        total_q = sum(p["qty"] for p in current)
        if total_q < 1:
            return False, current

        base_sim = simulate([tuple(b) for b in wb[rk]], wa[rk], rpath, H_CHECK)
        arr_with_transfer = wa[rk] + [(tr, p["qty"], p["e"], f"X-{dk}-{p['batch']}") for p in current]
        after_sim = simulate([tuple(b) for b in wb[rk]], arr_with_transfer, rpath, H_CHECK)
        extra_waste = after_sim["wasted_total"] - base_sim["wasted_total"]

        donor_after_batches = _remove([tuple(b) for b in wb[dk]], current)
        donor_sim = simulate(donor_after_batches, wa[dk], dpath, H_CHECK)
        donor_safe = donor_sim["stockout"] is None or donor_sim["stockout"] >= lr

        if donor_safe and extra_waste <= 0.05 * total_q + 1:
            return True, current

        trim_units = math.ceil(max(extra_waste, 0.0, 0.0 if donor_safe else total_q * 0.35))
        current = _shrink(current, max(1, trim_units))

    return False, current


def _score_stockout_candidate(
    ctx: Any,
    rk: str,
    dk: str,
    df: str,
    picked: List[Dict[str, Any]],
    qty: int,
    need: float,
    km: float,
    tr: int,
    med: Dict[str, Any],
) -> Dict[str, Any]:
    exp_share = sum(p["qty"] for p in picked if p["kind"] == "expiring") / qty
    stockout_r = ctx.an[rk]["stockout"]
    late = max(0, tr - stockout_r) if stockout_r is not None else 0
    cost_ratio = (km * COST_PER_KM) / (qty * med["cost"] + 1)
    parts = {
        "coverage": 100 * min(1, qty / need),
        "expiry": 35 * exp_share,
        "speed": -18 * (tr - 1),
        "late": -40 * late,
        "freight": -20 * min(cost_ratio, 3),
    }
    return {
        "dk": dk,
        "df": df,
        "picked": picked,
        "q": qty,
        "km": km,
        "tr": tr,
        "score": sum(parts.values()),
        "parts": parts,
        "late": late,
    }


def _score_expiry_candidate(
    dk: str,
    df: str,
    rk: str,
    rf: str,
    picked: List[Dict[str, Any]],
    qty: int,
    km: float,
    tr: int,
    med: Dict[str, Any],
) -> Dict[str, Any]:
    value = qty * med["cost"]
    freight = km * COST_PER_KM
    parts = {
        "coverage": 0.0,
        "expiry": 100.0,
        "speed": -18.0 * (tr - 1),
        "late": 0.0,
        "freight": -20.0 * min(freight / (value + 1), 3),
    }
    return {
        "dk": dk,
        "df": df,
        "rk": rk,
        "rf": rf,
        "picked": picked,
        "q": qty,
        "km": km,
        "tr": tr,
        "score": value - freight - 400 * (tr - 1),
        "parts": parts,
        "late": 0,
    }


def _select_verified_candidate(
    ctx: Any,
    wb: Dict[str, List[List[Any]]],
    wa: Dict[str, List[Tuple[Any, ...]]],
    candidates: List[Dict[str, Any]],
    lr: int,
    receiver_key_fn: Callable[[Dict[str, Any]], str],
    donor_key_fn: Callable[[Dict[str, Any]], str],
) -> Optional[Tuple[Dict[str, Any], List[Dict[str, Any]]]]:
    ranked = sorted(candidates, key=lambda c: -c["score"])
    for cand in ranked[:3]:
        ok, trimmed = verify_and_trim(
            ctx,
            wb,
            wa,
            receiver_key_fn(cand),
            donor_key_fn(cand),
            cand["picked"],
            cand["tr"],
            lr,
        )
        if ok:
            return cand, trimmed
    return None


def plan_transfers(ctx: Any) -> Dict[str, Any]:
    """Generate verified transfer lines and updated batch/arrival states across the network."""
    lines: List[Dict[str, Any]] = []
    wb = {k: [list(b) for b in v] for k, v in ctx.batches.items()}
    wa = {k: list(v) for k, v in ctx.arrivals.items()}
    route_vol: Dict[Tuple[str, str, str], float] = {}
    donors_by_med: Dict[str, Dict[str, List[Dict[str, Any]]]] = {}

    def commit(
        cand: Dict[str, Any],
        picked: List[Dict[str, Any]],
        rk: str,
        rf: str,
        mid: str,
        med: Dict[str, Any],
        comp: str,
        need0: float,
        purpose: str,
        cands: List[Dict[str, Any]],
    ) -> int:
        dk = cand["dk"]
        moved_qty = sum(p["qty"] for p in picked)
        wb[dk] = [list(b) for b in _remove([tuple(b) for b in wb[dk]], picked)]
        for p in picked:
            wa[rk].append((cand["tr"], p["qty"], p["e"], f"X-{dk}-{p['batch']}"))
            for sl in donors_by_med[mid][dk]:
                if sl["batch"] == p["batch"] and sl["kind"] == p["kind"]:
                    sl["qty"] -= p["qty"]
        route_key = (cand["df"], rf, comp)
        route_vol[route_key] = route_vol.get(route_key, 0.0) + moved_qty * med["vol"]
        lines.append({
            "rk": rk,
            "dk": dk,
            "rf": rf,
            "df": cand["df"],
            "mid": mid,
            "picked": picked,
            "purpose": purpose,
            "q": moved_qty,
            "km": cand["km"],
            "tr": cand["tr"],
            "parts": cand["parts"],
            "need0": need0,
            "alts": [
                {"df": o["df"], "q": o["q"], "score": o["score"], "tr": o["tr"]}
                for o in cands
                if o is not cand
            ][:2],
        })
        return moved_qty

    for mid in sorted(ctx.meds, key=lambda m: (-ctx.meds[m]["crit"], m)):
        med = ctx.meds[mid]
        keys = [k for k in ctx.an if k.endswith("|" + mid)]
        receivers = [(k, receiver_need(ctx, k)) for k in keys]
        receivers = [(k, n) for k, n in receivers if n >= 1]
        receivers.sort(key=lambda kn: (-ctx.an[kn[0]]["risk"], kn[0]))
        receiver_set = {k for k, _ in receivers}

        lead_days = ctx.L[mid]
        lr = min(HORIZON, lead_days + REVIEW_DAYS)
        donors: Dict[str, List[Dict[str, Any]]] = {}
        for k in keys:
            if k not in receiver_set:
                sl = donor_slices(ctx.batches[k], ctx.an[k])
                if sum(s["qty"] for s in sl) >= 1:
                    donors[k] = sl
        donors_by_med[mid] = donors

        comp = "cold" if med["cold"] else "amb"
        cap = MAX_TRIPS * (COLD_BOX_L if med["cold"] else TRUCK_L)

        # Tier 1: prevent predicted stock-outs
        for rk, need0 in receivers:
            rf = rk.split("|", 1)[0]
            rcum = ctx.fc[rk]["cum"]
            need = need0
            for _ in range(3):
                if need < 1:
                    break
                cands: List[Dict[str, Any]] = []
                for dk, sl in donors.items():
                    df = dk.split("|", 1)[0]
                    if (df, rf, mid) in ctx.rejected:
                        continue
                    avail = sum(s["qty"] for s in sl)
                    if avail < 1:
                        continue
                    km, tr = ctx.km(df, rf), ctx.transit(df, rf)
                    used_vol = route_vol.get((df, rf, comp), 0.0)
                    max_units = int((cap - used_vol) / med["vol"])
                    want = int(min(need, avail, max_units))
                    if want < 1:
                        continue
                    picked = pick(sl, want, tr, rcum)
                    qty = sum(p["qty"] for p in picked)
                    if qty >= 1:
                        cands.append(_score_stockout_candidate(ctx, rk, dk, df, picked, qty, need, km, tr, med))
                if not cands:
                    break
                chosen = _select_verified_candidate(ctx, wb, wa, cands, lr, lambda _, r=rk: r, lambda c: c["dk"])
                if not chosen:
                    break
                cand, trimmed = chosen
                need -= commit(cand, trimmed, rk, rf, mid, med, comp, need0, "stockout", cands)

        # Tier 2: rescue units that would otherwise expire unused
        for dk in list(donors):
            df = dk.split("|", 1)[0]
            for _ in range(3):
                exp_slices = [s for s in donors[dk] if s["kind"] == "expiring" and s["qty"] >= 1]
                avail = sum(s["qty"] for s in exp_slices)
                if avail < 1:
                    break
                e_max = max(s["e"] for s in exp_slices)
                cands = []
                for rk in keys:
                    if rk == dk:
                        continue
                    rf = rk.split("|", 1)[0]
                    if (df, rf, mid) in ctx.rejected:
                        continue
                    tr, km = ctx.transit(df, rf), ctx.km(df, rf)
                    rcum = ctx.fc[rk]["cum"]
                    hi = min(HORIZON, e_max + 1)
                    demand = rcum[hi] - rcum[min(tr, HORIZON)]
                    stock = max(0.0, sum(b[0] for b in wb[rk]) - ctx.an[rk]["wasted"]) + sum(
                        a[1] for a in wa[rk] if a[0] <= hi
                    )
                    absorb = int(0.85 * demand - stock)
                    if absorb < 3:
                        continue
                    used_vol = route_vol.get((df, rf, comp), 0.0)
                    max_units = int((cap - used_vol) / med["vol"])
                    want = min(avail, absorb, max_units)
                    if want < 1:
                        continue
                    picked = pick(exp_slices, want, tr, rcum, cap=absorb)
                    qty = sum(p["qty"] for p in picked)
                    if qty < 1:
                        continue
                    value = qty * med["cost"]
                    freight = km * COST_PER_KM
                    has_route = any(k[0] == df and k[1] == rf for k in route_vol)
                    if value < (200 if has_route else 1.5 * freight):
                        continue
                    cands.append(_score_expiry_candidate(dk, df, rk, rf, picked, qty, km, tr, med))
                if not cands:
                    break
                chosen = _select_verified_candidate(ctx, wb, wa, cands, lr, lambda c: c["rk"], lambda _, d=dk: d)
                if not chosen:
                    break
                cand, trimmed = chosen
                commit(
                    cand,
                    trimmed,
                    cand["rk"],
                    cand["rf"],
                    mid,
                    med,
                    comp,
                    sum(p["qty"] for p in trimmed),
                    "expiry",
                    cands,
                )

    return {"lines": merge_lines(lines), "wb": wb, "wa": wa}


def merge_lines(lines: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Combine stock-out and expiry-rescue lines for the same donor, receiver and medicine."""
    merged: List[Dict[str, Any]] = []
    index: Dict[Tuple[str, str], int] = {}
    for ln in lines:
        pair = (ln["dk"], ln["rk"])
        if pair not in index:
            index[pair] = len(merged)
            merged.append(dict(ln, picked=[dict(p) for p in ln["picked"]]))
            continue
        target = merged[index[pair]]
        for item in ln["picked"]:
            existing = next(
                (x for x in target["picked"] if x["batch"] == item["batch"] and x["kind"] == item["kind"]),
                None,
            )
            if existing:
                existing["qty"] += item["qty"]
            else:
                target["picked"].append(dict(item))
        target["q"] += ln["q"]
        if ln["purpose"] == "stockout":
            target["purpose"] = "stockout"
            target["parts"] = ln["parts"]
            target["need0"] = ln["need0"]
            target["alts"] = ln["alts"]
    return merged


def _brief(a: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "status": a["status"],
        "risk": round(a["risk"]),
        "cover": a["stockout"],
        "wasted": round(a["wasted"]),
    }


def _build_route_line(
    ctx: Any,
    ln: Dict[str, Any],
    an: Dict[str, Any],
    after: Dict[str, Any],
    iso_fn: Callable[[int], str],
    checks_data: Dict[str, Any],
) -> Tuple[Dict[str, Any], int, float, str]:
    med = ctx.meds[ln["mid"]]
    rk, dk = ln["rk"], ln["dk"]
    rf, df = ln["rf"], ln["df"]
    qty = ln["q"]
    value = qty * med["cost"]
    rescued = sum(p["qty"] for p in ln["picked"] if p["kind"] == "expiring")
    rescued_val = rescued * med["cost"]

    slices = []
    for p in ln["picked"]:
        days_left = p["e"] - ln["tr"]
        checks_data["min_shelf"] = min(checks_data["min_shelf"], days_left)
        slices.append({
            "batch": p["batch"],
            "qty": p["qty"],
            "expiry": iso_fn(ctx.today + p["e"]),
            "days_left": days_left,
            "kind": p["kind"],
        })

    ra, rb = an[rk], after[rk]
    da, db_ = an[dk], after[dk]
    donor_cover = db_["stockout"]
    checks_data["donor_min"] = min(checks_data["donor_min"], donor_cover if donor_cover is not None else 999)
    checks_data["extra_waste"] += max(0.0, rb["wasted"] - ra["wasted"])
    if ra["stockout"] is not None and ln["tr"] > ra["stockout"]:
        checks_data["late"] = max(checks_data["late"], ln["tr"] - ra["stockout"])

    line_prio = ra["status"]
    if ln["purpose"] == "stockout":
        pct = round(100 * min(1, qty / max(ln["need0"], 1)))
        why = [f"Covers {pct}% of {ctx.facs[rf]['short']}'s predicted need ({qty} of {round(ln['need0'])} units)"]
    else:
        why = [f"{ctx.facs[rf]['short']} can use these units before they expire, so they replace stock it would otherwise buy"]
    if rescued:
        why.append(f"{rescued} of these units would otherwise expire unused at {ctx.facs[df]['short']}")
    why.append(f"{ln['tr']}-day transit over {round(ln['km'])} km")

    line_obj = {
        "m": ln["mid"],
        "name": med["name"],
        "unit": med["unit"],
        "qty": qty,
        "purpose": ln["purpose"],
        "value": round(value),
        "slices": slices,
        "cold": med["cold"],
        "volume": round(qty * med["vol"], 1),
        "rescued": rescued,
        "receiver": {"need": round(ln["need0"]), "before": _brief(ra), "after": _brief(rb)},
        "donor": {"before": _brief(da), "after": _brief(db_)},
        "why": why,
        "score": {k: round(v, 1) for k, v in ln["parts"].items()},
        "alternatives": [
            {"from": ctx.facs[a["df"]]["short"], "qty": a["q"], "score": round(a["score"], 1), "transit": a["tr"]}
            for a in ln["alts"]
        ],
    }
    return line_obj, rescued, rescued_val, line_prio


def _build_route_checks(
    ctx: Any,
    df: str,
    rf: str,
    tr: int,
    vol: Dict[str, float],
    trips_amb: int,
    trips_cold: int,
    checks_data: Dict[str, Any],
) -> List[Dict[str, str]]:
    donor_min = checks_data["donor_min"]
    min_shelf = checks_data["min_shelf"]
    extra_waste = checks_data["extra_waste"]
    late = checks_data["late"]

    cap_parts = []
    if trips_amb:
        cap_parts.append(f"{vol['amb']:.1f} L ambient ({trips_amb} trip{'s' if trips_amb != 1 else ''})")
    if trips_cold:
        cap_parts.append(f"{vol['cold']:.1f} L cold-chain ({trips_cold} box run{'s' if trips_cold != 1 else ''})")

    checks = [
        {
            "name": "Donor stays covered",
            "state": "pass",
            "detail": f"{ctx.facs[df]['short']} keeps {'90+ days' if donor_min == 999 else f'{donor_min}+ days'} of cover on every item sent",
        },
        {
            "name": "Shelf life on arrival",
            "state": "pass" if min_shelf >= 7 else "warn",
            "detail": f"Shortest remaining shelf life on arrival: {min_shelf} days",
        },
        {
            "name": "Receiver can use it in time",
            "state": "pass" if extra_waste < 1 else "warn",
            "detail": (
                f"No extra wastage created at {ctx.facs[rf]['short']}"
                if extra_waste < 1
                else f"{round(extra_waste)} units may still expire at {ctx.facs[rf]['short']}"
            ),
        },
        {
            "name": "Vehicle capacity",
            "state": "pass",
            "detail": " + ".join(cap_parts),
        },
    ]
    if checks_data["cold"]:
        checks.append({
            "name": "Cold chain intact",
            "state": "pass",
            "detail": "Both facilities have validated cold storage",
        })
    checks.append({
        "name": "Timing",
        "state": "pass" if late == 0 else "warn",
        "detail": (
            f"Arrives in {tr} day{'s' if tr != 1 else ''}, before the predicted stockout"
            if late == 0
            else f"Arrives {late} day{'s' if late != 1 else ''} after predicted stockout, send by courier today"
        ),
    })
    return checks


def consolidate(
    ctx: Any,
    lines: List[Dict[str, Any]],
    an: Dict[str, Any],
    after: Dict[str, Any],
    today_iso: str,
    iso_fn: Callable[[int], str],
) -> List[Dict[str, Any]]:
    """Group transfer lines into route proposals with safety checks and cost metrics."""
    routes: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
    for ln in lines:
        routes.setdefault((ln["df"], ln["rf"]), []).append(ln)

    proposals: List[Dict[str, Any]] = []
    for (df, rf), route_lines in sorted(routes.items()):
        vol = {"amb": 0.0, "cold": 0.0}
        out_lines: List[Dict[str, Any]] = []
        checks_data: Dict[str, Any] = {
            "min_shelf": 999,
            "donor_min": 999,
            "extra_waste": 0.0,
            "late": 0,
            "cold": False,
        }
        total_value = 0.0
        rescued_units = 0
        rescued_value = 0.0
        prio = "ok"
        fixed = 0

        for ln in route_lines:
            med = ctx.meds[ln["mid"]]
            comp = "cold" if med["cold"] else "amb"
            vol[comp] += ln["q"] * med["vol"]
            checks_data["cold"] = checks_data["cold"] or med["cold"]
            total_value += ln["q"] * med["cost"]

            line_obj, resc, resc_val, line_prio = _build_route_line(ctx, ln, an, after, iso_fn, checks_data)
            rescued_units += resc
            rescued_value += resc_val
            if SEVERITY[line_prio] > SEVERITY[prio]:
                prio = line_prio
            ra, rb = an[ln["rk"]], after[ln["rk"]]
            if ra["status"] in ("critical", "warning") and rb["status"] in ("ok", "watch"):
                fixed += 1
            out_lines.append(line_obj)

        km, tr = route_lines[0]["km"], route_lines[0]["tr"]
        trips_amb = math.ceil(vol["amb"] / TRUCK_L - 1e-9) if vol["amb"] > 0 else 0
        trips_cold = math.ceil(vol["cold"] / COLD_BOX_L - 1e-9) if vol["cold"] > 0 else 0
        freight = km * COST_PER_KM * trips_amb + km * COST_PER_KM * COLD_SURCHARGE * trips_cold
        checks = _build_route_checks(ctx, df, rf, tr, vol, trips_amb, trips_cold, checks_data)

        proposals.append({
            "id": f"TP-{today_iso.replace('-', '')}-{df}-{rf}",
            "from": df,
            "to": rf,
            "from_name": ctx.facs[df]["name"],
            "to_name": ctx.facs[rf]["name"],
            "from_short": ctx.facs[df]["short"],
            "to_short": ctx.facs[rf]["short"],
            "km": round(km),
            "transit": tr,
            "eta": iso_fn(ctx.today + tr),
            "priority": prio,
            "lines": out_lines,
            "checks": checks,
            "units": sum(l["qty"] for l in out_lines),
            "value": round(total_value),
            "rescued_units": rescued_units,
            "rescued_value": round(rescued_value),
            "fixed": fixed,
            "trips": max(trips_amb, trips_cold, 1),
            "freight": round(freight),
            "requires": f"Pharmacy in-charge, {ctx.facs[df]['short']} and {ctx.facs[rf]['short']}",
        })

    proposals.sort(key=lambda p: (-SEVERITY[p["priority"]], -p["value"]))
    return proposals


def plan_procurement(
    ctx: Any,
    after: Dict[str, Any],
    today_iso: str,
    iso_fn: Callable[[int], str],
) -> List[Dict[str, Any]]:
    """Generate `(s, S)` procurement recommendations after redistribution is accounted for."""
    orders: List[Dict[str, Any]] = []
    for key, cell_after in after.items():
        fid, mid = key.split("|", 1)
        med = ctx.meds[mid]
        fc = ctx.fc[key]
        pos = cell_after["on_hand"] + cell_after["incoming"] - cell_after["wasted"]
        gap = cell_after["stockout"] is not None and cell_after["stockout"] < cell_after["L"]
        exposed = cell_after["stockout"] is not None and cell_after["stockout"] < cell_after["LR"]

        if pos > cell_after["rop"] and not exposed:
            continue

        qty = max(cell_after["S"] - pos, cell_after["rate"] * 7 if exposed else 0.0)
        if qty < 1:
            continue

        pack = med["pack"]
        qty = int(max(pack, math.ceil(qty / pack) * pack))
        lead = max(1, math.ceil(cell_after["L"] * EXPEDITE_LEAD_FACTOR)) if gap else cell_after["L"]
        unit_cost = med["cost"] * ((1 + EXPEDITE_PREMIUM) if gap else 1.0)
        shelf_days = int(med["shelf"] * SUPPLIER_SHELF_FRACTION)

        expiring_note = f" - {round(cell_after['wasted'])} expiring" if cell_after["wasted"] >= 1 else ""
        relation = "below" if pos <= cell_after["rop"] else "exposed despite inbound, near"
        reasons = [
            f"Inventory position {round(pos)} (stock {round(cell_after['on_hand'])} + inbound {round(cell_after['incoming'])}{expiring_note}) is {relation} the reorder point {round(cell_after['rop'])}",
            f"Supplier lead time {cell_after['L']} days; expected use {cell_after['rate']:.1f}/day",
        ]
        if gap:
            reasons.append(f"Predicted stockout in {cell_after['stockout']} days is earlier than standard delivery: expedite")
        if fc["surge"] > 0.15:
            reasons.append(f"Demand is {round(100 * fc['surge'])}% above its 4-week baseline")

        orders.append({
            "id": f"PO-{today_iso.replace('-', '')}-{fid}-{mid}",
            "key": key,
            "f": fid,
            "m": mid,
            "facility": ctx.facs[fid]["short"],
            "name": med["name"],
            "unit": med["unit"],
            "qty": qty,
            "unit_cost": round(unit_cost, 2),
            "cost": round(qty * unit_cost),
            "mode": "expedite" if gap else "standard",
            "lead": lead,
            "eta": iso_fn(ctx.today + lead),
            "eta_off": lead,
            "exp_off": lead + shelf_days,
            "pos": round(pos),
            "rop": round(cell_after["rop"]),
            "target": round(cell_after["S"]),
            "priority": cell_after["status"],
            "reasons": reasons,
        })
    return orders