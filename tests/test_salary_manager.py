import base64
import datetime as dt
import json
import unittest
from decimal import Decimal
from unittest.mock import patch

import httpx
from itsdangerous import TimestampSigner
from sqlalchemy import event, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app import create_app
from app.database import (
    Base, _ensure_payslip_salary_account, _ensure_salary_entry_allocation_exclusion,
    _ensure_salary_received_date, get_db,
)
from app.models import (
    SalaryAccount, SalaryAccountPreference, SalaryBalanceCheck, SalaryIncomeLink, SalaryLedgerEntry, SalaryLine,
    SalaryPayslip, SalaryReceipt, SalaryRecipient, SalaryTaxSettings, User,
)
from app.services.salary_calculator import calculate_salary_estimate
from app.services.salary_ledger import account_balances, convert_minor_units
from config import settings


class SalaryManagerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")

        @event.listens_for(self.engine.sync_engine, "connect")
        def enable_foreign_keys(connection, connection_record):
            connection.execute("PRAGMA foreign_keys=ON")

        self.factory = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with self.factory() as session:
            self.users = [
                User(username=name, display_name=name, hashed_password="unused", security_question="Test?", security_answer_hash="unused")
                for name in ("alice", "bob")
            ]
            session.add_all(self.users)
            await session.commit()
        self.app = create_app()

        async def test_db():
            async with self.factory() as session:
                try:
                    yield session
                    await session.commit()
                except Exception:
                    await session.rollback()
                    raise

        self.app.dependency_overrides[get_db] = test_db
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="http://test")
        self.payslip = {
            "salary_month": "2026-12", "received_date": "2027-01-03", "label": "December salary", "base": "4006.00",
            "phone_benefit": "20.00", "commuter": "50.00", "actual_withholding": "785.51",
            "actual_pension": "313.61", "actual_unemployment": "38.00", "actual_net": "3000.00",
            "notes": "Pay statement", "lines": [
                {"kind": "extra", "name": "Bonus", "amount": "270.00"},
                {"kind": "deduction", "name": "Other", "amount": "5.00"},
            ],
        }
        self.rates = {"withholding_rate": "18.5", "pension_rate": "7.3", "unemployment_rate": "0.88463"}

    async def asyncTearDown(self):
        await self.client.aclose()
        self.app.dependency_overrides.clear()
        await self.engine.dispose()

    def login(self, user):
        self.client.cookies.clear()
        payload = base64.b64encode(json.dumps({"user_id": user.id}).encode())
        self.client.cookies.set("stealthoak_session", TimestampSigner(settings.secret_key).sign(payload).decode())

    async def configure_rates(self):
        response = await self.client.put("/salary-manager/tax-settings", json=self.rates)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["revision"]

    def test_estimate_uses_workbook_bases_and_exact_rounding(self):
        result = calculate_salary_estimate(
            400600, 27000, 2000, 5000, Decimal("18.5"), Decimal("7.3"), Decimal("0.88463")
        )
        self.assertEqual(result, {
            "withholding_cents": 78551, "pension_cents": 31361, "unemployment_cents": 3800,
            "total_deductions_cents": 113712, "net_cents": 308888,
        })
        rounded = calculate_salary_estimate(5, 0, 0, 0, Decimal("10"), Decimal("0"), Decimal("0"))
        self.assertEqual(rounded["withholding_cents"], 1)
        bonus_and_deduction = calculate_salary_estimate(
            100000, 10000, 0, 0, Decimal("20"), Decimal("10"), Decimal("5"),
            other_deductions_cents=2500,
        )
        self.assertEqual(bonus_and_deduction, {
            "withholding_cents": 22000, "pension_cents": 11000, "unemployment_cents": 5500,
            "total_deductions_cents": 38500, "net_cents": 69000,
        })

    async def test_authentication_and_user_isolation(self):
        requests = [
            ("GET", "/salary-manager", None),
            ("PUT", "/salary-manager/tax-settings", self.rates),
            ("POST", "/salary-manager/payslips/estimate", {"base": "100"}),
            ("POST", "/salary-manager/payslips", self.payslip),
            ("PUT", "/salary-manager/payslips/1", self.payslip),
            ("DELETE", "/salary-manager/payslips/1", None),
            ("POST", "/salary-manager/receipts", {"salary_month": "2026-12", "received_date": "2027-01-03", "amount": "200"}),
            ("PUT", "/salary-manager/receipts/1", {"salary_month": "2026-12", "received_date": "2027-01-03", "amount": "200"}),
            ("DELETE", "/salary-manager/receipts/1", None),
        ]
        for method, path, body in requests:
            response = await self.client.request(method, path, json=body)
            self.assertEqual(response.status_code, 303)
            self.assertEqual(response.headers["location"], "/login")

        self.login(self.users[0])
        await self.configure_rates()
        created = await self.client.post("/salary-manager/payslips", json={**self.payslip, "user_id": self.users[1].id})
        self.assertEqual(created.status_code, 200)
        payslip_id = created.json()["id"]
        receipt = {"salary_month": "2026-12", "received_date": "2027-01-03", "amount": "200", "notes": "Alice private"}
        created_receipt = await self.client.post("/salary-manager/receipts", json={**receipt, "user_id": self.users[1].id})
        self.assertEqual(created_receipt.status_code, 200)
        receipt_id = created_receipt.json()["id"]

        self.login(self.users[1])
        page = await self.client.get("/salary-manager", params={"month": "2026-12"})
        self.assertEqual(page.status_code, 200)
        self.assertNotIn("December salary", page.text)
        self.assertNotIn("Alice private", page.text)
        for method, path, body in [
            ("PUT", f"/salary-manager/payslips/{payslip_id}", self.payslip),
            ("DELETE", f"/salary-manager/payslips/{payslip_id}", None),
            ("PUT", f"/salary-manager/receipts/{receipt_id}", receipt),
            ("DELETE", f"/salary-manager/receipts/{receipt_id}", None),
        ]:
            response = await self.client.request(method, path, json=body)
            self.assertEqual(response.status_code, 404)
        preview = await self.client.post("/salary-manager/payslips/estimate", json={"base": "100", "payslip_id": payslip_id})
        self.assertEqual(preview.status_code, 404)

        async with self.factory() as session:
            payslip = await session.get(SalaryPayslip, payslip_id)
            saved_receipt = await session.get(SalaryReceipt, receipt_id)
            self.assertEqual(payslip.user_id, self.users[0].id)
            self.assertEqual(saved_receipt.user_id, self.users[0].id)

    async def test_monthly_payslips_and_rate_carry_forward(self):
        self.login(self.users[0])
        await self.configure_rates()
        for label in ("December salary", "Holiday payment"):
            response = await self.client.post("/salary-manager/payslips", json={**self.payslip, "label": label})
            self.assertEqual(response.status_code, 200, response.text)
        response = await self.client.post("/salary-manager/receipts", json={
            "salary_month": "2026-12", "received_date": "2027-01-03", "amount": "3000.01", "notes": "Later payment",
        })
        self.assertEqual(response.status_code, 200, response.text)
        page = await self.client.get("/salary-manager", params={"month": "2026-12"})
        self.assertEqual(page.status_code, 200)
        for text in ("December salary", "Holiday payment", "03/01/2027", "8,592.00", "6,000.00", "2,284.24"):
            self.assertIn(text, page.text)
        self.assertNotIn("Later payment", page.text)
        self.assertNotIn("3,000.01", page.text)
        january = await self.client.get("/salary-manager", params={"month": "2027-01"})
        self.assertNotIn("Later payment", january.text)
        self.assertIn('"withholding_rate": "18.5"', january.text)
        self.assertIn('"unemployment_rate": "0.88463"', january.text)
        self.login(self.users[1])
        other = await self.client.get("/salary-manager", params={"month": "2027-01"})
        self.assertIn('"withholding_rate": ""', other.text)

    async def test_payslip_net_is_received_salary_with_an_independent_date(self):
        self.login(self.users[0])
        await self.configure_rates()
        payload = {**self.payslip, "received_date": "2027-01-03"}
        created = await self.client.post("/salary-manager/payslips", json=payload)
        self.assertEqual(created.status_code, 200)
        legacy_receipt = await self.client.post("/salary-manager/receipts", json={
            "salary_month": "2026-12", "received_date": "2027-01-03", "amount": "9999", "notes": "Legacy receipt",
        })
        self.assertEqual(legacy_receipt.status_code, 200)
        page = await self.client.get("/salary-manager", params={"month": "2026-12"})
        self.assertEqual(page.status_code, 200)
        self.assertIn("03/01/2027", page.text)
        self.assertIn('"received_date": "2027-01-03"', page.text)
        self.assertIn("3,000.00", page.text)
        self.assertNotIn("9,999.00", page.text)
        self.assertNotIn("Legacy receipt", page.text)
        self.assertNotIn('id="add-receipt"', page.text)
        january = await self.client.get("/salary-manager", params={"month": "2027-01"})
        self.assertNotIn("December salary", january.text)
        async with self.factory() as session:
            record = await session.get(SalaryPayslip, created.json()["id"])
            self.assertEqual(record.received_date.isoformat(), "2027-01-03")
            self.assertIsNotNone(await session.get(SalaryReceipt, legacy_receipt.json()["id"]))
        without_date = {key: value for key, value in payload.items() if key != "received_date"}
        updated = await self.client.put(f"/salary-manager/payslips/{created.json()['id']}", json=without_date)
        self.assertEqual(updated.status_code, 200)
        async with self.factory() as session:
            record = await session.get(SalaryPayslip, created.json()["id"])
            self.assertEqual(record.received_date.isoformat(), "2027-01-03")

    async def test_legacy_payslip_date_migration_preserves_records(self):
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        try:
            async with engine.begin() as connection:
                await connection.exec_driver_sql("CREATE TABLE salary_payslips (id INTEGER PRIMARY KEY, label TEXT, actual_net_cents INTEGER)")
                await connection.exec_driver_sql("INSERT INTO salary_payslips (id, label, actual_net_cents) VALUES (7, 'Existing', 12345)")
                await connection.run_sync(_ensure_salary_received_date)
                await connection.run_sync(_ensure_salary_received_date)
                result = await connection.exec_driver_sql("SELECT id, label, actual_net_cents, received_date FROM salary_payslips")
                self.assertEqual(result.all(), [(7, "Existing", 12345, None)])
        finally:
            await engine.dispose()

    async def test_legacy_payslip_account_migration_preserves_records(self):
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        try:
            async with engine.begin() as connection:
                await connection.exec_driver_sql("CREATE TABLE salary_accounts (id INTEGER PRIMARY KEY)")
                await connection.exec_driver_sql("CREATE TABLE salary_payslips (id INTEGER PRIMARY KEY, label TEXT)")
                await connection.exec_driver_sql("INSERT INTO salary_payslips (id, label) VALUES (7, 'Existing')")
                await connection.run_sync(_ensure_payslip_salary_account)
                await connection.run_sync(_ensure_payslip_salary_account)
                result = await connection.exec_driver_sql("SELECT id, label, salary_account_id FROM salary_payslips")
                self.assertEqual(result.all(), [(7, "Existing", None)])
        finally:
            await engine.dispose()

    async def test_legacy_activity_allocation_migration_preserves_records(self):
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        try:
            async with engine.begin() as connection:
                await connection.exec_driver_sql("CREATE TABLE salary_ledger_entries (id INTEGER PRIMARY KEY, notes TEXT)")
                await connection.exec_driver_sql("INSERT INTO salary_ledger_entries (id, notes) VALUES (7, 'Existing')")
                await connection.run_sync(_ensure_salary_entry_allocation_exclusion)
                await connection.run_sync(_ensure_salary_entry_allocation_exclusion)
                result = await connection.exec_driver_sql("SELECT id, notes, exclude_from_salary_allocation FROM salary_ledger_entries")
                self.assertEqual(result.all(), [(7, "Existing", 0)])
        finally:
            await engine.dispose()

    async def test_legacy_account_color_migration_preserves_records(self):
        from app.database import _ensure_salary_account_color

        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        try:
            async with engine.begin() as connection:
                await connection.exec_driver_sql("CREATE TABLE salary_accounts (id INTEGER PRIMARY KEY, name TEXT)")
                await connection.exec_driver_sql("INSERT INTO salary_accounts (id, name) VALUES (7, 'Existing')")
                await connection.run_sync(_ensure_salary_account_color)
                await connection.run_sync(_ensure_salary_account_color)
                result = await connection.exec_driver_sql("SELECT id, name, color FROM salary_accounts")
                self.assertEqual(result.all(), [(7, "Existing", None)])
        finally:
            await engine.dispose()

    async def test_edits_delete_and_unknown_estimates(self):
        self.login(self.users[0])
        async with self.factory() as session:
            record = SalaryPayslip(user_id=self.users[0].id, salary_month="2026-12", label="Legacy", base_cents=10000, phone_benefit_cents=0, commuter_cents=0, lines=[])
            session.add(record)
            await session.commit()
            payslip_id = record.id
        page = await self.client.get("/salary-manager", params={"month": "2026-12"})
        self.assertIn('"estimate": null', page.text)
        changed = {**self.payslip, "salary_month": "2027-01", "lines": [{"kind": "extra", "name": "New bonus", "amount": "1.23"}]}
        response = await self.client.put(f"/salary-manager/payslips/{payslip_id}", json=changed)
        self.assertEqual(response.status_code, 200)
        async with self.factory() as session:
            record = await session.get(SalaryPayslip, payslip_id)
            self.assertEqual(record.salary_month, "2027-01")
            self.assertEqual([(line.name, line.amount_cents) for line in record.lines], [("New bonus", 123)])
        receipt = await self.client.post("/salary-manager/receipts", json={"salary_month": "2026-12", "received_date": "2026-12-01", "amount": "5"})
        receipt_id = receipt.json()["id"]
        changed_receipt = {"salary_month": "2027-01", "received_date": "2027-02-01", "amount": "8.22"}
        self.assertEqual((await self.client.put(f"/salary-manager/receipts/{receipt_id}", json=changed_receipt)).status_code, 200)
        self.assertEqual((await self.client.delete(f"/salary-manager/receipts/{receipt_id}")).status_code, 200)
        self.assertEqual((await self.client.delete(f"/salary-manager/payslips/{payslip_id}")).status_code, 200)
        async with self.factory() as session:
            self.assertEqual((await session.execute(select(SalaryLine))).scalars().all(), [])
            self.assertIsNone(await session.get(SalaryReceipt, receipt_id))

    async def test_admin_delete_removes_only_target_salary_data_without_foreign_keys(self):
        async with self.factory() as session:
            admin = await session.get(User, self.users[0].id)
            admin.is_admin = True
            await session.commit()
        for user in self.users:
            self.login(user)
            await self.configure_rates()
            created = await self.client.post("/salary-manager/payslips", json=self.payslip)
            self.assertEqual(created.status_code, 200)
            payslip_id = created.json()["id"]
            created = await self.client.post("/salary-manager/receipts", json={
                "salary_month": "2026-12", "received_date": "2026-12-01", "amount": "10",
            })
            self.assertEqual(created.status_code, 200)
            bank = await self.ledger_account("Bank", "bank")
            wise = await self.ledger_account("Wise", "wise")
            await self.ledger_account("Jar", "jar", parent=wise)
            recipient = await self.client.post("/salary-manager/ledger/recipients", json={"name": "Recipient", "currency": "INR"})
            self.assertEqual(recipient.status_code, 200)
            entry = await self.client.post("/salary-manager/ledger/entries", json={
                "kind": "transfer", "transaction_date": "2026-12-01", "source_account_id": bank,
                "recipient_id": recipient.json()["id"], "amount": "10", "exchange_rate": "110",
            })
            self.assertEqual(entry.status_code, 200)
            check = await self.client.post("/salary-manager/ledger/balance-checks", json={
                "account_id": bank, "checked_date": "2026-12-01", "reported_amount": "0",
            })
            self.assertEqual(check.status_code, 200)
            link = await self.client.post("/salary-manager/ledger/salary-links", json={"payslip_id": payslip_id, "account_id": bank})
            self.assertEqual(link.status_code, 200)
        async with self.factory() as session:
            await session.execute(text("PRAGMA foreign_keys=OFF"))
        self.login(self.users[0])
        response = await self.client.post(f"/admin/user/{self.users[1].id}/delete")
        self.assertEqual(response.status_code, 303)
        async with self.factory() as session:
            payslips = (await session.execute(select(SalaryPayslip))).scalars().all()
            receipts = (await session.execute(select(SalaryReceipt))).scalars().all()
            lines = (await session.execute(select(SalaryLine))).scalars().all()
            tax_settings = (await session.execute(select(SalaryTaxSettings))).scalars().all()
            accounts = (await session.execute(select(SalaryAccount))).scalars().all()
            recipients = (await session.execute(select(SalaryRecipient))).scalars().all()
            entries = (await session.execute(select(SalaryLedgerEntry))).scalars().all()
            links = (await session.execute(select(SalaryIncomeLink))).scalars().all()
            checks = (await session.execute(select(SalaryBalanceCheck))).scalars().all()
            preferences = (await session.execute(select(SalaryAccountPreference))).scalars().all()
            self.assertEqual([record.user_id for record in payslips], [self.users[0].id])
            self.assertEqual([record.user_id for record in receipts], [self.users[0].id])
            self.assertEqual({line.payslip_id for line in lines}, {payslips[0].id})
            self.assertEqual(len(lines), 2)
            self.assertEqual([entry.user_id for entry in tax_settings], [self.users[0].id])
            self.assertEqual(len(accounts), 4)
            for records in (accounts, recipients, entries, links, checks, preferences):
                self.assertTrue(records)
                self.assertTrue(all(record.user_id == self.users[0].id for record in records))

    async def test_invalid_inputs_are_rejected_without_writes(self):
        self.login(self.users[0])
        for rates in ({**self.rates, "pension_rate": None}, {**self.rates, "withholding_rate": "101"}, {**self.rates, "pension_rate": "NaN"}):
            self.assertEqual((await self.client.put("/salary-manager/tax-settings", json=rates)).status_code, 422)
        await self.configure_rates()
        bad_payslips = [
            {**self.payslip, "base": "NaN"},
            {**self.payslip, "base": "10.001"},
            {**self.payslip, "salary_month": "2026-13"},
            {**self.payslip, "commuter": "999999"},
            {**self.payslip, "lines": [{"kind": "extra", "name": "   ", "amount": "1"}]},
        ]
        for payload in bad_payslips:
            response = await self.client.post("/salary-manager/payslips", json=payload)
            self.assertEqual(response.status_code, 422, response.text)
        for payload in [
            {"salary_month": "2026-12", "received_date": "2026-12-01", "amount": "0"},
            {"salary_month": "0000-12", "received_date": "2026-12-01", "amount": "1"},
        ]:
            self.assertEqual((await self.client.post("/salary-manager/receipts", json=payload)).status_code, 422)
        self.assertEqual((await self.client.get("/salary-manager", params={"month": "bad"})).status_code, 400)
        async with self.factory() as session:
            self.assertEqual((await session.execute(select(SalaryPayslip))).scalars().all(), [])
            self.assertEqual((await session.execute(select(SalaryReceipt))).scalars().all(), [])

    async def test_saved_rates_prefill_amounts_and_preserve_history(self):
        self.login(self.users[0])
        payload = {key: value for key, value in self.payslip.items() if not key.startswith("actual_")}
        self.assertEqual((await self.client.post("/salary-manager/payslips", json=payload)).status_code, 400)
        first_revision = await self.configure_rates()
        preview = await self.client.post("/salary-manager/payslips/estimate", json={**payload, "settings_revision": first_revision})
        self.assertEqual(preview.status_code, 200)
        self.assertEqual(preview.json()["withholding"], "785.51")
        self.assertEqual(preview.json()["net"], "3083.88")
        created = await self.client.post("/salary-manager/payslips", json={**payload, "settings_revision": first_revision})
        self.assertEqual(created.status_code, 200)
        old_id = created.json()["id"]
        changed_rates = {"withholding_rate": "25", "pension_rate": "8", "unemployment_rate": "1"}
        changed = await self.client.put("/salary-manager/tax-settings", json=changed_rates)
        self.assertEqual(changed.json()["revision"], first_revision + 1)
        stale = await self.client.post("/salary-manager/payslips", json={**payload, "settings_revision": first_revision})
        self.assertEqual(stale.status_code, 409)
        stale_preview = await self.client.post("/salary-manager/payslips/estimate", json={**payload, "settings_revision": first_revision})
        self.assertEqual(stale_preview.status_code, 409)
        old_preview = await self.client.post("/salary-manager/payslips/estimate", json={**payload, "payslip_id": old_id})
        self.assertEqual(old_preview.json()["withholding"], "785.51")
        new = await self.client.post("/salary-manager/payslips", json={**payload, "salary_month": "2027-01"})
        self.assertEqual(new.status_code, 200)
        async with self.factory() as session:
            old = await session.get(SalaryPayslip, old_id)
            latest = await session.get(SalaryPayslip, new.json()["id"])
            self.assertEqual((old.withholding_rate, old.actual_withholding_cents, old.actual_net_cents), ("18.5", 78551, 308388))
            self.assertEqual(latest.withholding_rate, "25")
            self.assertNotEqual(latest.actual_withholding_cents, old.actual_withholding_cents)
        self.login(self.users[1])
        page = await self.client.get("/salary-manager")
        self.assertIn('"configured": false', page.text)
        self.assertEqual((await self.client.post("/salary-manager/payslips", json=payload)).status_code, 400)

    async def test_expanded_estimate_matches_preview_with_other_deductions(self):
        self.login(self.users[0])
        await self.configure_rates()
        payload = {key: value for key, value in self.payslip.items() if not key.startswith("actual_")}
        preview = await self.client.post("/salary-manager/payslips/estimate", json=payload)
        self.assertEqual(preview.json()["net"], "3083.88")
        created = await self.client.post("/salary-manager/payslips", json=payload)
        self.assertEqual(created.status_code, 200)
        page = await self.client.get("/salary-manager", params={"month": "2026-12"})
        self.assertIn('"net": "3083.88"', page.text)
        self.assertNotIn("Payslip withholding</span>", page.text)
        self.assertNotIn("Payslip pension</span>", page.text)
        self.assertNotIn("Payslip unemployment</span>", page.text)

    async def test_expanded_payslip_shows_tax_and_total_deductions(self):
        self.login(self.users[0])
        await self.configure_rates()
        payload = {**self.payslip, "actual_withholding": "800.00"}
        created = await self.client.post("/salary-manager/payslips", json=payload)
        self.assertEqual(created.status_code, 200)
        page = await self.client.get("/salary-manager", params={"month": "2026-12"})
        self.assertEqual(page.status_code, 200)
        self.assertIn('"tax_deductions": "1151.61"', page.text)
        self.assertIn('"actual_deductions": "1156.61"', page.text)
        self.assertIn("Total tax deductions", page.text)
        self.assertIn("Actual deductions", page.text)
        self.assertIn("1,151.61", page.text)
        self.assertIn("1,156.61", page.text)
        self.assertIn("Gross salary", page.text)
        self.assertIn("Net salary", page.text)
        self.assertIn("Actual deduction", page.text)
        self.assertIn("4,296.00", page.text)
        self.assertIn("3,000.00", page.text)
        self.assertIn("Monthly activity", page.text)
        self.assertNotIn("Salary deposits", page.text)
        self.assertNotIn("Assign account", page.text)

    async def test_deduction_totals_handle_missing_and_no_extra_deductions(self):
        self.login(self.users[0])
        await self.configure_rates()
        created = await self.client.post("/salary-manager/payslips", json={**self.payslip, "lines": []})
        self.assertEqual(created.status_code, 200)
        page = await self.client.get("/salary-manager", params={"month": "2026-12"})
        self.assertIn('"tax_deductions": "1137.12"', page.text)
        self.assertIn('"actual_deductions": "1137.12"', page.text)

        async with self.factory() as session:
            record = await session.get(SalaryPayslip, created.json()["id"])
            record.actual_pension_cents = None
            await session.commit()
        page = await self.client.get("/salary-manager", params={"month": "2026-12"})
        self.assertIn('"tax_deductions": null', page.text)
        self.assertIn('"actual_deductions": null', page.text)

    async def test_edit_preview_preserves_manual_corrections_and_uses_saved_rates(self):
        self.login(self.users[0])
        await self.configure_rates()
        original = {**self.payslip, "actual_withholding": "800", "actual_net": "3000"}
        created = await self.client.post("/salary-manager/payslips", json=original)
        payslip_id = created.json()["id"]
        await self.client.put("/salary-manager/tax-settings", json={
            "withholding_rate": "25", "pension_rate": "8", "unemployment_rate": "1",
        })
        changed = {
            **original,
            "payslip_id": payslip_id,
            "preserve_net_adjustment": True,
            "lines": [
                {"kind": "extra", "name": "Bonus", "amount": "270"},
                {"kind": "deduction", "name": "Other", "amount": "15"},
            ],
        }
        preview = await self.client.post("/salary-manager/payslips/estimate", json=changed)
        self.assertEqual(preview.status_code, 200)
        self.assertEqual(preview.json()["withholding"], "785.51")
        self.assertEqual(preview.json()["net"], "2990.00")
        async with self.factory() as session:
            old = await session.get(SalaryPayslip, payslip_id)
            self.assertEqual((old.actual_withholding_cents, old.actual_net_cents), (80000, 300000))
        reset = await self.client.post("/salary-manager/payslips/estimate", json={
            **changed, "preserve_net_adjustment": False,
            "actual_withholding": None, "actual_pension": None, "actual_unemployment": None,
        })
        self.assertEqual(reset.json()["net"], "3073.88")

    async def test_manual_corrections_and_legacy_settings_suggestions(self):
        self.login(self.users[0])
        await self.configure_rates()
        payload = {key: value for key, value in self.payslip.items() if not key.startswith("actual_")}
        payload["actual_withholding"] = "800"
        preview = await self.client.post("/salary-manager/payslips/estimate", json=payload)
        self.assertEqual(preview.json()["net"], "3069.39")
        created = await self.client.post("/salary-manager/payslips", json=payload)
        self.assertEqual(created.status_code, 200)
        payslip_id = created.json()["id"]
        async with self.factory() as session:
            record = await session.get(SalaryPayslip, payslip_id)
            self.assertEqual(record.actual_withholding_cents, 80000)
            self.assertEqual(record.actual_net_cents, 306939)
            settings_record = (await session.execute(select(SalaryTaxSettings))).scalar_one()
            await session.delete(settings_record)
            await session.commit()
        page = await self.client.get("/salary-manager", params={"month": "2027-01"})
        self.assertIn('"configured": false', page.text)
        self.assertIn('"withholding_rate": "18.5"', page.text)
        self.assertEqual((await self.client.post("/salary-manager/payslips", json=payload)).status_code, 400)

    async def ledger_account(self, name, kind, currency="EUR", parent=None, precision=2):
        response = await self.client.post("/salary-manager/ledger/accounts", json={
            "name": name, "kind": kind, "currency": currency, "precision": precision, "parent_account_id": parent,
        })
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["id"]

    async def test_account_colors_persist_and_preserve_legacy_defaults(self):
        self.login(self.users[0])
        wise = await self.ledger_account("Wise Main Account", "wise")
        jar = await self.ledger_account("Salary Savings", "jar", parent=wise)
        bank = await self.ledger_account("S-Pankki", "bank")
        ibkr = await self.ledger_account("IBKR", "other")
        view = (await self.client.get("/salary-manager/ledger", params={"month": dt.date.today().strftime("%Y-%m")})).json()
        colors = {item["id"]: item["color"] for item in view["accounts"]}
        self.assertEqual(colors, {wise: "green", jar: "purple", bank: "white", ibkr: "red"})

        payload = {"name": "Wise Main Account", "kind": "wise", "currency": "EUR", "precision": 2, "color": "blue"}
        response = await self.client.put(f"/salary-manager/ledger/accounts/{wise}", json=payload)
        self.assertEqual(response.status_code, 200, response.text)
        response = await self.client.put(f"/salary-manager/ledger/accounts/{wise}", json={key: value for key, value in payload.items() if key != "color"})
        self.assertEqual(response.status_code, 200, response.text)
        view = (await self.client.get("/salary-manager/ledger", params={"month": dt.date.today().strftime("%Y-%m")})).json()
        self.assertEqual(next(item["color"] for item in view["accounts"] if item["id"] == wise), "blue")
        response = await self.client.put(f"/salary-manager/ledger/accounts/{wise}", json={**payload, "color": "not-a-color"})
        self.assertEqual(response.status_code, 422)
        created = await self.client.post("/salary-manager/ledger/accounts", json={
            "name": "Custom", "kind": "other", "currency": "USD", "color": "peach",
        })
        self.assertEqual(created.status_code, 200, created.text)
        response = await self.client.put(f"/salary-manager/ledger/accounts/{ibkr}", json={
            "name": "IBKR", "kind": "other", "currency": "EUR", "color": "white",
        })
        self.assertEqual(response.status_code, 200, response.text)
        view = (await self.client.get("/salary-manager/ledger", params={"month": dt.date.today().strftime("%Y-%m")})).json()
        colors = {item["id"]: item["color"] for item in view["accounts"]}
        self.assertEqual(colors[created.json()["id"]], "peach")
        self.assertEqual(colors[ibkr], "white")

    async def test_account_and_recipient_currency_options_are_shared_and_extensible(self):
        self.login(self.users[0])
        with patch.dict("app.routers.salary.SALARY_CURRENCIES", {"GBP": "£"}):
            page = await self.client.get("/salary-manager")
        self.assertEqual(page.status_code, 200)
        for code, symbol in [("EUR", "€"), ("INR", "₹"), ("GBP", "£")]:
            self.assertEqual(page.text.count(f'<option value="{code}"'), 2)
            self.assertIn(f"{symbol} ({code})", page.text)
        self.assertIn('"GBP": "\\u00a3"', page.text)

    async def test_ledger_transfers_fx_and_user_isolation(self):
        self.login(self.users[0])
        bank = await self.ledger_account("Bank", "bank")
        wise = await self.ledger_account("Wise", "wise")
        jar = await self.ledger_account("Savings", "jar", parent=wise)
        recipient = await self.client.post("/salary-manager/ledger/recipients", json={"name": "Recipient", "currency": "INR"})
        self.assertEqual(recipient.status_code, 200)
        recipient_id = recipient.json()["id"]
        operations = [
            {"kind": "income", "transaction_date": "2026-11-01", "destination_account_id": bank, "amount": "1000"},
            {"kind": "transfer", "transaction_date": "2026-11-02", "source_account_id": bank, "destination_account_id": wise, "amount": "500"},
            {"kind": "transfer", "transaction_date": "2026-11-03", "source_account_id": wise, "recipient_id": recipient_id, "amount": "100", "exchange_rate": "110.1234"},
            {"kind": "transfer", "transaction_date": "2026-11-04", "source_account_id": wise, "destination_account_id": jar, "amount": "200"},
            {"kind": "expense", "transaction_date": "2026-11-05", "source_account_id": jar, "amount": "10"},
            {"kind": "refund", "transaction_date": "2026-11-06", "destination_account_id": jar, "amount": "2"},
        ]
        entry_ids = []
        for operation in operations:
            response = await self.client.post("/salary-manager/ledger/entries", json=operation)
            self.assertEqual(response.status_code, 200, response.text)
            entry_ids.append(response.json()["id"])
        async with self.factory() as session:
            balances = await account_balances(session, self.users[0].id, dt.date(2026, 11, 30))
            salary_account = (await session.execute(select(SalaryAccountPreference))).scalar_one().account_id
            self.assertEqual(balances, {bank: 50000, wise: 20000, jar: 19200, salary_account: 0})
            transfer = await session.get(SalaryLedgerEntry, entry_ids[2])
            self.assertEqual(transfer.destination_amount_minor, 1101234)
            self.assertEqual(transfer.exchange_rate, "110.1234")
        quote = await self.client.post("/salary-manager/ledger/quote", json={
            **operations[2], "received_amount": "11000",
        })
        self.assertEqual(quote.json()["expected_received"], "11012.34")
        self.assertTrue(quote.json()["warnings"])
        history = await self.client.get(f"/salary-manager/ledger/recipients/{recipient_id}/history")
        self.assertEqual(history.status_code, 200)
        self.assertEqual(history.json()["transfers"][0]["received_display"], "INR 11,012.34")
        self.assertEqual(history.json()["transfers"][0]["exchange_rate"], "110.1234")
        self.assertEqual((await self.client.delete(f"/salary-manager/ledger/accounts/{wise}")).status_code, 409)
        self.assertEqual((await self.client.delete(f"/salary-manager/ledger/recipients/{recipient_id}")).status_code, 409)

        self.login(self.users[1])
        for path, data in [
            ("/salary-manager/ledger/entries", {"kind": "expense", "transaction_date": "2026-11-01", "source_account_id": bank, "amount": "10"}),
            ("/salary-manager/ledger/accounts", {"name": "Foreign jar", "kind": "jar", "currency": "EUR", "parent_account_id": wise}),
            ("/salary-manager/ledger/balance-checks", {"account_id": bank, "checked_date": "2026-11-01", "reported_amount": "1"}),
        ]:
            self.assertEqual((await self.client.post(path, json=data)).status_code, 404)
        self.assertEqual((await self.client.delete(f"/salary-manager/ledger/entries/{entry_ids[0]}")).status_code, 404)
        self.assertEqual((await self.client.get(f"/salary-manager/ledger/recipients/{recipient_id}/history")).status_code, 404)
        async with self.factory() as session:
            self.assertEqual(await account_balances(session, self.users[1].id, dt.date(2026, 11, 30)), {})

    async def test_salary_net_is_assumed_in_s_pankki_and_tracks_payslip_changes(self):
        self.login(self.users[0])
        await self.configure_rates()
        other_bank = await self.ledger_account("Other bank", "bank")
        created = await self.client.post("/salary-manager/payslips", json=self.payslip)
        self.assertEqual(created.status_code, 200, created.text)
        payslip_id = created.json()["id"]
        async with self.factory() as session:
            bank = (await session.execute(select(SalaryAccountPreference))).scalar_one().account_id
            self.assertEqual(
                await account_balances(session, self.users[0].id, dt.date(2027, 1, 3)),
                {other_bank: 0, bank: 300000},
            )
        async with self.factory() as session:
            before_received = await account_balances(session, self.users[0].id, dt.date(2027, 1, 2))
            after_received = await account_balances(session, self.users[0].id, dt.date(2027, 1, 3))
            self.assertEqual(before_received[bank], 0)
            self.assertEqual(after_received[bank], 300000)
            self.assertEqual(after_received[other_bank], 0)
        updated = {**self.payslip, "received_date": "2027-01-04", "actual_net": "2500"}
        self.assertEqual((await self.client.put(f"/salary-manager/payslips/{payslip_id}", json=updated)).status_code, 200)
        async with self.factory() as session:
            self.assertEqual((await account_balances(session, self.users[0].id, dt.date(2027, 1, 3)))[bank], 0)
            self.assertEqual((await account_balances(session, self.users[0].id, dt.date(2027, 1, 4)))[bank], 250000)
        self.assertEqual((await self.client.delete(f"/salary-manager/payslips/{payslip_id}")).status_code, 200)
        async with self.factory() as session:
            self.assertEqual((await session.execute(select(SalaryIncomeLink))).scalars().all(), [])
            self.assertEqual((await account_balances(session, self.users[0].id, dt.date(2027, 1, 4)))[bank], 0)

    async def test_salary_account_switch_preserves_history_and_monthly_net(self):
        self.login(self.users[0])
        await self.configure_rates()
        bank = await self.ledger_account("S-Pankki", "bank")
        wise = await self.ledger_account("Wise", "wise")
        today = dt.date.today()
        month = today.strftime("%Y-%m")
        payload = {**self.payslip, "received_date": today.isoformat(), "actual_net": "2781.92"}
        first = await self.client.post("/salary-manager/payslips", json=payload)
        self.assertEqual(first.status_code, 200, first.text)
        transfer = await self.client.post("/salary-manager/ledger/entries", json={
            "kind": "transfer", "transaction_date": today.isoformat(),
            "source_account_id": bank, "destination_account_id": wise, "amount": "2000",
        })
        self.assertEqual(transfer.status_code, 200, transfer.text)
        for operation in [
            {"kind": "expense", "source_account_id": wise, "amount": "50"},
            {"kind": "adjustment", "destination_account_id": bank, "amount": "-10"},
        ]:
            response = await self.client.post("/salary-manager/ledger/entries", json={
                **operation, "transaction_date": today.isoformat(),
            })
            self.assertEqual(response.status_code, 200, response.text)
        view = (await self.client.get("/salary-manager/ledger", params={"month": month})).json()
        accounts = {record["id"]: record for record in view["accounts"]}
        self.assertEqual(accounts[bank]["monthly_inflow_display"], "EUR 781.92")
        self.assertEqual(accounts[bank]["balance_display"], "EUR 771.92")
        self.assertEqual(accounts[wise]["monthly_inflow_display"], "EUR 2,000.00")
        self.assertTrue(accounts[bank]["is_salary_account"])
        self.assertEqual((await self.client.delete(f"/salary-manager/ledger/accounts/{bank}")).status_code, 409)

        renamed = await self.client.put(f"/salary-manager/ledger/accounts/{bank}", json={
            "name": "Old bank", "kind": "bank", "currency": "EUR",
        })
        self.assertEqual(renamed.status_code, 200, renamed.text)
        change = await self.client.put(f"/salary-manager/ledger/accounts/{wise}", json={
            "name": "Wise", "kind": "wise", "currency": "EUR", "use_for_salary": True,
        })
        self.assertEqual(change.status_code, 200, change.text)
        second = await self.client.post("/salary-manager/payslips", json={**payload, "label": "New salary", "actual_net": "1000"})
        self.assertEqual(second.status_code, 200, second.text)
        async with self.factory() as session:
            self.assertEqual((await session.get(SalaryPayslip, first.json()["id"])).salary_account_id, bank)
            self.assertEqual((await session.get(SalaryPayslip, second.json()["id"])).salary_account_id, wise)
        view = (await self.client.get("/salary-manager/ledger", params={"month": month})).json()
        accounts = {record["id"]: record for record in view["accounts"]}
        self.assertEqual(accounts[bank]["monthly_inflow_display"], "EUR 2,781.92")
        self.assertEqual(accounts[wise]["monthly_inflow_display"], "EUR 2,950.00")
        self.assertTrue(accounts[wise]["is_salary_account"])
        old_history = (await self.client.get(f"/salary-manager/ledger/accounts/{bank}/history")).json()["history"]
        new_history = (await self.client.get(f"/salary-manager/ledger/accounts/{wise}/history")).json()["history"]
        self.assertTrue(any(record["label"] == "Salary · December salary" for record in old_history))
        self.assertFalse(any(record["label"] == "Salary · December salary" for record in new_history))
        self.assertTrue(any(record["label"] == "Salary · New salary" for record in new_history))
        invalid = await self.client.put(f"/salary-manager/ledger/accounts/{bank}", json={
            "name": "Old bank", "kind": "bank", "currency": "INR",
        })
        self.assertEqual(invalid.status_code, 400)
        self.assertEqual((await self.client.delete(f"/salary-manager/ledger/accounts/{bank}")).status_code, 409)

    async def test_initial_salary_account_conflict_and_legacy_assignments(self):
        self.login(self.users[0])
        await self.configure_rates()
        await self.ledger_account("S-Pankki", "bank", currency="INR")
        alternative = await self.ledger_account("Alternative", "bank")
        async with self.factory() as session:
            for user in self.users:
                session.add(SalaryPayslip(
                    user_id=user.id, salary_month="2026-12", label="Legacy", base_cents=10000,
                    actual_net_cents=10000, received_date=None,
                ))
            await session.commit()
        month = dt.date.today().strftime("%Y-%m")
        view = (await self.client.get("/salary-manager/ledger", params={"month": month})).json()
        self.assertIsNotNone(view["salary_setup_error"])
        self.assertFalse(any(record["is_salary_account"] for record in view["accounts"]))
        self.assertEqual((await self.client.post("/salary-manager/payslips", json=self.payslip)).status_code, 409)
        changed = await self.client.put(f"/salary-manager/ledger/accounts/{alternative}", json={
            "name": "Alternative", "kind": "bank", "currency": "EUR", "use_for_salary": True,
        })
        self.assertEqual(changed.status_code, 200, changed.text)
        for _ in range(2):
            view = (await self.client.get("/salary-manager/ledger", params={"month": month})).json()
            self.assertIsNone(view["salary_setup_error"])
            self.assertEqual(len(view["accounts"]), 2)
        async with self.factory() as session:
            records = (await session.execute(select(SalaryPayslip).order_by(SalaryPayslip.user_id))).scalars().all()
            self.assertEqual(records[0].salary_account_id, alternative)
            self.assertIsNone(records[1].salary_account_id)
            self.assertEqual((await account_balances(session, self.users[0].id, dt.date.today()))[alternative], 0)

    async def test_received_date_is_required_when_saving(self):
        self.login(self.users[0])
        await self.configure_rates()
        no_date = {key: value for key, value in self.payslip.items() if key != "received_date"}
        self.assertEqual((await self.client.post("/salary-manager/payslips", json=no_date)).status_code, 400)
        created = await self.client.post("/salary-manager/payslips", json=self.payslip)
        self.assertEqual(created.status_code, 200, created.text)
        payslip_id = created.json()["id"]
        async with self.factory() as session:
            payslip = await session.get(SalaryPayslip, payslip_id)
            payslip.received_date = None
            await session.commit()
        self.assertEqual((await self.client.put(f"/salary-manager/payslips/{payslip_id}", json=no_date)).status_code, 400)
        self.assertEqual((await self.client.put(f"/salary-manager/payslips/{payslip_id}", json=self.payslip)).status_code, 200)

    async def test_salary_allocation_traces_each_month_and_foreign_currency(self):
        self.login(self.users[0])
        await self.configure_rates()
        bank = await self.ledger_account("S-Pankki", "bank")
        wise = await self.ledger_account("Wise", "wise")
        jar = await self.ledger_account("Savings", "jar", parent=wise)
        recipient = (await self.client.post("/salary-manager/ledger/recipients", json={
            "name": "Recipient", "currency": "INR",
        })).json()["id"]
        for month in ("2026-01", "2026-02"):
            date = month + "-05"
            payslip = await self.client.post("/salary-manager/payslips", json={
                **self.payslip, "salary_month": month, "received_date": date, "actual_net": "1000",
            })
            self.assertEqual(payslip.status_code, 200, payslip.text)
            for operation in [
                {"source_account_id": wise, "destination_account_id": jar, "amount": "500" if month == "2026-01" else "300"},
                {"source_account_id": wise, "recipient_id": recipient, "amount": "200", "exchange_rate": "100"},
                {"source_account_id": bank, "destination_account_id": wise, "amount": "700"},
            ]:
                response = await self.client.post("/salary-manager/ledger/entries", json={
                    **operation, "kind": "transfer", "salary_month": month, "transaction_date": date,
                })
                self.assertEqual(response.status_code, 200, response.text)
        for month in ("2026-01", "2026-02"):
            view = (await self.client.get("/salary-manager/ledger", params={"month": month})).json()
            allocation = view["salary_allocation"]
            self.assertEqual(allocation["issues"], [])
            self.assertEqual(allocation["salary_display"], "EUR 1,000.00")
            items = {item["label"]: item for item in allocation["items"]}
            self.assertEqual(items["S-Pankki"]["amount_display"], "EUR 300.00")
            self.assertEqual(items["S-Pankki"]["category"], "remaining")
            if month == "2026-01":
                self.assertNotIn("Wise", items)
            else:
                self.assertEqual(items["Wise"]["amount_display"], "EUR 200.00")
                self.assertEqual(items["Wise"]["category"], "outflow")
            self.assertEqual(items["Savings"]["amount_display"], "EUR 500.00" if month == "2026-01" else "EUR 300.00")
            self.assertEqual(items["Savings"]["category"], "outflow")
            self.assertEqual(items["Recipient"]["amount_display"], "INR 20,000.00")
            self.assertEqual(items["Recipient"]["category"], "outflow")
            self.assertEqual(items["Recipient"]["salary_basis_display"], "EUR 200.00")
            accounts = {account["id"]: account for account in view["accounts"]}
            self.assertEqual(accounts[wise]["monthly_inflow_display"], "EUR 700.00")

    async def test_salary_allocation_flags_unassigned_and_insufficient_funds(self):
        self.login(self.users[0])
        await self.configure_rates()
        bank = await self.ledger_account("S-Pankki", "bank")
        wise = await self.ledger_account("Wise", "wise")
        month = "2026-01"
        payslip = await self.client.post("/salary-manager/payslips", json={
            **self.payslip, "salary_month": month, "received_date": "2026-01-05", "actual_net": "1000",
        })
        self.assertEqual(payslip.status_code, 200, payslip.text)
        entry_data = {
            "kind": "transfer", "transaction_date": "2026-01-06",
            "source_account_id": bank, "destination_account_id": wise, "amount": "700",
        }
        created = await self.client.post("/salary-manager/ledger/entries", json=entry_data)
        self.assertEqual(created.status_code, 200, created.text)
        view = (await self.client.get("/salary-manager/ledger", params={"month": month})).json()
        self.assertIn("needs a Salary month", view["salary_allocation"]["issues"][0]["message"])
        self.assertEqual(view["salary_allocation"]["items"], [])
        updated = await self.client.put(f"/salary-manager/ledger/entries/{created.json()['id']}", json={
            **entry_data, "salary_month": month, "amount": "1200",
        })
        self.assertEqual(updated.status_code, 200, updated.text)
        view = (await self.client.get("/salary-manager/ledger", params={"month": month})).json()
        self.assertIn("exceeds the traced salary", view["salary_allocation"]["issues"][0]["message"])
        self.assertEqual(view["salary_allocation"]["items"], [])
        excluded = await self.client.put(f"/salary-manager/ledger/entries/{created.json()['id']}", json={
            **entry_data, "salary_month": month, "amount": "1200", "exclude_from_salary_allocation": True,
        })
        self.assertEqual(excluded.status_code, 200, excluded.text)
        view = (await self.client.get("/salary-manager/ledger", params={"month": month})).json()
        self.assertEqual(view["salary_allocation"]["issues"], [])
        self.assertTrue(view["entries"][0]["exclude_from_salary_allocation"])
        preserved = await self.client.put(f"/salary-manager/ledger/entries/{created.json()['id']}", json={
            **entry_data, "salary_month": month, "amount": "1200",
        })
        self.assertEqual(preserved.status_code, 200, preserved.text)
        view = (await self.client.get("/salary-manager/ledger", params={"month": month})).json()
        self.assertTrue(view["entries"][0]["exclude_from_salary_allocation"])
        updated = await self.client.put(f"/salary-manager/ledger/entries/{created.json()['id']}", json={
            **entry_data, "salary_month": month, "exclude_from_salary_allocation": False,
        })
        self.assertEqual(updated.status_code, 200, updated.text)
        view = (await self.client.get("/salary-manager/ledger", params={"month": month})).json()
        self.assertEqual(view["salary_allocation"]["issues"], [])
        later = await self.client.post("/salary-manager/ledger/entries", json={
            "kind": "expense", "transaction_date": "2026-02-01", "source_account_id": wise, "amount": "10",
        })
        self.assertEqual(later.status_code, 200, later.text)
        view = (await self.client.get("/salary-manager/ledger", params={"month": month})).json()
        issue = view["salary_allocation"]["issues"][0]
        self.assertEqual(issue["entry_id"], later.json()["id"])
        self.assertEqual(issue["activity_month"], "2026-02")

    async def test_ledger_validation_negative_warning_and_reconciliation(self):
        self.login(self.users[0])
        bank = await self.ledger_account("Bank", "bank")
        negative = await self.client.post("/salary-manager/ledger/entries", json={
            "kind": "expense", "transaction_date": "2026-11-01", "source_account_id": bank, "amount": "5",
        })
        self.assertEqual(negative.status_code, 200)
        self.assertTrue(negative.json()["warnings"])
        check = await self.client.post("/salary-manager/ledger/balance-checks", json={
            "account_id": bank, "checked_date": "2026-11-01", "reported_amount": "100",
        })
        self.assertEqual(check.status_code, 200)
        async with self.factory() as session:
            self.assertEqual((await account_balances(session, self.users[0].id, dt.date(2026, 11, 1)))[bank], -500)
            snapshot = await session.get(SalaryBalanceCheck, check.json()["id"])
            self.assertEqual(snapshot.reported_minor, 10000)
        for payload in [
            {"kind": "income", "transaction_date": "2026-11-01", "destination_account_id": bank, "amount": "1.001"},
            {"kind": "expense", "transaction_date": "2026-11-01", "source_account_id": bank, "amount": "NaN"},
            {"kind": "transfer", "transaction_date": "2026-11-01", "source_account_id": bank, "destination_account_id": bank, "amount": "1"},
        ]:
            response = await self.client.post("/salary-manager/ledger/entries", json=payload)
            self.assertIn(response.status_code, (400, 422))
        self.assertEqual(convert_minor_units(12345, 2, 2, Decimal("110.1234")), 1359473)
        self.assertEqual(convert_minor_units(101, 2, 0, Decimal("1.5")), 2)

    async def test_ledger_view_groups_salary_month_and_reconciles_by_date(self):
        self.login(self.users[0])
        bank = await self.ledger_account("Bank", "bank")
        today = dt.date.today()
        month = today.strftime("%Y-%m")
        income = await self.client.post("/salary-manager/ledger/entries", json={
            "kind": "income", "transaction_date": today.isoformat(), "destination_account_id": bank, "amount": "100",
        })
        self.assertEqual(income.status_code, 200)
        expense = await self.client.post("/salary-manager/ledger/entries", json={
            "kind": "expense", "transaction_date": (today + dt.timedelta(days=1)).isoformat(),
            "salary_month": month, "source_account_id": bank, "amount": "30",
        })
        self.assertEqual(expense.status_code, 200)
        reported = await self.client.post("/salary-manager/ledger/balance-checks", json={
            "account_id": bank, "checked_date": today.isoformat(), "reported_amount": "90",
        })
        self.assertEqual(reported.status_code, 200)
        view = await self.client.get("/salary-manager/ledger", params={"month": month})
        self.assertEqual(view.status_code, 200, view.text)
        state = view.json()
        self.assertEqual(state["accounts"][0]["balance"], "100.00")
        self.assertEqual({entry["id"] for entry in state["entries"]}, {income.json()["id"], expense.json()["id"]})
        self.assertEqual(state["checks"][0]["difference_display"], "EUR -10.00")
        self.login(self.users[1])
        other = await self.client.get("/salary-manager/ledger", params={"month": month})
        self.assertEqual([(a["name"], a["balance"]) for a in other.json()["accounts"]], [("S-Pankki", "0.00")])
        self.assertEqual(other.json()["entries"], [])
        self.assertEqual(other.json()["checks"], [])

    async def test_ledger_view_shows_monthly_inflows_and_cumulative_balances(self):
        self.login(self.users[0])
        bank = await self.ledger_account("S-Pankki", "bank")
        wise = await self.ledger_account("Wise", "wise")
        jar = await self.ledger_account("Savings jar", "jar", parent=wise)
        today = dt.date.today()
        month = today.strftime("%Y-%m")
        month_end = dt.date(today.year + today.month // 12, today.month % 12 + 1, 1)
        last_day = month_end - dt.timedelta(days=1)

        await self.configure_rates()
        payslip = await self.client.post("/salary-manager/payslips", json={
            **self.payslip, "salary_month": month, "received_date": last_day.isoformat(),
        })
        self.assertEqual(payslip.status_code, 200, payslip.text)
        operations = [
            {"kind": "income", "transaction_date": last_day.isoformat(), "destination_account_id": bank, "amount": "100"},
            {"kind": "transfer", "transaction_date": last_day.isoformat(), "source_account_id": bank, "destination_account_id": wise, "amount": "30"},
            {"kind": "transfer", "transaction_date": last_day.isoformat(), "source_account_id": wise, "destination_account_id": jar, "amount": "10"},
            {"kind": "refund", "transaction_date": last_day.isoformat(), "destination_account_id": jar, "amount": "2"},
            {"kind": "adjustment", "transaction_date": last_day.isoformat(), "destination_account_id": bank, "amount": "-5"},
            {"kind": "income", "transaction_date": month_end.isoformat(), "salary_month": month, "destination_account_id": bank, "amount": "90"},
        ]
        for operation in operations:
            response = await self.client.post("/salary-manager/ledger/entries", json=operation)
            self.assertEqual(response.status_code, 200, response.text)

        view = await self.client.get("/salary-manager/ledger", params={"month": month})
        self.assertEqual(view.status_code, 200, view.text)
        accounts = {account["id"]: account for account in view.json()["accounts"]}
        self.assertEqual(accounts[bank]["monthly_inflow_display"], "EUR 3,070.00")
        self.assertEqual(accounts[wise]["monthly_inflow_display"], "EUR 30.00")
        self.assertEqual(accounts[jar]["monthly_inflow_display"], "EUR 12.00")
        self.assertIn("balance_display", accounts[bank])

    async def test_recipient_monthly_received_and_total_received(self):
        self.login(self.users[0])
        bank = await self.ledger_account("Bank", "bank")
        recipient = await self.client.post("/salary-manager/ledger/recipients", json={"name": "Recipient", "currency": "INR"})
        empty_recipient = await self.client.post("/salary-manager/ledger/recipients", json={"name": "Empty", "currency": "INR"})
        self.assertEqual(recipient.status_code, 200, recipient.text)
        self.assertEqual(empty_recipient.status_code, 200, empty_recipient.text)
        today = dt.date.today()
        month_start = today.replace(day=1)
        previous_day = month_start - dt.timedelta(days=1)
        next_month = dt.date(today.year + today.month // 12, today.month % 12 + 1, 1)
        for date, received in [(previous_day, "1200"), (today, "2500"), (next_month, "5000")]:
            response = await self.client.post("/salary-manager/ledger/entries", json={
                "kind": "transfer", "transaction_date": date.isoformat(),
                "salary_month": previous_day.strftime("%Y-%m"), "source_account_id": bank,
                "recipient_id": recipient.json()["id"], "amount": "10",
                "exchange_rate": "100", "received_amount": received,
            })
            self.assertEqual(response.status_code, 200, response.text)

        for month, expected in [(previous_day, "INR 1,200.00"), (today, "INR 2,500.00"), (next_month, "INR 5,000.00")]:
            response = await self.client.get("/salary-manager/ledger", params={"month": month.strftime("%Y-%m")})
            self.assertEqual(response.status_code, 200, response.text)
            recipients = {record["id"]: record for record in response.json()["recipients"]}
            self.assertEqual(recipients[recipient.json()["id"]]["monthly_received_display"], expected)
            self.assertEqual(recipients[recipient.json()["id"]]["received_display"], "INR 3,700.00")
            self.assertEqual(recipients[empty_recipient.json()["id"]]["monthly_received_display"], "INR 0.00")
            self.assertEqual(recipients[empty_recipient.json()["id"]]["received_display"], "INR 0.00")

    async def test_account_balance_edits_create_adjustments_without_monthly_inflow(self):
        self.login(self.users[0])
        bank = await self.ledger_account("Bank", "bank")
        today = dt.date.today()
        month = today.strftime("%Y-%m")
        income = await self.client.post("/salary-manager/ledger/entries", json={
            "kind": "income", "transaction_date": today.isoformat(),
            "destination_account_id": bank, "amount": "1000",
        })
        self.assertEqual(income.status_code, 200, income.text)
        check = await self.client.post("/salary-manager/ledger/balance-checks", json={
            "account_id": bank, "checked_date": today.isoformat(), "reported_amount": "990",
        })
        self.assertEqual(check.status_code, 200, check.text)
        account = {"name": "Bank", "kind": "bank", "currency": "EUR", "precision": 2}
        for expected, target in [("1000", "850"), ("850", "900"), ("900", "900")]:
            response = await self.client.put(f"/salary-manager/ledger/accounts/{bank}", json={
                **account, "balance": target, "expected_balance": expected,
            })
            self.assertEqual(response.status_code, 200, response.text)
        view = (await self.client.get("/salary-manager/ledger", params={"month": month})).json()
        self.assertEqual(view["accounts"][0]["balance_display"], "EUR 900.00")
        self.assertEqual(view["accounts"][0]["monthly_inflow_display"], "EUR 1,000.00")
        adjustments = [entry for entry in view["entries"] if entry["kind"] == "adjustment"]
        self.assertEqual(sorted(entry["amount_display"] for entry in adjustments), ["EUR -150.00", "EUR 50.00"])
        self.assertTrue(all(entry["transaction_date"] == today.isoformat() for entry in adjustments))
        self.assertEqual(view["checks"][0]["id"], check.json()["id"])
        history = (await self.client.get(f"/salary-manager/ledger/accounts/{bank}/history")).json()
        self.assertEqual(history["points"][-1]["balance_display"], "EUR 900.00")

        refund = await self.client.post("/salary-manager/ledger/entries", json={
            "kind": "refund", "transaction_date": today.isoformat(),
            "destination_account_id": bank, "amount": "1",
        })
        self.assertEqual(refund.status_code, 200, refund.text)
        stale = await self.client.put(f"/salary-manager/ledger/accounts/{bank}", json={
            **account, "name": "Renamed", "balance": "950", "expected_balance": "900",
        })
        self.assertEqual(stale.status_code, 409)
        view = (await self.client.get("/salary-manager/ledger", params={"month": month})).json()
        self.assertEqual(view["accounts"][0]["name"], "Bank")
        self.assertEqual(view["accounts"][0]["balance"], "901.00")
        self.assertEqual(len([entry for entry in view["entries"] if entry["kind"] == "adjustment"]), 2)

    async def test_account_and_recipient_history_reconcile_with_current_totals(self):
        self.login(self.users[0])
        bank = await self.ledger_account("S-Pankki", "bank")
        wise = await self.ledger_account("Wise", "wise")
        empty_account = await self.ledger_account("Empty", "other")
        recipient_response = await self.client.post("/salary-manager/ledger/recipients", json={"name": "Recipient", "currency": "INR"})
        recipient = recipient_response.json()["id"]
        today = dt.date.today()
        yesterday = today - dt.timedelta(days=1)
        tomorrow = today + dt.timedelta(days=1)
        await self.configure_rates()
        payslip = await self.client.post("/salary-manager/payslips", json={
            **self.payslip, "salary_month": yesterday.strftime("%Y-%m"), "received_date": yesterday.isoformat(),
        })
        self.assertEqual(payslip.status_code, 200, payslip.text)
        operations = [
            {"kind": "income", "transaction_date": yesterday.isoformat(), "destination_account_id": bank, "amount": "100"},
            {"kind": "transfer", "transaction_date": yesterday.isoformat(), "source_account_id": bank, "destination_account_id": wise, "amount": "50"},
            {"kind": "adjustment", "transaction_date": today.isoformat(), "destination_account_id": bank, "amount": "-5"},
            {"kind": "transfer", "transaction_date": today.isoformat(), "source_account_id": wise, "recipient_id": recipient, "amount": "10", "exchange_rate": "100", "received_amount": "950"},
            {"kind": "income", "transaction_date": tomorrow.isoformat(), "destination_account_id": bank, "amount": "90"},
            {"kind": "transfer", "transaction_date": tomorrow.isoformat(), "source_account_id": wise, "recipient_id": recipient, "amount": "10", "exchange_rate": "100"},
        ]
        for operation in operations:
            response = await self.client.post("/salary-manager/ledger/entries", json=operation)
            self.assertEqual(response.status_code, 200, response.text)

        view = (await self.client.get("/salary-manager/ledger", params={"month": today.strftime("%Y-%m")})).json()
        account_history = await self.client.get(f"/salary-manager/ledger/accounts/{bank}/history")
        self.assertEqual(account_history.status_code, 200, account_history.text)
        account_data = account_history.json()
        self.assertEqual(account_data["points"][-1]["balance_display"], "EUR 3,045.00")
        self.assertEqual(account_data["points"][-1]["balance_display"], next(a["balance_display"] for a in view["accounts"] if a["id"] == bank))
        self.assertEqual([point["balance_display"] for point in account_data["points"]], ["EUR 3,050.00", "EUR 3,045.00"])
        self.assertEqual(len([item for item in account_data["history"] if item["label"].startswith("Salary")]), 1)
        self.assertEqual(account_data["history"][-1]["included"], False)
        self.assertIsNone(account_data["history"][-1]["balance_display"])

        recipient_history = await self.client.get(f"/salary-manager/ledger/recipients/{recipient}/history")
        self.assertEqual(recipient_history.status_code, 200, recipient_history.text)
        recipient_data = recipient_history.json()
        self.assertEqual(recipient_data["points"][-1]["balance_display"], "INR 950.00")
        self.assertEqual(recipient_data["points"][-1]["balance_display"], view["recipients"][0]["received_display"])
        self.assertEqual(recipient_data["history"][0]["sent_display"], "EUR 10.00")
        self.assertFalse(recipient_data["history"][-1]["included"])
        self.assertEqual(len(recipient_data["transfers"]), 2)

        wise_history = (await self.client.get(f"/salary-manager/ledger/accounts/{wise}/history")).json()
        self.assertEqual(wise_history["points"][-1]["balance_display"], "EUR 40.00")
        recipient_transfer = next(item for item in wise_history["history"] if item["label"] == "Transfer to Recipient")
        self.assertEqual(recipient_transfer["counterpart_display"], "INR 950.00")
        self.assertEqual(recipient_transfer["exchange_rate"], "100")
        empty_history = (await self.client.get(f"/salary-manager/ledger/accounts/{empty_account}/history")).json()
        self.assertEqual(empty_history["points"], [])
        self.assertEqual(empty_history["history"], [])
        self.login(self.users[1])
        self.assertEqual((await self.client.get(f"/salary-manager/ledger/accounts/{bank}/history")).status_code, 404)
        self.assertEqual((await self.client.get(f"/salary-manager/ledger/recipients/{recipient}/history")).status_code, 404)

    async def test_account_history_preserves_negative_balance(self):
        self.login(self.users[0])
        account = await self.ledger_account("Bank", "bank")
        response = await self.client.post("/salary-manager/ledger/entries", json={
            "kind": "expense", "transaction_date": dt.date.today().isoformat(),
            "source_account_id": account, "amount": "5",
        })
        self.assertEqual(response.status_code, 200, response.text)
        history = (await self.client.get(f"/salary-manager/ledger/accounts/{account}/history")).json()
        self.assertEqual(history["points"][-1]["value"], "-5.00")
        self.assertEqual(history["history"][-1]["balance_display"], "EUR -5.00")

    async def test_ledger_routes_require_authentication(self):
        calls = [
            ("GET", "/salary-manager/ledger?month=2026-11", None),
            ("POST", "/salary-manager/ledger/accounts", {"name": "A", "kind": "bank", "currency": "EUR"}),
            ("POST", "/salary-manager/ledger/recipients", {"name": "B", "currency": "INR"}),
            ("POST", "/salary-manager/ledger/entries", {"kind": "income", "transaction_date": "2026-11-01", "amount": "1", "destination_account_id": 1}),
            ("POST", "/salary-manager/ledger/balance-checks", {"account_id": 1, "checked_date": "2026-11-01", "reported_amount": "1"}),
            ("POST", "/salary-manager/ledger/salary-links", {"payslip_id": 1, "account_id": 1}),
            ("GET", "/salary-manager/ledger/accounts/1/history", None),
            ("GET", "/salary-manager/ledger/recipients/1/history", None),
        ]
        for method, path, body in calls:
            response = await self.client.request(method, path, json=body)
            self.assertEqual(response.status_code, 303)
            self.assertEqual(response.headers["location"], "/login")

    async def test_ledger_edit_delete_and_explicit_reconciliation_adjustment(self):
        self.login(self.users[0])
        bank = await self.ledger_account("Bank", "bank")
        recipient = await self.client.post("/salary-manager/ledger/recipients", json={"name": "Mom", "currency": "INR"})
        recipient_id = recipient.json()["id"]
        today = dt.date.today().isoformat()
        month = today[:7]
        income = await self.client.post("/salary-manager/ledger/entries", json={
            "kind": "income", "transaction_date": today, "destination_account_id": bank, "amount": "1000",
        })
        self.assertEqual(income.status_code, 200)
        payload = {
            "kind": "transfer", "transaction_date": today, "source_account_id": bank,
            "recipient_id": recipient_id, "amount": "100", "exchange_rate": "110",
            "received_amount": "10999", "notes": "First transfer",
        }
        created = await self.client.post("/salary-manager/ledger/entries", json=payload)
        self.assertEqual(created.status_code, 200)
        self.assertTrue(created.json()["warnings"])
        entry_id = created.json()["id"]
        changed = {**payload, "amount": "200", "exchange_rate": "111.5", "received_amount": "20000"}
        updated = await self.client.put(f"/salary-manager/ledger/entries/{entry_id}", json=changed)
        self.assertEqual(updated.status_code, 200)
        self.assertTrue(updated.json()["warnings"])
        history = await self.client.get(f"/salary-manager/ledger/recipients/{recipient_id}/history")
        transfer = history.json()["transfers"][0]
        self.assertEqual(transfer["sent_display"], "EUR 200.00")
        self.assertEqual(transfer["received_display"], "INR 20,000.00")
        self.assertEqual(transfer["exchange_rate"], "111.5")
        view = (await self.client.get("/salary-manager/ledger", params={"month": month})).json()
        self.assertEqual(view["accounts"][0]["balance"], "800.00")
        check = await self.client.post("/salary-manager/ledger/balance-checks", json={
            "account_id": bank, "checked_date": today, "reported_amount": "790",
        })
        self.assertEqual(check.status_code, 200)
        view = (await self.client.get("/salary-manager/ledger", params={"month": month})).json()
        self.assertEqual(view["checks"][0]["difference_display"], "EUR -10.00")
        self.assertEqual(view["accounts"][0]["balance"], "800.00")
        adjustment = await self.client.post("/salary-manager/ledger/entries", json={
            "kind": "adjustment", "transaction_date": today, "destination_account_id": bank, "amount": "-10",
        })
        self.assertEqual(adjustment.status_code, 200)
        view = (await self.client.get("/salary-manager/ledger", params={"month": month})).json()
        self.assertEqual(view["accounts"][0]["balance"], "790.00")
        self.assertEqual(view["checks"][0]["difference_display"], "EUR 0.00")
        updated_check = await self.client.put(f"/salary-manager/ledger/balance-checks/{check.json()['id']}", json={
            "account_id": bank, "checked_date": today, "reported_amount": "795",
        })
        self.assertEqual(updated_check.status_code, 200)
        self.assertEqual((await self.client.delete(f"/salary-manager/ledger/balance-checks/{check.json()['id']}")).status_code, 200)
        self.assertEqual((await self.client.delete(f"/salary-manager/ledger/entries/{entry_id}")).status_code, 200)
        view = (await self.client.get("/salary-manager/ledger", params={"month": month})).json()
        self.assertEqual(view["accounts"][0]["balance"], "990.00")
        self.assertEqual(view["recipients"][0]["received_display"], "INR 0.00")
        self.assertEqual((await self.client.get(f"/salary-manager/ledger/recipients/{recipient_id}/history")).json()["transfers"], [])

    async def test_ledger_warns_when_editing_or_removing_income_makes_later_balance_negative(self):
        self.login(self.users[0])
        bank = await self.ledger_account("Bank", "bank")
        first_date = (dt.date.today() - dt.timedelta(days=2)).isoformat()
        later_date = (dt.date.today() - dt.timedelta(days=1)).isoformat()
        income_data = {"kind": "income", "transaction_date": first_date, "destination_account_id": bank, "amount": "100"}
        income = await self.client.post("/salary-manager/ledger/entries", json=income_data)
        expense = await self.client.post("/salary-manager/ledger/entries", json={
            "kind": "expense", "transaction_date": later_date, "source_account_id": bank, "amount": "80",
        })
        self.assertEqual(expense.json()["warnings"], [])
        updated = await self.client.put(f"/salary-manager/ledger/entries/{income.json()['id']}", json={**income_data, "amount": "50"})
        self.assertEqual(updated.status_code, 200)
        self.assertTrue(any(later_date in warning for warning in updated.json()["warnings"]))
        removed = await self.client.delete(f"/salary-manager/ledger/entries/{income.json()['id']}")
        self.assertEqual(removed.status_code, 200)
        self.assertTrue(any(later_date in warning for warning in removed.json()["warnings"]))

    async def test_s_pankki_salary_changes_warn_about_negative_balances(self):
        self.login(self.users[0])
        await self.configure_rates()
        bank = await self.ledger_account("S-Pankki", "bank")
        received = (dt.date.today() - dt.timedelta(days=2)).isoformat()
        spent = (dt.date.today() - dt.timedelta(days=1)).isoformat()
        payload = {**self.payslip, "received_date": received}
        created = await self.client.post("/salary-manager/payslips", json=payload)
        payslip_id = created.json()["id"]
        expense = await self.client.post("/salary-manager/ledger/entries", json={
            "kind": "expense", "transaction_date": spent, "source_account_id": bank, "amount": "2500",
        })
        self.assertEqual(expense.json()["warnings"], [])
        updated = await self.client.put(f"/salary-manager/payslips/{payslip_id}", json={**payload, "actual_net": "1000"})
        self.assertEqual(updated.status_code, 200)
        self.assertTrue(any(spent in warning for warning in updated.json()["warnings"]))
        removed = await self.client.delete(f"/salary-manager/payslips/{payslip_id}")
        self.assertEqual(removed.status_code, 200)
        self.assertTrue(any(spent in warning for warning in removed.json()["warnings"]))


if __name__ == "__main__":
    unittest.main()