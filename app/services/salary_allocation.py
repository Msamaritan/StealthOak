from itertools import groupby

from app.models import SalaryAccount, SalaryLedgerEntry, SalaryPayslip, SalaryRecipient
from app.services.salary_ledger import format_minor_units


def salary_allocation(
    payslips: list[SalaryPayslip],
    entries: list[SalaryLedgerEntry],
    accounts: dict[int, SalaryAccount],
    recipients: dict[int, SalaryRecipient],
    month: str,
) -> dict:
    issues = []
    events = []
    total_salary = 0
    for payslip in payslips:
        if payslip.received_date is None or payslip.salary_account_id not in accounts or payslip.actual_net_cents is None:
            issues.append({"entry_id": None, "message": "A payslip is missing its received date, net salary or salary account."})
            continue
        total_salary += payslip.actual_net_cents
        events.append((payslip.received_date, 0, payslip.id, payslip))
    for entry in entries:
        if entry.kind in ("transfer", "expense") and not entry.exclude_from_salary_allocation:
            events.append((entry.transaction_date, 1, entry.id, entry))
    events.sort(key=lambda event: event[:3])

    pools: dict[int, list[int]] = {}
    destinations: dict[tuple[str, int | str, int], list[int]] = {}
    for _, day_events in groupby(events, key=lambda event: event[0]):
        pending = []
        unassigned = []
        day_accounts = {account_id for account_id, pool in pools.items() if pool[0] > 0}
        for _, _, _, record in day_events:
            if isinstance(record, SalaryPayslip):
                pool = pools.setdefault(record.salary_account_id, [0, 0])
                pool[0] += record.actual_net_cents
                pool[1] += record.actual_net_cents
                if record.actual_net_cents > 0:
                    day_accounts.add(record.salary_account_id)
            elif record.salary_month is None:
                unassigned.append(record)
            elif record.salary_month == month:
                pending.append(record)

        while pending:
            deferred = []
            progressed = False
            for record in pending:
                source = accounts.get(record.source_account_id)
                amount = record.source_amount_minor or 0
                pool = pools.get(record.source_account_id, [0, 0])
                target_account = accounts.get(record.destination_account_id)
                recipient = recipients.get(record.recipient_id)
                if source is None or amount <= 0 or (record.kind == "transfer" and (
                    (target_account is None and recipient is None)
                    or record.destination_amount_minor is None or record.destination_amount_minor <= 0
                )):
                    issues.append({"entry_id": record.id, "message": f"Activity {record.id} has invalid source, destination or amount."})
                    continue
                if amount > pool[0]:
                    deferred.append(record)
                    continue
                progressed = True
                salary_basis = pool[1] if amount == pool[0] else pool[1] * amount // pool[0]
                pool[0] -= amount
                pool[1] -= salary_basis
                if record.kind == "expense":
                    destination = destinations.setdefault(("expense", source.currency, source.precision), [0, 0])
                    destination[0] += amount
                    destination[1] += salary_basis
                elif target_account is not None:
                    destination = pools.setdefault(target_account.id, [0, 0])
                    destination[0] += record.destination_amount_minor
                    destination[1] += salary_basis
                    day_accounts.add(target_account.id)
                else:
                    destination = destinations.setdefault(("recipient", recipient.id, recipient.precision), [0, 0])
                    destination[0] += record.destination_amount_minor
                    destination[1] += salary_basis
            if not progressed:
                for record in deferred:
                    issues.append({
                        "entry_id": record.id,
                        "message": f"Activity {record.id} ({record.transaction_date.isoformat()}) exceeds the traced salary available in its source account. "
                        "Edit its Salary month, mark it as not salary-funded, or split it into separate activities.",
                    })
                break
            pending = deferred
        for record in unassigned:
            if record.source_account_id in day_accounts:
                issues.append({
                    "entry_id": record.id,
                    "activity_month": record.transaction_date.strftime("%Y-%m"),
                    "message": f"Activity {record.id} ({record.transaction_date.isoformat()}) needs a Salary month assignment or exclusion.",
                })

    items = []
    if not issues:
        salary_account_ids = {payslip.salary_account_id for payslip in payslips}
        for account_id, (amount, basis) in pools.items():
            if amount == 0:
                continue
            account = accounts[account_id]
            items.append({
                "label": account.name, "amount_display": format_minor_units(amount, account.currency, account.precision),
                "salary_basis_display": format_minor_units(basis, "EUR", 2),
                "category": "remaining" if account_id in salary_account_ids else "outflow",
            })
        for (kind, identifier, precision), (amount, basis) in destinations.items():
            if amount == 0:
                continue
            if kind == "recipient":
                recipient = recipients[identifier]
                label, currency = recipient.name, recipient.currency
            else:
                label, currency = "Expenses", identifier
            items.append({
                "label": label, "amount_display": format_minor_units(amount, currency, precision),
                "salary_basis_display": format_minor_units(basis, "EUR", 2),
                "category": "outflow",
            })
    return {
        "salary_display": format_minor_units(total_salary, "EUR", 2),
        "salary_has_amount": total_salary != 0,
        "has_payslips": bool(payslips), "items": items, "issues": issues,
    }
