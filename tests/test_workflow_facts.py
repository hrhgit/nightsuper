from nightsuper.workflow import verified_invoice_fields


def test_verified_invoice_hides_reader_category():
    field = {"description": "$T4", "message_kind": "invoice", "issue_category": "appliance",
             "amount_cents": 16000, "sender_id": "vendor-electric"}
    safe = verified_invoice_fields(field)
    assert "issue_category" not in safe
    assert safe["invoice_check"] == "verified_by_code"
    assert safe["amount_cents"] == 16000 and safe["sender_id"] == "vendor-electric"
    assert field["issue_category"] == "appliance"
