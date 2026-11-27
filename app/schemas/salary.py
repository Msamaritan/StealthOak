import datetime as dt
from decimal import Decimal
from typing import Literal, Optional

from pydantic import BaseModel, Field, field_validator, model_validator


class SalaryLineInput(BaseModel):
    kind: Literal["extra", "deduction"]
    name: str = Field(min_length=1, max_length=100)
    amount: Decimal = Field(ge=0, le=9999999999, max_digits=12, decimal_places=2)

    @field_validator("name")
    @classmethod
    def clean_name(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Name is required")
        return value


class SalaryMonthInput(BaseModel):
    salary_month: str = Field(pattern=r"^[0-9]{4}-(0[1-9]|1[0-2])$")

    @field_validator("salary_month")
    @classmethod
    def valid_month(cls, value: str) -> str:
        dt.date.fromisoformat(value + "-01")
        return value


class SalaryTaxSettingsInput(BaseModel):
    withholding_rate: Decimal = Field(ge=0, le=100, max_digits=9, decimal_places=6)
    pension_rate: Decimal = Field(ge=0, le=100, max_digits=9, decimal_places=6)
    unemployment_rate: Decimal = Field(ge=0, le=100, max_digits=9, decimal_places=6)


class SalaryCalculationInput(BaseModel):
    base: Decimal = Field(ge=0, le=9999999999, max_digits=12, decimal_places=2)
    phone_benefit: Decimal = Field(default=Decimal("0"), ge=0, le=9999999999, max_digits=12, decimal_places=2)
    commuter: Decimal = Field(default=Decimal("0"), ge=0, le=9999999999, max_digits=12, decimal_places=2)
    lines: list[SalaryLineInput] = Field(default_factory=list, max_length=50)

    @model_validator(mode="after")
    def validate_estimate(self):
        extras = sum((line.amount for line in self.lines if line.kind == "extra"), Decimal("0"))
        if self.commuter > self.base + extras + self.phone_benefit:
            raise ValueError("Commuter amount cannot exceed the taxable base")
        return self


class SalaryEstimateInput(SalaryCalculationInput):
    payslip_id: Optional[int] = Field(default=None, gt=0)
    settings_revision: Optional[int] = Field(default=None, gt=0)
    preserve_net_adjustment: bool = False
    actual_withholding: Optional[Decimal] = Field(default=None, ge=0, le=9999999999, max_digits=12, decimal_places=2)
    actual_pension: Optional[Decimal] = Field(default=None, ge=0, le=9999999999, max_digits=12, decimal_places=2)
    actual_unemployment: Optional[Decimal] = Field(default=None, ge=0, le=9999999999, max_digits=12, decimal_places=2)


class SalaryPayslipInput(SalaryMonthInput, SalaryCalculationInput):
    label: str = Field(min_length=1, max_length=100)
    received_date: Optional[dt.date] = None
    settings_revision: Optional[int] = Field(default=None, gt=0)
    actual_withholding: Optional[Decimal] = Field(default=None, ge=0, le=9999999999, max_digits=12, decimal_places=2)
    actual_pension: Optional[Decimal] = Field(default=None, ge=0, le=9999999999, max_digits=12, decimal_places=2)
    actual_unemployment: Optional[Decimal] = Field(default=None, ge=0, le=9999999999, max_digits=12, decimal_places=2)
    actual_net: Optional[Decimal] = Field(default=None, ge=0, le=9999999999, max_digits=12, decimal_places=2)
    notes: Optional[str] = Field(default=None, max_length=1000)

    @field_validator("label")
    @classmethod
    def clean_label(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Label is required")
        return value

class SalaryReceiptInput(SalaryMonthInput):
    received_date: dt.date
    amount: Decimal = Field(gt=0, le=9999999999, max_digits=12, decimal_places=2)
    notes: Optional[str] = Field(default=None, max_length=1000)