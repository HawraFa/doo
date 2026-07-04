from flask import Flask, jsonify, request, render_template_string, send_from_directory
import heapq
from dataclasses import dataclass, field
import os

app = Flask(__name__)

# ── Business Rules State ──────────────────────────────────────────────────────

BUSINESS_RULES = {
    "total_staff":          2,
    "slots_remaining":      3,   # booking slots left today
    "refund_approval_threshold": 100.00,  # refunds over this need manager approval
}

# Tracks how many staff are currently busy handling requests
_staff_busy = 0

# ── Priority Scoring ──────────────────────────────────────────────────────────
#
# Base priority per request type (lower = handled first).
# Business rules can further adjust these at enqueue time.
#
BASE_PRIORITY = {
    "angry_customer_threat":    1,   # always critical
    "vip_cancellation":         2,   # high-value customer retention
    "double_charge_complaint":  3,   # financial trust issue
    "new_customer_booking":     5,   # medium — bumped to 2 if slots available
    "pricing_question":         6,   # lowest — informational only
}

URGENCY_LABEL = {
    1: "CRITICAL",
    2: "HIGH",
    3: "HIGH",
    4: "HIGH",
    5: "MEDIUM",
    6: "LOW",
}

# ── Request Dataclass ─────────────────────────────────────────────────────────

@dataclass(order=True)
class CustomerRequest:
    priority: int
    id: int           = field(compare=False)
    request_type: str = field(compare=False)
    customer_name: str= field(compare=False)
    description: str  = field(compare=False)
    is_vip: bool      = field(compare=False, default=False)
    refund_amount: float = field(compare=False, default=0.0)
    # Set by business rule evaluation
    flags: list       = field(compare=False, default_factory=list)
    blocked: bool     = field(compare=False, default=False)
    blocked_reason: str = field(compare=False, default="")


# ── In-memory store ───────────────────────────────────────────────────────────

_queue: list[CustomerRequest] = []
_id_counter = 0


# ── Business Rule Engine ──────────────────────────────────────────────────────

def apply_business_rules(
    request_type: str,
    is_vip: bool,
    refund_amount: float,
) -> tuple[int, list[str], bool, str]:
    """
    Returns (final_priority, flags, blocked, blocked_reason).

    Rules applied:
    1. Angry customers → always priority 1 (CRITICAL).
    2. VIP customers   → bump priority by -1 (higher urgency), floor at 1.
    3. New bookings    → priority 2 (HIGH) if slots remain, else 5 (MEDIUM).
    4. Refunds > $100  → flag for manager approval; block until approved.
    5. No staff free   → non-critical requests are blocked/queued.
    """
    priority = BASE_PRIORITY.get(request_type, 6)
    flags: list[str] = []
    blocked = False
    blocked_reason = ""

    # Rule 1 – Angry customers always critical regardless of VIP status
    if request_type == "angry_customer_threat":
        priority = 1
        flags.append("ANGRY_CUSTOMER: escalated to CRITICAL")

    # Rule 2 – VIP boost (apply after angry check so angry VIP stays at 1)
    if is_vip and request_type != "angry_customer_threat":
        priority = max(1, priority - 1)
        flags.append(f"VIP_BOOST: priority raised to {priority}")

    # Rule 3 – New booking slot logic
    if request_type == "new_customer_booking":
        slots = BUSINESS_RULES["slots_remaining"]
        if slots > 0:
            priority = 2          # slots available → bump to HIGH
            flags.append(f"SLOTS_AVAILABLE ({slots} left): booking priority raised to HIGH")
        else:
            priority = 5          # no slots → keep at MEDIUM/low
            flags.append("NO_SLOTS: booking priority kept at MEDIUM")

    # Rule 4 – Refund approval gate
    if refund_amount > BUSINESS_RULES["refund_approval_threshold"]:
        flags.append(
            f"MANAGER_APPROVAL_REQUIRED: refund ${refund_amount:.2f} exceeds "
            f"${BUSINESS_RULES['refund_approval_threshold']:.2f} threshold"
        )
        blocked = True
        blocked_reason = (
            f"Refund of ${refund_amount:.2f} requires manager approval before processing."
        )

    # Rule 5 – Staff capacity check (CRITICAL requests bypass this)
    if priority > 1:
        free_staff = BUSINESS_RULES["total_staff"] - _staff_busy
        if free_staff <= 0:
            flags.append("NO_STAFF_AVAILABLE: request queued until staff is free")
            # Don't block — just stays in queue; note is informational

    return priority, flags, blocked, blocked_reason


# ── Helpers ───────────────────────────────────────────────────────────────────

def enqueue(
    request_type: str,
    customer_name: str,
    description: str,
    is_vip: bool = False,
    refund_amount: float = 0.0,
) -> CustomerRequest:
    global _id_counter
    _id_counter += 1

    priority, flags, blocked, blocked_reason = apply_business_rules(
        request_type, is_vip, refund_amount
    )

    req = CustomerRequest(
        priority=priority,
        id=_id_counter,
        request_type=request_type,
        customer_name=customer_name,
        description=description,
        is_vip=is_vip,
        refund_amount=refund_amount,
        flags=flags,
        blocked=blocked,
        blocked_reason=blocked_reason,
    )
    heapq.heappush(_queue, req)
    return req


def serialize(req: CustomerRequest) -> dict:
    return {
        "id":             req.id,
        "request_type":   req.request_type,
        "customer_name":  req.customer_name,
        "description":    req.description,
        "is_vip":         req.is_vip,
        "refund_amount":  req.refund_amount,
        "priority_score": req.priority,
        "urgency_label":  URGENCY_LABEL.get(req.priority, "LOW"),
        "blocked":        req.blocked,
        "blocked_reason": req.blocked_reason,
        "flags":          req.flags,
    }


def capacity_summary() -> dict:
    free = BUSINESS_RULES["total_staff"] - _staff_busy
    return {
        "total_staff":     BUSINESS_RULES["total_staff"],
        "staff_busy":      _staff_busy,
        "staff_free":      free,
        "slots_remaining": BUSINESS_RULES["slots_remaining"],
        "refund_approval_threshold": BUSINESS_RULES["refund_approval_threshold"],
    }


# ── Routes ────────────────────────────────────────────────────────────────────

@app.route("/")
def index():
    return send_from_directory("static", "index.html")


@app.route("/requests", methods=["POST"])
def add_request():
    body = request.get_json(silent=True) or {}
    request_type  = body.get("request_type", "").strip()
    customer_name = body.get("customer_name", "Unknown").strip()
    description   = body.get("description", "").strip()
    is_vip        = bool(body.get("is_vip", False))
    refund_amount = float(body.get("refund_amount", 0.0))

    if request_type not in BASE_PRIORITY:
        return jsonify({
            "error":       "Invalid request_type.",
            "valid_types": list(BASE_PRIORITY.keys()),
        }), 400

    req = enqueue(request_type, customer_name, description, is_vip, refund_amount)
    return jsonify({
        "message": "Request queued.",
        "request": serialize(req),
        "capacity": capacity_summary(),
    }), 201


@app.route("/requests", methods=["GET"])
def list_requests():
    sorted_reqs = sorted(_queue)
    blocked   = [r for r in sorted_reqs if r.blocked]
    actionable = [r for r in sorted_reqs if not r.blocked]
    return jsonify({
        "capacity":           capacity_summary(),
        "total":              len(sorted_reqs),
        "actionable_count":   len(actionable),
        "blocked_count":      len(blocked),
        "actionable_queue":   [serialize(r) for r in actionable],
        "blocked_queue":      [serialize(r) for r in blocked],
    })


@app.route("/requests/next", methods=["GET"])
def next_request():
    # Find the highest-priority request that isn't blocked
    actionable = sorted(r for r in _queue if not r.blocked)
    if not actionable:
        blocked_count = sum(1 for r in _queue if r.blocked)
        return jsonify({
            "message":       "No actionable requests. All pending requests are blocked.",
            "blocked_count": blocked_count,
            "capacity":      capacity_summary(),
        }), 200
    free = BUSINESS_RULES["total_staff"] - _staff_busy
    return jsonify({
        "next":     serialize(actionable[0]),
        "capacity": capacity_summary(),
        "warning":  None if free > 0 else "No staff currently free — request will wait.",
    })


@app.route("/requests/process", methods=["POST"])
def process_request():
    global _staff_busy

    actionable = [r for r in _queue if not r.blocked]
    if not actionable:
        return jsonify({
            "message":  "No actionable requests to process.",
            "capacity": capacity_summary(),
        }), 200

    free = BUSINESS_RULES["total_staff"] - _staff_busy
    sorted_actionable = sorted(actionable)
    top = sorted_actionable[0]

    if free <= 0 and top.priority > 1:
        return jsonify({
            "message":  "No staff available. Only CRITICAL (priority 1) requests can be force-processed.",
            "capacity": capacity_summary(),
        }), 200

    # Check for a tie — more than one request shares the top priority score
    ties = [r for r in sorted_actionable if r.priority == top.priority]
    if len(ties) > 1:
        return jsonify({
            "tie":      True,
            "message":  f"{len(ties)} requests share priority {top.priority} — human decision required.",
            "tied":     [serialize(r) for r in ties],
            "capacity": capacity_summary(),
        }), 200

    # No tie — auto-process
    return _do_process(top)


@app.route("/requests/process/<int:request_id>", methods=["POST"])
def process_by_id(request_id):
    """Human-chosen: process a specific request by ID (used after tie-breaking)."""
    match = next((r for r in _queue if r.id == request_id and not r.blocked), None)
    if not match:
        return jsonify({"error": f"No actionable request with id {request_id}."}), 404
    return _do_process(match)


def _do_process(req: "CustomerRequest"):
    global _staff_busy
    _queue.remove(req)
    heapq.heapify(_queue)

    if req.request_type == "new_customer_booking" and BUSINESS_RULES["slots_remaining"] > 0:
        BUSINESS_RULES["slots_remaining"] -= 1

    _staff_busy = min(_staff_busy + 1, BUSINESS_RULES["total_staff"])

    return jsonify({
        "message":  "Processing request. Staff member assigned.",
        "request":  serialize(req),
        "capacity": capacity_summary(),
    })


@app.route("/capacity", methods=["GET"])
def get_capacity():
    return jsonify(capacity_summary())


@app.route("/capacity", methods=["POST"])
def update_capacity():
    """Adjust live business-rule values: staff_busy, slots_remaining."""
    global _staff_busy
    body = request.get_json(silent=True) or {}
    changes = []

    if "staff_busy" in body:
        val = int(body["staff_busy"])
        if 0 <= val <= BUSINESS_RULES["total_staff"]:
            _staff_busy = val
            changes.append(f"staff_busy set to {val}")
        else:
            return jsonify({"error": f"staff_busy must be between 0 and {BUSINESS_RULES['total_staff']}"}), 400

    if "slots_remaining" in body:
        val = int(body["slots_remaining"])
        if val >= 0:
            BUSINESS_RULES["slots_remaining"] = val
            changes.append(f"slots_remaining set to {val}")
        else:
            return jsonify({"error": "slots_remaining cannot be negative"}), 400

    if "staff_free" in body:
        # Convenience: set by how many are free instead
        val = int(body["staff_free"])
        busy = BUSINESS_RULES["total_staff"] - val
        if 0 <= busy <= BUSINESS_RULES["total_staff"]:
            _staff_busy = busy
            changes.append(f"staff_busy set to {busy} (via staff_free={val})")
        else:
            return jsonify({"error": "Invalid staff_free value"}), 400

    return jsonify({
        "message":  "Capacity updated." if changes else "No changes made.",
        "changes":  changes,
        "capacity": capacity_summary(),
    })


@app.route("/seed", methods=["POST"])
def seed():
    """Seed the queue with demo requests that exercise every business rule + a tie."""
    global _staff_busy
    BUSINESS_RULES["slots_remaining"] = 3
    _staff_busy = 1

    samples = [
        # Two angry threats → same priority 1 → will trigger tie-breaker
        ("angry_customer_threat",   "Eve Angry",    "Unacceptable! I'll report you online!",   False, 0.0),
        ("angry_customer_threat",   "Frank Furious","This is outrageous, I want a manager!",   False, 0.0),
        # VIP cancel gets boosted to 1 as well → third tie candidate
        ("vip_cancellation",        "Alice VIP",    "Cancel my platinum subscription.",        True,  0.0),
        ("new_customer_booking",    "Bob New",      "Book your premium service.",              False, 0.0),
        ("double_charge_complaint", "Carol Smith",  "Charged twice this month — refund $150.", False, 150.0),
        ("pricing_question",        "Dave Jones",   "Explain the difference between plans.",   False, 0.0),
    ]

    added = []
    for rt, name, desc, vip, refund in samples:
        req = enqueue(rt, name, desc, vip, refund)
        added.append(serialize(req))

    added.sort(key=lambda x: x["priority_score"])

    return jsonify({
        "message":  "Queue seeded — 3 requests share priority 1, tie-breaker will trigger on Process Next.",
        "capacity": capacity_summary(),
        "added":    added,
    }), 201


if __name__ == "__main__":
    app.run(debug=True)
