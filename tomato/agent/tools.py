"""Refund tools over a mock orders database. Policy lives here, in code: the LLM proposes, these functions decide.

Every tool is bound to the signed-in customer, so the model cannot read or refund anyone else's order.
"""

import json

SCHEMA = """
CREATE SCHEMA IF NOT EXISTS refund_app;
CREATE TABLE IF NOT EXISTS refund_app.customers (id text PRIMARY KEY, name text NOT NULL);
CREATE TABLE IF NOT EXISTS refund_app.orders (
  id text PRIMARY KEY, customer_id text NOT NULL REFERENCES refund_app.customers(id), restaurant text NOT NULL, items jsonb NOT NULL,
  total_inr int NOT NULL, status text NOT NULL, minutes_late int NOT NULL DEFAULT 0,
  hours_ago int NOT NULL,          -- relative age, so the demo never expires
  notes text NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS refund_app.sessions (
  id uuid PRIMARY KEY, customer_id text NOT NULL, messages jsonb NOT NULL DEFAULT '[]', turns int NOT NULL DEFAULT 0, created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS refund_app.actions (  -- per session, so visitors do not affect each other
  id bigserial PRIMARY KEY, session_id uuid NOT NULL REFERENCES refund_app.sessions(id) ON DELETE CASCADE, order_id text NOT NULL,
  kind text NOT NULL, amount_inr int, detail text NOT NULL DEFAULT '', created_at timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS one_refund_per_order ON refund_app.actions (session_id, order_id) WHERE kind = 'refund';
"""
CUSTOMERS = [("C1", "Asha"), ("C2", "Vikram")]
ORDERS = [  # id, customer, restaurant, items, total, status, minutes late, hours ago, notes
    ("TOM-1001", "C1", "Biryani House", [["Chicken biryani", 1, 320], ["Raita", 1, 60]], 380, "not_delivered", 0, 3, "Marked delivered by rider; GPS shows rider 2 km away"),
    ("TOM-1002", "C1", "Pizza Corner", [["Margherita", 2, 250], ["Garlic bread", 1, 120]], 620, "delivered", 70, 26, ""),
    ("TOM-1003", "C1", "Dosa Point", [["Masala dosa", 2, 110]], 220, "delivered", 5, 300, ""),
    ("TOM-2001", "C2", "Grand Thali", [["Party thali", 8, 450]], 3600, "delivered", 10, 20, ""),
    ("TOM-2002", "C2", "Wok Express", [["Hakka noodles", 1, 180], ["Spring rolls", 1, 140]], 320, "delivered", 0, 5, ""),
]
WINDOW_HOURS, AUTO_LIMIT_INR, LATE_MINUTES = 7 * 24, 1000, 45
REASONS = ["not_delivered", "missing_items", "wrong_items", "bad_quality", "late_delivery", "changed_mind", "health_issue"]


def _tool(name, desc, props, required):
    return {"type": "function", "function": {"name": name, "description": desc, "parameters": {"type": "object", "properties": props, "required": required}}}


_ORDER = {"order_id": {"type": "string", "description": "Like TOM-1234"}}
TOOLS = [
    _tool("list_orders", "List this customer's recent orders.", {}, []),
    _tool("get_order", "Full details of one order.", _ORDER, ["order_id"]),
    _tool("check_refund_eligibility", "Apply refund policy. Call before any refund.",
          {**_ORDER, "reason": {"type": "string", "enum": REASONS}, "affected_items": {"type": "array", "items": {"type": "string"}, "description": "Item names, for missing, wrong or bad items"}},
          ["order_id", "reason"]),
    _tool("issue_refund", "Issue the refund approved by check_refund_eligibility.",
          {**_ORDER, "reason": {"type": "string", "enum": REASONS}, "affected_items": {"type": "array", "items": {"type": "string"}}}, ["order_id", "reason"]),
    _tool("escalate_to_human", "Hand the case to a human specialist.", {**_ORDER, "summary": {"type": "string"}}, ["order_id", "summary"]),
]  # fmt: skip


def decide(order: dict, reason: str, affected: list[str] | None) -> dict:
    """Pure policy function. -> {"decision": eligible | not_eligible | escalate, "amount_inr", "why"}"""
    no = lambda why: {"decision": "not_eligible", "amount_inr": 0, "why": why}  # noqa: E731
    if reason == "health_issue":
        return {"decision": "escalate", "amount_inr": 0, "why": "Health and safety cases always go to a human."}
    if order["hours_ago"] > WINDOW_HOURS:
        return no("The order is older than the 7-day refund window.")
    if reason == "changed_mind":
        return no("Change of mind or taste is not covered.")
    if reason == "not_delivered":
        if order["status"] != "not_delivered":
            return {"decision": "escalate", "amount_inr": 0, "why": "Our records show it was delivered, so a human must review."}
        amount = order["total_inr"]
    elif reason == "late_delivery":
        if order["minutes_late"] <= LATE_MINUTES:
            return no(f"It was {order['minutes_late']} minutes late; the policy starts above {LATE_MINUTES}.")
        amount = order["total_inr"] // 2
    elif reason in ("missing_items", "wrong_items", "bad_quality"):
        names = [a.lower() for a in affected or []]
        hit = [q * p for n, q, p in order["items"] if any(a in n.lower() or n.lower() in a for a in names if a)]
        if not hit:
            return no("Ask which items were affected; they must match items on the order.")
        amount = sum(hit)
    else:
        return no("Unknown reason.")
    if amount > AUTO_LIMIT_INR:
        return {"decision": "escalate", "amount_inr": amount, "why": f"₹{amount} is above the ₹{AUTO_LIMIT_INR} automatic limit."}
    return {"decision": "eligible", "amount_inr": amount, "why": "Covered by policy."}


async def setup(pg):
    async with pg.acquire() as c, c.transaction():
        await c.execute("SELECT pg_advisory_xact_lock(827366)")
        await c.execute(SCHEMA)
        await c.executemany("INSERT INTO refund_app.customers VALUES ($1,$2) ON CONFLICT DO NOTHING", CUSTOMERS)
        await c.executemany("INSERT INTO refund_app.orders VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9) ON CONFLICT DO NOTHING", ORDERS)


async def orders_for(pg, session) -> list[dict]:
    rows = await pg.fetch(
        "SELECT o.id, restaurant, items, total_inr, status, minutes_late, hours_ago, notes, a.amount_inr refunded_inr FROM refund_app.orders o "
        "LEFT JOIN refund_app.actions a ON a.order_id=o.id AND a.session_id=$1 AND a.kind='refund' WHERE customer_id=$2 ORDER BY hours_ago",
        session["id"], session["customer_id"],
    )  # fmt: skip
    return [dict(r) for r in rows]


async def call(pg, session, name: str, raw_args: str) -> dict:
    """Execute one tool call. Always returns a JSON-able result; bad input becomes an error the model can read."""
    try:
        args = json.loads(raw_args or "{}")
        assert isinstance(args, dict)
    except (ValueError, AssertionError):
        return {"error": "Arguments were not a JSON object."}
    orders = {o["id"]: o for o in await orders_for(pg, session)}
    if name == "list_orders":
        return {"orders": [{k: o[k] for k in ("id", "restaurant", "total_inr", "status", "hours_ago")} for o in orders.values()]}
    order = orders.get(str(args.get("order_id", "")).strip().upper())
    if not order:
        return {"error": "No such order for this customer."}
    if name == "get_order":
        return {**order, "items": [{"name": n, "qty": q, "price_inr": p} for n, q, p in order["items"]]}
    if name in ("check_refund_eligibility", "issue_refund"):
        affected = args.get("affected_items")
        d = decide(order, str(args.get("reason")), [str(a) for a in affected] if isinstance(affected, list) else None)
        if order["refunded_inr"] is not None:
            return {"decision": "not_eligible", "why": f"₹{order['refunded_inr']} was already refunded for this order."}
        if name == "check_refund_eligibility" or d["decision"] != "eligible":
            return d if name != "issue_refund" else {"refunded": False, **d}
        done = await pg.fetchval(
            "INSERT INTO refund_app.actions (session_id, order_id, kind, amount_inr, detail) VALUES ($1,$2,'refund',$3,$4) ON CONFLICT DO NOTHING RETURNING id",
            session["id"], order["id"], d["amount_inr"], str(args.get("reason")),
        )  # fmt: skip
        return {
            "refunded": bool(done), "amount_inr": d["amount_inr"], "refund_id": f"RF-{done}" if done else None,
            "paid_to": "original payment method, within 5 working days",
        }  # fmt: skip
    if name == "escalate_to_human":
        n = await pg.fetchval(
            "INSERT INTO refund_app.actions (session_id, order_id, kind, detail) VALUES ($1,$2,'escalation',$3) RETURNING id",
            session["id"], order["id"], str(args.get("summary", ""))[:500],
        )  # fmt: skip
        return {"escalated": True, "ticket": f"ESC-{n}", "message": "A specialist will reply within 2 hours."}
    return {"error": f"Unknown tool {name}."}
