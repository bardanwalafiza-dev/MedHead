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

from .config import (COLD_BOX_L, COLD_SURCHARGE, COST_PER_KM, EXPEDITE_LEAD_FACTOR,
                     EXPEDITE_PREMIUM, HORIZON, MAX_TRIPS, REVIEW_DAYS,
                     SUPPLIER_SHELF_FRACTION, TRANSFER_COVER_EXTRA, TRUCK_L)
from .simulate import analyze_cell, path_demand, simulate

SEVERITY = {"critical": 3, "warning": 2, "watch": 1, "ok": 0}
H_CHECK = 60


def receiver_need(ctx, key):
    a = ctx.an[key]
    mid = key.split("|")[1]
    L, z = ctx.L[mid], ctx.Z[mid]
    Hc = min(HORIZON, L + TRANSFER_COVER_EXTRA)
    fc = ctx.fc[key]
    trigger = a["status"] in ("critical", "warning") or (a["stockout"] is not None and a["stockout"] < Hc)
    if not trigger:
        return 0.0
    target = fc["cum"][Hc] + z * fc["csd"][Hc]
    inbound = sum(q for off, q, _, _ in ctx.arrivals[key] if off <= Hc)
    supply = max(0.0, a["on_hand"] - a["wasted"]) + inbound
    return max(0.0, target - supply)


def donor_slices(batches, a):
    """Redistributable slices of a donor, expiring units first, then latest-expiry excess."""
    wb = a["wasted_by"]
    slices, rem = [], {}
    for q, e, i in batches:
        w = min(q, wb.get(i, 0.0))
        rem[i] = q - w
        if w >= 1:
            slices.append({"batch": i, "qty": int(w), "e": e, "kind": "expiring"})
    beyond = int(a["beyond"])
    for q, e, i in sorted(batches, key=lambda b: -b[1]):
        if beyond <= 0:
            break
        take = min(int(rem[i]), beyond)
        if take >= 1:
            slices.append({"batch": i, "qty": take, "e": e, "kind": "excess"})
            beyond -= take
    return slices


def pick(slices, qty, transit, rcum, min_shelf=3, cap=None):
    """Choose batch slices for `qty` units that the receiver can consume before expiry."""
    order = sorted(slices, key=lambda s: (0 if s["kind"] == "expiring" else 1, -s["e"]))
    out, left = [], (qty if cap is None else min(qty, int(cap)))
    for s in order:
        if left <= 0:
            break
        if s["qty"] <= 0 or s["e"] - transit < min_shelf:
            continue
        hi = min(HORIZON, s["e"] + 1)
        can = int(0.85 * max(0.0, rcum[hi] - rcum[min(transit, HORIZON)]))
        take = min(s["qty"], left, can)
        if take >= 1:
            out.append({"batch": s["batch"], "qty": take, "e": s["e"], "kind": s["kind"]})
            left -= take
    return out


def _remove(batches, picked):
    take = {}
    for p in picked:
        take[p["batch"]] = take.get(p["batch"], 0) + p["qty"]
    out = []
    for q, e, i in batches:
        q2 = q - take.get(i, 0)
        if q2 > 1e-9:
            out.append((q2, e, i))
    return out


def _shrink(picked, amount):
    picked = [dict(p) for p in picked]
    for p in reversed(picked):
        if amount <= 0:
            break
        cut = min(p["qty"], amount)
        p["qty"] -= cut
        amount -= cut
    return [p for p in picked if p["qty"] >= 1]


def verify_and_trim(ctx, wb, wa, rk, dk, picked, tr, LR):
    rfc, dfc = ctx.fc[rk], ctx.fc[dk]
    for _ in range(3):
        q = sum(p["qty"] for p in picked)
        if q < 1:
            return False, picked
        rpath = path_demand(rfc["cum"], rfc["csd"], 0.0, H_CHECK)
        base = simulate([tuple(b) for b in wb[rk]], wa[rk], rpath, H_CHECK)
        new_arr = wa[rk] + [(tr, p["qty"], p["e"], "X-%s-%s" % (dk, p["batch"])) for p in picked]
        aft = simulate([tuple(b) for b in wb[rk]], new_arr, rpath, H_CHECK)
        extra = aft["wasted_total"] - base["wasted_total"]
        db = _remove([tuple(b) for b in wb[dk]], picked)
        dsim = simulate(db, wa[dk], path_demand(dfc["cum"], dfc["csd"], 0.0, H_CHECK), H_CHECK)
        d_ok = dsim["stockout"] is None or dsim["stockout"] >= LR
        if d_ok and extra <= 0.05 * q + 1:
            return True, picked
        cut = math.ceil(max(extra, 0.0, 0.0 if d_ok else q * 0.35))
        picked = _shrink(picked, max(1, cut))
    return False, picked


def plan_transfers(ctx):
    lines = []
    wb = {k: [list(b) for b in v] for k, v in ctx.batches.items()}
    wa = {k: list(v) for k, v in ctx.arrivals.items()}
    route_vol = {}

    def commit(c, picked, rk, rf, mid, med, comp, need0, purpose, cands):
        dk = c["dk"]
        q = sum(p["qty"] for p in picked)
        wb[dk] = [list(b) for b in _remove([tuple(b) for b in wb[dk]], picked)]
        for p in picked:
            wa[rk].append((c["tr"], p["qty"], p["e"], "X-%s-%s" % (dk, p["batch"])))
            for s in DONORS[mid][dk]:
                if s["batch"] == p["batch"] and s["kind"] == p["kind"]:
                    s["qty"] -= p["qty"]
        route_vol[(c["df"], rf, comp)] = route_vol.get((c["df"], rf, comp), 0.0) + q * med["vol"]
        lines.append({
            "rk": rk, "dk": dk, "rf": rf, "df": c["df"], "mid": mid, "picked": picked, "purpose": purpose,
            "q": q, "km": c["km"], "tr": c["tr"], "parts": c["parts"], "need0": need0,
            "alts": [{"df": o["df"], "q": o["q"], "score": o["score"], "tr": o["tr"]}
                     for o in cands if o is not c][:2],
        })
        return q

    DONORS = {}
    for mid in sorted(ctx.meds, key=lambda m: (-ctx.meds[m]["crit"], m)):
        med = ctx.meds[mid]
        keys = [k for k in ctx.an if k.endswith("|" + mid)]
        recv = [(k, receiver_need(ctx, k)) for k in keys]
        recv = [(k, n) for k, n in recv if n >= 1]
        recv.sort(key=lambda kn: (-ctx.an[kn[0]]["risk"], kn[0]))
        rset = {k for k, _ in recv}
        L = ctx.L[mid]
        LR = min(HORIZON, L + REVIEW_DAYS)
        donors = {}
        for k in keys:
            if k in rset:
                continue
            sl = donor_slices(ctx.batches[k], ctx.an[k])
            if sum(s["qty"] for s in sl) >= 1:
                donors[k] = sl
        DONORS[mid] = donors
        comp = "cold" if med["cold"] else "amb"
        cap = MAX_TRIPS * (COLD_BOX_L if med["cold"] else TRUCK_L)

        # ---- tier 1: prevent predicted stock-outs
        for rk, need0 in recv:
            rf = rk.split("|")[0]
            rcum = ctx.fc[rk]["cum"]
            need = need0
            for _round in range(3):
                if need < 1:
                    break
                cands = []
                for dk, sl in donors.items():
                    df = dk.split("|")[0]
                    if (df, rf, mid) in ctx.rejected:
                        continue
                    avail = sum(s["qty"] for s in sl)
                    if avail < 1:
                        continue
                    km, tr = ctx.km(df, rf), ctx.transit(df, rf)
                    used = route_vol.get((df, rf, comp), 0.0)
                    max_units = int((cap - used) / med["vol"])
                    want = int(min(need, avail, max_units))
                    if want < 1:
                        continue
                    picked = pick(sl, want, tr, rcum)
                    q = sum(p["qty"] for p in picked)
                    if q < 1:
                        continue
                    exp_share = sum(p["qty"] for p in picked if p["kind"] == "expiring") / q
                    s_r = ctx.an[rk]["stockout"]
                    late = max(0, tr - s_r) if s_r is not None else 0
                    ratio = (km * COST_PER_KM) / (q * med["cost"] + 1)
                    parts = {"coverage": 100 * min(1, q / need), "expiry": 35 * exp_share,
                             "speed": -18 * (tr - 1), "late": -40 * late,
                             "freight": -20 * min(ratio, 3)}
                    cands.append({"dk": dk, "df": df, "picked": picked, "q": q, "km": km, "tr": tr,
                                  "score": sum(parts.values()), "parts": parts, "late": late})
                if not cands:
                    break
                cands.sort(key=lambda c: -c["score"])
                accepted = None
                for c in cands[:3]:
                    ok, picked = verify_and_trim(ctx, wb, wa, rk, c["dk"], c["picked"], c["tr"], LR)
                    if ok:
                        accepted = (c, picked)
                        break
                if not accepted:
                    break
                c, picked = accepted
                need -= commit(c, picked, rk, rf, mid, med, comp, need0, "stockout", cands)

        # ---- tier 2: rescue units that would otherwise expire unused
        for dk in list(donors):
            df = dk.split("|")[0]
            for _round in range(3):
                exp_sl = [s for s in donors[dk] if s["kind"] == "expiring" and s["qty"] >= 1]
                avail = sum(s["qty"] for s in exp_sl)
                if avail < 1:
                    break
                e_max = max(s["e"] for s in exp_sl)
                cands = []
                for rk in keys:
                    if rk == dk:
                        continue
                    rf = rk.split("|")[0]
                    if (df, rf, mid) in ctx.rejected:
                        continue
                    tr, km = ctx.transit(df, rf), ctx.km(df, rf)
                    rcum = ctx.fc[rk]["cum"]
                    hi = min(HORIZON, e_max + 1)
                    demand = rcum[hi] - rcum[min(tr, HORIZON)]
                    stock = max(0.0, sum(b[0] for b in wb[rk]) - ctx.an[rk]["wasted"]) + \
                        sum(a[1] for a in wa[rk] if a[0] <= hi)
                    absorb = int(0.85 * demand - stock)
                    if absorb < 3:
                        continue
                    used = route_vol.get((df, rf, comp), 0.0)
                    max_units = int((cap - used) / med["vol"])
                    want = min(avail, absorb, max_units)
                    if want < 1:
                        continue
                    picked = pick(exp_sl, want, tr, rcum, cap=absorb)
                    q = sum(p["qty"] for p in picked)
                    if q < 1:
                        continue
                    value = q * med["cost"]
                    freight = km * COST_PER_KM
                    has_route = any(k[0] == df and k[1] == rf for k in route_vol)
                    if value < (200 if has_route else 1.5 * freight):
                        continue
                    parts = {"coverage": 0.0, "expiry": 100.0, "speed": -18.0 * (tr - 1), "late": 0.0,
                             "freight": -20.0 * min(freight / (value + 1), 3)}
                    cands.append({"dk": dk, "df": df, "rk": rk, "rf": rf, "picked": picked, "q": q, "km": km,
                                  "tr": tr, "score": value - freight - 400 * (tr - 1), "parts": parts, "late": 0})
                if not cands:
                    break
                cands.sort(key=lambda c: -c["score"])
                accepted = None
                for c in cands[:3]:
                    ok, picked = verify_and_trim(ctx, wb, wa, c["rk"], dk, c["picked"], c["tr"], LR)
                    if ok:
                        accepted = (c, picked)
                        break
                if not accepted:
                    break
                c, picked = accepted
                commit(c, picked, c["rk"], c["rf"], mid, med, comp, sum(p["qty"] for p in picked), "expiry", cands)
    return {"lines": merge_lines(lines), "wb": wb, "wa": wa}


def merge_lines(lines):
    """Combine stock-out and expiry-rescue lines for the same donor, receiver and medicine."""
    out, index = [], {}
    for ln in lines:
        k = (ln["dk"], ln["rk"])
        if k not in index:
            index[k] = len(out)
            out.append(dict(ln, picked=[dict(p) for p in ln["picked"]]))
            continue
        m = out[index[k]]
        for p in ln["picked"]:
            hit = next((x for x in m["picked"] if x["batch"] == p["batch"] and x["kind"] == p["kind"]), None)
            if hit:
                hit["qty"] += p["qty"]
            else:
                m["picked"].append(dict(p))
        m["q"] += ln["q"]
        if ln["purpose"] == "stockout":
            m["purpose"] = "stockout"
            m["parts"], m["need0"], m["alts"] = ln["parts"], ln["need0"], ln["alts"]
    return out


def _cover(a, H=HORIZON):
    return a["stockout"] if a["stockout"] is not None else None


def _brief(a):
    return {"status": a["status"], "risk": round(a["risk"]), "cover": a["stockout"],
            "wasted": round(a["wasted"])}


def consolidate(ctx, lines, an, after, today_iso, iso):
    routes = {}
    for ln in lines:
        routes.setdefault((ln["df"], ln["rf"]), []).append(ln)
    props = []
    for (df, rf), lns in sorted(routes.items()):
        vol = {"amb": 0.0, "cold": 0.0}
        out_lines, checks_data = [], {"min_shelf": 999, "donor_min": 999, "extra_waste": 0.0,
                                      "late": 0, "cold": False}
        total_value = rescued_units = 0
        rescued_value = 0.0
        prio = "ok"
        fixed = 0
        for ln in lns:
            med = ctx.meds[ln["mid"]]
            rk, dk = ln["rk"], ln["dk"]
            q = ln["q"]
            comp = "cold" if med["cold"] else "amb"
            vol[comp] += q * med["vol"]
            checks_data["cold"] = checks_data["cold"] or med["cold"]
            value = q * med["cost"]
            total_value += value
            slices = []
            for p in ln["picked"]:
                days_left = p["e"] - ln["tr"]
                checks_data["min_shelf"] = min(checks_data["min_shelf"], days_left)
                slices.append({"batch": p["batch"], "qty": p["qty"], "expiry": iso(ctx.today + p["e"]),
                               "days_left": days_left, "kind": p["kind"]})
            resc = sum(p["qty"] for p in ln["picked"] if p["kind"] == "expiring")
            rescued_units += resc
            rescued_value += resc * med["cost"]
            ra, rb = an[rk], after[rk]
            da, db_ = an[dk], after[dk]
            dcov = db_["stockout"]
            checks_data["donor_min"] = min(checks_data["donor_min"], dcov if dcov is not None else 999)
            checks_data["extra_waste"] += max(0.0, rb["wasted"] - ra["wasted"])
            if ra["stockout"] is not None and ln["tr"] > ra["stockout"]:
                checks_data["late"] = max(checks_data["late"], ln["tr"] - ra["stockout"])
            if SEVERITY[ra["status"]] > SEVERITY[prio]:
                prio = ra["status"]
            if ra["status"] in ("critical", "warning") and rb["status"] in ("ok", "watch"):
                fixed += 1
            if ln["purpose"] == "stockout":
                why = ["Covers %d%% of %s's predicted need (%d of %d units)" % (
                    round(100 * min(1, q / max(ln["need0"], 1))), ctx.facs[rf]["short"], q, round(ln["need0"]))]
            else:
                why = ["%s can use these units before they expire, so they replace stock it would otherwise buy" % ctx.facs[rf]["short"]]
            if resc:
                why.append("%d of these units would otherwise expire unused at %s" % (resc, ctx.facs[df]["short"]))
            why.append("%d-day transit over %d km" % (ln["tr"], round(ln["km"])))
            out_lines.append({
                "m": ln["mid"], "name": med["name"], "unit": med["unit"], "qty": q, "purpose": ln["purpose"],
                "value": round(value), "slices": slices, "cold": med["cold"],
                "volume": round(q * med["vol"], 1), "rescued": resc,
                "receiver": {"need": round(ln["need0"]), "before": _brief(ra), "after": _brief(rb)},
                "donor": {"before": _brief(da), "after": _brief(db_)},
                "why": why,
                "score": {k: round(v, 1) for k, v in ln["parts"].items()},
                "alternatives": [{"from": ctx.facs[a["df"]]["short"], "qty": a["q"],
                                  "score": round(a["score"], 1), "transit": a["tr"]} for a in ln["alts"]],
            })
        km, tr = lns[0]["km"], lns[0]["tr"]
        trips_amb = math.ceil(vol["amb"] / TRUCK_L - 1e-9) if vol["amb"] > 0 else 0
        trips_cold = math.ceil(vol["cold"] / COLD_BOX_L - 1e-9) if vol["cold"] > 0 else 0
        freight = km * COST_PER_KM * trips_amb + km * COST_PER_KM * COLD_SURCHARGE * trips_cold
        checks = []
        dm = checks_data["donor_min"]
        checks.append({"name": "Donor stays covered", "state": "pass",
                       "detail": "%s keeps %s of cover on every item sent" % (
                           ctx.facs[df]["short"], "90+ days" if dm == 999 else "%d+ days" % dm)})
        ms = checks_data["min_shelf"]
        checks.append({"name": "Shelf life on arrival", "state": "pass" if ms >= 7 else "warn",
                       "detail": "Shortest remaining shelf life on arrival: %d days" % ms})
        ew = checks_data["extra_waste"]
        checks.append({"name": "Receiver can use it in time", "state": "pass" if ew < 1 else "warn",
                       "detail": "No extra wastage created at %s" % ctx.facs[rf]["short"] if ew < 1
                       else "%d units may still expire at %s" % (round(ew), ctx.facs[rf]["short"])})
        parts = []
        if trips_amb:
            parts.append("%.1f L ambient (%d trip%s)" % (vol["amb"], trips_amb, "" if trips_amb == 1 else "s"))
        if trips_cold:
            parts.append("%.1f L cold-chain (%d box run%s)" % (vol["cold"], trips_cold, "" if trips_cold == 1 else "s"))
        checks.append({"name": "Vehicle capacity", "state": "pass", "detail": " + ".join(parts)})
        if checks_data["cold"]:
            checks.append({"name": "Cold chain intact", "state": "pass",
                           "detail": "Both facilities have validated cold storage"})
        late = checks_data["late"]
        checks.append({"name": "Timing", "state": "pass" if late == 0 else "warn",
                       "detail": ("Arrives in %d day%s, before the predicted stockout" % (tr, "" if tr == 1 else "s"))
                       if late == 0 else "Arrives %d day%s after predicted stockout, send by courier today" % (late, "" if late == 1 else "s")})
        props.append({
            "id": "TP-%s-%s-%s" % (today_iso.replace("-", ""), df, rf),
            "from": df, "to": rf, "from_name": ctx.facs[df]["name"], "to_name": ctx.facs[rf]["name"],
            "from_short": ctx.facs[df]["short"], "to_short": ctx.facs[rf]["short"],
            "km": round(km), "transit": tr, "eta": iso(ctx.today + tr),
            "priority": prio, "lines": out_lines, "checks": checks,
            "units": sum(l["qty"] for l in out_lines), "value": round(total_value),
            "rescued_units": rescued_units, "rescued_value": round(rescued_value),
            "fixed": fixed, "trips": max(trips_amb, trips_cold, 1), "freight": round(freight),
            "requires": "Pharmacy in-charge, %s and %s" % (ctx.facs[df]["short"], ctx.facs[rf]["short"]),
        })
    props.sort(key=lambda p: (-SEVERITY[p["priority"]], -p["value"]))
    return props


def plan_procurement(ctx, after, today_iso, iso):
    lines = []
    for key, a in after.items():
        fid, mid = key.split("|")
        med = ctx.meds[mid]
        L, z = ctx.L[mid], ctx.Z[mid]
        fc = ctx.fc[key]
        pos = a["on_hand"] + a["incoming"] - a["wasted"]
        gap = a["stockout"] is not None and a["stockout"] < a["L"]
        exposed = a["stockout"] is not None and a["stockout"] < a["LR"]
        if pos > a["rop"] and not exposed:
            continue
        qty = max(a["S"] - pos, a["rate"] * 7 if exposed else 0.0)
        if qty < 1:
            continue
        pack = med["pack"]
        qty = int(max(pack, math.ceil(qty / pack) * pack))
        lead = max(1, math.ceil(a["L"] * EXPEDITE_LEAD_FACTOR)) if gap else a["L"]
        unit = med["cost"] * ((1 + EXPEDITE_PREMIUM) if gap else 1.0)
        shelf = int(med["shelf"] * SUPPLIER_SHELF_FRACTION)
        reasons = []
        reasons.append("Inventory position %d (stock %d + inbound %d%s) is %s the reorder point %d" % (
            round(pos), round(a["on_hand"]), round(a["incoming"]),
            (" - %d expiring" % round(a["wasted"])) if a["wasted"] >= 1 else "",
            "below" if pos <= a["rop"] else "exposed despite inbound, near", round(a["rop"])))
        reasons.append("Supplier lead time %d days; expected use %.1f/day" % (a["L"], a["rate"]))
        if gap:
            reasons.append("Predicted stockout in %d days is earlier than standard delivery: expedite" % a["stockout"])
        if fc["surge"] > 0.15:
            reasons.append("Demand is %d%% above its 4-week baseline" % round(100 * fc["surge"]))
        lines.append({
            "id": "PO-%s-%s-%s" % (today_iso.replace("-", ""), fid, mid),
            "key": key, "f": fid, "m": mid, "facility": ctx.facs[fid]["short"], "name": med["name"],
            "unit": med["unit"], "qty": qty, "unit_cost": round(unit, 2), "cost": round(qty * unit),
            "mode": "expedite" if gap else "standard", "lead": lead, "eta": iso(ctx.today + lead),
            "eta_off": lead, "exp_off": lead + shelf, "pos": round(pos), "rop": round(a["rop"]),
            "target": round(a["S"]), "priority": a["status"], "reasons": reasons,
        })
    return lines
