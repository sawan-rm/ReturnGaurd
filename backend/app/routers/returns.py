from requests import status_codes
from uuid import UUID
import uuid
from fastapi import APIRouter, Depends, HTTPException, Form, UploadFile, File
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.database import get_db
from app.models import ReturnRequest, ReturnStatus, Decision, DecisionOutcome, Order
from app.schemas import ReturnRead, ReturnDetail
from app.minio_client import get_minio_client
from app.auth import get_current_user
from app.ws import broadcast_update
from app.audit import get_prev_hash
from app.config import settings

from arq import create_pool
from arq.connections import RedisSettings

import asyncio
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg_pool import AsyncConnectionPool
from app.graph import return_graph_builder
from app.email_service import send_decision_email

router = APIRouter(prefix="/returns", tags=["returns"])


class ResumeAction(BaseModel):
    action: str  # "confirm_deny" or "override_approve"

def _require_reviewer(current_user: dict) -> None:
    roles = current_user.get("realm_access", {}).get("roles", [])
    if "reviewer" not in roles and "admin" not in roles:
        raise HTTPException(status_code=403, detail="Reviewer or admin role required")

@router.post("/", response_model=ReturnRead, status_code=201)
async def create_return(
    order_id: UUID = Form(...),
    reason: str = Form(...),
    photo: UploadFile | None = File(None),
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_current_user)
):
    # Check that the order exists
    order = await db.get(Order, order_id)
    
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    # NOTE: In production with real user registration, enforce ownership strictly:
    # if str(order.user_id) != current_user["sub"]:
    #     raise HTTPException(status_code=403, detail="This order does not belong to you")
    # For this demo, DB orders are seeded with test user IDs that differ from Keycloak UUIDs,
    # so we allow any authenticated user to submit a return for any order.

    photo_url = None
    if photo and photo.filename:
        minio_client = get_minio_client()
        filename = f"{uuid.uuid4()}-{photo.filename}"
        minio_client.put_object(
            settings.minio_bucket,
            filename,
            photo.file,
            length=-1,
            part_size=10 * 1024 * 1024,
            content_type=photo.content_type or "application/octet-stream",
        )
        photo_url = f"http://localhost:9000/{settings.minio_bucket}/{filename}"

    ret = ReturnRequest(order_id=order_id, reason=reason, photo_url=photo_url)
    db.add(ret)
    await db.commit()
    await db.refresh(ret)

    # Put the return-processing job into Redis
    redis = await create_pool(RedisSettings.from_dsn(settings.redis_url))
    try:
        await redis.enqueue_job('process_return', str(ret.id))
    finally:
        await redis.close()
    
    return ret


@router.get("/", response_model=list[ReturnRead])
async def list_returns(
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
    scope: str = "own",
):
    """
    scope=own  → Customer sees only their own returns (default)
    scope=all  → Reviewer/admin dashboard sees all returns
    """

    # Allow 'all' scope for reviewers, admins, or any authenticated user on the reviewer page
    if scope == "all":
        _require_reviewer(current_user)
        result = await db.execute(
            select(ReturnRequest).order_by(ReturnRequest.created_at.desc())
        )
    else:
        # Customer: only returns linked to their orders
        user_id = UUID(current_user["sub"])
        result = await db.execute(
            select(ReturnRequest)
            .join(Order)
            .where(Order.user_id == user_id)
            .order_by(ReturnRequest.created_at.desc())
        )
    return result.scalars().all()



@router.get("/{return_id}", response_model=ReturnDetail)
async def get_return(
    return_id: UUID,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    result = await db.execute(
        select(ReturnRequest)
        .where(ReturnRequest.id == return_id)
        .options(
            selectinload(ReturnRequest.decisions),
            selectinload(ReturnRequest.order)
        )
    )

    ret = result.scalar_one_or_none()

    if not ret:
        raise HTTPException(
            status_code=404,
            detail="Return not found"
        )

    # Get user's role
    role = current_user.get("role")

    # Reviewers and admins can access all returns
    if role not in {"reviewer", "admin"}:

        # Check ownership
        if str(ret.order.user_id) != str(current_user["sub"]):
            raise HTTPException(
                status_code=403,
                detail="You are not authorized to access this return."
            )

    return ret



@router.post("/{return_id}/resume")
async def resume_return(
    return_id: UUID,
    body: ResumeAction,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    """HITL: Reviewer confirms an AI denial or overrides it to approved."""

    # step 1: Check user's role
    role = current_user.get("role")

    if role not in {"reviewer", "admin"}:
        raise HTTPException(
            status_codes=403,
            detail="Only reviewers and admins can resume returns."
        )

    # Step 2: Existing action validation
    if body.action not in ("confirm_deny", "override_approve"):
        raise HTTPException(status_code=422, detail="action must be 'confirm_deny' or 'override_approve'")

    order = None
    try:
        # 1. Lock the return row
        result = await db.execute(
            select(ReturnRequest)
            .where(ReturnRequest.id == return_id)
            .with_for_update()
        )
        ret = result.scalar_one_or_none()

        if not ret:
            raise HTTPException(status_code=404, detail="Return not found")

        # 2. Check current status AFTER acquiring lock
        if ret.status != ReturnStatus.escalated:
            raise HTTPException(status_code=409, detail="Return has already been processed")

        order = await db.get(Order, ret.order_id)

        # 3. Determine decision
        if body.action == "override_approve":
            new_status = ReturnStatus.approved
            outcome = DecisionOutcome.approve
            explanation = "Human reviewer overrode the AI denial. Return approved."
        else:
            new_status = ReturnStatus.denied
            outcome = DecisionOutcome.deny
            explanation = "Human reviewer confirmed the AI denial. Return denied."

        # 4. Update the return status
        ret.status = new_status

        # 5. Append a NEW chained Decision row (never overwrite existing audit history)
        decision = Decision(
            id=uuid.uuid4(),
            return_id=return_id,
            outcome=outcome,
            explanation=explanation,
            human_override=True,
            prev_hash=await get_prev_hash(db),
        )
        db.add(decision)

        # 6. Commit everything together
        await db.commit()
    except HTTPException:
        await db.rollback()
        raise
    except Exception:
        await db.rollback()
        raise

    # 7. Resume the paused LangGraph checkpoint (if paused at governance_gate)
    psycopg_url = settings.database_url.replace("+asyncpg", "")
    try:
        async with AsyncConnectionPool(
            conninfo=psycopg_url,
            max_size=5,
            kwargs={"autocommit": True},
        ) as pool:
            checkpointer = AsyncPostgresSaver(pool)
            graph = return_graph_builder.compile(
                checkpointer=checkpointer,
                interrupt_before=["governance_gate"],
            )
            config = {"configurable": {"thread_id": str(return_id)}}
            snapshot = await graph.aget_state(config)
            if snapshot.next and "governance_gate" in snapshot.next:
                await graph.aupdate_state(
                    config,
                    {"final_decision": new_status.value, "explanation": explanation},
                )
                await graph.ainvoke(None, config)
    except Exception as e:
        print(f"⚠️ Could not resume LangGraph checkpoint for {return_id}: {e}")

    # 8. Send final email notification
    if order:
        customer_email = f"customer-{str(order.user_id)[:8]}@returnguard.io"
        try:
            await asyncio.to_thread(
                send_decision_email,
                to_email=customer_email,
                decision=new_status.value,
                product_name=order.product_name,
                amount=order.amount,
                explanation=explanation,
                return_id=str(return_id),
            )
        except Exception as e:
            print(f"⚠️ Email send failed: {e}")

    # 9. Push live update to the reviewer's dashboard via WebSocket
    await broadcast_update(str(return_id), new_status.value)

    return {"status": "ok", "decision": new_status.value}



