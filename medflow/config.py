"""Policy knobs and security/validation bounds for MedFlow.

Everything the planner assumes lives here so a pharmacy lead can inspect or
adjust policy parameters without touching algorithmic code.
"""

from typing import Dict

# Target service level (z-score of the normal distribution) by medicine criticality.
# 3 = life-saving (97.9 %), 2 = essential (95 %), 1 = routine (90 %)
SERVICE_Z: Dict[int, float] = {1: 1.28, 2: 1.64, 3: 2.05}

HORIZON: int = 90              # days simulated forward
REVIEW_DAYS: int = 14          # procurement review period
TRANSFER_COVER_EXTRA: int = 7  # transfers bridge supplier lead time + this many days

# Logistics
ROAD_FACTOR: float = 1.25        # straight-line km -> road km
KM_PER_DAY: float = 80.0         # effective inter-facility distance a consignment covers per day
TRUCK_L: float = 400.0           # ambient vehicle capacity per trip (litres)
COLD_BOX_L: float = 120.0        # cold-chain box capacity per trip (litres)
MAX_TRIPS: int = 2             # max dispatches per route per planning cycle
COST_PER_KM: float = 26.0        # INR / km
COLD_SURCHARGE: float = 1.8      # cold chain freight multiplier

# Procurement
EXPEDITE_PREMIUM: float = 0.15
EXPEDITE_LEAD_FACTOR: float = 0.5
SUPPLIER_SHELF_FRACTION: float = 0.8   # suppliers typically deliver with 80 % shelf life left

# Governance & Security
REJECT_DAYS: int = 3           # a rejected route is not re-proposed for this many days
MAX_CSV_ROWS: int = 50000      # upper bound on CSV rows to prevent resource exhaustion
MAX_ACTOR_LEN: int = 60        # max length for operator/approver name
MAX_AUDIT_ENTRIES: int = 200
MAX_EVENT_ENTRIES: int = 300

# Risk thresholds on the 0-100 risk score
RISK_CRITICAL: float = 55.0
RISK_WARNING: float = 28.0
RISK_WATCH: float = 10.0