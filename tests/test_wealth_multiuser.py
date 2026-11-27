import base64
import json
import unittest
from datetime import date

import httpx
from sqlalchemy import event, inspect, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from itsdangerous import TimestampSigner

from app import create_app
from app.database import Base, get_db
from app.models import PPFBalance, PPFTransaction, User
from config import settings


class WealthTransactionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")

        @event.listens_for(self.engine.sync_engine, "connect")
        def enable_foreign_keys(connection, connection_record):
            connection.execute("PRAGMA foreign_keys=ON")

        self.factory = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
            columns = await connection.run_sync(
                lambda sync_connection: inspect(sync_connection).get_columns("ppf_balances")
            )
            legacy_columns = {column["name"]: column for column in columns}
            for name in ("invested_amount", "current_value"):
                self.assertIn(name, legacy_columns)
                self.assertTrue(legacy_columns[name]["nullable"] is False)
                self.assertIsNone(legacy_columns[name]["default"])
        async with self.factory() as session:
            self.users = [
                User(
                    username=username,
                    display_name=username,
                    hashed_password="unused",
                    security_question="Test?",
                    security_answer_hash="unused",
                )
                for username in ("alice", "bob")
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
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url="http://test"
        )

    async def asyncTearDown(self):
        await self.client.aclose()
        self.app.dependency_overrides.clear()
        await self.engine.dispose()

    def login(self, user):
        self.client.cookies.clear()
        payload = base64.b64encode(json.dumps({"user_id": user.id}).encode())
        signed_cookie = TimestampSigner(settings.secret_key).sign(payload).decode()
        self.client.cookies.set("stealthoak_session", signed_cookie)

    async def test_first_wealth_visit_and_ppf_transactions_for_each_user(self):
        for user in self.users:
            self.login(user)
            page = await self.client.get("/wealth")
            self.assertEqual(page.status_code, 200)

            async with self.factory() as session:
                account = (
                    await session.execute(
                        select(PPFBalance).where(PPFBalance.user_id == user.id)
                    )
                ).scalar_one()
                self.assertEqual(account.transactions, [])

            saved = await self.client.post(
                "/wealth/ppf/transaction",
                data={
                    "transaction_type": "deposit",
                    "amount": "125.50",
                    "transaction_date": "2026-10-05",
                    "note": f"{user.username} deposit",
                    "user_id": self.users[1].id,
                    "ppf_id": 9999,
                },
            )
            self.assertEqual(saved.status_code, 200)
            self.assertEqual(saved.json(), {"success": True})

            history = await self.client.get("/wealth/ppf/transactions")
            self.assertEqual(history.status_code, 200)
            self.assertEqual(history.json()["invested"], 125.5)
            self.assertEqual(history.json()["current"], 125.5)
            self.assertEqual(
                history.json()["transactions"],
                [{
                    "id": history.json()["transactions"][0]["id"],
                    "type": "deposit",
                    "amount": 125.5,
                    "date": date(2026, 10, 5).isoformat(),
                    "note": f"{user.username} deposit",
                }],
            )

        async with self.factory() as session:
            accounts = (await session.execute(select(PPFBalance))).scalars().all()
            self.assertEqual({account.user_id for account in accounts}, {user.id for user in self.users})
            transactions = (await session.execute(select(PPFTransaction))).scalars().all()
            self.assertEqual(len(transactions), 2)

    async def test_ppf_transaction_rejects_invalid_amount_and_oversized_note(self):
        self.login(self.users[0])
        invalid_transactions = [
            {"transaction_type": "deposit", "amount": "NaN", "transaction_date": "2026-10-05"},
            {"transaction_type": "deposit", "amount": "Infinity", "transaction_date": "2026-10-05"},
            {"transaction_type": "deposit", "amount": "10", "transaction_date": "2026-10-05", "note": "x" * 201},
            {"transaction_type": "transfer", "amount": "10", "transaction_date": "2026-10-05"},
            {"transaction_type": "deposit", "amount": "10", "transaction_date": "not-a-date"},
        ]
        for data in invalid_transactions:
            with self.subTest(data=data):
                response = await self.client.post("/wealth/ppf/transaction", data=data)
                self.assertEqual(response.status_code, 400)
                self.assertFalse(response.json()["success"])
                self.assertTrue(response.json()["errors"])

        async with self.factory() as session:
            self.assertEqual((await session.execute(select(PPFBalance))).scalars().all(), [])
            self.assertEqual((await session.execute(select(PPFTransaction))).scalars().all(), [])


if __name__ == "__main__":
    unittest.main()
