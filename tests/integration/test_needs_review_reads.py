"""The needs-review list: a 0.00 purchase, and a vendor that is a label.

Both are read from what is stored, with no re-read: a receipt already
stored joins the list as soon as the code that lists it runs. Every
receipt here is made up.
"""

from __future__ import annotations

import uuid
from datetime import date
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import pytest

from receipt_index.repository import count_receipts, insert_receipt, search_receipts
from receipt_index.store import LocalEvidenceStore, pdf_path_for, store_rendition

if TYPE_CHECKING:
    from pathlib import Path

    import psycopg

    from receipt_index.models import Receipt

    Conn = psycopg.Connection[dict[str, Any]]


def _receipt(
    conn: Conn,
    tmp_path: Path,
    *,
    vendor: str = "Acme Parking (U.S.), LLC",
    amount: str = "30.00",
    paid: str | None = "30.00",
    kind: str = "purchase",
    manual: list[str] | None = None,
) -> Receipt:
    stored = store_rendition(
        LocalEvidenceStore(tmp_path),
        f"%PDF-1.4 not really a pdf {uuid.uuid4().hex}".encode(),
        receipt_date=date(2026, 10, 27),
        vendor=vendor,
        amount=Decimal(amount),
    )
    receipt = insert_receipt(
        conn,
        source_id=f"<{uuid.uuid4().hex}@example.com>",
        source_type="imap",
        source_name="personal-email",
        vendor=vendor,
        amount=Decimal(amount),
        paid_amount=None if paid is None else Decimal(paid),
        currency="USD",
        receipt_date=date(2026, 10, 27),
        description=None,
        confidence=0.9,
        kind=kind,
        pdf_path=pdf_path_for(stored.ref),
        email_subject="Your receipt",
        email_sender="receipts@example.com",
        email_date=None,
    )
    if manual:
        conn.execute(
            "UPDATE receipt.receipts SET manual_fields = %s WHERE id = %s",
            (manual, receipt.id),
        )
        conn.commit()
    return receipt


def _listed(conn: Conn) -> set[uuid.UUID]:
    found = {r.id for r in search_receipts(conn, needs_review=True)}
    assert count_receipts(conn, needs_review=True) == len(found)
    conn.commit()
    return found


class TestZeroAmount:
    @pytest.mark.parametrize(
        ("amount", "paid"),
        [("0.00", "0.00"), ("0.00", None), ("25.00", "0.00")],
        ids=["even exchange", "unreadable total", "nothing charged"],
    )
    def test_a_zero_purchase_is_listed(
        self, pg_conn: Conn, tmp_path: Path, amount: str, paid: str | None
    ) -> None:
        receipt = _receipt(pg_conn, tmp_path, amount=amount, paid=paid)
        assert receipt.id in _listed(pg_conn)
        # The stored amount stays as read.
        assert receipt.effective_amount == Decimal("0.00")

    @pytest.mark.parametrize("manual", [["amount"], ["paid_amount"]])
    def test_a_zero_set_by_hand_is_not(
        self, pg_conn: Conn, tmp_path: Path, manual: list[str]
    ) -> None:
        receipt = _receipt(pg_conn, tmp_path, amount="0.00", paid="0.00", manual=manual)
        assert receipt.id not in _listed(pg_conn)

    @pytest.mark.parametrize("kind", ["refund", "credit"])
    def test_a_zero_refund_or_credit_is_not(
        self, pg_conn: Conn, tmp_path: Path, kind: str
    ) -> None:
        # All of it returned as store credit: 0 is the true figure.
        receipt = _receipt(pg_conn, tmp_path, amount="20.00", paid="0.00", kind=kind)
        assert receipt.id not in _listed(pg_conn)

    def test_a_paid_purchase_is_not(self, pg_conn: Conn, tmp_path: Path) -> None:
        receipt = _receipt(pg_conn, tmp_path)
        assert receipt.id not in _listed(pg_conn)


class TestLabelVendor:
    @pytest.mark.parametrize(
        "vendor", ["Unknown", "Operator Name", "merchant:", "{{vendor}}", "[Vendor]"]
    )
    def test_a_label_vendor_is_listed(
        self, pg_conn: Conn, tmp_path: Path, vendor: str
    ) -> None:
        receipt = _receipt(pg_conn, tmp_path, vendor=vendor)
        assert receipt.id in _listed(pg_conn)

    def test_a_label_set_by_hand_is_not(self, pg_conn: Conn, tmp_path: Path) -> None:
        receipt = _receipt(pg_conn, tmp_path, vendor="Unknown", manual=["vendor"])
        assert receipt.id not in _listed(pg_conn)

    @pytest.mark.parametrize(
        "vendor", ["Acme Parking (U.S.), LLC", "Unknown Mortals Records", "Hub Desk"]
    )
    def test_a_name_is_not(self, pg_conn: Conn, tmp_path: Path, vendor: str) -> None:
        receipt = _receipt(pg_conn, tmp_path, vendor=vendor)
        assert receipt.id not in _listed(pg_conn)
