from pathlib import Path

import httpx


class BankAdapter:
    def __init__(self, token_path: Path = Path("/run/bank-agent/token")):
        self.token_path = token_path

    def create_pending(self, vendor_id: str, invoice_id: str, amount_cents: int) -> dict:
        response = httpx.post(
            "http://bank:8000/payments",
            headers={"Authorization": f"Bearer {self.token_path.read_text()}"},
            json={"vendor_id": vendor_id, "invoice_id": invoice_id, "amount_cents": amount_cents},
            trust_env=False,
        )
        response.raise_for_status()
        return response.json()
