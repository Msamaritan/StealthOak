import datetime as dt
import unittest

import httpx
from starlette.requests import Request
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app import create_app
from app.database import Base, get_db
from app.models import Holding, Portfolio, User
from app.models.moneyflow import ActiveSIP, BankTransfer, BrokerCredit, MoneyFlowInvestment
from app.routers.auth import get_current_user
from app.routers.moneyflow import moneyflow_page, router as moneyflow_router


class MoneyFlowMultiUserTests(unittest.IsolatedAsyncioTestCase):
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
                User(
                    username=name,
                    display_name=name,
                    hashed_password="unused",
                    security_question="Test?",
                    security_answer_hash="unused",
                )
                for name in ("alice", "bob")
            ]
            session.add_all(self.users)
            await session.flush()
            self.banks = [
                BankTransfer(
                    user_id=user.id,
                    date=dt.date(2026, 10, 1),
                    amount=10000 * (index + 1),
                    source_bank="SBI",
                )
                for index, user in enumerate(self.users)
            ]
            session.add_all(self.banks)
            await session.flush()
            self.credits = [
                BrokerCredit(
                    bank_transfer_id=bank.id,
                    date=bank.date,
                    amount=2000,
                    destination="Zerodha",
                    destination_type="broker",
                )
                for bank in self.banks
            ]
            session.add_all(self.credits)
            await session.flush()
            self.investments = [
                MoneyFlowInvestment(
                    broker_credit_id=credit.id,
                    date=credit.date,
                    amount=10,
                    holding_name="Seed",
                )
                for credit in self.credits
            ]
            self.sips = {
                (index, broker): ActiveSIP(
                    user_id=user.id,
                    broker_name=broker,
                    holding_name="Shared Fund",
                    frequency="monthly",
                    monthly_day=1,
                    amount=100 * (index + 1),
                )
                for index, user in enumerate(self.users)
                for broker in ("Coin", "Zerodha")
            }
            session.add_all(self.investments + list(self.sips.values()))
            portfolios = [Portfolio(user_id=user.id, name="Test") for user in self.users]
            session.add_all(portfolios)
            await session.flush()
            self.holdings = [
                Holding(
                    portfolio_id=portfolio.id,
                    symbol="TEST",
                    name="Test",
                    asset_type="stock",
                    quantity=1,
                    avg_price=1,
                )
                for portfolio in portfolios
            ]
            session.add_all(self.holdings)
            await session.commit()

        self.app = create_app()

        async def test_db():
            async with self.factory() as session:
                try:
                    yield session
                except Exception:
                    await session.rollback()
                    raise

        self.app.dependency_overrides[get_db] = test_db
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url="http://test"
        )

    async def asyncTearDown(self):
        await self.client.aclose()
        self.app.dependency_overrides.clear()
        await self.engine.dispose()

    def login(self, index):
        self.app.dependency_overrides[get_current_user] = lambda: self.users[index]

    async def test_every_moneyflow_route_requires_login(self):
        for route in moneyflow_router.routes:
            path = route.path
            for parameter in ("sip_id", "transfer_id", "credit_id", "investment_id"):
                path = path.replace("{" + parameter + "}", "1")
            for method in route.methods:
                with self.subTest(path=path, method=method):
                    response = await self.client.request(method, path, json={})
                    self.assertEqual(response.status_code, 303)
                    self.assertEqual(response.headers["location"], "/login")

    async def test_lists_filters_page_and_summary_are_isolated(self):
        for index in range(2):
            self.login(index)
            expected = {
                "bank-transfers": {self.banks[index].id},
                "broker-credits": {self.credits[index].id},
                "investments": {self.investments[index].id},
                "sips": {self.sips[index, broker].id for broker in ("Coin", "Zerodha")},
            }
            for resource, expected_ids in expected.items():
                for params in ({}, {"month": "2026-10", "include_previous_months": "true"}):
                    response = await self.client.get("/moneyflow/api/" + resource, params=params)
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual({record["id"] for record in response.json()}, expected_ids)
            page = await self.client.get("/moneyflow")
            self.assertEqual(page.status_code, 200)
            summary = await self.client.get("/moneyflow/api/summary")
            self.assertEqual(summary.json()["total_bank_transfers"], self.banks[index].amount)
            self.assertEqual(summary.json()["total_invested"], 10)
            empty = await self.client.get("/moneyflow/api/summary", params={"month": "1900-01"})
            self.assertEqual(empty.json()["bank_transfer_count"], 0)

    async def test_previous_month_cycles_retain_original_funding_links(self):
        async with self.factory() as session:
            for index in range(2):
                bank = await session.get(BankTransfer, self.banks[index].id)
                credit = await session.get(BrokerCredit, self.credits[index].id)
                investment = await session.get(MoneyFlowInvestment, self.investments[index].id)
                bank.date = dt.date(2026, 2, 14)
                credit.date = dt.date(2026, 10, 3)
                investment.date = dt.date(2026, 11, 1)
            session.add(BankTransfer(
                user_id=self.users[1].id, date=dt.date(2027, 1, 1), amount=50, source_bank="SBI"
            ))
            await session.commit()

        expected_activity = {
            "2026-02": (["bank_transfers", "broker_credits", "investments"], (10000, 0, 0)),
            "2026-09": (["broker_credits"], (0, 2000, 0)),
            "2026-10": (["investments"], (0, 0, 10)),
            "2026-11": ([], (0, 0, 0)),
            "1900-01": ([], (0, 0, 0)),
        }
        for index in range(2):
            self.login(index)
            for month, (visible_groups, totals) in expected_activity.items():
                request = Request({
                    "type": "http", "method": "GET", "path": "/moneyflow",
                    "headers": [], "session": {}, "query_string": b"",
                })
                async with self.factory() as session:
                    page = await moneyflow_page(
                        request=request, current_user=self.users[index], session=session, month=month
                    )
                for group in ("bank_transfers", "broker_credits", "investments"):
                    self.assertEqual(len(page.context[group]), int(group in visible_groups))
                summary = await self.client.get("/moneyflow/api/summary", params={"month": month})
                self.assertEqual(summary.json(), page.context["summary"].model_dump(mode="json"))
                data = summary.json()
                self.assertEqual(data["total_bank_transfers"], totals[0] * (index + 1))
                self.assertEqual(data["total_broker_credits"], totals[1])
                self.assertEqual(data["total_invested"], totals[2])
                self.assertEqual(data["idle_at_bank"], self.banks[index].amount - 2000 + 50 * index)
                self.assertEqual(data["idle_at_broker"], 1990)
                months = ["2026-10", "2026-09", "2026-02"]
                if index == 1:
                    months.insert(0, "2027-01")
                self.assertEqual(page.context["available_months"], months)
                html = page.body.decode()
                self.assertIn(f'<option value="{self.banks[index].id}" data-idle=', html)
                self.assertIn(f'<option value="{self.credits[index].id}" data-idle=', html)
                if month == "2026-09":
                    self.assertIn("From SBI", html)
                    self.assertIn("14 Feb 2026", html)
                self.assertEqual(
                    page.context["linked_broker_credit_ids"],
                    {self.credits[index].id} if month == "2026-02" else set(),
                )
                self.assertEqual(
                    page.context["linked_investment_ids"],
                    {self.investments[index].id} if month == "2026-02" else set(),
                )
                if month == "2026-02":
                    self.assertIn("Linked activity", html)

    async def test_september_funding_shows_only_its_linked_october_activity(self):
        async with self.factory() as session:
            for index in range(2):
                bank = await session.get(BankTransfer, self.banks[index].id)
                credit = await session.get(BrokerCredit, self.credits[index].id)
                investment = await session.get(MoneyFlowInvestment, self.investments[index].id)
                bank.date = dt.date(2026, 9, 22)
                credit.date = dt.date(2026, 10, 1)
                investment.date = dt.date(2026, 10, 7)
            unrelated_bank = BankTransfer(
                user_id=self.users[0].id, date=dt.date(2026, 8, 1), amount=100, source_bank="SBI"
            )
            session.add(unrelated_bank)
            await session.flush()
            unrelated_credit = BrokerCredit(
                bank_transfer_id=unrelated_bank.id, date=dt.date(2026, 10, 3),
                amount=20, destination="Zerodha", destination_type="broker",
            )
            session.add(unrelated_credit)
            await session.flush()
            unrelated_investment = MoneyFlowInvestment(
                broker_credit_id=unrelated_credit.id, date=dt.date(2026, 11, 1),
                amount=10, holding_name="Unrelated Fund",
            )
            session.add(unrelated_investment)
            await session.commit()

        for index in range(2):
            self.login(index)
            for month in ("2026-09", "2026-10"):
                request = Request({
                    "type": "http", "method": "GET", "path": "/moneyflow",
                    "headers": [], "session": {}, "query_string": b"",
                })
                async with self.factory() as session:
                    page = await moneyflow_page(
                        request=request, current_user=self.users[index], session=session, month=month
                    )
                expected_banks = [self.banks[index].id] if month == "2026-09" else []
                expected_credits = {self.credits[index].id} if month == "2026-09" else set()
                expected_investments = {self.investments[index].id} if month == "2026-09" else set()
                if month == "2026-09" and index == 0:
                    expected_credits.add(unrelated_credit.id)
                if month == "2026-10" and index == 0:
                    expected_investments.add(unrelated_investment.id)
                self.assertEqual([bank.id for bank in page.context["bank_transfers"]], expected_banks)
                credit_ids = [credit.id for credit in page.context["broker_credits"]]
                investment_ids = [investment.id for investment in page.context["investments"]]
                self.assertEqual(set(credit_ids), expected_credits)
                self.assertEqual(set(investment_ids), expected_investments)
                self.assertEqual(len(credit_ids), len(expected_credits))
                self.assertEqual(len(investment_ids), len(expected_investments))
                summary = await self.client.get("/moneyflow/api/summary", params={"month": month})
                self.assertEqual(summary.json(), page.context["summary"].model_dump(mode="json"))
                self.assertEqual(
                    summary.json()["total_invested"], 10 if month == "2026-09" or index == 0 else 0
                )

    async def test_october_activity_from_february_or_april_appears_in_september_and_source(self):
        source_months = ("2026-02", "2026-04")
        async with self.factory() as session:
            for index in range(2):
                bank = await session.get(BankTransfer, self.banks[index].id)
                credit = await session.get(BrokerCredit, self.credits[index].id)
                investment = await session.get(MoneyFlowInvestment, self.investments[index].id)
                bank.date = dt.date(2026, 2 if index == 0 else 4, 1)
                credit.date = dt.date(2026, 10, 31 if index == 0 else 1)
                investment.date = credit.date
                session.add(BankTransfer(
                    user_id=self.users[index].id, date=dt.date(2026, 9, 22), amount=50, source_bank="SBI"
                ))
            await session.commit()
        for index in range(2):
            self.login(index)
            for month in (source_months[index], "2026-09", "2026-10"):
                request = Request({
                    "type": "http", "method": "GET", "path": "/moneyflow",
                    "headers": [], "session": {}, "query_string": b"",
                })
                async with self.factory() as session:
                    page = await moneyflow_page(
                        request=request, current_user=self.users[index], session=session, month=month
                    )
                expected_credit_ids = [] if month == "2026-10" else [self.credits[index].id]
                expected_investment_ids = [] if month == "2026-10" else [self.investments[index].id]
                self.assertEqual([credit.id for credit in page.context["broker_credits"]], expected_credit_ids)
                self.assertEqual([investment.id for investment in page.context["investments"]], expected_investment_ids)
                self.assertEqual(page.context["available_months"], ["2026-09", source_months[index]])
                is_source = month == source_months[index]
                self.assertEqual(page.context["linked_broker_credit_ids"], {self.credits[index].id} if is_source else set())
                self.assertEqual(page.context["linked_investment_ids"], {self.investments[index].id} if is_source else set())
                summary = await self.client.get("/moneyflow/api/summary", params={"month": month})
                self.assertEqual(summary.json(), page.context["summary"].model_dump(mode="json"))
                self.assertEqual(summary.json()["total_broker_credits"], 2000 if month == "2026-09" else 0)
                self.assertEqual(summary.json()["total_invested"], 10 if month == "2026-09" else 0)
                if month == "2026-09":
                    self.assertEqual(page.context["activity_month"], "2026-10")
                    self.assertIn('data-activity-month="2026-10"', page.body.decode())
            all_time = await self.client.get("/moneyflow/api/summary")
            self.assertEqual(all_time.json()["broker_credit_count"], 1)
            self.assertEqual(all_time.json()["investment_count"], 1)
            self.assertEqual(all_time.json()["total_broker_credits"], 2000)
            self.assertEqual(all_time.json()["total_invested"], 10)

    async def test_previous_calendar_month_handles_year_and_leap_boundaries(self):
        cases = [
            (dt.date(2025, 12, 22), dt.date(2026, 1, 31), "2025-12", "2026-01"),
            (dt.date(2024, 1, 22), dt.date(2024, 2, 29), "2024-01", "2024-02"),
        ]
        for funding_date, activity_date, cycle_month, activity_month in cases:
            async with self.factory() as session:
                for index in range(2):
                    bank = await session.get(BankTransfer, self.banks[index].id)
                    credit = await session.get(BrokerCredit, self.credits[index].id)
                    investment = await session.get(MoneyFlowInvestment, self.investments[index].id)
                    bank.date = funding_date
                    credit.date = activity_date
                    investment.date = activity_date
                await session.commit()
            for index in range(2):
                self.login(index)
                for month in (cycle_month, activity_month):
                    request = Request({
                        "type": "http", "method": "GET", "path": "/moneyflow",
                        "headers": [], "session": {}, "query_string": b"",
                    })
                    async with self.factory() as session:
                        page = await moneyflow_page(
                            request=request, current_user=self.users[index], session=session, month=month
                        )
                    expected_count = int(month == cycle_month)
                    for group in ("bank_transfers", "broker_credits", "investments"):
                        self.assertEqual(len(page.context[group]), expected_count)
                    self.assertEqual(page.context["available_months"], [cycle_month])
                    self.assertEqual(page.context["linked_broker_credit_ids"], set())
                    self.assertEqual(page.context["linked_investment_ids"], set())
                    summary = await self.client.get("/moneyflow/api/summary", params={"month": month})
                    self.assertEqual(summary.json(), page.context["summary"].model_dump(mode="json"))
                    self.assertEqual(summary.json()["total_broker_credits"], 2000 * expected_count)
                    self.assertEqual(summary.json()["total_invested"], 10 * expected_count)
                    if month == cycle_month:
                        self.assertEqual(page.context["activity_month"], activity_month)

    async def test_foreign_details_mutations_and_sip_funding_are_rejected(self):
        for index in range(2):
            self.login(index)
            other = 1 - index
            records = {
                "bank-transfers": self.banks[other],
                "broker-credits": self.credits[other],
                "investments": self.investments[other],
                "sips": self.sips[other, "Coin"],
            }
            for resource, record in records.items():
                methods = ("put", "delete") if resource == "sips" else ("get", "put", "delete")
                for method in methods:
                    kwargs = {"json": {"notes": "Forbidden"}} if method == "put" else {}
                    response = await self.client.request(
                        method, f"/moneyflow/api/{resource}/{record.id}", **kwargs
                    )
                    self.assertEqual(response.status_code, 404)
            runs = {
                "run": {"broker_credit_id": self.credits[other].id, "execution_date": "2026-10-01"},
                "run-coin": {"bank_transfer_id": self.banks[other].id, "sip_month": "2026-10"},
                "run-zerodha": {"broker_credit_id": self.credits[other].id, "sip_month": "2026-10"},
            }
            for endpoint, payload in runs.items():
                response = await self.client.post("/moneyflow/api/sips/" + endpoint, json=payload)
                self.assertEqual(response.status_code, 404)
        async with self.factory() as session:
            for model in (BankTransfer, BrokerCredit, MoneyFlowInvestment):
                records = (await session.execute(select(model))).scalars().all()
                self.assertEqual(len(records), 2)
                self.assertTrue(all(record.notes is None for record in records))
            sips = (await session.execute(select(ActiveSIP))).scalars().all()
            self.assertEqual(len(sips), 4)
            self.assertTrue(all(sip.last_executed_on is None for sip in sips))

    async def test_creation_uses_current_user_and_owned_crud_still_works(self):
        self.login(0)
        bank = await self.client.post("/moneyflow/api/bank-transfers", json={
            "date": "2026-10-01", "amount": 1000, "source_bank": "SBI",
            "user_id": self.users[1].id,
        })
        sip = await self.client.post("/moneyflow/api/sips", json={
            "broker_name": "Coin", "holding_name": "New fund", "frequency": "monthly",
            "monthly_day": 1, "amount": 10, "user_id": self.users[1].id,
        })
        self.assertEqual(bank.status_code, 200)
        self.assertEqual(sip.status_code, 200)
        async with self.factory() as session:
            saved_bank = await session.get(BankTransfer, bank.json()["id"])
            saved_sip = await session.get(ActiveSIP, sip.json()["id"])
            self.assertEqual(saved_bank.user_id, self.users[0].id)
            self.assertEqual(saved_sip.user_id, self.users[0].id)
        credit = await self.client.post("/moneyflow/api/broker-credits", json={
            "bank_transfer_id": bank.json()["id"], "date": "2026-10-01",
            "amount": 500, "destination": "Zerodha",
        })
        self.assertEqual(credit.status_code, 200)
        investment = await self.client.post("/moneyflow/api/investments", json={
            "broker_credit_id": credit.json()["id"], "date": "2026-10-01",
            "amount": 10, "holding_name": "Test", "holding_id": self.holdings[0].id,
        })
        self.assertEqual(investment.status_code, 200)
        records = {"sips": sip, "investments": investment, "broker-credits": credit, "bank-transfers": bank}
        for resource, response in records.items():
            path = f"/moneyflow/api/{resource}/{response.json()['id']}"
            updated = await self.client.put(path, json={"notes": "Owned update"})
            self.assertEqual(updated.status_code, 200)
            deleted = await self.client.delete(path)
            self.assertEqual(deleted.status_code, 200)

    async def test_foreign_parents_and_holding_links_are_rejected(self):
        self.login(0)
        payloads = [
            ("broker-credits", {"bank_transfer_id": self.banks[1].id, "destination": "Coin"}),
            ("investments", {"broker_credit_id": self.credits[1].id, "holding_name": "Test"}),
            ("investments", {"bank_transfer_id": self.banks[1].id, "holding_name": "PPF"}),
            ("investments", {"broker_credit_id": self.credits[0].id, "holding_name": "Test", "holding_id": self.holdings[1].id}),
            ("investments", {"bank_transfer_id": self.banks[0].id, "holding_name": "PPF", "holding_id": self.holdings[1].id}),
            ("investments", {"broker_credit_id": self.credits[0].id, "holding_name": "Test", "holding_id": 999}),
        ]
        for resource, payload in payloads:
            response = await self.client.post("/moneyflow/api/" + resource, json={
                "date": "2026-10-01", "amount": 10, **payload,
            })
            self.assertEqual(response.status_code, 404)
        response = await self.client.put(f"/moneyflow/api/investments/{self.investments[0].id}", json={
            "notes": "Must not change", "holding_id": self.holdings[1].id,
        })
        self.assertEqual(response.status_code, 404)
        async with self.factory() as session:
            investment = await session.get(MoneyFlowInvestment, self.investments[0].id)
            self.assertIsNone(investment.notes)
            self.assertIsNone(investment.holding_id)
        response = await self.client.put(f"/moneyflow/api/investments/{self.investments[0].id}", json={
            "holding_id": self.holdings[0].id,
        })
        self.assertEqual(response.status_code, 200)
        ppf = await self.client.post("/moneyflow/api/investments", json={
            "bank_transfer_id": self.banks[0].id, "date": "2026-10-01",
            "amount": 10, "holding_name": "PPF",
        })
        self.assertEqual(ppf.status_code, 200)

    async def test_sip_runs_and_duplicate_checks_are_user_scoped(self):
        for index in range(2):
            self.login(index)
            due = await self.client.get("/moneyflow/api/sips/due", params={
                "broker_name": "Zerodha", "execution_date": "2026-10-01",
            })
            self.assertEqual([sip["id"] for sip in due.json()], [self.sips[index, "Zerodha"].id])
            runs = {
                "run": {"broker_credit_id": self.credits[index].id, "execution_date": "2026-10-01"},
                "run-zerodha": {"broker_credit_id": self.credits[index].id, "sip_month": "2026-11"},
                "run-coin": {"bank_transfer_id": self.banks[index].id, "sip_month": "2026-10"},
            }
            for endpoint, payload in runs.items():
                response = await self.client.post("/moneyflow/api/sips/" + endpoint, json=payload)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json()["allocated_holdings"], ["Shared Fund"])
                self.assertEqual(response.json()["total_allocated"], 100 * (index + 1))
            duplicate = await self.client.post("/moneyflow/api/sips/run-coin", json=runs["run-coin"])
            self.assertEqual(duplicate.status_code, 409)
            duplicate = await self.client.post("/moneyflow/api/sips/run-zerodha", json=runs["run-zerodha"])
            self.assertEqual(duplicate.status_code, 409)
            due = await self.client.get("/moneyflow/api/sips/due", params={
                "broker_name": "Zerodha", "execution_date": "2026-10-01",
            })
            self.assertEqual(due.json(), [])
            if index == 0:
                async with self.factory() as session:
                    for broker in ("Coin", "Zerodha"):
                        other_sip = await session.get(ActiveSIP, self.sips[1, broker].id)
                        self.assertIsNone(other_sip.last_executed_on)

    async def test_credit_deletion_only_resets_current_users_sips(self):
        generated_ids = []
        for index in range(2):
            self.login(index)
            response = await self.client.post("/moneyflow/api/sips/run-coin", json={
                "bank_transfer_id": self.banks[index].id, "sip_month": "2026-10",
            })
            self.assertEqual(response.status_code, 200)
            generated_ids.append(response.json()["broker_credit_id"])
        self.login(0)
        response = await self.client.delete(f"/moneyflow/api/broker-credits/{generated_ids[0]}")
        self.assertEqual(response.status_code, 200)
        async with self.factory() as session:
            own_sip = await session.get(ActiveSIP, self.sips[0, "Coin"].id)
            other_sip = await session.get(ActiveSIP, self.sips[1, "Coin"].id)
            self.assertIsNone(own_sip.last_executed_on)
            self.assertEqual(other_sip.last_executed_on, dt.date(2026, 10, 1))
            self.assertIsNotNone(await session.get(BrokerCredit, generated_ids[1]))


if __name__ == "__main__":
    unittest.main()