"""Build the admin member Excel export."""

from __future__ import annotations

import io
import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, ROUND_HALF_UP

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.worksheet import Worksheet
from sqlalchemy.orm import Session

from models import Invoice, Member, MembershipSubscription
from repositories.invoice_repository import InvoiceRepository
from repositories.member_repository import MemberRepository
from repositories.subscription_repository import SubscriptionRepository

_PLAN_DURATION_SUFFIX_RE = re.compile(
    r"\s*-\s*\d+\s*(day|days|month|months|year|years)\s*$",
    re.IGNORECASE,
)

_HEADERS = [
    "Member ID",
    "Member Name",
    "Mobile",
    "Gender",
    "Membership Name",
    "Membership Start Date",
    "Membership End Date",
    "Status",
    "Membership Cost",
    "Discount",
    "Amount Paid",
    "Counsellor",
]

# Query-param keys used by the Members list filter (must match frontend).
MEMBERSHIP_STATUS_FILTERS: dict[str, str] = {
    "active": "Active",
    "active_pending_payment": "Active - Pending Payment",
    "inactive_unpaid": "Inactive (Unpaid)",
    "expired": "Expired",
    "none": "No Membership",
}

STATUS_LABEL_TO_KEY: dict[str, str] = {label: key for key, label in MEMBERSHIP_STATUS_FILTERS.items()}


@dataclass(frozen=True)
class ActiveMembershipItem:
    subscription_id: int
    plan_label: str
    end_date: date


@dataclass
class MembershipSummary:
    """List-safe membership snapshot for one member."""

    status_key: str
    status_label: str
    plan_label: str | None
    start_date: date | None
    end_date: date | None
    payment_status: str | None
    focus_subscription_id: int | None
    active_memberships: list[ActiveMembershipItem]
    membership_cost: Decimal | None = None
    discount: Decimal | None = None
    amount_paid: Decimal | None = None
    counsellor: str | None = None


@dataclass
class MemberExportRow:
    member_id: int
    member_name: str
    mobile: str
    gender: str
    membership_name: str | None
    start_date: date | None
    end_date: date | None
    status: str
    membership_cost: Decimal | None
    discount: Decimal | None
    amount_paid: Decimal | None
    counsellor: str | None


class MemberExportService:
    """Export members with current membership and invoice snapshot."""

    def __init__(self, db: Session, *, viewer_role: str | None = None):
        self.member_repo = MemberRepository(db, viewer_role=viewer_role)
        self.subscription_repo = SubscriptionRepository(db)
        self.invoice_repo = InvoiceRepository(db, viewer_role=viewer_role)

    def build_xlsx(self) -> bytes:
        rows = self._build_rows()
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "Members"

        header_font = Font(bold=True, color="FFFFFF")
        header_fill = PatternFill("solid", fgColor="B91C1C")
        header_alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        thin = Border(
            left=Side(style="thin", color="D1D5DB"),
            right=Side(style="thin", color="D1D5DB"),
            top=Side(style="thin", color="D1D5DB"),
            bottom=Side(style="thin", color="D1D5DB"),
        )

        for col_index, header in enumerate(_HEADERS, start=1):
            cell = sheet.cell(row=1, column=col_index, value=header)
            cell.font = header_font
            cell.fill = header_fill
            cell.alignment = header_alignment
            cell.border = thin

        money_columns = {9, 10, 11}
        date_columns = {6, 7}

        for row_index, row in enumerate(rows, start=2):
            values = [
                row.member_id,
                row.member_name,
                row.mobile,
                row.gender,
                row.membership_name,
                row.start_date,
                row.end_date,
                row.status,
                row.membership_cost,
                row.discount,
                row.amount_paid,
                row.counsellor,
            ]
            for col_index, value in enumerate(values, start=1):
                cell = sheet.cell(row=row_index, column=col_index, value=_excel_value(value))
                cell.border = thin
                cell.alignment = Alignment(vertical="center")
                if col_index in money_columns and value is not None:
                    cell.number_format = "#,##0.00"
                if col_index in date_columns and value is not None:
                    cell.number_format = "YYYY-MM-DD"

        _autosize_columns(sheet)
        sheet.auto_filter.ref = f"A1:{get_column_letter(len(_HEADERS))}{max(len(rows) + 1, 1)}"
        sheet.freeze_panes = "A2"
        sheet.row_dimensions[1].height = 22

        buffer = io.BytesIO()
        workbook.save(buffer)
        return buffer.getvalue()

    def build_rows_for_search(self, search: str | None = None) -> list[MemberExportRow]:
        """Build export-style rows for members matching an optional search."""
        members = self.member_repo.list_members_matching_search(search)
        return self._build_rows_for_members(members)

    def build_summaries_for_member_ids(self, member_ids: list[int]) -> dict[int, MembershipSummary]:
        """Batch-compute membership summaries for the given member IDs."""
        if not member_ids:
            return {}

        subscriptions = self.subscription_repo.list_subscriptions_for_member_ids(member_ids)
        subscriptions_by_member: dict[int, list[MembershipSubscription]] = {
            member_id: [] for member_id in member_ids
        }
        for subscription in subscriptions:
            subscriptions_by_member.setdefault(subscription.member_id, []).append(subscription)

        invoices = self.invoice_repo.list_invoices_for_subscription_ids(
            [subscription.id for subscription in subscriptions]
        )
        latest_invoice_by_subscription: dict[int, Invoice] = {}
        for invoice in invoices:
            if invoice.subscription_id not in latest_invoice_by_subscription:
                latest_invoice_by_subscription[invoice.subscription_id] = invoice

        today = date.today()
        return {
            member_id: _summary_for_subscriptions(
                subscriptions_by_member.get(member_id, []),
                latest_invoice_by_subscription,
                today,
            )
            for member_id in member_ids
        }

    def _build_rows(self) -> list[MemberExportRow]:
        members = self.member_repo.list_non_deleted_members()
        rows = self._build_rows_for_members(members)
        rows.sort(key=lambda row: (row.end_date is None, row.end_date or date.max, row.member_id))
        return rows

    def _build_rows_for_members(self, members: list[Member]) -> list[MemberExportRow]:
        summaries = self.build_summaries_for_member_ids([member.id for member in members])
        return [
            _export_row_from_summary(member, summaries.get(member.id) or _empty_summary())
            for member in members
        ]

    def _row_for_member(
        self,
        member: Member,
        subscriptions: list[MembershipSubscription],
        latest_invoice_by_subscription: dict[int, Invoice],
        today: date,
    ) -> MemberExportRow:
        summary = _summary_for_subscriptions(subscriptions, latest_invoice_by_subscription, today)
        return _export_row_from_summary(member, summary)


@dataclass
class _MoneySnapshot:
    cost: Decimal
    discount: Decimal
    amount_paid: Decimal
    outstanding: Decimal
    payment_status: str
    counsellor: str | None


def _empty_summary() -> MembershipSummary:
    return MembershipSummary(
        status_key="none",
        status_label="No Membership",
        plan_label=None,
        start_date=None,
        end_date=None,
        payment_status=None,
        focus_subscription_id=None,
        active_memberships=[],
    )


def _summary_for_subscriptions(
    subscriptions: list[MembershipSubscription],
    latest_invoice_by_subscription: dict[int, Invoice],
    today: date,
) -> MembershipSummary:
    if not subscriptions:
        return _empty_summary()

    active = [
        item
        for item in subscriptions
        if item.status == "active" and item.start_date <= today and item.end_date >= today
    ]

    if active:
        money_by_id = {
            item.id: _money_from_invoice(item, latest_invoice_by_subscription.get(item.id))
            for item in active
        }
        # Prefer unpaid/partial for list action + status (matches Members UI); else soonest expiry.
        unpaid = [item for item in active if money_by_id[item.id].payment_status != "paid"]
        focus_pool = unpaid or active
        focus = min(focus_pool, key=lambda item: (item.end_date, item.id))
        money = money_by_id[focus.id]
        status_label = _active_status_label(money.payment_status)
        active_memberships = [
            ActiveMembershipItem(
                subscription_id=item.id,
                plan_label=_plan_name(item),
                end_date=item.end_date,
            )
            for item in sorted(active, key=lambda item: (item.end_date, item.id))
        ]
        return MembershipSummary(
            status_key=STATUS_LABEL_TO_KEY.get(status_label, "active"),
            status_label=status_label,
            plan_label=" · ".join(item.plan_label for item in active_memberships if item.plan_label),
            start_date=focus.start_date,
            end_date=focus.end_date,
            payment_status=money.payment_status,
            focus_subscription_id=focus.id,
            active_memberships=active_memberships,
            membership_cost=money.cost,
            discount=money.discount,
            amount_paid=money.amount_paid,
            counsellor=money.counsellor,
        )

    upcoming = [
        item
        for item in subscriptions
        if item.status in {"active", "scheduled"} and item.start_date > today
    ]
    if upcoming:
        money_by_id = {
            item.id: _money_from_invoice(item, latest_invoice_by_subscription.get(item.id))
            for item in upcoming
        }
        unpaid = [item for item in upcoming if money_by_id[item.id].payment_status != "paid"]
        focus_pool = unpaid or upcoming
        focus = min(focus_pool, key=lambda item: (item.start_date, item.id))
        money = money_by_id[focus.id]
        status_label = _active_status_label(money.payment_status)
        return MembershipSummary(
            status_key=STATUS_LABEL_TO_KEY.get(status_label, "active"),
            status_label=status_label,
            plan_label=_plan_name(focus),
            start_date=focus.start_date,
            end_date=focus.end_date,
            payment_status=money.payment_status,
            focus_subscription_id=focus.id,
            active_memberships=[],
            membership_cost=money.cost,
            discount=money.discount,
            amount_paid=money.amount_paid,
            counsellor=money.counsellor,
        )

    latest = max(subscriptions, key=lambda item: (item.end_date, item.id))
    invoice = latest_invoice_by_subscription.get(latest.id)
    money = _money_from_invoice(latest, invoice)
    return MembershipSummary(
        status_key="expired",
        status_label="Expired",
        plan_label=_plan_name(latest),
        start_date=latest.start_date,
        end_date=latest.end_date,
        payment_status=money.payment_status,
        focus_subscription_id=latest.id,
        active_memberships=[],
        membership_cost=money.cost,
        discount=money.discount,
        amount_paid=money.amount_paid,
        counsellor=money.counsellor,
    )


def _export_row_from_summary(member: Member, summary: MembershipSummary) -> MemberExportRow:
    gender = (member.gender or "").strip()
    gender_label = gender.capitalize() if gender else ""
    focus_plan = summary.plan_label
    if summary.focus_subscription_id is not None and summary.active_memberships:
        for item in summary.active_memberships:
            if item.subscription_id == summary.focus_subscription_id:
                focus_plan = item.plan_label
                break
    return MemberExportRow(
        member_id=member.id,
        member_name=member.full_name,
        mobile=member.mobile_number,
        gender=gender_label,
        membership_name=focus_plan,
        start_date=summary.start_date,
        end_date=summary.end_date,
        status=summary.status_label,
        membership_cost=summary.membership_cost,
        discount=summary.discount,
        amount_paid=summary.amount_paid,
        counsellor=summary.counsellor,
    )


def _to_money(value: object | None) -> Decimal:
    if value is None:
        return Decimal("0.00")
    return Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _plan_name(subscription: MembershipSubscription) -> str:
    raw = ""
    if subscription.plan is not None:
        raw = subscription.plan.name or ""
    return _PLAN_DURATION_SUFFIX_RE.sub("", raw).strip()


def _money_from_invoice(subscription: MembershipSubscription, invoice: Invoice | None) -> _MoneySnapshot:
    if invoice is None:
        cost = _to_money(subscription.total_amount)
        payment_status = (subscription.payment_status or "pending").strip().lower()
        if payment_status == "paid":
            return _MoneySnapshot(
                cost=cost,
                discount=Decimal("0.00"),
                amount_paid=cost,
                outstanding=Decimal("0.00"),
                payment_status="paid",
                counsellor=None,
            )
        return _MoneySnapshot(
            cost=cost,
            discount=Decimal("0.00"),
            amount_paid=Decimal("0.00"),
            outstanding=cost,
            payment_status=payment_status or "pending",
            counsellor=None,
        )

    cost = _to_money(invoice.original_price if invoice.original_price is not None else subscription.total_amount)
    final_amount = _to_money(
        invoice.final_amount_received if invoice.final_amount_received is not None else invoice.amount
    )
    discount = (
        _to_money(invoice.discount_amount)
        if invoice.discount_amount is not None
        else max(cost - final_amount, Decimal("0.00"))
    )
    if invoice.total_paid is not None:
        amount_paid = _to_money(invoice.total_paid)
    elif invoice.amount_paid_today is not None:
        amount_paid = _to_money(invoice.amount_paid_today)
    else:
        amount_paid = Decimal("0.00")

    outstanding = (
        _to_money(invoice.outstanding_balance)
        if invoice.outstanding_balance is not None
        else max(final_amount - amount_paid, Decimal("0.00"))
    )

    invoice_status = (invoice.status or "").strip().lower()
    if outstanding <= Decimal("0.00") or invoice_status == "paid":
        payment_status = "paid"
    elif amount_paid > Decimal("0.00") or invoice_status == "partial":
        payment_status = "partial"
    else:
        payment_status = "pending"

    counsellor = (invoice.counsellor or "").strip() or None
    return _MoneySnapshot(
        cost=cost,
        discount=discount,
        amount_paid=amount_paid,
        outstanding=outstanding,
        payment_status=payment_status,
        counsellor=counsellor,
    )


def _active_status_label(payment_status: str) -> str:
    if payment_status == "paid":
        return "Active"
    if payment_status == "partial":
        return "Active - Pending Payment"
    return "Inactive (Unpaid)"


def _excel_value(value: object) -> object:
    if isinstance(value, Decimal):
        return float(value)
    return value


def _autosize_columns(sheet: Worksheet) -> None:
    widths = {
        1: 12,
        2: 28,
        3: 16,
        4: 12,
        5: 28,
        6: 22,
        7: 22,
        8: 26,
        9: 16,
        10: 12,
        11: 14,
        12: 22,
    }
    for col_index, width in widths.items():
        sheet.column_dimensions[get_column_letter(col_index)].width = width
