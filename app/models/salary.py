import datetime as dt
from typing import Optional

from sqlalchemy import Date, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base


class SalaryTaxSettings(Base):
    __tablename__ = "salary_tax_settings"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False, unique=True)
    withholding_rate: Mapped[str] = mapped_column(String(16), nullable=False)
    pension_rate: Mapped[str] = mapped_column(String(16), nullable=False)
    unemployment_rate: Mapped[str] = mapped_column(String(16), nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1)


class SalaryPayslip(Base):
    __tablename__ = "salary_payslips"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    salary_month: Mapped[str] = mapped_column(String(7), nullable=False, index=True)
    received_date: Mapped[Optional[dt.date]] = mapped_column(Date, nullable=True)
    label: Mapped[str] = mapped_column(String(100), nullable=False)
    base_cents: Mapped[int] = mapped_column(Integer, nullable=False)
    phone_benefit_cents: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    commuter_cents: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    withholding_rate: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    pension_rate: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    unemployment_rate: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    actual_withholding_cents: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    actual_pension_cents: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    actual_unemployment_cents: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    actual_net_cents: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    lines: Mapped[list["SalaryLine"]] = relationship(
        back_populates="payslip", cascade="all, delete-orphan", lazy="selectin"
    )


class SalaryLine(Base):
    __tablename__ = "salary_lines"

    id: Mapped[int] = mapped_column(primary_key=True)
    payslip_id: Mapped[int] = mapped_column(ForeignKey("salary_payslips.id", ondelete="CASCADE"), nullable=False)
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    amount_cents: Mapped[int] = mapped_column(Integer, nullable=False)
    payslip: Mapped["SalaryPayslip"] = relationship(back_populates="lines")


class SalaryReceipt(Base):
    __tablename__ = "salary_receipts"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    salary_month: Mapped[str] = mapped_column(String(7), nullable=False, index=True)
    received_date: Mapped[dt.date] = mapped_column(Date, nullable=False)
    amount_cents: Mapped[int] = mapped_column(Integer, nullable=False)
    notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)