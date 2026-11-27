from decimal import Decimal, ROUND_HALF_UP


def calculate_salary_estimate(
    base_cents: int,
    extras_cents: int,
    phone_benefit_cents: int,
    commuter_cents: int,
    withholding_rate: Decimal,
    pension_rate: Decimal,
    unemployment_rate: Decimal,
    other_deductions_cents: int = 0,
) -> dict[str, int]:
    taxable_cents = base_cents + extras_cents + phone_benefit_cents

    def deduction(amount_cents: int, rate: Decimal) -> int:
        return int((Decimal(amount_cents) * rate / 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))

    withholding = deduction(taxable_cents - commuter_cents, withholding_rate)
    pension = deduction(taxable_cents, pension_rate)
    unemployment = deduction(taxable_cents, unemployment_rate)
    total_deductions = withholding + pension + unemployment
    return {
        "withholding_cents": withholding,
        "pension_cents": pension,
        "unemployment_cents": unemployment,
        "total_deductions_cents": total_deductions,
        "net_cents": base_cents + extras_cents - commuter_cents - total_deductions - other_deductions_cents,
    }