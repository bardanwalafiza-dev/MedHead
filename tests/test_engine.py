import json
import os
import sys
import threading
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["MEDFLOW_QUIET"] = "1"

from medflow.core import ApiError, Platform
from medflow.forecast import forecast
from medflow.simulate import path_demand, simulate, prob_within
from medflow.server import serve


def total_units(p):
    st = p.state
    n = sum(b["qty"] for c in st["cells"].values() for b in c["batches"])
    n += sum(ln["qty"] for s in st["shipments"] for ln in s["lines"])
    return n


class ForecastTests(unittest.TestCase):
    def test_flat_series(self):
        hist = [10] * 100
        fc = forecast(hist, 700, 30)
        self.assertAlmostEqual(fc["cum"][7] / 7, 10, delta=0.5)
        self.assertTrue(all(fc["csd"][i] <= fc["csd"][i + 1] for i in range(30)))

    def test_trend_is_picked_up(self):
        hist = [10] * 60 + [10 + i * 0.5 for i in range(30)]
        fc = forecast([int(x) for x in hist], 700, 14)
        self.assertGreater(fc["cum"][7] / 7, 12)

    def test_weekday_pattern(self):
        hist = []
        for i in range(120):
            hist.append(20 if (700 - 119 + i) % 7 == 1 else 10)
        fc = forecast(hist, 700, 14)
        peaks = [i for i, m in enumerate(fc["mean"]) if m > 14]
        self.assertTrue(all((701 + i) % 7 == 1 for i in peaks) and peaks)


class SimulationTests(unittest.TestCase):
    def test_stockout_day_matches_brief_example(self):
        cumd = [1.25 * t for t in range(31)]
        r = simulate([(5, 100, "a")], [], cumd, 30)
        self.assertEqual(r["stockout"], 4)

    def test_expiry_waste(self):
        cumd = [2.0 * t for t in range(61)]
        r = simulate([(60, 22, "a"), (40, 180, "b")], [], cumd, 60)
        self.assertAlmostEqual(r["wasted_by"]["a"], 60 - 2.0 * 23, delta=2.01)

    def test_arrival_prevents_stockout(self):
        cumd = [1.0 * t for t in range(31)]
        self.assertIsNotNone(simulate([(5, 100, "a")], [], cumd, 30)["stockout"])
        self.assertIsNone(simulate([(5, 100, "a")], [(4, 40, 100, "b")], cumd, 30)["stockout"])

    def test_probability_monotone(self):
        cum = [10.0 * t for t in range(31)]
        csd = [3.0 * t ** 0.5 * 2 for t in range(31)]
        a = prob_within([(60, 99, "a")], [], cum, csd, 5)
        b = prob_within([(60, 99, "a")], [], cum, csd, 10)
        self.assertLess(a, b)
        self.assertGreater(b, 0.5)


class PlatformBriefTests(unittest.TestCase):
    def setUp(self):
        self.p = Platform(profile="brief", seed=3)

    def test_flagship_example(self):
        s = self.p.snapshot()
        a = s["grid"]["FA|MX"]
        self.assertEqual(a["status"], "critical")
        self.assertIn(a["cover"], (3, 4, 5))
        self.assertGreater(s["grid"]["FB|MX"]["wasted"], 5)  # Facility B's stock partly expires
        t = [x for x in s["transfers"] if x["from"] == "FB" and x["to"] == "FA"]
        self.assertTrue(t and any(l["m"] == "MX" for l in t[0]["lines"]))
        self.assertTrue(all(c["state"] != "fail" for x in s["transfers"] for c in x["checks"]))
        self.assertEqual(s["grid"]["FA|MX"]["after"]["status"], "ok")

    def test_transfers_conserve_units_and_never_go_negative(self):
        before = total_units(self.p)
        self.p.approve_all("transfers", "ok", "tester")
        self.assertEqual(total_units(self.p), before)
        self.p.advance(3)
        for c in self.p.state["cells"].values():
            self.assertTrue(all(b["qty"] >= 0 for b in c["batches"]))

    def test_platform_prevents_shortages(self):
        idle = Platform(profile="brief", seed=3)
        idle.advance(14)
        acted = Platform(profile="brief", seed=3)
        acted.approve_all("all", "ok", "tester")
        acted.advance(14)
        self.assertLess(acted.state["metrics"]["unmet_units"], idle.state["metrics"]["unmet_units"])
        self.assertLess(acted.state["metrics"]["wasted_units"], idle.state["metrics"]["wasted_units"] + 1)

    def test_reject_proposes_alternative_or_none(self):
        s = self.p.snapshot()
        t = s["transfers"][0]
        self.p.reject_transfer(t["id"], "tester")
        s2 = self.p.snapshot()
        routes = {(x["from"], x["to"]) for x in s2["transfers"]}
        self.assertNotIn((t["from"], t["to"]), routes)

    def test_stale_proposal_is_refused(self):
        s = self.p.snapshot()
        pid = s["transfers"][0]["id"]
        self.p.approve_transfer(pid, "tester")
        with self.assertRaises(ApiError) as cm:
            self.p.approve_transfer(pid, "tester")
        self.assertEqual(cm.exception.status, 409)

    def test_scenario_validation_and_effect(self):
        base = self.p.snapshot()["kpis"]["at_risk"][0]
        self.p.set_scenario(2.0, "", 0)
        hot = self.p.snapshot()["kpis"]["at_risk"][0]
        self.assertGreaterEqual(hot, base)
        with self.assertRaises(ApiError):
            self.p.set_scenario(9, "", 0)
        with self.assertRaises(ApiError):
            self.p.set_scenario(1, "NOPE", 0)

    def test_determinism(self):
        a = Platform(profile="brief", seed=11)
        b = Platform(profile="brief", seed=11)
        a.advance(5)
        b.advance(5)
        self.assertEqual(json.dumps(a.state["cells"], sort_keys=True), json.dumps(b.state["cells"], sort_keys=True))

    def test_import_validation(self):
        with self.assertRaises(ApiError):
            self.p.import_csv("facility,medicine\nFA,MX\n", "")
        with self.assertRaises(ApiError):
            self.p.import_csv("facility,medicine,batch,qty,expiry\nZZ,MX,b1,5,2027-01-01\n", "")
        r = self.p.import_csv("facility,medicine,batch,qty,expiry\nFA,MX,b1,50,2027-03-01\n", "")
        self.assertEqual(r["inventory_series"], 1)
        self.assertEqual(self.p.snapshot()["grid"]["FA|MX"]["on_hand"], 50)

    def test_export_roundtrip(self):
        inv = self.p.export_inventory()
        cons = self.p.export_consumption()
        self.p.import_csv(inv, cons)
        self.assertEqual(self.p.snapshot()["grid"]["FA|MX"]["on_hand"], 5)


class PlatformNetworkTests(unittest.TestCase):
    def test_planted_stories_are_detected(self):
        p = Platform(profile="network", seed=7)
        s = p.snapshot()
        g = s["grid"]
        self.assertIn(g["F3|M03"]["status"], ("critical", "warning"))   # ORS outbreak at Lakeside
        self.assertGreater(g["F3|M03"]["surge"], 0.3)
        self.assertGreater(g["F1|M08"]["wasted"], 100)                  # hub surplus will expire
        self.assertLess(s["kpis"]["at_risk"][2], s["kpis"]["at_risk"][0])
        self.assertLess(s["kpis"]["expiry_value_after"], s["kpis"]["expiry_value_before"])

    def test_capacity_respected(self):
        p = Platform(profile="network", seed=7)
        for t in p.snapshot()["transfers"]:
            amb = sum(l["volume"] for l in t["lines"] if not l["cold"])
            cold = sum(l["volume"] for l in t["lines"] if l["cold"])
            self.assertLessEqual(amb, 800 + 1)
            self.assertLessEqual(cold, 240 + 1)

    def test_cell_detail(self):
        p = Platform(profile="network", seed=7)
        d = p.cell_detail("F3", "M03")
        self.assertEqual(len(d["paths"]["exp"]), 46)
        self.assertTrue(d["explain"]["headline"])
        with self.assertRaises(ApiError):
            p.cell_detail("F6", "M06")  # rural post has no cold chain -> not stocked

    def test_advance_30_days_stays_consistent(self):
        p = Platform(profile="network", seed=5)
        p.approve_all("all", "ok", "tester")
        p.advance(30)
        s = p.snapshot()
        self.assertEqual(s["meta"]["day_count"], 30)
        for c in p.state["cells"].values():
            self.assertTrue(all(b["qty"] > 0 and b["exp"] >= p.state["today"] for b in c["batches"]))


class ApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.httpd, cls.platform = serve("127.0.0.1", 0, None)
        cls.port = cls.httpd.server_address[1]
        cls.t = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.t.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()

    def call(self, method, path, body=None):
        req = urllib.request.Request("http://127.0.0.1:%d%s" % (self.port, path), method=method,
                                     data=None if body is None else json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    def test_snapshot_and_static(self):
        st, body = self.call("GET", "/api/snapshot")
        self.assertEqual(st, 200)
        self.assertIn("grid", json.loads(body))
        st, body = self.call("GET", "/")
        self.assertEqual(st, 200)

    def test_errors_are_json(self):
        st, body = self.call("POST", "/api/scenario", {"demand_mult": 99})
        self.assertEqual(st, 400)
        self.assertIn("error", json.loads(body))
        st, _ = self.call("GET", "/api/nope")
        self.assertEqual(st, 404)
        st, _ = self.call("GET", "/../../etc/passwd")
        self.assertEqual(st, 404)
        st, _ = self.call("GET", "/api/cell?f=%27&m=x")
        self.assertEqual(st, 400)

    def test_flow(self):
        self.call("POST", "/api/reset", {"profile": "brief", "seed": 3})
        _, body = self.call("GET", "/api/snapshot")
        s = json.loads(body)
        pid = s["transfers"][0]["id"]
        st, _ = self.call("POST", "/api/transfers/%s/approve" % pid, {"by": "Dr. Rao"})
        self.assertEqual(st, 200)
        st, _ = self.call("POST", "/api/advance", {"days": 2})
        self.assertEqual(st, 200)
        st, body = self.call("GET", "/api/export/inventory.csv")
        self.assertIn(b"facility,medicine", body)




class SecurityAndEdgeCaseTests(unittest.TestCase):
    def test_zero_demand_and_short_history_edge_cases(self):
        fc_zero = forecast([0] * 30, 700, 14)
        self.assertEqual(fc_zero["rate"], 0.0)
        self.assertIsNone(fc_zero["acc"])
        res = simulate([(10, 5, "b1")], [], fc_zero["cum"], 14)
        self.assertIsNone(res["stockout"])
        self.assertEqual(res["wasted_total"], 10.0)

    def test_csv_injection_and_malformed_batch_blocked(self):
        p = Platform(profile="brief", seed=3)
        with self.assertRaises(ApiError):
            p.import_csv("facility,medicine,batch,qty,expiry\nFA,MX,=CMD|' /C calc'!A0,5,2027-01-01\n", "")
        with self.assertRaises(ApiError):
            p.import_csv("facility,medicine,batch,qty,expiry\nFA,MX,B1,-10,2027-01-01\n", "")

    def test_cold_chain_facilities_respected(self):
        p = Platform(profile="network", seed=7)
        s = p.snapshot()
        self.assertNotIn("F2|M06", s["grid"])
        self.assertNotIn("F6|M06", s["grid"])
        for t in s["transfers"]:
            if any(ln["cold"] for ln in t["lines"]):
                to_fac = next(f for f in s["facilities"] if f["id"] == t["to"])
                self.assertTrue(to_fac["cold_chain"])


class SecurityHeaderAndCsrfApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.httpd, cls.platform = serve("127.0.0.1", 0, None)
        cls.port = cls.httpd.server_address[1]
        cls.t = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.t.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()

    def test_security_headers_and_csrf_block(self):
        with urllib.request.urlopen("http://127.0.0.1:%d/" % self.port) as r:
            self.assertEqual(r.headers.get("X-Frame-Options"), "DENY")
            self.assertEqual(r.headers.get("X-Content-Type-Options"), "nosniff")
            self.assertIn("default-src 'self'", r.headers.get("Content-Security-Policy", ""))

        req = urllib.request.Request(
            "http://127.0.0.1:%d/api/advance" % self.port,
            method="POST",
            data=json.dumps({"days": 1}).encode(),
            headers={"Content-Type": "application/json", "Sec-Fetch-Site": "cross-site"},
        )
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.urlopen(req)
        self.assertEqual(cm.exception.code, 403)


if __name__ == "__main__":
    unittest.main()
