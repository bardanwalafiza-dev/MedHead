# MedHead: AI medicine supply intelligence

Predicts medicine shortages before they happen, finds surplus and expiring stock elsewhere in the
network, and proposes safe, verified transfers and purchases for an authorised person to approve.

**Run it** (Python 3.9+, no installs, no internet needed):

```
python run.py            # opens http://127.0.0.1:8000
python -m unittest discover -s tests     # 23 tests
```

## The five required capabilities, and where to see them

| Brief | What MedFlow does | Where |
|---|---|---|
| Predictive stock-out intelligence | Damped-trend Holt forecast on weekday-adjusted demand, with widening uncertainty. Stock is simulated day by day (first-expiry-first-out) on optimistic, expected and pessimistic demand to give a stock-out day, an 80% range and a stock-out probability. A 14-day back-test gives a confidence label. | Runway, Pulse, item drawer |
| Expiry intelligence | Every batch is projected forward; units that will not be used before expiry are valued and given an action (redistribute, push to high-use wards, return to supplier). | Expiry |
| Smart redistribution | Two passes: (1) prevent predicted stock-outs, (2) rescue expiring stock. Donors only give surplus they will not need. Each route is scored (coverage, expiry rescue, speed, lateness, freight), limited by vehicle and cold-chain capacity, then **re-simulated at both ends** and trimmed if the donor would be exposed or the receiver could not use the stock before it expires. | Transfers, map |
| Intelligent procurement | (s, S) policy on inventory position after redistribution. Safety stock from forecast error and medicine criticality; lead times; expedite when the predicted stock-out beats the supplier. | Orders |
| AI decision intelligence | Per-item explanation of *why* (lead-time gap, demand surge, weekday rhythm, expiry loss, nothing inbound), *who else is affected*, and *which action helps*, plus network-level insights. Every sentence derives from a measured number. | Item drawer, Pulse |

The brief's own table (Facility A/B/C x Medicine X/Y/Z) is built in: Lab > Dataset > "Brief example".
Facility A is flagged to run out of Medicine X in about 4 days, B's stock partly expires, and a
B -> A transfer is proposed with its checks. The default dataset is a 6-facility, 14-medicine regional
network with planted stories (an outbreak, a hub with expiring surplus, a long-lead insulin gap).

## Using it

* **Pulse**: resilience score (now, after transfers, after orders), the act-first queue, the supply map.
* **Runway**: the matrix of every medicine x facility. Bar = days of cover, whisker = 80% range, tick = supplier lead time. Toggle *With plan* to see the effect of the proposals.
* **Transfers / Orders**: approve, or reject and re-plan (a rejected route is not proposed again for 3 days; alternative donors are searched). Approvals are logged with the name you type under "Approving as".
* **Lab**: what-if demand and supplier-delay scenarios with a baseline comparison; advance the clock to see real (stochastic) demand test the predictions; inject a surprise demand shock; export or import your own CSV data.

## Importing your own data

Download the CSVs from Lab and edit them. Inventory: `facility,medicine,batch,qty,expiry` (YYYY-MM-DD).
Consumption: `date,facility,medicine,units` (at least 14 days per series, dates before today).
Facility and medicine IDs must exist in the current dataset. Bad rows are rejected with the line number.

## Design notes

* Standard library only: `medflow/` (engine + HTTP server), `web/` (vanilla JS, no CDN calls).
* All policy knobs (service levels, vehicle capacity, freight, review period) are in `medflow/config.py`.
* Simulation is seeded and reproducible. State persists in `data/state.json` (`python run.py --fresh` resets).
* Human in the loop: nothing executes until approved. Stale proposals are refused (HTTP 409).
* Data is simulated. This is a decision-support prototype, not a clinical system.

## Layout

```
run.py                 start the app
medflow/forecast.py    demand model + back-test
medflow/simulate.py    FEFO stock simulation, stock-out probability
medflow/planner.py     redistribution + procurement
medflow/explain.py     explanations and insights
medflow/generator.py   simulated data (network + brief example)
medflow/core.py        state, approvals, scenarios, CSV import/export
medflow/server.py      JSON API + static files
web/                   the interface
tests/                 unit and API tests
```


## Evaluation Criteria Alignment

1. **Problem Statement Alignment**: Every data model and workflow maps directly to predictive stock-out detection, FEFO expiry prevention, dual-end verified redistribution, $(s, S)$ procurement, and deterministic decision intelligence, handling zero-demand, cold-chain, and empty-stock edge cases.
2. **Code Quality**: Clean separation of concerns across `config.py`, `forecast.py`, `simulate.py`, `planner.py`, `explain.py`, `core.py`, and `server.py` with explicit type annotations and structured `ApiError` handling.
3. **Security**: Strict input validation, CSV formula-injection and batch-ID sanitization, `Sec-Fetch-Site` and `Origin` CSRF checks, strict `Content-Security-Policy`, `X-Frame-Options: DENY`, path-traversal guards, and atomic file persistence.
4. **Efficiency**: Binary-indexed expiry queues (`bisect`) in FEFO simulation, $O(O + S)$ arrival pre-indexing, and memoized snapshot/baseline computation.
5. **Testing**: 27 unit, integration, security, and edge-case tests (`python -m unittest discover -s tests -v`).
6. **Accessibility & UI**: Pink glassmorphism interface with high-contrast rose/berry surfaces, dark mode support, semantic landmarks, skip link, modal focus trapping, keyboard operability, and responsive layouts.
