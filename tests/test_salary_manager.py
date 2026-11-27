import base64
import json
import unittest
from decimal import Decimal

import httpx
from itsdangerous import TimestampSigner
from sqlalchemy import event, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app import create_app
from app.database import Base, _ensure_salary_received_date, get_db
from app.models import SalaryLine, SalaryPayslip, SalaryReceipt, SalaryTaxSettings, User
from app.services.salary_calculator import calculate_salary_estimate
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
        for text in ("December salary", "Holiday payment", "03/01/2027", "6,167.76", "6,000.00"):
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
            created = await self.client.post("/salary-manager/receipts", json={
                "salary_month": "2026-12", "received_date": "2026-12-01", "amount": "10",
            })
            self.assertEqual(created.status_code, 200)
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
            self.assertEqual([record.user_id for record in payslips], [self.users[0].id])
            self.assertEqual([record.user_id for record in receipts], [self.users[0].id])
            self.assertEqual({line.payslip_id for line in lines}, {payslips[0].id})
            self.assertEqual(len(lines), 2)
            self.assertEqual([entry.user_id for entry in tax_settings], [self.users[0].id])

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


if __name__ == "__main__":
    unittest.main()