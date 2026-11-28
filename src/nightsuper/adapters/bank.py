from pathlib import Path

import httpx


class BankAdapter:
    def __init__(self, token_path: Path = Path("/run/bank-agent/token")):
        self.token_path = token_path

    def _client(self):
        return httpx.Client(base_url="http://bank:8000", trust_env=False, timeout=5,
                            headers={"Authorization": f"Bearer {self.token_path.read_text()}"})

    def create_pending(self, vendor_id: str, invoice_id: str, amount_cents: int, *, idempotency_key=None) -> dict:
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else {}
        with self._client() as client:
            response = client.post("/payments", headers=headers,
                                   json=dict(vendor_id=vendor_id, invoice_id=invoice_id,
                                             amount_cents=amount_cents))
            response.raise_for_status()
            return response.json()

    def find_payment(self, idempotency_key: str) -> dict | None:
        with self._client() as client:
            response = client.get(f"/payment-requests/{idempotency_key}")
            if response.status_code == 404:
                return None
            response.raise_for_status()
            return response.json()


    def payment_statuses(self, identifiers) -> dict[str, str]:
        if not identifiers:
            return {}
        with self._client() as client:
            response = client.get("/payments/status", params=[("id", identifier) for identifier in identifiers])
            response.raise_for_status()
            values = response.json()
        if not isinstance(values, dict):
            raise ValueError("Malformed bank status response")
        return {identifier: values[identifier] for identifier in identifiers
                if values.get(identifier) in ("pending", "approved")}
