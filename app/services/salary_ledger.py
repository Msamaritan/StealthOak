import datetime as dt
from decimal import Decimal, ROUND_HALF_UP, localcontext

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import SalaryAccount, SalaryAccountPreference, SalaryLedgerEntry, SalaryPayslip, User


# Add new selectable currency codes and their display symbols here.
SALARY_CURRENCIES = {"EUR": "€", "INR": "₹"}


def to_minor_units(amount: Decimal, precision: int) -> int:
    scaled = amount.scaleb(precision)
    if scaled != scaled.to_integral_value():
        raise ValueError(f"Amount must have at most {precision} decimal places")
    return int(scaled)


def format_minor_units(amount: int, currency: str, precision: int) -> str:
    value = Decimal(amount).scaleb(-precision)
    return f"{currency} {value:,.{precision}f}"


def convert_minor_units(
    source_minor: int,
    source_precision: int,
    destination_precision: int,
    rate: Decimal,
) -> int:
    with localcontext() as context:
        context.prec = 50
        source_amount = Decimal(source_minor).scaleb(-source_precision)
        destination_minor = (source_amount * rate).scaleb(destination_precision)
        return int(destination_minor.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


async def salary_account_id(db: AsyncSession, user_id: int) -> int | None:
    return (await db.execute(
        select(SalaryAccountPreference.account_id).where(SalaryAccountPreference.user_id == user_id)
    )).scalar_one_or_none()


async def lock_salary_account_setup(db: AsyncSession, user_id: int) -> None:
    # Serialize initial setup and account changes, including on SQLite where FOR UPDATE is ignored.
    await db.execute(update(User.__table__).where(User.__table__.c.id == user_id).values(id=User.__table__.c.id))


async def set_salary_account(db: AsyncSession, user_id: int, account_id: int) -> None:
    await lock_salary_account_setup(db, user_id)
    preference = await db.get(SalaryAccountPreference, user_id)
    if preference is None:
        db.add(SalaryAccountPreference(user_id=user_id, account_id=account_id))
        await db.flush()
        await db.execute(update(SalaryPayslip).where(
            SalaryPayslip.user_id == user_id, SalaryPayslip.salary_account_id.is_(None),
        ).values(salary_account_id=account_id))
    else:
        preference.account_id = account_id
        await db.flush()


async def ensure_salary_account(db: AsyncSession, user_id: int) -> int | None:
    existing = await salary_account_id(db, user_id)
    if existing is not None:
        return existing
    await lock_salary_account_setup(db, user_id)
    existing = await salary_account_id(db, user_id)
    if existing is not None:
        return existing
    matches = (await db.execute(select(SalaryAccount).where(
        SalaryAccount.user_id == user_id, func.lower(SalaryAccount.name) == "s-pankki",
    ))).scalars().all()
    if len(matches) > 1:
        return None
    if matches:
        account = matches[0]
        if account.currency != "EUR" or account.precision != 2 or account.kind == "jar":
            return None
    else:
        account = SalaryAccount(user_id=user_id, name="S-Pankki", kind="bank", currency="EUR", precision=2)
        db.add(account)
        await db.flush()
    await set_salary_account(db, user_id, account.id)
    return account.id


async def account_balances(
    db: AsyncSession,
    user_id: int,
    through_date,
) -> dict[int, int]:
    accounts = (await db.execute(select(SalaryAccount).where(SalaryAccount.user_id == user_id))).scalars().all()
    balances = {account.id: 0 for account in accounts}
    entries = (await db.execute(
        select(SalaryLedgerEntry).where(
            SalaryLedgerEntry.user_id == user_id,
            SalaryLedgerEntry.transaction_date <= through_date,
        )
    )).scalars().all()
    for entry in entries:
        if entry.source_account_id in balances:
            balances[entry.source_account_id] -= entry.source_amount_minor or 0
        if entry.destination_account_id in balances:
            balances[entry.destination_account_id] += entry.destination_amount_minor or 0
    salary_income = (await db.execute(
        select(SalaryPayslip.salary_account_id, func.sum(SalaryPayslip.actual_net_cents))
        .where(
            SalaryPayslip.user_id == user_id,
            SalaryPayslip.salary_account_id.is_not(None),
            SalaryPayslip.actual_net_cents.is_not(None),
            SalaryPayslip.received_date <= through_date,
        )
        .group_by(SalaryPayslip.salary_account_id)
    )).all()
    for account_id, amount in salary_income:
        if account_id in balances:
            balances[account_id] += amount
    return balances


async def negative_balance_warnings(
    db: AsyncSession,
    user_id: int,
    account_ids: set[int],
    start_date: dt.date,
    end_date: dt.date,
) -> list[str]:
    if not account_ids:
        return []
    accounts = (await db.execute(select(SalaryAccount).where(
        SalaryAccount.user_id == user_id, SalaryAccount.id.in_(account_ids),
    ))).scalars().all()
    account_names = {account.id: account.name for account in accounts}
    changes: dict[dt.date, dict[int, int]] = {start_date: {}}

    def add_change(day: dt.date, account_id: int | None, amount: int) -> None:
        if account_id in account_names:
            day_changes = changes.setdefault(day, {})
            day_changes[account_id] = day_changes.get(account_id, 0) + amount

    entries = (await db.execute(select(SalaryLedgerEntry).where(
        SalaryLedgerEntry.user_id == user_id, SalaryLedgerEntry.transaction_date <= end_date,
    ))).scalars().all()
    for entry in entries:
        add_change(entry.transaction_date, entry.source_account_id, -(entry.source_amount_minor or 0))
        add_change(entry.transaction_date, entry.destination_account_id, entry.destination_amount_minor or 0)
    income = (await db.execute(
        select(SalaryPayslip.salary_account_id, SalaryPayslip.received_date, SalaryPayslip.actual_net_cents)
        .where(
            SalaryPayslip.user_id == user_id,
            SalaryPayslip.salary_account_id.in_(account_names),
            SalaryPayslip.received_date <= end_date,
            SalaryPayslip.actual_net_cents.is_not(None),
        )
    )).all()
    for account_id, received_date, amount_cents in income:
        if received_date is not None:
            add_change(received_date, account_id, amount_cents)
    balances = {account_id: 0 for account_id in account_names}
    warned = set()
    warnings = []
    for day in sorted(changes):
        for account_id, amount in changes[day].items():
            balances[account_id] += amount
        if start_date <= day <= end_date:
            for account_id, balance in balances.items():
                if balance < 0 and account_id not in warned:
                    warnings.append(f"{account_names[account_id]} has a negative calculated balance on {day.isoformat()}.")
                    warned.add(account_id)
    return warnings