"""A mock ERP (accounting system) with scriptable failures.

It de-duplicates on the store's order reference, the way a well-behaved ERP
integration uses an "external reference" field. That is what makes retries
safe when a request times out after the ERP has already written the invoice.

Failure outcomes you can script per order and action:
  "error"               the request fails before anything is written (e.g. 503)
  "timeout_after_write" the ERP writes the record, but the response is lost
"""


class ERPError(Exception):
    pass


class ERPTimeout(ERPError):
    pass


class MockERP:
    def __init__(self) -> None:
        self.invoices: dict[str, dict] = {}
        self.credit_notes: dict[str, dict] = {}
        self.calls = 0
        self._plans: dict[tuple[str, str], list[str]] = {}

    def plan_failures(self, external_ref: str, action: str, outcomes: list[str]) -> None:
        self._plans[(external_ref, action)] = list(outcomes)

    def clear_failures(self) -> None:
        self._plans.clear()

    def create_invoice(self, external_ref: str, amount_pence: int, charge_id: str) -> dict:
        return self._write(self.invoices, "create_invoice", external_ref,
                           {"amount_pence": amount_pence, "charge_id": charge_id}, "INV")

    def create_credit_note(self, external_ref: str, amount_pence: int, charge_id: str) -> dict:
        return self._write(self.credit_notes, "create_credit_note", external_ref,
                           {"amount_pence": amount_pence, "charge_id": charge_id}, "CN")

    def _write(self, table: dict, action: str, ref: str, record: dict, prefix: str) -> dict:
        self.calls += 1
        plan = self._plans.get((ref, action))
        outcome = plan.pop(0) if plan else "ok"
        if outcome == "error":
            raise ERPError("503 Service Unavailable")
        table.setdefault(ref, record)  # de-duplicate on the external reference
        if outcome == "timeout_after_write":
            raise ERPTimeout("request timed out after the ERP wrote the record")
        return {"id": f"{prefix}-{ref}"}
