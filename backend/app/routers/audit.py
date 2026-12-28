from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession
from app.audit import verify_decision_chain
from app.auth import require_reviewer
from app.database import get_db

router = APIRouter(prefix="/audit", tags=["audit"])


@router.get("/verify")
async def verify_audit_chain(
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_reviewer),
):
    return await verify_decision_chain(db)