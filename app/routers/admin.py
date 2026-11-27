# ============================================
# StealthOak - Admin Router
# ============================================

from typing import List

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models import (
    ActiveSIP,
    BankTransfer,
    BrokerCredit,
    Holding,
    InsurancePolicy,
    InsurancePremiumPayment,
    KiteSession,
    MoneyFlowInvestment,
    Portfolio,
    PPFBalance,
    PPFTransaction,
    SalaryLine,
    SalaryAccount,
    SalaryAccountPreference,
    SalaryBalanceCheck,
    SalaryIncomeLink,
    SalaryLedgerEntry,
    SalaryPayslip,
    SalaryReceipt,
    SalaryRecipient,
    SalaryTaxSettings,
    SyncLog,
    Transaction,
    User,
)
from app.routers.auth import (
    SECURITY_QUESTION_TEMPLATES,
    get_current_user,
    hash_password,
    hash_security_answer,
    validate_password_strength,
    validate_security_question,
    validate_username,
)
from app.utils import get_configured_templates

router = APIRouter(prefix="/admin", tags=["Admin"])
templates = get_configured_templates()


def _check_admin(user: User):
    """Verify user is admin, raise 403 if not"""
    if not user.is_admin:
        raise HTTPException(status_code=403, detail="Admin access required")


@router.get("/users", response_class=HTMLResponse)
async def admin_users_list(
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """Admin panel: List all users"""
    _check_admin(current_user)
    
    result = await db.execute(
        select(User)
        .order_by(User.id.asc())
    )
    all_users: List[User] = list(result.scalars().all())
    
    return templates.TemplateResponse(
        "admin/users.html",
        {
            "request": request,
            "current_user": current_user,
            "users": all_users,
            "total_users": len(all_users),
        }
    )


@router.post("/user/{user_id}/toggle-admin")
async def toggle_user_admin(
    user_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """Admin action: Toggle admin status for a user"""
    _check_admin(current_user)
    
    # Prevent admin from removing their own admin status
    if user_id == current_user.id:
        raise HTTPException(status_code=400, detail="Cannot remove your own admin status")
    
    result = await db.execute(
        select(User).where(User.id == user_id)
    )
    user = result.scalar_one_or_none()
    
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    
    user.is_admin = not user.is_admin
    await db.commit()
    
    return RedirectResponse(url="/admin/users", status_code=303)


@router.post("/user/{user_id}/toggle-active")
async def toggle_user_active(
    user_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """Admin action: Toggle active status for a user"""
    _check_admin(current_user)
    
    # Prevent admin from deactivating themselves
    if user_id == current_user.id:
        raise HTTPException(status_code=400, detail="Cannot deactivate your own account")
    
    result = await db.execute(
        select(User).where(User.id == user_id)
    )
    user = result.scalar_one_or_none()
    
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    
    user.is_active = not user.is_active
    await db.commit()
    
    return RedirectResponse(url="/admin/users", status_code=303)

"""Admin action: Create a new user

@router.post("/user")
async def create_user(
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    
    _check_admin(current_user)
    
    form = await request.form()
    username = (form.get("username") or "").strip().lower()
    display_name = (form.get("display_name") or "").strip()
    password = form.get("password") or ""
    security_question = (form.get("security_question") or "").strip()
    security_answer = (form.get("security_answer") or "").strip()
    
    errors = []
    
    # Validate username
    errors.extend(validate_username(username))

    # Check if username already exists
    result = await db.execute(select(User).where(User.username == username))
    if result.scalar_one_or_none():
        errors.append(f"Username '{username}' already exists")
    
    # Validate display name
    if not display_name:
        errors.append("Display name is required")
    
    # Validate password
    errors.extend(validate_password_strength(password))

    # Validate security recovery fields
    errors.extend(validate_security_question(security_question))

    if not security_answer:
        errors.append("Security answer is required")
    elif len(security_answer.encode("utf-8")) > 72:
        errors.append("Security answer is too long (max 72 bytes)")
    
    if errors:
        return JSONResponse(
            {"success": False, "errors": errors},
            status_code=400
        )
    
    # Create new user
    new_user = User(
        username=username,
        display_name=display_name,
        hashed_password=hash_password(password),
        security_question=security_question,
        security_answer_hash=hash_security_answer(security_answer),
        is_active=True,
        is_admin=False,  # New users are regular users by default
    )
    
    db.add(new_user)
    await db.commit()
    
    return RedirectResponse(url="/admin/users", status_code=303)
 """

@router.post("/user/{user_id}/delete")
async def delete_user(
    user_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Admin action: Delete a user and all records linked to that user."""
    _check_admin(current_user)

    if user_id == current_user.id:
        raise HTTPException(status_code=400, detail="You cannot delete your own account")

    result = await db.execute(select(User).where(User.id == user_id))
    target_user = result.scalar_one_or_none()
    if not target_user:
        raise HTTPException(status_code=404, detail="User not found")

    portfolio_ids_subq = select(Portfolio.id).where(Portfolio.user_id == user_id)
    holding_ids_subq = select(Holding.id).where(Holding.portfolio_id.in_(portfolio_ids_subq))
    bank_transfer_ids_subq = select(BankTransfer.id).where(BankTransfer.user_id == user_id)
    broker_credit_ids_subq = select(BrokerCredit.id).where(BrokerCredit.bank_transfer_id.in_(bank_transfer_ids_subq))
    ppf_ids_subq = select(PPFBalance.id).where(PPFBalance.user_id == user_id)
    policy_ids_subq = select(InsurancePolicy.id).where(InsurancePolicy.user_id == user_id)
    salary_ids_subq = select(SalaryPayslip.id).where(SalaryPayslip.user_id == user_id)

    # Delete dependent rows first to avoid orphan/constraint issues in SQLite.
    await db.execute(delete(Transaction).where(Transaction.holding_id.in_(holding_ids_subq)))
    await db.execute(delete(Holding).where(Holding.portfolio_id.in_(portfolio_ids_subq)))

    await db.execute(delete(MoneyFlowInvestment).where(MoneyFlowInvestment.broker_credit_id.in_(broker_credit_ids_subq)))
    await db.execute(delete(BrokerCredit).where(BrokerCredit.bank_transfer_id.in_(bank_transfer_ids_subq)))

    await db.execute(delete(PPFTransaction).where(PPFTransaction.ppf_id.in_(ppf_ids_subq)))
    await db.execute(delete(InsurancePremiumPayment).where(InsurancePremiumPayment.policy_id.in_(policy_ids_subq)))
    await db.execute(delete(SalaryLine).where(SalaryLine.payslip_id.in_(salary_ids_subq)))
    await db.execute(delete(SalaryIncomeLink).where(SalaryIncomeLink.user_id == user_id))
    await db.execute(delete(SalaryAccountPreference).where(SalaryAccountPreference.user_id == user_id))
    await db.execute(delete(SalaryBalanceCheck).where(SalaryBalanceCheck.user_id == user_id))
    await db.execute(delete(SalaryLedgerEntry).where(SalaryLedgerEntry.user_id == user_id))

    # Delete roots with direct user ownership.
    await db.execute(delete(SyncLog).where(SyncLog.user_id == user_id))
    await db.execute(delete(KiteSession).where(KiteSession.user_id == user_id))
    await db.execute(delete(ActiveSIP).where(ActiveSIP.user_id == user_id))
    await db.execute(delete(SalaryReceipt).where(SalaryReceipt.user_id == user_id))
    await db.execute(delete(SalaryPayslip).where(SalaryPayslip.user_id == user_id))
    await db.execute(delete(SalaryTaxSettings).where(SalaryTaxSettings.user_id == user_id))
    await db.execute(delete(SalaryAccount).where(SalaryAccount.user_id == user_id))
    await db.execute(delete(SalaryRecipient).where(SalaryRecipient.user_id == user_id))
    await db.execute(delete(InsurancePolicy).where(InsurancePolicy.user_id == user_id))
    await db.execute(delete(PPFBalance).where(PPFBalance.user_id == user_id))
    await db.execute(delete(BankTransfer).where(BankTransfer.user_id == user_id))
    await db.execute(delete(Portfolio).where(Portfolio.user_id == user_id))

    # Finally, delete the user row itself.
    await db.execute(delete(User).where(User.id == user_id))
    await db.commit()

    return RedirectResponse(url="/admin/users", status_code=303)
