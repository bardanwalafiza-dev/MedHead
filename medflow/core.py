"""MedFlow platform: state, planning pipeline and every operation the API exposes."""
import csv
import io
import json
import math
import os
import threading
from types import SimpleNamespace

from . import generator
import re
from typing import Any, Dict, List
from .config import (HORIZON, KM_PER_DAY, MAX_ACTOR_LEN, MAX_AUDIT_ENTRIES,
                     MAX_CSV_ROWS, MAX_EVENT_ENTRIES, REJECT_DAYS, REVIEW_DAYS,
                     ROAD_FACTOR, SERVICE_Z)

SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_\-]{1,32}$")
FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _clean_text(val: Any, max_len: int = MAX_ACTOR_LEN) -> str:
    s = re.sub(r"[\x00-\x1f\x7f]", "", str(val or "")).strip()
    if s.startswith(FORMULA_PREFIXES):
        s = "'" + s
    return s[:max_len]
from .explain import explain_cell, network_insights, confidence
from .forecast import forecast
from .generator import iso, draw
from .planner import SEVERITY, consolidate, plan_procurement, plan_transfers
from .simulate import analyze_cell, stock_paths

DEFAULT_SCN = {"demand_mult": 1.0, "facility": "", "lead_delay": 0}


class ApiError(Exception):
    def __init__(self, status, message):
        Exception.__init__(self, message)
        self.status = status
        self.message = message


class Platform:
    def __init__(self, path=None, profile="network", seed=7):
        self.lock = threading.RLock()
        self.path = path
        self.version = 0
        self._bundle_cache = None
        self._baseline_cache = None
        self.state = None
        if path and os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    self.state = json.load(fh)
            except Exception:
                self.state = None
        if self.state is None:
            self.state = generator.generate(profile, seed)
            self._save()

    # ------------------------------------------------------------------ persistence
    def _save(self):
        if not self.path:
            return
        os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(self.state, fh)
        os.replace(tmp, self.path)

    def _touch(self):
        self.version += 1
        self._bundle_cache = None
        self._baseline_cache = None
        self._save()

    def _audit(self, kind, text, by="system", ref=None):
        self.state["audit"].append({
            "day": iso(self.state["today"]),
            "type": kind,
            "by": _clean_text(by, MAX_ACTOR_LEN) or "system",
            "text": _clean_text(text, 240),
            "ref": ref,
        })
        self.state["audit"] = self.state["audit"][-MAX_AUDIT_ENTRIES:]

    # ------------------------------------------------------------------ planning pipeline
    def _build_ctx(self, scn):
        st = self.state
        today = st["today"]
        ctx = SimpleNamespace(today=today, facs={f["id"]: f for f in st["facilities"]},
                              meds={m["id"]: m for m in st["medicines"]},
                              batches={}, arrivals={}, fc={}, L={}, Z={}, an={}, iso=iso)
        delay = int(scn.get("lead_delay", 0))
        for mid, m in ctx.meds.items():
            ctx.L[mid] = max(1, min(HORIZON - REVIEW_DAYS, m["lead"] + delay))
            ctx.Z[mid] = SERVICE_Z[m["crit"]]
        ctx.rejected = {(r[0], r[1], r[2]) for r in st["rejected"] if r[3] >= today}

        def km(a, b):
            fa, fb = ctx.facs[a], ctx.facs[b]
            return math.hypot(fa["x"] - fb["x"], fa["y"] - fb["y"]) * ROAD_FACTOR

        ctx.km = km
        ctx.transit = lambda a, b: max(1, math.ceil(km(a, b) / KM_PER_DAY - 1e-9))
        indexed_arrivals: Dict[str, List[Any]] = {k: [] for k in st["cells"]}
        for o in st["orders"]:
            k = "%s|%s" % (o["f"], o["m"])
            if k in indexed_arrivals:
                indexed_arrivals[k].append((max(0, o["arrive"] - today), o["qty"], o["exp"] - today, o["id"]))
        for sh in st["shipments"]:
            for ln in sh["lines"]:
                k = "%s|%s" % (sh["to"], ln["m"])
                if k in indexed_arrivals:
                    indexed_arrivals[k].append((max(0, sh["arrive"] - today), ln["qty"], ln["exp"] - today,
                                                "%s-%s" % (sh["id"], ln["batch"])))

        for key, cell in st["cells"].items():
            f, m = key.split("|")
            mult = scn["demand_mult"] if scn.get("facility", "") in ("", f) else 1.0
            ctx.fc[key] = forecast(cell["history"], today - 1, HORIZON, mult)
            ctx.batches[key] = [(b["qty"], b["exp"] - today, b["id"]) for b in cell["batches"] if b["exp"] >= today]
            ctx.arrivals[key] = indexed_arrivals[key]
        return ctx

    def _compute(self, scn):
        ctx = self._build_ctx(scn)
        today_iso = iso(ctx.today)
        for key in ctx.batches:
            mid = key.split("|")[1]
            ctx.an[key] = analyze_cell(ctx.batches[key], ctx.arrivals[key], ctx.fc[key], ctx.L[mid], ctx.Z[mid])
        an = ctx.an
        plan = plan_transfers(ctx)
        after = {}
        for key, a in an.items():
            mid = key.split("|")[1]
            nb = [tuple(b) for b in plan["wb"][key]]
            na = plan["wa"][key]
            if nb == ctx.batches[key] and na == ctx.arrivals[key]:
                after[key] = a
            else:
                after[key] = analyze_cell(nb, na, ctx.fc[key], ctx.L[mid], ctx.Z[mid])
        proposals = consolidate(ctx, plan["lines"], an, after, today_iso, iso)
        po = plan_procurement(ctx, after, today_iso, iso)
        final = dict(after)
        for p in po:
            key, mid = p["key"], p["m"]
            nb = [tuple(b) for b in plan["wb"][key]]
            na = plan["wa"][key] + [(p["eta_off"], p["qty"], p["exp_off"], p["id"])]
            final[key] = analyze_cell(nb, na, ctx.fc[key], ctx.L[mid], ctx.Z[mid])
        return SimpleNamespace(ctx=ctx, an=an, after=after, final=final, plan=plan, proposals=proposals, po=po)

    def _bundle(self):
        if self._bundle_cache is None:
            self._bundle_cache = self._compute(self.state["scenario"])
        return self._bundle_cache

    def _baseline(self):
        scn = self.state["scenario"]
        if scn == DEFAULT_SCN:
            return None
        if self._baseline_cache is None:
            b = self._compute(dict(DEFAULT_SCN))
            self._baseline_cache = self._kpis(b)
        return self._baseline_cache

    # ------------------------------------------------------------------ KPIs
    def _resilience(self, an, ctx):
        num = den = 0.0
        for k, a in an.items():
            w = ctx.meds[k.split("|")[1]]["crit"]
            num += w * a["risk"]
            den += w
        return round(max(0.0, 100 - 1.6 * num / max(den, 1)), 1)

    def _kpis(self, b):
        ctx, an, after, final = b.ctx, b.an, b.after, b.final

        def ex_val(d):
            return sum(a["wasted"] * ctx.meds[k.split("|")[1]]["cost"] for k, a in d.items())

        def cnt(d, pred):
            return sum(1 for a in d.values() if pred(a))

        so14 = lambda a: a["stockout"] is not None and a["stockout"] < 14
        risky = lambda a: a["status"] in ("critical", "warning")
        ev_b, ev_a = ex_val(an), ex_val(after)
        return {
            "cells": len(an),
            "critical": cnt(an, lambda a: a["status"] == "critical"),
            "warning": cnt(an, lambda a: a["status"] == "warning"),
            "stockout14": [cnt(an, so14), cnt(after, so14), cnt(final, so14)],
            "at_risk": [cnt(an, risky), cnt(after, risky), cnt(final, risky)],
            "resilience": [self._resilience(an, ctx), self._resilience(after, ctx), self._resilience(final, ctx)],
            "expiry_value_before": round(ev_b), "expiry_value_after": round(ev_a),
            "expiry_saved_value": round(max(0.0, ev_b - ev_a)),
            "expiry_units_before": round(sum(a["wasted"] for a in an.values())),
            "transfers": len(b.proposals), "transfer_value": sum(p["value"] for p in b.proposals),
            "transfer_units": sum(p["units"] for p in b.proposals),
            "po_lines": len(b.po), "po_cost": sum(p["cost"] for p in b.po),
            "po_expedite": sum(1 for p in b.po if p["mode"] == "expedite"),
        }

    # ------------------------------------------------------------------ snapshot
    def snapshot(self):
        with self.lock:
            b = self._bundle()
            ctx, an, after, final = b.ctx, b.an, b.after, b.final
            st = self.state
            kpis = self._kpis(b)
            grid = {}
            transfer_keys = {}
            for p in b.proposals:
                for ln in p["lines"]:
                    transfer_keys.setdefault("%s|%s" % (p["to"], ln["m"]), []).append(p["id"])
                    transfer_keys.setdefault("%s|%s" % (p["from"], ln["m"]), []).append(p["id"])
            po_by_key = {p["key"]: p for p in b.po}
            for key, a in an.items():
                fid, mid = key.split("|")
                med = ctx.meds[mid]
                fc = ctx.fc[key]
                dl = [e for q, e, i in ctx.batches[key] if a["wasted_by"].get(i, 0) >= 1]
                tier = None
                if dl:
                    d0 = min(dl)
                    tier = "critical" if d0 <= 14 else "warning" if d0 <= 30 else "watch" if d0 <= 60 else None
                grid[key] = {
                    "on_hand": round(a["on_hand"]), "incoming": round(a["incoming"]), "rate": round(fc["rate"], 2),
                    "cover": a["stockout"], "early": a["stockout_early"], "late": a["stockout_late"],
                    "pL": round(a["pL"], 3), "p7": round(a["p7"], 3), "risk": round(a["risk"]), "status": a["status"],
                    "L": a["L"], "wasted": round(a["wasted"]), "wasted_value": round(a["wasted"] * med["cost"]),
                    "tier": tier, "surge": round(fc["surge"], 3), "acc": None if fc["acc"] is None else round(fc["acc"], 2),
                    "donatable": round(a["donatable"]),
                    "after": {"status": after[key]["status"], "risk": round(after[key]["risk"]), "cover": after[key]["stockout"]},
                    "final": {"status": final[key]["status"], "risk": round(final[key]["risk"]), "cover": final[key]["stockout"]},
                    "proposals": sorted(set(transfer_keys.get(key, []))),
                    "po": po_by_key[key]["id"] if key in po_by_key else None,
                }
            facs = []
            for f in st["facilities"]:
                cells = [a for k, a in an.items() if k.startswith(f["id"] + "|")]
                cnts = {s: sum(1 for a in cells if a["status"] == s) for s in SEVERITY}
                worst = max(SEVERITY, key=lambda s: SEVERITY[s] if cnts[s] else -1)
                facs.append(dict(f, counts=cnts, worst=worst,
                                 expiry_value=round(sum(a["wasted"] * ctx.meds[k.split("|")[1]]["cost"]
                                                        for k, a in an.items() if k.startswith(f["id"] + "|")))))
            insights = network_insights(ctx, an, after, final, b.proposals, b.po, kpis)
            scn = st["scenario"]
            return {
                "meta": {"today": iso(ctx.today), "profile": st["profile"], "seed": st["seed"], "version": self.version,
                         "day_count": st["day_count"], "scenario": scn, "scenario_active": scn != DEFAULT_SCN,
                         "horizon": HORIZON, "dow": (ctx.today % 7)},
                "facilities": facs, "medicines": st["medicines"], "grid": grid, "kpis": kpis,
                "baseline": self._baseline(),
                "transfers": b.proposals, "procurement": self._proc_view(b),
                "expiry": self._expiry_view(b), "insights": insights,
                "audit": list(reversed(st["audit"]))[:60], "events": list(reversed(st["events"]))[:40],
                "metrics": st["metrics"],
                "pending": {"orders": [dict(o, arrive_iso=iso(o["arrive"])) for o in st["orders"]],
                            "shipments": [dict(s, arrive_iso=iso(s["arrive"])) for s in st["shipments"]]},
            }

    def _proc_view(self, b):
        by_med = {}
        for p in b.po:
            m = by_med.setdefault(p["m"], {"m": p["m"], "name": p["name"], "unit": p["unit"], "qty": 0, "cost": 0, "lines": 0})
            m["qty"] += p["qty"]
            m["cost"] += p["cost"]
            m["lines"] += 1
        lines = []
        for p in b.po:
            q = dict(p)
            f = b.final[p["key"]]
            q["after"] = {"status": f["status"], "cover": f["stockout"]}
            q["gap_days"] = max(0, p["lead"] - f["stockout"]) if f["stockout"] is not None else 0
            lines.append(q)
        lines.sort(key=lambda p: (-SEVERITY[p["priority"]], p["m"], p["f"]))
        return {"lines": lines, "by_medicine": sorted(by_med.values(), key=lambda m: -m["cost"])}

    def _expiry_view(self, b):
        ctx = b.ctx
        rescued = {}
        for p in b.proposals:
            for ln in p["lines"]:
                for s in ln["slices"]:
                    if s["kind"] == "expiring":
                        k = (p["from"], ln["m"], s["batch"])
                        rescued[k] = rescued.get(k, 0) + s["qty"]
        rows = []
        weeks = [{"week": w, "before": 0.0, "after": 0.0} for w in range(13)]
        for key, a in b.an.items():
            fid, mid = key.split("|")
            med = ctx.meds[mid]
            af = b.after[key]
            for q, e, i in ctx.batches[key]:
                w = a["wasted_by"].get(i, 0.0)
                if w < 1 and e > 45:
                    continue
                w_after = af["wasted_by"].get(i, 0.0)
                r = rescued.get((fid, mid, i), 0)
                if e <= 90 and w >= 1:
                    wk = min(12, e // 7)
                    weeks[wk]["before"] += w * med["cost"]
                    weeks[wk]["after"] += w_after * med["cost"]
                if w < 1:
                    action = "Will be used in time. Keep FEFO order."
                elif r >= w - 0.5:
                    action = "Redistribute: %d units go out in a proposed transfer." % r
                elif r > 0:
                    action = "Redistribute %d units; for the remaining %d, %s." % (
                        r, round(w - r), "return to supplier or release to a partner facility" if e <= 21 else "push to highest-use wards (FEFO)")
                elif e <= 21:
                    action = "No network taker. Return to supplier or release to a partner facility now."
                else:
                    action = "Push to highest-use wards, and hold back new orders for this item."
                rows.append({"key": key, "f": fid, "facility": ctx.facs[fid]["short"], "m": mid, "name": med["name"],
                             "unit": med["unit"], "batch": i, "qty": round(q), "expiry": iso(ctx.today + e), "days_left": e,
                             "wasted": round(w), "wasted_after": round(w_after), "rescued": r,
                             "value": round(w * med["cost"]), "action": action,
                             "tier": "critical" if e <= 14 else "warning" if e <= 30 else "watch" if e <= 60 else "ok"})
        rows.sort(key=lambda r: (r["days_left"], -r["value"]))
        for w in weeks:
            w["before"], w["after"] = round(w["before"]), round(w["after"])
        return {"rows": rows, "weeks": weeks}

    # ------------------------------------------------------------------ detail
    def cell_detail(self, fid, mid):
        with self.lock:
            b = self._bundle()
            ctx = b.ctx
            key = "%s|%s" % (fid, mid)
            if key not in b.an:
                raise ApiError(404, "No such stocked item: %s" % key)
            a, fc = b.an[key], ctx.fc[key]
            hist = self.state["cells"][key]["history"][-42:]
            sig = fc["sigma"]
            mean = fc["mean"][:28]
            band = [[max(0.0, m - 1.28 * sig), m + 1.28 * sig] for m in mean]
            paths = stock_paths(ctx.batches[key], ctx.arrivals[key], fc, 45)
            fin_b = [tuple(x) for x in b.plan["wb"][key]]
            fin_a = list(b.plan["wa"][key])
            po = next((p for p in b.po if p["key"] == key), None)
            if po:
                fin_a = fin_a + [(po["eta_off"], po["qty"], po["exp_off"], po["id"])]
            paths_after = stock_paths(fin_b, fin_a, fc, 45)
            tin = [p for p in b.proposals if p["to"] == fid and any(l["m"] == mid for l in p["lines"])]
            tout = [p for p in b.proposals if p["from"] == fid and any(l["m"] == mid for l in p["lines"])]
            expl = explain_cell(ctx, key, b.an, b.after, b.final, tin, tout, po)
            batches = [{"id": i, "qty": round(q), "expiry": iso(ctx.today + e), "days_left": e,
                        "wasted": round(a["wasted_by"].get(i, 0))} for q, e, i in sorted(ctx.batches[key], key=lambda x: x[1])]
            arrivals = []
            for off, q, e, i in sorted(ctx.arrivals[key]):
                arrivals.append({"day": off, "qty": round(q), "kind": "transfer" if i.startswith("SH") else "order", "id": i})
            for p in tin:
                for ln in p["lines"]:
                    if ln["m"] == mid:
                        arrivals.append({"day": p["transit"], "qty": ln["qty"], "kind": "proposed transfer", "id": p["id"]})
            if po:
                arrivals.append({"day": po["lead"], "qty": po["qty"], "kind": "proposed order", "id": po["id"]})
            med, fac = ctx.meds[mid], ctx.facs[fid]
            grid = self.snapshot_cell(key, b)
            return {"key": key, "facility": fac, "medicine": med, "analysis": grid, "explain": expl,
                    "history": hist, "forecast": {"mean": [round(x, 2) for x in mean], "band": [[round(x, 2) for x in r] for r in band]},
                    "paths": {k: [round(x, 1) for x in v] for k, v in paths.items()},
                    "paths_after": {k: [round(x, 1) for x in v] for k, v in paths_after.items()},
                    "batches": batches, "arrivals": arrivals, "today": iso(ctx.today), "dow": ctx.today % 7,
                    "L": a["L"], "rop": round(a["rop"]), "target": round(a["S"]), "z": ctx.Z[mid],
                    "p": {"p7": round(a["p7"], 3), "pL": round(a["pL"], 3), "pW": round(a["pW"], 3)},
                    "proposals": [p["id"] for p in tin + tout], "po": po["id"] if po else None}

    def snapshot_cell(self, key, b):
        a, af, fi = b.an[key], b.after[key], b.final[key]
        return {"on_hand": round(a["on_hand"]), "incoming": round(a["incoming"]), "status": a["status"], "risk": round(a["risk"]),
                "cover": a["stockout"], "early": a["stockout_early"], "late": a["stockout_late"],
                "wasted": round(a["wasted"]), "donatable": round(a["donatable"]), "rate": round(a["rate"], 2),
                "after": {"status": af["status"], "cover": af["stockout"], "risk": round(af["risk"])},
                "final": {"status": fi["status"], "cover": fi["stockout"], "risk": round(fi["risk"])}}

    # ------------------------------------------------------------------ approvals
    def _apply_transfer(self, p, by):
        st = self.state
        for ln in p["lines"]:
            cell = st["cells"]["%s|%s" % (p["from"], ln["m"])]
            for s in ln["slices"]:
                bt = next((x for x in cell["batches"] if x["id"] == s["batch"]), None)
                if bt is None or bt["qty"] < s["qty"]:
                    raise ApiError(409, "Stock changed since this proposal was made. Refresh and review again.")
        st["counters"]["ship"] += 1
        sid = "SH-%04d" % st["counters"]["ship"]
        lines = []
        for ln in p["lines"]:
            cell = st["cells"]["%s|%s" % (p["from"], ln["m"])]
            for s in ln["slices"]:
                bt = next(x for x in cell["batches"] if x["id"] == s["batch"])
                bt["qty"] -= s["qty"]
                lines.append({"m": ln["m"], "qty": s["qty"], "exp": bt["exp"], "batch": s["batch"]})
            cell["batches"] = [x for x in cell["batches"] if x["qty"] > 0]
        st["shipments"].append({"id": sid, "from": p["from"], "to": p["to"], "arrive": st["today"] + p["transit"],
                                "lines": lines, "by": by, "proposal": p["id"]})
        st["metrics"]["transfers"] += 1
        st["metrics"]["transfer_value"] += p["value"]
        self._audit("transfer", "Approved transfer %s to %s: %d units, INR %s" % (
            p["from_short"], p["to_short"], p["units"], format(p["value"], ",")), by, p["id"])

    def _apply_po(self, p, by):
        st = self.state
        st["counters"]["ship"] += 1
        st["orders"].append({"id": "PO-%04d" % st["counters"]["ship"], "f": p["f"], "m": p["m"], "qty": p["qty"],
                             "arrive": st["today"] + p["eta_off"], "exp": st["today"] + p["exp_off"],
                             "expedite": p["mode"] == "expedite", "by": by})
        st["metrics"]["orders"] += 1
        st["metrics"]["order_value"] += p["cost"]
        self._audit("order", "Approved %s order: %d %s of %s for %s" % (p["mode"], p["qty"], p["unit"], p["name"], p["facility"]),
                    by, p["id"])

    def approve_transfer(self, pid, by):
        with self.lock:
            b = self._bundle()
            p = next((x for x in b.proposals if x["id"] == pid), None)
            if not p:
                raise ApiError(409, "That proposal is no longer current. Refresh to see the updated plan.")
            self._apply_transfer(p, by or "Pharmacy in-charge")
            self._touch()
            return {"ok": True}

    def approve_po(self, pid, by):
        with self.lock:
            b = self._bundle()
            p = next((x for x in b.po if x["id"] == pid), None)
            if not p:
                raise ApiError(409, "That order is no longer current. Refresh to see the updated plan.")
            self._apply_po(p, by or "Procurement officer")
            self._touch()
            return {"ok": True}

    def approve_all(self, kind, min_priority, by):
        with self.lock:
            b = self._bundle()
            floor = SEVERITY.get(min_priority, 0)
            n = 0
            if kind in ("transfers", "all"):
                for p in b.proposals:
                    if SEVERITY[p["priority"]] >= floor:
                        self._apply_transfer(p, by or "Pharmacy in-charge")
                        n += 1
            if kind in ("orders", "all"):
                for p in b.po:
                    if SEVERITY[p["priority"]] >= floor:
                        self._apply_po(p, by or "Procurement officer")
                        n += 1
            if n:
                self._touch()
            return {"ok": True, "approved": n}

    def reject_transfer(self, pid, by):
        with self.lock:
            b = self._bundle()
            p = next((x for x in b.proposals if x["id"] == pid), None)
            if not p:
                raise ApiError(409, "That proposal is no longer current.")
            for ln in p["lines"]:
                self.state["rejected"].append([p["from"], p["to"], ln["m"], self.state["today"] + REJECT_DAYS])
            self._audit("reject", "Rejected transfer %s to %s; searching for alternative donors" % (p["from_short"], p["to_short"]),
                        by or "Pharmacy in-charge", pid)
            self._touch()
            return {"ok": True}

    # ------------------------------------------------------------------ simulation controls
    def set_scenario(self, demand_mult, facility, lead_delay):
        with self.lock:
            try:
                dm = float(demand_mult)
                ld = int(lead_delay)
            except (TypeError, ValueError):
                raise ApiError(400, "demand_mult must be a number and lead_delay an integer")
            if not 0.5 <= dm <= 3.0:
                raise ApiError(400, "demand_mult must be between 0.5 and 3.0")
            if not 0 <= ld <= 14:
                raise ApiError(400, "lead_delay must be between 0 and 14 days")
            if facility and facility not in {f["id"] for f in self.state["facilities"]}:
                raise ApiError(400, "Unknown facility")
            self.state["scenario"] = {"demand_mult": round(dm, 2), "facility": facility or "", "lead_delay": ld}
            self._touch()
            return {"ok": True}

    def advance(self, n):
        with self.lock:
            try:
                n = int(n)
            except (TypeError, ValueError):
                raise ApiError(400, "days must be an integer")
            if not 1 <= n <= 30:
                raise ApiError(400, "days must be between 1 and 30")
            for _ in range(n):
                self._advance_one()
            self._touch()
            return {"ok": True}

    def _advance_one(self):
        st = self.state
        today = st["today"]
        meds = {m["id"]: m for m in st["medicines"]}
        facs = {f["id"]: f for f in st["facilities"]}
        mt = st["metrics"]
        for key, cell in st["cells"].items():
            fid, mid = key.split("|")
            d = draw(cell["truth"], today, st["anchor"], st["seed"], key)
            cell["history"].append(d)
            if len(cell["history"]) > 200:
                cell["history"] = cell["history"][-200:]
            need = d
            cell["batches"].sort(key=lambda b: b["exp"])
            for b in cell["batches"]:
                if need <= 0:
                    break
                take = min(b["qty"], need)
                b["qty"] -= take
                need -= take
            cell["batches"] = [b for b in cell["batches"] if b["qty"] > 0]
            if need > 0:
                mt["unmet_units"] += need
                mt["unmet_value"] += need * meds[mid]["cost"]
                mt["stockout_days"] += 1
                st["events"].append({"day": iso(today), "type": "stockout", "f": fid, "m": mid,
                                     "text": "%s ran short of %s by %d %s" % (facs[fid]["short"], meds[mid]["name"], need, meds[mid]["unit"])})
        st["today"] = today + 1
        st["day_count"] += 1
        today = st["today"]
        arrived = [o for o in st["orders"] if o["arrive"] <= today]
        st["orders"] = [o for o in st["orders"] if o["arrive"] > today]
        for o in arrived:
            cell = st["cells"].get("%s|%s" % (o["f"], o["m"]))
            if cell:
                cell["batches"].append({"id": o["id"], "qty": o["qty"], "exp": o["exp"]})
                st["events"].append({"day": iso(today), "type": "arrival", "f": o["f"], "m": o["m"],
                                     "text": "Order of %d %s arrived at %s" % (o["qty"], meds[o["m"]]["name"], facs[o["f"]]["short"])})
        shipped = [s for s in st["shipments"] if s["arrive"] <= today]
        st["shipments"] = [s for s in st["shipments"] if s["arrive"] > today]
        for s in shipped:
            for ln in s["lines"]:
                cell = st["cells"].get("%s|%s" % (s["to"], ln["m"]))
                if cell:
                    cell["batches"].append({"id": "%s-%s" % (s["id"], ln["batch"]), "qty": ln["qty"], "exp": ln["exp"]})
            st["events"].append({"day": iso(today), "type": "arrival", "f": s["to"], "m": "",
                                 "text": "Transfer %s arrived at %s from %s" % (s["id"], facs[s["to"]]["short"], facs[s["from"]]["short"])})
        for key, cell in st["cells"].items():
            fid, mid = key.split("|")
            for b in cell["batches"]:
                if b["exp"] < today:
                    mt["wasted_units"] += b["qty"]
                    mt["wasted_value"] += b["qty"] * meds[mid]["cost"]
                    st["events"].append({"day": iso(today), "type": "expiry", "f": fid, "m": mid,
                                         "text": "%d %s of %s expired at %s" % (b["qty"], meds[mid]["unit"], meds[mid]["name"], facs[fid]["short"])})
            cell["batches"] = [b for b in cell["batches"] if b["exp"] >= today]
        st["rejected"] = [r for r in st["rejected"] if r[3] >= today]
        st["events"] = st["events"][-300:]

    def shock(self, fid, mid, mult):
        with self.lock:
            st = self.state
            try:
                mult = float(mult)
            except (TypeError, ValueError):
                raise ApiError(400, "multiplier must be a number")
            if not 0.3 <= mult <= 4.0:
                raise ApiError(400, "multiplier must be between 0.3 and 4.0")
            keys = [k for k in st["cells"] if k.split("|")[0] == fid and (mid in ("*", "") or k.split("|")[1] == mid)]
            if not keys:
                raise ApiError(400, "No stocked item matches that facility and medicine")
            for k in keys:
                st["cells"][k]["truth"]["events"].append({"start": st["today"], "ramp": 3, "mult": mult})
            names = {f["id"]: f["short"] for f in st["facilities"]}
            self._audit("shock", "Injected real demand shock x%.1f at %s (%s)" % (mult, names.get(fid, fid), mid or "all medicines"))
            self._touch()
            return {"ok": True, "cells": len(keys)}

    def reset(self, profile, seed):
        with self.lock:
            if profile not in ("network", "brief"):
                raise ApiError(400, "profile must be 'network' or 'brief'")
            try:
                seed = int(seed)
            except (TypeError, ValueError):
                raise ApiError(400, "seed must be an integer")
            self.state = generator.generate(profile, seed)
            self._touch()
            return {"ok": True}

    # ------------------------------------------------------------------ CSV in / out
    def export_inventory(self):
        with self.lock:
            out = io.StringIO()
            w = csv.writer(out)
            w.writerow(["facility", "medicine", "batch", "qty", "expiry"])
            for key, cell in sorted(self.state["cells"].items()):
                f, m = key.split("|")
                for b in cell["batches"]:
                    w.writerow([f, m, b["id"], b["qty"], iso(b["exp"])])
            return out.getvalue()

    def export_consumption(self):
        with self.lock:
            st = self.state
            out = io.StringIO()
            w = csv.writer(out)
            w.writerow(["date", "facility", "medicine", "units"])
            for key, cell in sorted(st["cells"].items()):
                f, m = key.split("|")
                n = len(cell["history"])
                for i, v in enumerate(cell["history"]):
                    w.writerow([iso(st["today"] - (n - i)), f, m, v])
            return out.getvalue()

    def import_csv(self, inventory_csv, consumption_csv):
        import datetime as dt
        with self.lock:
            st = self.state
            valid = set(st["cells"])
            new_inv, new_hist = {}, {}
            if inventory_csv:
                rd = csv.DictReader(io.StringIO(inventory_csv))
                need = {"facility", "medicine", "batch", "qty", "expiry"}
                if not rd.fieldnames or not need <= set(rd.fieldnames):
                    raise ApiError(400, "inventory CSV needs columns: facility, medicine, batch, qty, expiry")
                for ln, row in enumerate(rd, start=2):
                    if ln > MAX_CSV_ROWS:
                        raise ApiError(400, "inventory CSV exceeds %d row limit" % MAX_CSV_ROWS)
                    key = "%s|%s" % ((row.get("facility") or "").strip(), (row.get("medicine") or "").strip())
                    if key not in valid:
                        raise ApiError(400, "inventory line %d: unknown facility/medicine %s" % (ln, key))
                    batch_id = (row.get("batch") or "").strip() or "IMP%d" % ln
                    if not SAFE_ID_RE.match(batch_id):
                        raise ApiError(400, "inventory line %d: invalid batch ID format" % ln)
                    try:
                        qty = int(float(row["qty"]))
                        exp = dt.date.fromisoformat(row["expiry"].strip()).toordinal()
                    except (ValueError, TypeError, KeyError):
                        raise ApiError(400, "inventory line %d: bad qty or expiry (use YYYY-MM-DD)" % ln)
                    if qty < 0 or qty > 10_000_000:
                        raise ApiError(400, "inventory line %d: qty out of valid range" % ln)
                    new_inv.setdefault(key, []).append({"id": batch_id, "qty": qty, "exp": exp})
            if consumption_csv:
                rd = csv.DictReader(io.StringIO(consumption_csv))
                need = {"date", "facility", "medicine", "units"}
                if not rd.fieldnames or not need <= set(rd.fieldnames):
                    raise ApiError(400, "consumption CSV needs columns: date, facility, medicine, units")
                raw = {}
                for ln, row in enumerate(rd, start=2):
                    key = "%s|%s" % (row["facility"].strip(), row["medicine"].strip())
                    if key not in valid:
                        raise ApiError(400, "consumption line %d: unknown facility/medicine %s" % (ln, key))
                    try:
                        d = dt.date.fromisoformat(row["date"].strip()).toordinal()
                        u = max(0, int(float(row["units"])))
                    except (ValueError, TypeError):
                        raise ApiError(400, "consumption line %d: bad date or units" % ln)
                    if d >= st["today"]:
                        raise ApiError(400, "consumption line %d: dates must be before today (%s)" % (ln, iso(st["today"])))
                    raw.setdefault(key, {})[d] = raw.get(key, {}).get(d, 0) + u
                for key, days in raw.items():
                    lo, hi = min(days), st["today"] - 1
                    series = [days.get(d, 0) for d in range(lo, hi + 1)]
                    if len(series) < 14:
                        raise ApiError(400, "%s needs at least 14 days of consumption history" % key)
                    new_hist[key] = series[-200:]
            for key, bl in new_inv.items():
                st["cells"][key]["batches"] = [b for b in bl if b["qty"] > 0]
            for key, h in new_hist.items():
                st["cells"][key]["history"] = h
            self._audit("import", "Imported data: %d inventory series, %d consumption series" % (len(new_inv), len(new_hist)), "user")
            self._touch()
            return {"ok": True, "inventory_series": len(new_inv), "consumption_series": len(new_hist)}
