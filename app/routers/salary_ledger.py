import datetime as dt
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models import (
    SalaryAccount, SalaryAccountPreference, SalaryBalanceCheck, SalaryIncomeLink, SalaryLedgerEntry,
    SalaryPayslip, SalaryRecipient, User,
)
from app.routers.auth import get_current_user
from app.schemas.salary_ledger import (
    SalaryAccountInput, SalaryAccountUpdateInput, SalaryBalanceCheckInput, SalaryIncomeLinkInput,
    SalaryLedgerEntryInput, SalaryRecipientInput,
)
from app.services.salary_allocation import salary_allocation
from app.services.salary_ledger import (
    account_balances, convert_minor_units, ensure_salary_account, format_minor_units, lock_salary_account_setup, negative_balance_warnings,
    salary_account_id, set_salary_account, to_minor_units,
)

router = APIRouter(prefix="/salary-manager/ledger", tags=["Salary Manager"])


async def _owned(db: AsyncSession, model, record_id: int, user_id: int):
    result = await db.execute(select(model).where(model.id == record_id, model.user_id == user_id))
    record = result.scalar_one_or_none()
    if record is None:
        raise HTTPException(status_code=404, detail="Record not found")
    return record


def _minor(amount: Decimal, precision: int) -> int:
    try:
        return to_minor_units(amount, precision)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


def _decimal_amount(amount: int, precision: int) -> str:
    return f"{Decimal(amount).scaleb(-precision):.{precision}f}"


def _account_color(account: SalaryAccount) -> str:
    if account.color:
        return account.color
    name = account.name.strip().lower()
    if name == "wise main account" and account.kind == "wise":
        return "green"
    if name == "ibkr":
        return "red"
    if name in ("salary saving", "salary savings") and account.kind == "jar":
        return "purple"
    return "white"


def _history_timeline(records: list[dict], currency: str, precision: int, as_of: dt.date) -> dict:
    records.sort(key=lambda item: (item["date"], item["_order"]))
    balance = 0
    points = []
    history = []
    for record in records:
        amount = record.pop("_minor")
        record.pop("_order")
        included = record["date"] <= as_of.isoformat()
        record["included"] = included
        record["positive"] = amount > 0
        record["change_display"] = format_minor_units(amount, currency, precision)
        if included:
            balance += amount
            point = {
                "date": record["date"],
                "value": _decimal_amount(balance, precision),
                "balance_display": format_minor_units(balance, currency, precision),
            }
            if points and points[-1]["date"] == record["date"]:
                points[-1] = point
            else:
                points.append(point)
        record["balance_display"] = format_minor_units(balance, currency, precision) if included else None
        history.append(record)
    return {"as_of": as_of.isoformat(), "history": history, "points": points}


@router.get("")
async def ledger_view(month: str, current_user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    try:
        month_start = dt.date.fromisoformat(month + "-01")
        if month_start.strftime("%Y-%m") != month:
            raise ValueError()
        month_end = dt.date(month_start.year + month_start.month // 12, month_start.month % 12 + 1, 1)
    except ValueError:
        raise HTTPException(status_code=400, detail="Month must be YYYY-MM")
    salary_account = await ensure_salary_account(db, current_user.id)
    accounts = (await db.execute(select(SalaryAccount).where(
        SalaryAccount.user_id == current_user.id,
    ).order_by(SalaryAccount.name.asc()))).scalars().all()
    recipients = (await db.execute(select(SalaryRecipient).where(
        SalaryRecipient.user_id == current_user.id,
    ).order_by(SalaryRecipient.name.asc()))).scalars().all()
    account_map = {account.id: account for account in accounts}
    recipient_map = {recipient.id: recipient for recipient in recipients}
    balances = await account_balances(db, current_user.id, dt.date.today())
    monthly_inflows = {account.id: 0 for account in accounts}
    inflow_rows = await db.execute(
        select(SalaryLedgerEntry.destination_account_id, func.sum(SalaryLedgerEntry.destination_amount_minor))
        .where(
            SalaryLedgerEntry.user_id == current_user.id,
            SalaryLedgerEntry.destination_account_id.is_not(None),
            SalaryLedgerEntry.destination_amount_minor > 0,
            SalaryLedgerEntry.kind != "adjustment",
            SalaryLedgerEntry.transaction_date >= month_start,
            SalaryLedgerEntry.transaction_date < month_end,
        )
        .group_by(SalaryLedgerEntry.destination_account_id)
    )
    for account_id, amount in inflow_rows.all():
        if account_id in monthly_inflows:
            monthly_inflows[account_id] += amount

    salary_inflows = await db.execute(
        select(SalaryPayslip.salary_account_id, func.sum(SalaryPayslip.actual_net_cents)).where(
            SalaryPayslip.user_id == current_user.id, SalaryPayslip.salary_account_id.is_not(None),
            SalaryPayslip.actual_net_cents.is_not(None),
            SalaryPayslip.received_date >= month_start, SalaryPayslip.received_date < month_end,
        ).group_by(SalaryPayslip.salary_account_id)
    )
    for account_id, amount in salary_inflows.all():
        if account_id in monthly_inflows:
            monthly_inflows[account_id] += amount
    if salary_account in monthly_inflows:
        outflow = await db.execute(select(func.sum(SalaryLedgerEntry.source_amount_minor)).where(
            SalaryLedgerEntry.user_id == current_user.id, SalaryLedgerEntry.source_account_id == salary_account,
            SalaryLedgerEntry.transaction_date >= month_start, SalaryLedgerEntry.transaction_date < month_end,
        ))
        monthly_inflows[salary_account] -= outflow.scalar_one() or 0

    entries = (await db.execute(select(SalaryLedgerEntry).where(
        SalaryLedgerEntry.user_id == current_user.id,
        or_(SalaryLedgerEntry.salary_month == month, and_(
            SalaryLedgerEntry.salary_month.is_(None),
            SalaryLedgerEntry.transaction_date >= month_start,
            SalaryLedgerEntry.transaction_date < month_end,
        )),
    ).order_by(SalaryLedgerEntry.transaction_date.desc(), SalaryLedgerEntry.id.desc()))).scalars().all()
    allocation_payslips = (await db.execute(select(SalaryPayslip).where(
        SalaryPayslip.user_id == current_user.id, SalaryPayslip.salary_month == month,
    ))).scalars().all()
    received_dates = [payslip.received_date for payslip in allocation_payslips if payslip.received_date is not None]
    unassigned = []
    if received_dates:
        unassigned = (await db.execute(select(SalaryLedgerEntry).where(
            SalaryLedgerEntry.user_id == current_user.id,
            SalaryLedgerEntry.salary_month.is_(None),
            SalaryLedgerEntry.kind.in_(("transfer", "expense")),
            SalaryLedgerEntry.exclude_from_salary_allocation.is_(False),
            SalaryLedgerEntry.transaction_date >= min(received_dates),
        ))).scalars().all()
    allocation_entries = [entry for entry in entries if entry.salary_month == month] + unassigned
    allocation = salary_allocation(allocation_payslips, allocation_entries, account_map, recipient_map, month)
    all_recipient_entries = (await db.execute(select(SalaryLedgerEntry).where(
        SalaryLedgerEntry.user_id == current_user.id, SalaryLedgerEntry.recipient_id.is_not(None),
        SalaryLedgerEntry.transaction_date <= dt.date.today(),
    ))).scalars().all()
    recipient_totals = {recipient.id: 0 for recipient in recipients}
    for entry in all_recipient_entries:
        if entry.recipient_id in recipient_totals:
            recipient_totals[entry.recipient_id] += entry.destination_amount_minor or 0
    recipient_monthly = {recipient.id: 0 for recipient in recipients}
    recipient_inflows = await db.execute(
        select(SalaryLedgerEntry.recipient_id, func.sum(SalaryLedgerEntry.destination_amount_minor))
        .where(
            SalaryLedgerEntry.user_id == current_user.id,
            SalaryLedgerEntry.recipient_id.is_not(None),
            SalaryLedgerEntry.destination_amount_minor > 0,
            SalaryLedgerEntry.transaction_date >= month_start,
            SalaryLedgerEntry.transaction_date < month_end,
        )
        .group_by(SalaryLedgerEntry.recipient_id)
    )
    for recipient_id, amount in recipient_inflows.all():
        if recipient_id in recipient_monthly:
            recipient_monthly[recipient_id] = amount

    checks = (await db.execute(select(SalaryBalanceCheck).where(
        SalaryBalanceCheck.user_id == current_user.id,
    ).order_by(SalaryBalanceCheck.checked_date.desc(), SalaryBalanceCheck.id.desc()))).scalars().all()
    balances_by_date = {}
    serialized_checks = []
    for check in checks:
        account = account_map.get(check.account_id)
        if account is None:
            continue
        if check.checked_date not in balances_by_date:
            balances_by_date[check.checked_date] = await account_balances(db, current_user.id, check.checked_date)
        calculated = balances_by_date[check.checked_date].get(account.id, 0)
        serialized_checks.append({
            "id": check.id, "account_id": account.id, "account": account.name,
            "checked_date": check.checked_date.isoformat(),
            "reported_amount": _decimal_amount(check.reported_minor, account.precision),
            "reported_display": format_minor_units(check.reported_minor, account.currency, account.precision),
            "calculated_display": format_minor_units(calculated, account.currency, account.precision),
            "difference_display": format_minor_units(check.reported_minor - calculated, account.currency, account.precision),
            "notes": check.notes or "",
        })

    serialized_entries = []
    for entry in entries:
        source = account_map.get(entry.source_account_id)
        target = account_map.get(entry.destination_account_id) or recipient_map.get(entry.recipient_id)
        serialized_entries.append({
            "id": entry.id, "kind": entry.kind, "transaction_date": entry.transaction_date.isoformat(),
            "salary_month": entry.salary_month, "source_account_id": entry.source_account_id,
            "exclude_from_salary_allocation": entry.exclude_from_salary_allocation,
            "destination_account_id": entry.destination_account_id, "recipient_id": entry.recipient_id,
            "source": source.name if source else None, "destination": target.name if target else None,
            "amount": _decimal_amount(entry.source_amount_minor, source.precision) if source else _decimal_amount(entry.destination_amount_minor, target.precision),
            "amount_display": format_minor_units(entry.source_amount_minor, source.currency, source.precision) if source else format_minor_units(entry.destination_amount_minor, target.currency, target.precision),
            "received_amount": _decimal_amount(entry.destination_amount_minor, target.precision) if entry.kind == "transfer" and target else None,
            "received_display": format_minor_units(entry.destination_amount_minor, target.currency, target.precision) if entry.kind == "transfer" and target else None,
            "exchange_rate": entry.exchange_rate, "notes": entry.notes or "",
        })
    return {
        "as_of": dt.date.today().isoformat(),
        "salary_setup_error": "Select an eligible EUR account for salary; the existing S-Pankki account cannot be used." if salary_account is None else None,
        "salary_allocation": allocation,
        "accounts": [{
            "id": account.id, "name": account.name, "kind": account.kind, "currency": account.currency,
            "is_salary_account": account.id == salary_account,
            "color": _account_color(account),
            "precision": account.precision, "parent_account_id": account.parent_account_id,
            "parent_name": account_map[account.parent_account_id].name if account.parent_account_id in account_map else None,
            "balance": _decimal_amount(balances[account.id], account.precision),
            "balance_display": format_minor_units(balances[account.id], account.currency, account.precision),
            "monthly_inflow_display": format_minor_units(monthly_inflows[account.id], account.currency, account.precision),
            "negative": balances[account.id] < 0,
        } for account in accounts],
        "recipients": [{
            "id": recipient.id, "name": recipient.name, "currency": recipient.currency, "precision": recipient.precision,
            "received_display": format_minor_units(recipient_totals[recipient.id], recipient.currency, recipient.precision),
            "monthly_received_display": format_minor_units(recipient_monthly[recipient.id], recipient.currency, recipient.precision),
        } for recipient in recipients],
        "entries": serialized_entries,
        "checks": serialized_checks,
    }


async def _account_referenced(db: AsyncSession, account_id: int, user_id: int) -> bool:
    queries = (
        select(SalaryLedgerEntry.id).where(SalaryLedgerEntry.user_id == user_id, or_(
            SalaryLedgerEntry.source_account_id == account_id, SalaryLedgerEntry.destination_account_id == account_id,
        )),
        select(SalaryIncomeLink.id).where(SalaryIncomeLink.user_id == user_id, SalaryIncomeLink.account_id == account_id),
        select(SalaryPayslip.id).where(SalaryPayslip.user_id == user_id, SalaryPayslip.salary_account_id == account_id),
        select(SalaryAccountPreference.user_id).where(SalaryAccountPreference.user_id == user_id, SalaryAccountPreference.account_id == account_id),
        select(SalaryBalanceCheck.id).where(SalaryBalanceCheck.user_id == user_id, SalaryBalanceCheck.account_id == account_id),
        select(SalaryAccount.id).where(SalaryAccount.user_id == user_id, SalaryAccount.parent_account_id == account_id),
    )
    for query in queries:
        if (await db.execute(query.limit(1))).scalar_one_or_none() is not None:
            return True
    return False


async def _validate_account(db: AsyncSession, data: SalaryAccountInput, user_id: int, account_id: int | None = None):
    query = select(SalaryAccount.id).where(
        SalaryAccount.user_id == user_id, func.lower(SalaryAccount.name) == data.name.lower(),
    )
    if account_id is not None:
        query = query.where(SalaryAccount.id != account_id)
    if (await db.execute(query)).scalar_one_or_none() is not None:
        raise HTTPException(status_code=400, detail="An account with this name already exists.")
    if data.kind == "jar":
        if data.parent_account_id is None or data.parent_account_id == account_id:
            raise HTTPException(status_code=400, detail="Choose the Wise account that holds this jar.")
        parent = await _owned(db, SalaryAccount, data.parent_account_id, user_id)
        if parent.kind != "wise" or parent.currency != data.currency or parent.precision != data.precision:
            raise HTTPException(status_code=400, detail="A jar must use its Wise account's currency and precision.")
    elif data.parent_account_id is not None:
        raise HTTPException(status_code=400, detail="Only jars can have a parent account.")


@router.post("/accounts")
async def create_account(data: SalaryAccountInput, current_user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    await lock_salary_account_setup(db, current_user.id)
    await _validate_account(db, data, current_user.id)
    account = SalaryAccount(user_id=current_user.id, **data.model_dump())
    db.add(account)
    await db.flush()
    return {"id": account.id}


@router.put("/accounts/{account_id}")
async def update_account(account_id: int, data: SalaryAccountUpdateInput, current_user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    await lock_salary_account_setup(db, current_user.id)
    account = await _owned(db, SalaryAccount, account_id, current_user.id)
    await _validate_account(db, data, current_user.id, account_id)
    if not data.use_for_salary:
        await ensure_salary_account(db, current_user.id)
    if data.use_for_salary and (data.currency != "EUR" or data.precision != 2 or data.kind == "jar"):
        raise HTTPException(status_code=400, detail="Choose a non-jar EUR account with two decimal places for salary.")
    if (data.balance is None) != (data.expected_balance is None):
        raise HTTPException(status_code=400, detail="Provide both the new balance and the balance originally displayed.")
    requested_balance = data.balance
    expected_balance = data.expected_balance
    today = dt.date.today()
    if requested_balance is not None and expected_balance is not None and requested_balance != expected_balance:
        expected = _minor(expected_balance, account.precision)
        current = (await account_balances(db, current_user.id, today))[account.id]
        if current != expected:
            raise HTTPException(status_code=409, detail="The balance changed since you opened this form. Close it and reopen the account before adjusting the balance.")
    if (account.currency, account.precision, account.kind, account.parent_account_id) != (
        data.currency, data.precision, data.kind, data.parent_account_id
    ) and await _account_referenced(db, account_id, current_user.id):
        raise HTTPException(status_code=400, detail="An account with history or jars cannot change type, currency, precision or parent.")
    values = data.model_dump(exclude={"balance", "expected_balance", "use_for_salary"})
    if "color" not in data.model_fields_set:
        values.pop("color")
    for field, value in values.items():
        setattr(account, field, value)
    if data.use_for_salary:
        await db.flush()
        await set_salary_account(db, current_user.id, account.id)
    warnings = []
    if requested_balance is not None and expected_balance is not None and requested_balance != expected_balance:
        await db.flush()
        current = (await account_balances(db, current_user.id, today))[account.id]
        difference = _minor(requested_balance, account.precision) - current
        if abs(difference) > 9999999999 * 10 ** account.precision:
            raise HTTPException(status_code=400, detail="The balance adjustment exceeds the supported limit.")
        if difference:
            result = await _save_entry(db, SalaryLedgerEntryInput(
                kind="adjustment", transaction_date=today, destination_account_id=account.id,
                amount=Decimal(difference).scaleb(-account.precision), notes="Balance adjusted from account settings",
            ), current_user.id)
            warnings = result["warnings"]
    return {"id": account.id, "warnings": warnings}


@router.delete("/accounts/{account_id}")
async def delete_account(account_id: int, current_user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    await lock_salary_account_setup(db, current_user.id)
    account = await _owned(db, SalaryAccount, account_id, current_user.id)
    await ensure_salary_account(db, current_user.id)
    if await salary_account_id(db, current_user.id) == account_id:
        raise HTTPException(status_code=409, detail="Choose another salary account before deleting this account.")
    if await _account_referenced(db, account_id, current_user.id):
        check = await db.execute(select(SalaryBalanceCheck.id).where(
            SalaryBalanceCheck.user_id == current_user.id, SalaryBalanceCheck.account_id == account_id,
        ).limit(1))
        if check.scalar_one_or_none() is not None:
            raise HTTPException(status_code=409, detail="This account has retained balance reconciliation records and cannot be deleted while they exist.")
        raise HTTPException(status_code=409, detail="Remove this account's history and jars before deleting it.")
    await db.delete(account)
    return {"success": True}


@router.get("/accounts/{account_id}/history")
async def account_history(account_id: int, current_user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    account = await _owned(db, SalaryAccount, account_id, current_user.id)
    await ensure_salary_account(db, current_user.id)
    accounts = (await db.execute(select(SalaryAccount).where(SalaryAccount.user_id == current_user.id))).scalars().all()
    recipients = (await db.execute(select(SalaryRecipient).where(SalaryRecipient.user_id == current_user.id))).scalars().all()
    account_map = {item.id: item for item in accounts}
    recipient_map = {item.id: item for item in recipients}
    entries = (await db.execute(select(SalaryLedgerEntry).where(
        SalaryLedgerEntry.user_id == current_user.id,
        or_(SalaryLedgerEntry.source_account_id == account.id, SalaryLedgerEntry.destination_account_id == account.id),
    ))).scalars().all()
    kinds = {"expense": "Expense", "income": "Other income", "refund": "Refund", "adjustment": "Balance adjustment"}
    records = []
    for entry in entries:
        outgoing = entry.source_account_id == account.id
        details = {}
        if entry.kind == "transfer":
            source = account_map.get(entry.source_account_id)
            target = account_map.get(entry.destination_account_id) or recipient_map.get(entry.recipient_id)
            other = target if outgoing else source
            label = ("Transfer to " if outgoing else "Transfer from ") + (other.name if other else "Unknown")
            if source and target:
                details = {
                    "counterpart_label": "Received" if outgoing else "Sent",
                    "counterpart_display": format_minor_units(
                        entry.destination_amount_minor if outgoing else entry.source_amount_minor,
                        target.currency if outgoing else source.currency,
                        target.precision if outgoing else source.precision,
                    ),
                    "exchange_rate": entry.exchange_rate,
                    "source_currency": source.currency, "destination_currency": target.currency,
                }
        else:
            label = kinds[entry.kind]
        amount = -(entry.source_amount_minor or 0) if outgoing else (entry.destination_amount_minor or 0)
        records.append({
            "date": entry.transaction_date.isoformat(), "label": label, "notes": entry.notes or "",
            "salary_month": entry.salary_month or entry.transaction_date.strftime("%Y-%m"),
            "_minor": amount, "_order": (1, entry.id), **details,
        })
    payslips = (await db.execute(select(
        SalaryPayslip.id, SalaryPayslip.received_date, SalaryPayslip.label, SalaryPayslip.salary_month,
        SalaryPayslip.actual_net_cents, SalaryPayslip.notes,
    ).where(
        SalaryPayslip.user_id == current_user.id, SalaryPayslip.salary_account_id == account.id,
        SalaryPayslip.received_date.is_not(None), SalaryPayslip.actual_net_cents.is_not(None),
    ))).all()
    for payslip in payslips:
        records.append({
            "date": payslip.received_date.isoformat(), "label": "Salary · " + payslip.label,
            "notes": payslip.notes or "", "salary_month": payslip.salary_month,
            "_minor": payslip.actual_net_cents, "_order": (0, payslip.id),
        })
    return {"name": account.name, **_history_timeline(records, account.currency, account.precision, dt.date.today())}


@router.post("/recipients")
async def create_recipient(data: SalaryRecipientInput, current_user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    existing = await db.execute(select(SalaryRecipient.id).where(
        SalaryRecipient.user_id == current_user.id, func.lower(SalaryRecipient.name) == data.name.lower(),
    ))
    if existing.scalar_one_or_none() is not None:
        raise HTTPException(status_code=400, detail="A recipient with this name already exists.")
    recipient = SalaryRecipient(user_id=current_user.id, **data.model_dump())
    db.add(recipient)
    await db.flush()
    return {"id": recipient.id}


@router.put("/recipients/{recipient_id}")
async def update_recipient(recipient_id: int, data: SalaryRecipientInput, current_user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    recipient = await _owned(db, SalaryRecipient, recipient_id, current_user.id)
    duplicate = await db.execute(select(SalaryRecipient.id).where(
        SalaryRecipient.user_id == current_user.id, SalaryRecipient.id != recipient_id,
        func.lower(SalaryRecipient.name) == data.name.lower(),
    ))
    if duplicate.scalar_one_or_none() is not None:
        raise HTTPException(status_code=400, detail="A recipient with this name already exists.")
    if (recipient.currency, recipient.precision) != (data.currency, data.precision):
        existing = await db.execute(select(SalaryLedgerEntry.id).where(
            SalaryLedgerEntry.user_id == current_user.id, SalaryLedgerEntry.recipient_id == recipient_id,
        ).limit(1))
        if existing.scalar_one_or_none() is not None:
            raise HTTPException(status_code=400, detail="A recipient with transfer history cannot change currency or precision.")
    for field, value in data.model_dump().items():
        setattr(recipient, field, value)
    return {"id": recipient.id}


@router.delete("/recipients/{recipient_id}")
async def delete_recipient(recipient_id: int, current_user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    recipient = await _owned(db, SalaryRecipient, recipient_id, current_user.id)
    result = await db.execute(select(SalaryLedgerEntry.id).where(
        SalaryLedgerEntry.user_id == current_user.id, SalaryLedgerEntry.recipient_id == recipient_id,
    ).limit(1))
    if result.scalar_one_or_none() is not None:
        raise HTTPException(status_code=409, detail="Remove this recipient's transfer history before deleting it.")
    await db.delete(recipient)
    return {"success": True}


@router.get("/recipients/{recipient_id}/history")
async def recipient_history(recipient_id: int, current_user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    recipient = await _owned(db, SalaryRecipient, recipient_id, current_user.id)
    result = await db.execute(
        select(SalaryLedgerEntry, SalaryAccount)
        .join(SalaryAccount, SalaryLedgerEntry.source_account_id == SalaryAccount.id)
        .where(
            SalaryLedgerEntry.user_id == current_user.id,
            SalaryAccount.user_id == current_user.id,
            SalaryLedgerEntry.recipient_id == recipient.id,
        )
        .order_by(SalaryLedgerEntry.transaction_date.desc(), SalaryLedgerEntry.id.desc())
    )
    rows = result.all()
    transfers = [{
            "transaction_date": entry.transaction_date.isoformat(),
            "salary_month": entry.salary_month or entry.transaction_date.strftime("%Y-%m"),
            "source": account.name,
            "sent_display": format_minor_units(entry.source_amount_minor, account.currency, account.precision),
            "received_display": format_minor_units(entry.destination_amount_minor, recipient.currency, recipient.precision),
            "exchange_rate": entry.exchange_rate,
            "source_currency": account.currency,
            "destination_currency": recipient.currency,
            "notes": entry.notes or "",
        } for entry, account in rows]
    records = [{
        "date": entry.transaction_date.isoformat(), "label": "Transfer from " + account.name,
        "notes": entry.notes or "", "salary_month": entry.salary_month or entry.transaction_date.strftime("%Y-%m"),
        "sent_display": format_minor_units(entry.source_amount_minor, account.currency, account.precision),
        "exchange_rate": entry.exchange_rate, "source_currency": account.currency,
        "destination_currency": recipient.currency,
        "_minor": entry.destination_amount_minor, "_order": (1, entry.id),
    } for entry, account in rows]
    return {
        "name": recipient.name, "transfers": transfers,
        **_history_timeline(records, recipient.currency, recipient.precision, dt.date.today()),
    }


async def _entry_values(db: AsyncSession, data: SalaryLedgerEntryInput, user_id: int) -> dict:
    source = await _owned(db, SalaryAccount, data.source_account_id, user_id) if data.source_account_id else None
    destination = await _owned(db, SalaryAccount, data.destination_account_id, user_id) if data.destination_account_id else None
    recipient = await _owned(db, SalaryRecipient, data.recipient_id, user_id) if data.recipient_id else None
    if data.exclude_from_salary_allocation and data.kind not in ("transfer", "expense"):
        raise HTTPException(status_code=400, detail="Only transfers and expenses can be marked as not salary-funded.")
    if data.kind == "transfer":
        if source is None or (destination is None) == (recipient is None):
            raise HTTPException(status_code=400, detail="Choose a source and exactly one account or recipient destination.")
        if destination and source.id == destination.id:
            raise HTTPException(status_code=400, detail="Source and destination must be different.")
    elif data.kind == "expense":
        if source is None or destination is not None or recipient is not None:
            raise HTTPException(status_code=400, detail="Choose only the account paying this expense.")
    elif source is not None or destination is None or recipient is not None:
        raise HTTPException(status_code=400, detail="Choose only the account receiving this entry.")
    if data.amount == 0 or (data.kind != "adjustment" and data.amount < 0):
        raise HTTPException(status_code=400, detail="Amount must be positive, except for a signed adjustment.")
    if data.kind != "transfer" and (data.received_amount is not None or data.exchange_rate is not None):
        raise HTTPException(status_code=400, detail="Exchange details apply only to transfers.")

    source_minor = _minor(data.amount, source.precision) if source else None
    destination_minor = None
    expected_minor = None
    warnings = []
    rate = None
    if data.kind == "transfer":
        target = destination or recipient
        if source.currency == target.currency:
            if source.precision != target.precision:
                raise HTTPException(status_code=400, detail="Accounts using the same currency must have matching precision.")
            if data.exchange_rate is not None and data.exchange_rate != 1:
                raise HTTPException(status_code=400, detail="The exchange rate for the same currency must be 1.")
            expected_minor = source_minor
            if data.received_amount is not None and _minor(data.received_amount, target.precision) != expected_minor:
                raise HTTPException(status_code=400, detail="Same-currency transfers must have matching amounts.")
            destination_minor = expected_minor
        else:
            if data.exchange_rate is None:
                raise HTTPException(status_code=400, detail="Enter the destination currency per unit of source currency.")
            rate = str(data.exchange_rate)
            expected_minor = convert_minor_units(source_minor, source.precision, target.precision, data.exchange_rate)
            destination_minor = _minor(data.received_amount, target.precision) if data.received_amount is not None else expected_minor
            if destination_minor <= 0:
                raise HTTPException(status_code=400, detail="The received amount must be greater than zero.")
            if destination_minor > 9999999999 * 10 ** target.precision:
                raise HTTPException(status_code=400, detail="The received amount exceeds the supported limit.")
            if destination_minor != expected_minor:
                warnings.append("The received amount differs from the amount calculated using the entered rate.")
    elif destination is not None:
        destination_minor = _minor(data.amount, destination.precision)
    return {
        "kind": data.kind, "transaction_date": data.transaction_date, "salary_month": data.salary_month,
        "source_account_id": source.id if source else None,
        "destination_account_id": destination.id if destination else None,
        "recipient_id": recipient.id if recipient else None,
        "source_amount_minor": source_minor, "destination_amount_minor": destination_minor,
        "exchange_rate": rate, "notes": data.notes.strip() if data.notes else None,
        "expected_minor": expected_minor, "target": destination or recipient, "warnings": warnings,
    }


@router.post("/quote")
async def quote_entry(data: SalaryLedgerEntryInput, current_user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    values = await _entry_values(db, data, current_user.id)
    target = values["target"]
    return {
        "expected_received": _decimal_amount(values["expected_minor"], target.precision) if values["expected_minor"] is not None else None,
        "received": _decimal_amount(values["destination_amount_minor"], target.precision) if target and values["destination_amount_minor"] is not None else None,
        "currency": target.currency if target else None,
        "warnings": values["warnings"],
    }


async def _save_entry(db: AsyncSession, data: SalaryLedgerEntryInput, user_id: int, entry: SalaryLedgerEntry | None = None) -> dict:
    await ensure_salary_account(db, user_id)
    values = await _entry_values(db, data, user_id)
    warnings = values.pop("warnings")
    values.pop("expected_minor")
    values.pop("target")
    if "exclude_from_salary_allocation" in data.model_fields_set or entry is None or data.kind not in ("transfer", "expense"):
        values["exclude_from_salary_allocation"] = data.exclude_from_salary_allocation
    old_date = entry.transaction_date if entry is not None else data.transaction_date
    affected_accounts = {entry.source_account_id, entry.destination_account_id} if entry is not None else set()
    if entry is None:
        entry = SalaryLedgerEntry(user_id=user_id, **values)
        db.add(entry)
    else:
        for field, value in values.items():
            setattr(entry, field, value)
    await db.flush()
    affected_accounts.update((entry.source_account_id, entry.destination_account_id))
    warnings.extend(await negative_balance_warnings(
        db, user_id, affected_accounts - {None}, min(old_date, data.transaction_date),
        max(dt.date.today(), old_date, data.transaction_date),
    ))
    return {"id": entry.id, "warnings": warnings}


@router.post("/entries")
async def create_entry(data: SalaryLedgerEntryInput, current_user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    return await _save_entry(db, data, current_user.id)


@router.put("/entries/{entry_id}")
async def update_entry(entry_id: int, data: SalaryLedgerEntryInput, current_user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    entry = await _owned(db, SalaryLedgerEntry, entry_id, current_user.id)
    return await _save_entry(db, data, current_user.id, entry)


@router.delete("/entries/{entry_id}")
async def delete_entry(entry_id: int, current_user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    entry = await _owned(db, SalaryLedgerEntry, entry_id, current_user.id)
    await ensure_salary_account(db, current_user.id)
    affected = {entry.source_account_id, entry.destination_account_id} - {None}
    entry_date = entry.transaction_date
    await db.delete(entry)
    await db.flush()
    warnings = await negative_balance_warnings(db, current_user.id, affected, entry_date, max(dt.date.today(), entry_date))
    return {"success": True, "warnings": warnings}


@router.post("/salary-links")
async def link_salary(data: SalaryIncomeLinkInput, current_user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    payslip = await _owned(db, SalaryPayslip, data.payslip_id, current_user.id)
    account = await _owned(db, SalaryAccount, data.account_id, current_user.id)
    if payslip.received_date is None or payslip.actual_net_cents is None:
        raise HTTPException(status_code=400, detail="The payslip needs a received date and net salary before linking.")
    if account.currency != "EUR" or account.precision != 2 or account.kind == "jar":
        raise HTTPException(status_code=400, detail="Choose a non-jar EUR account with two decimal places.")
    existing = await db.execute(select(SalaryIncomeLink).where(SalaryIncomeLink.payslip_id == payslip.id))
    if existing.scalar_one_or_none() is not None:
        raise HTTPException(status_code=409, detail="This payslip is already linked to an account.")
    link = SalaryIncomeLink(user_id=current_user.id, payslip_id=payslip.id, account_id=account.id)
    db.add(link)
    await db.flush()
    return {"id": link.id}


@router.delete("/salary-links/{link_id}")
async def unlink_salary(link_id: int, current_user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    link = await _owned(db, SalaryIncomeLink, link_id, current_user.id)
    payslip = await _owned(db, SalaryPayslip, link.payslip_id, current_user.id)
    account_id = link.account_id
    await db.delete(link)
    await db.flush()
    warnings = []
    if payslip.received_date is not None:
        warnings = await negative_balance_warnings(db, current_user.id, {account_id}, payslip.received_date, max(dt.date.today(), payslip.received_date))
    return {"success": True, "warnings": warnings}


@router.post("/balance-checks")
async def create_balance_check(data: SalaryBalanceCheckInput, current_user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    account = await _owned(db, SalaryAccount, data.account_id, current_user.id)
    check = SalaryBalanceCheck(
        user_id=current_user.id, account_id=account.id, checked_date=data.checked_date,
        reported_minor=_minor(data.reported_amount, account.precision), notes=data.notes.strip() if data.notes else None,
    )
    db.add(check)
    await db.flush()
    return {"id": check.id}


@router.delete("/balance-checks/{check_id}")
async def delete_balance_check(check_id: int, current_user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    check = await _owned(db, SalaryBalanceCheck, check_id, current_user.id)
    await db.delete(check)
    return {"success": True}


@router.put("/balance-checks/{check_id}")
async def update_balance_check(check_id: int, data: SalaryBalanceCheckInput, current_user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    check = await _owned(db, SalaryBalanceCheck, check_id, current_user.id)
    account = await _owned(db, SalaryAccount, data.account_id, current_user.id)
    check.account_id = account.id
    check.checked_date = data.checked_date
    check.reported_minor = _minor(data.reported_amount, account.precision)
    check.notes = data.notes.strip() if data.notes else None
    return {"id": check.id}