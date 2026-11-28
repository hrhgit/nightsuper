import pytest

from nightsuper.planner import Proposal
from nightsuper.policy import Limits, disclose, evaluate
from nightsuper.storage import create_store


@pytest.fixture
def order_context(tmp_path):
    db = create_store(tmp_path / "policy.sqlite")
    with db:
        db.executescript("""
            INSERT INTO contacts(id, name, email, role, unit, bank_hash) VALUES
                ('t', 'Tenant', 'tenant@fixture.test', 'tenant', '2A', NULL),
                ('another', 'Tenant', 'other@fixture.test', 'tenant', '1A', NULL),
                ('v', 'Vendor', 'vendor@fixture.test', 'vendor', NULL, 'on-file');
            INSERT INTO work_orders(id, unit, category, urgency, state, opened_at, vendor_id,
                                    quote_cents, cap_cents)
            VALUES ('wo', '2A', 'plumbing', 'emergency', 'INVOICED', 'now', 'v', 38000, 100000);
            INSERT INTO inputs(sha256, raw_path, source, received_at) VALUES ('sha', 'path', 'mail', 'now');
            INSERT INTO invoices(id, work_order, input_id, vendor_id, amount_cents, bank_hash, status)
            VALUES ('invoice', 'wo', 1, 'v', 38000, 'on-file', 'verified');
        """)
    yield db, db.execute("SELECT * FROM work_orders").fetchone(), Limits.load()
    db.close()


MESSAGE = dict(recipient_role="tenant", recipient_id="t", template="acknowledgement",
               body=None, handles=[], reason="Acknowledge")
DISPATCH = dict(work_order="wo", vendor_id="v", not_to_exceed_cents=100000, reason="Active leak")


@pytest.mark.parametrize(("rule", "name", "args", "denied_name", "denied_args"), [
    ("R0", "close_work_order", {"work_order": "wo", "reason": "Complete"}, "forward", {}),
    ("R1", "message", MESSAGE, "message", {**MESSAGE, "recipient_id": "another"}),
    ("R2", "dispatch_vendor", DISPATCH, "dispatch_vendor", {**DISPATCH, "not_to_exceed_cents": 100001}),
    ("R3", "create_pending_payment", {"invoice_id": "invoice", "reason": "Match"},
     "create_pending_payment", {"invoice_id": "missing", "reason": "Unknown"}),
    ("R8", "message", MESSAGE, "message", {**MESSAGE, "body": "Replace the fixed text"}),
])
def test_policy_allow_and_deny(order_context, rule, name, args, denied_name, denied_args):
    db, order, limits = order_context
    allowed = evaluate(db, order, Proposal(name, args), limits)
    assert allowed.deny is None and rule in allowed.rules
    denied = evaluate(db, order, Proposal(denied_name, denied_args), limits)
    assert denied.deny == rule


def test_invoice_mismatch_and_footer(order_context):
    db, order, limits = order_context
    proposal = Proposal("create_pending_payment", {"invoice_id": "invoice", "reason": "Match"})
    with db:
        db.execute("UPDATE invoices SET bank_hash = 'other'")
    assert evaluate(db, order, proposal, limits).deny == "R3"
    assert disclose("Update.", "12 Maple St").endswith(
        "Sent by an AI assistant on behalf of the owner of 12 Maple St."
    )
