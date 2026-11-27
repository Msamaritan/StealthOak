import datetime as dt
from decimal import Decimal
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models import SalaryLine, SalaryPayslip, SalaryReceipt, SalaryTaxSettings, User
from app.routers.auth import get_current_user
from app.schemas.salary import SalaryCalculationInput, SalaryEstimateInput, SalaryPayslipInput, SalaryReceiptInput, SalaryTaxSettingsInput
from app.services.salary_calculator import calculate_salary_estimate
from app.services.salary_ledger import SALARY_CURRENCIES, ensure_salary_account, negative_balance_warnings
from app.utils import get_configured_templates

router = APIRouter(prefix="/salary-manager", tags=["Salary Manager"])
templates = get_configured_templates()


def _required_cents(value: Decimal) -> int:
    return int(value * 100)


def _cents(value: Optional[Decimal]) -> Optional[int]:
    return _required_cents(value) if value is not None else None


def _amount(value: Optional[int]) -> Optional[str]:
    return f"{Decimal(value) / 100:.2f}" if value is not None else None


def _serialize_payslip(payslip: SalaryPayslip) -> dict:
    extras = sum(line.amount_cents for line in payslip.lines if line.kind == "extra")
    rates = (payslip.withholding_rate, payslip.pension_rate, payslip.unemployment_rate)
    estimate = None
    if all(rate is not None for rate in rates):
        calculation = calculate_salary_estimate(
            payslip.base_cents, extras, payslip.phone_benefit_cents, payslip.commuter_cents,
            Decimal(payslip.withholding_rate), Decimal(payslip.pension_rate), Decimal(payslip.unemployment_rate),
            other_deductions_cents=sum(line.amount_cents for line in payslip.lines if line.kind == "deduction"),
        )
        estimate = {key.removesuffix("_cents"): _amount(value) for key, value in calculation.items()}

    actual_deductions = (
        payslip.actual_withholding_cents, payslip.actual_pension_cents, payslip.actual_unemployment_cents
    )
    tax_total = None
    actual_total = None
    if all(value is not None for value in actual_deductions):
        tax_total = sum(actual_deductions)
        actual_total = tax_total + sum(
            line.amount_cents for line in payslip.lines if line.kind == "deduction"
        )
    return {
        "id": payslip.id,
        "salary_month": payslip.salary_month,
        "received_date": payslip.received_date.isoformat() if payslip.received_date else None,
        "label": payslip.label,
        "base": _amount(payslip.base_cents),
        "phone_benefit": _amount(payslip.phone_benefit_cents),
        "commuter": _amount(payslip.commuter_cents),
        "withholding_rate": payslip.withholding_rate,
        "pension_rate": payslip.pension_rate,
        "unemployment_rate": payslip.unemployment_rate,
        "actual_withholding": _amount(payslip.actual_withholding_cents),
        "actual_pension": _amount(payslip.actual_pension_cents),
        "actual_unemployment": _amount(payslip.actual_unemployment_cents),
        "actual_net": _amount(payslip.actual_net_cents),
        "tax_deductions": _amount(tax_total),
        "actual_deductions": _amount(actual_total),
        "notes": payslip.notes or "",
        "lines": [{"kind": line.kind, "name": line.name, "amount": _amount(line.amount_cents)} for line in payslip.lines],
        "estimate": estimate,
    }


async def _owned_record(db: AsyncSession, model, record_id: int, user_id: int):
    result = await db.execute(select(model).where(model.id == record_id, model.user_id == user_id))
    record = result.scalar_one_or_none()
    if record is None:
        raise HTTPException(status_code=404, detail="Record not found")
    return record


def _apply_payslip(payslip: SalaryPayslip, data: SalaryPayslipInput) -> None:
    payslip.salary_month = data.salary_month
    if "received_date" in data.model_fields_set:
        payslip.received_date = data.received_date
    payslip.label = data.label
    for field in ("base", "phone_benefit", "commuter", "actual_withholding", "actual_pension", "actual_unemployment", "actual_net"):
        setattr(payslip, field + "_cents", _cents(getattr(data, field)))
    payslip.notes = data.notes.strip() if data.notes else None
    payslip.lines = [
        SalaryLine(kind=line.kind, name=line.name, amount_cents=_cents(line.amount))
        for line in data.lines
    ]


async def _tax_settings(db: AsyncSession, user_id: int) -> Optional[SalaryTaxSettings]:
    result = await db.execute(select(SalaryTaxSettings).where(SalaryTaxSettings.user_id == user_id))
    return result.scalar_one_or_none()


def _calculate_values(data: SalaryCalculationInput, rates: tuple[str, str, str]) -> dict[str, int]:
    extras = sum(_required_cents(line.amount) for line in data.lines if line.kind == "extra")
    return calculate_salary_estimate(
        _required_cents(data.base), extras, _required_cents(data.phone_benefit), _required_cents(data.commuter),
        Decimal(rates[0]), Decimal(rates[1]), Decimal(rates[2]),
        other_deductions_cents=sum(_required_cents(line.amount) for line in data.lines if line.kind == "deduction"),
    )


@router.get("", response_class=HTMLResponse)
async def salary_page(
    request: Request,
    month: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    selected_month = month or dt.date.today().strftime("%Y-%m")
    try:
        if len(selected_month) != 7 or dt.date.fromisoformat(selected_month + "-01").strftime("%Y-%m") != selected_month:
            raise ValueError()
    except ValueError:
        raise HTTPException(status_code=400, detail="Month must be YYYY-MM")

    result = await db.execute(
        select(SalaryPayslip).where(SalaryPayslip.user_id == current_user.id, SalaryPayslip.salary_month == selected_month)
        .order_by(SalaryPayslip.id.desc())
    )
    payslips = [_serialize_payslip(record) for record in result.scalars().all()]
    settings = await _tax_settings(db, current_user.id)
    suggested = None
    if settings is None:
        result = await db.execute(
            select(SalaryPayslip).where(
                SalaryPayslip.user_id == current_user.id,
                SalaryPayslip.withholding_rate.is_not(None),
                SalaryPayslip.pension_rate.is_not(None),
                SalaryPayslip.unemployment_rate.is_not(None),
            ).order_by(SalaryPayslip.salary_month.desc(), SalaryPayslip.id.desc()).limit(1)
        )
        suggested = result.scalar_one_or_none()
    rates_source = settings or suggested
    tax_settings = {
        field: getattr(rates_source, field) if rates_source else ""
        for field in ("withholding_rate", "pension_rate", "unemployment_rate")
    }
    tax_settings["configured"] = settings is not None
    tax_settings["revision"] = settings.revision if settings else None
    actual_values = [Decimal(record["actual_net"]) for record in payslips if record["actual_net"] is not None]
    gross_values = [
        Decimal(record["base"]) + Decimal(record["phone_benefit"])
        + sum((Decimal(line["amount"]) for line in record["lines"] if line["kind"] == "extra"), Decimal("0"))
        for record in payslips
    ]
    actual_deduction_values = [
        Decimal(record["actual_deductions"]) for record in payslips
        if record["actual_deductions"] is not None
    ]
    return templates.TemplateResponse("salary.html", {
        "request": request,
        "current_user": current_user,
        "selected_month": selected_month,
        "payslips": payslips,
        "tax_settings": tax_settings,
        "ledger_currencies": SALARY_CURRENCIES,
        "total_gross": f"{sum(gross_values, Decimal('0')):.2f}" if payslips else None,
        "total_received": f"{sum(actual_values, Decimal('0')):.2f}" if payslips and len(actual_values) == len(payslips) else None,
        "total_actual_deductions": f"{sum(actual_deduction_values, Decimal('0')):.2f}" if payslips and len(actual_deduction_values) == len(payslips) else None,
    })


@router.put("/tax-settings")
async def update_tax_settings(
    data: SalaryTaxSettingsInput,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    settings = await _tax_settings(db, current_user.id)
    if settings is None:
        settings = SalaryTaxSettings(user_id=current_user.id, revision=1)
        db.add(settings)
    else:
        settings.revision += 1
    settings.withholding_rate = str(data.withholding_rate)
    settings.pension_rate = str(data.pension_rate)
    settings.unemployment_rate = str(data.unemployment_rate)
    await db.flush()
    return {"revision": settings.revision}


@router.post("/payslips/estimate")
async def estimate_payslip(
    data: SalaryEstimateInput,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    if data.payslip_id is not None:
        source = await _owned_record(db, SalaryPayslip, data.payslip_id, current_user.id)
    else:
        source = await _tax_settings(db, current_user.id)
        if source is not None and data.settings_revision is not None and data.settings_revision != source.revision:
            raise HTTPException(status_code=409, detail="Tax settings changed. Reload the page before continuing.")
    if source is None or any(getattr(source, field) is None for field in ("withholding_rate", "pension_rate", "unemployment_rate")):
        raise HTTPException(status_code=400, detail="Tax rates are not available for this payslip.")
    rates = (source.withholding_rate, source.pension_rate, source.unemployment_rate)
    values = _calculate_values(data, rates)
    for field in ("withholding", "pension", "unemployment"):
        actual = getattr(data, "actual_" + field)
        if actual is not None:
            values["net_cents"] += values[field + "_cents"] - _cents(actual)
    if data.payslip_id is not None and data.preserve_net_adjustment:
        deductions = (source.actual_withholding_cents, source.actual_pension_cents, source.actual_unemployment_cents)
        if source.actual_net_cents is not None and all(value is not None for value in deductions):
            original_extras = sum(line.amount_cents for line in source.lines if line.kind == "extra")
            original_other = sum(line.amount_cents for line in source.lines if line.kind == "deduction")
            original_calculated_net = source.base_cents + original_extras - source.commuter_cents - sum(deductions) - original_other
            values["net_cents"] += source.actual_net_cents - original_calculated_net
    if values["net_cents"] < 0:
        raise HTTPException(status_code=400, detail="Deductions exceed the estimated cash salary.")
    return {key.removesuffix("_cents"): _amount(value) for key, value in values.items()}


@router.post("/payslips")
async def create_payslip(
    data: SalaryPayslipInput,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    settings = await _tax_settings(db, current_user.id)
    if settings is None:
        raise HTTPException(status_code=400, detail="Set your tax rates before adding a payslip.")
    if data.settings_revision is not None and data.settings_revision != settings.revision:
        raise HTTPException(status_code=409, detail="Tax settings changed. Reload the page before continuing.")
    if data.received_date is None:
        raise HTTPException(status_code=400, detail="Enter the date the salary was received.")
    account_id = await ensure_salary_account(db, current_user.id)
    if account_id is None:
        raise HTTPException(status_code=409, detail="Choose a EUR salary account in Accounts and Jars before saving a payslip.")
    rates = (settings.withholding_rate, settings.pension_rate, settings.unemployment_rate)
    values = _calculate_values(data, rates)
    payslip = SalaryPayslip(user_id=current_user.id, salary_account_id=account_id)
    _apply_payslip(payslip, data)
    payslip.withholding_rate, payslip.pension_rate, payslip.unemployment_rate = rates
    for field in ("withholding", "pension", "unemployment"):
        if getattr(payslip, "actual_" + field + "_cents") is None:
            setattr(payslip, "actual_" + field + "_cents", values[field + "_cents"])
    if payslip.actual_net_cents is None:
        payslip.actual_net_cents = (
            _cents(data.base) + sum(_cents(line.amount) for line in data.lines if line.kind == "extra")
            - _cents(data.commuter) - payslip.actual_withholding_cents - payslip.actual_pension_cents
            - payslip.actual_unemployment_cents - sum(_cents(line.amount) for line in data.lines if line.kind == "deduction")
        )
        if payslip.actual_net_cents < 0:
            raise HTTPException(status_code=400, detail="Deductions exceed the cash salary.")
    db.add(payslip)
    await db.flush()
    return {"id": payslip.id}


@router.put("/payslips/{payslip_id}")
async def update_payslip(
    payslip_id: int,
    data: SalaryPayslipInput,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    if await ensure_salary_account(db, current_user.id) is None:
        raise HTTPException(status_code=409, detail="Choose a EUR salary account in Accounts and Jars before saving a payslip.")
    payslip = await _owned_record(db, SalaryPayslip, payslip_id, current_user.id)
    previous_date = payslip.received_date
    received_date = data.received_date if "received_date" in data.model_fields_set else payslip.received_date
    if received_date is None:
        raise HTTPException(status_code=400, detail="Enter the date the salary was received.")
    _apply_payslip(payslip, data)
    await db.flush()
    warnings = []
    account_id = payslip.salary_account_id
    if account_id is not None and (previous_date is not None or received_date is not None):
        dates = [date for date in (previous_date, received_date) if date is not None]
        warnings = await negative_balance_warnings(
            db, current_user.id, {account_id}, min(dates), max(dt.date.today(), *dates),
        )
    return {"id": payslip.id, "warnings": warnings}


@router.delete("/payslips/{payslip_id}")
async def delete_payslip(
    payslip_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await ensure_salary_account(db, current_user.id)
    payslip = await _owned_record(db, SalaryPayslip, payslip_id, current_user.id)
    account_id = payslip.salary_account_id
    received_date = payslip.received_date
    await db.delete(payslip)
    await db.flush()
    warnings = []
    if account_id is not None and received_date is not None:
        warnings = await negative_balance_warnings(
            db, current_user.id, {account_id}, received_date, max(dt.date.today(), received_date),
        )
    return {"success": True, "warnings": warnings}


@router.post("/receipts")
async def create_receipt(
    data: SalaryReceiptInput,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    receipt = SalaryReceipt(
        user_id=current_user.id, salary_month=data.salary_month, received_date=data.received_date,
        amount_cents=_cents(data.amount), notes=data.notes.strip() if data.notes else None,
    )
    db.add(receipt)
    await db.flush()
    return {"id": receipt.id}


@router.put("/receipts/{receipt_id}")
async def update_receipt(
    receipt_id: int,
    data: SalaryReceiptInput,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    receipt = await _owned_record(db, SalaryReceipt, receipt_id, current_user.id)
    receipt.salary_month = data.salary_month
    receipt.received_date = data.received_date
    receipt.amount_cents = _cents(data.amount)
    receipt.notes = data.notes.strip() if data.notes else None
    await db.flush()
    return {"id": receipt.id}


@router.delete("/receipts/{receipt_id}")
async def delete_receipt(
    receipt_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    receipt = await _owned_record(db, SalaryReceipt, receipt_id, current_user.id)
    await db.delete(receipt)
    return {"success": True}