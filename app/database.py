# ============================================
# StealthOak - Database Setup
# ============================================

from typing import AsyncGenerator
from sqlalchemy import inspect
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase

from config import settings


# --------------------------------------------
# 1. DATABASE ENGINE
# --------------------------------------------
# The engine is the starting point for any SQLAlchemy application.
# It manages the connection pool to the database. 
# Connection manager between python and SQLite.

engine = create_async_engine(
    settings.database_url,
    echo=settings.debug,  # Log SQL statements when debug=True
    hide_parameters=True,
)


# --------------------------------------------
# 2. SESSION FACTORY
# --------------------------------------------
# Sessions are how we interact with the database.
# This factory creates new sessions when needed.

async_session_factory = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,  # Keep data accessible after commit
    autocommit=False,        # We control when to commit
    autoflush=False,         # We control when to flush
)


# --------------------------------------------
# 3. BASE MODEL CLASS
# --------------------------------------------
# All our models (Portfolio, Holding, etc.) will inherit from this.
# SQLAlchemy uses this to track all models and create tables.

class Base(DeclarativeBase):
    """Base class for all database models."""
    pass


# --------------------------------------------
# 4. DEPENDENCY INJECTION
# --------------------------------------------
# FastAPI will use this to provide database sessions to routes.
# The session is automatically closed after each request.

async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """
    Dependency that provides a database session.
    
    Usage in routes:
        @app.get("/stocks")
        async def get_stocks(db: AsyncSession = Depends(get_db)):
            ...
    """
    async with async_session_factory() as session:
        try:
            yield session
            await session.commit()  # Commit if no errors
        except Exception:
            await session.rollback()  # Rollback on error
            raise


# --------------------------------------------
# 5. DATABASE INITIALIZATION
# --------------------------------------------
# Creates all tables defined by our models.
# Called once when the app starts.

def _ensure_salary_received_date(connection) -> None:
    inspector = inspect(connection)
    if inspector.has_table("salary_payslips"):
        columns = {column["name"] for column in inspector.get_columns("salary_payslips")}
        if "received_date" not in columns:
            connection.exec_driver_sql("ALTER TABLE salary_payslips ADD COLUMN received_date DATE")


def _ensure_salary_account_color(connection) -> None:
    inspector = inspect(connection)
    if inspector.has_table("salary_accounts"):
        columns = {column["name"] for column in inspector.get_columns("salary_accounts")}
        if "color" not in columns:
            connection.exec_driver_sql("ALTER TABLE salary_accounts ADD COLUMN color VARCHAR(16)")


def _ensure_payslip_salary_account(connection) -> None:
    inspector = inspect(connection)
    if inspector.has_table("salary_payslips"):
        columns = {column["name"] for column in inspector.get_columns("salary_payslips")}
        if "salary_account_id" not in columns:
            connection.exec_driver_sql(
                "ALTER TABLE salary_payslips ADD COLUMN salary_account_id INTEGER REFERENCES salary_accounts(id)"
            )


def _ensure_salary_entry_allocation_exclusion(connection) -> None:
    inspector = inspect(connection)
    if inspector.has_table("salary_ledger_entries"):
        columns = {column["name"] for column in inspector.get_columns("salary_ledger_entries")}
        if "exclude_from_salary_allocation" not in columns:
            connection.exec_driver_sql(
                "ALTER TABLE salary_ledger_entries ADD COLUMN exclude_from_salary_allocation BOOLEAN NOT NULL DEFAULT 0"
            )


async def init_db() -> None:
    """
    Create all database tables.
    
    This is called on app startup.
    Safe to call multiple times - only creates missing tables.
    """
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.run_sync(_ensure_salary_received_date)
        await conn.run_sync(_ensure_salary_account_color)
        await conn.run_sync(_ensure_payslip_salary_account)
        await conn.run_sync(_ensure_salary_entry_allocation_exclusion)


async def close_db() -> None:
    """
    Close database connections.
    
    Called on app shutdown for clean exit.
    """
    await engine.dispose()
