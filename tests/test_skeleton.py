from nightsuper.bank import health


def test_bank_health():
    assert health() == {"status": "ok"}
