import datetime as dt
from decimal import Decimal
from typing import Literal, Optional

from pydantic import BaseModel, Field, field_validator


class SalaryAccountInput(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    kind: Literal["bank", "wise", "jar", "other"]
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    precision: int = Field(default=2, ge=0, le=3)
    parent_account_id: Optional[int] = Field(default=None, gt=0)
    color: Optional[Literal["white", "green", "red", "purple", "blue", "yellow", "peach"]] = None

    @field_validator("name")
    @classmethod
    def clean_name(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Name is required")
        return value

    @field_validator("currency", mode="before")
    @classmethod
    def clean_currency(cls, value):
        return value.strip().upper() if isinstance(value, str) else value


class SalaryAccountUpdateInput(SalaryAccountInput):
    balance: Optional[Decimal] = Field(default=None, ge=-9999999999, le=9999999999, max_digits=16, decimal_places=3)
    expected_balance: Optional[Decimal] = Field(default=None, allow_inf_nan=False)
    use_for_salary: bool = False


class SalaryRecipientInput(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    precision: int = Field(default=2, ge=0, le=3)

    @field_validator("name")
    @classmethod
    def clean_name(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Name is required")
        return value

    @field_validator("currency", mode="before")
    @classmethod
    def clean_currency(cls, value):
        return value.strip().upper() if isinstance(value, str) else value


class SalaryLedgerEntryInput(BaseModel):
    kind: Literal["income", "expense", "refund", "transfer", "adjustment"]
    transaction_date: dt.date
    salary_month: Optional[str] = Field(default=None, pattern=r"^[0-9]{4}-(0[1-9]|1[0-2])$")
    exclude_from_salary_allocation: bool = False
    source_account_id: Optional[int] = Field(default=None, gt=0)
    destination_account_id: Optional[int] = Field(default=None, gt=0)
    recipient_id: Optional[int] = Field(default=None, gt=0)
    amount: Decimal = Field(ge=-9999999999, le=9999999999, max_digits=16, decimal_places=3)
    received_amount: Optional[Decimal] = Field(default=None, gt=0, le=9999999999, max_digits=16, decimal_places=3)
    exchange_rate: Optional[Decimal] = Field(default=None, gt=0, le=9999999999, max_digits=22, decimal_places=12)
    notes: Optional[str] = Field(default=None, max_length=1000)

    @field_validator("salary_month")
    @classmethod
    def valid_month(cls, value: Optional[str]) -> Optional[str]:
        if value is not None:
            dt.date.fromisoformat(value + "-01")
        return value


class SalaryIncomeLinkInput(BaseModel):
    payslip_id: int = Field(gt=0)
    account_id: int = Field(gt=0)


class SalaryBalanceCheckInput(BaseModel):
    account_id: int = Field(gt=0)
    checked_date: dt.date
    reported_amount: Decimal = Field(ge=-9999999999, le=9999999999, max_digits=16, decimal_places=3)
    notes: Optional[str] = Field(default=None, max_length=1000)