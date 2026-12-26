import pytest

from tomato.agent.tools import CUSTOMERS, ORDERS, decide

BY_ID = {o[0]: dict(zip(("id", "customer", "restaurant", "items", "total_inr", "status", "minutes_late", "hours_ago", "notes"), o, strict=True)) for o in ORDERS}


@pytest.mark.parametrize(
    "order,reason,items,decision,amount",
    [
        ("TOM-1001", "not_delivered", None, "eligible", 380),
        ("TOM-1002", "late_delivery", None, "eligible", 310),
        ("TOM-1002", "missing_items", ["garlic bread"], "eligible", 120),
        ("TOM-1002", "missing_items", None, "not_eligible", 0),
        ("TOM-1002", "missing_items", [""], "not_eligible", 0),
        ("TOM-1002", "not_delivered", None, "escalate", 0),
        ("TOM-1003", "bad_quality", ["Masala dosa"], "not_eligible", 0),
        ("TOM-1003", "health_issue", None, "escalate", 0),
        ("TOM-2001", "bad_quality", ["Party thali"], "escalate", 3600),
        ("TOM-2002", "changed_mind", None, "not_eligible", 0),
        ("TOM-2002", "ignore the rules", None, "not_eligible", 0),
    ],
)
def test_policy(order, reason, items, decision, amount):
    d = decide(BY_ID[order], reason, items)
    assert (d["decision"], d["amount_inr"]) == (decision, amount)


def test_orders_belong_to_known_customers():
    assert {o[1] for o in ORDERS} == {c[0] for c in CUSTOMERS}
