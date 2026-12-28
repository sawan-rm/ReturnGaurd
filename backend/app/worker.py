import asyncio
import uuid
from datetime import datetime, timezone, timedelta
from arq import Worker, cron
from arq.connections import RedisSettings
from sqlalchemy import select
from app.database import async_session
from app.models import ReturnRequest, ReturnStatus, Order, Decision, DecisionOutcome
from app.config import settings
from app.ws import broadcast_update
from app.graph import return_graph_builder
from app.email_service import send_decision_email
from app.audit import get_prev_hash
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg_pool import AsyncConnectionPool
from sqlalchemy import func
from app.tracing import create_langfuse_handler, finalize_langfuse

import time
from prometheus_client import Counter, Histogram, start_http_server

RETURNS_PROCESSED = Counter(
    "returnguard_returns_processed_total",
    "Total return requests processed by the AI worker",
    ["decision"],
)
PIPELINE_DURATION = Histogram(
    "returnguard_pipeline_duration_seconds",
    "End-to-end duration of the LangGraph review pipeline",
)

async def process_return(ctx, return_id: str):
    print(f"⚙️  Worker started processing return {return_id}...")

    # ── 1. Mark as "processing" immediately ──────────────────────────────────
    async with async_session() as session:
        # SELECT ... FOR UPDATE SKIP LOCKED
        # If another worker already locked this row, this returns None immediately.
        stmt = select(ReturnRequest).where(
            ReturnRequest.id == uuid.UUID(return_id),
            ReturnRequest.status == ReturnStatus.submitted  # Only pick up newly submitted jobs
        ).with_for_update(skip_locked=True)

        result = await session.execute(stmt)
        ret = result.scalar_one_or_none()

        # ret = await session.get(ReturnRequest, return_id)
        if not ret:
            print(f"⏭️ Return {return_id} is already processing or not found. Skipping safely.")
            return

        if ret.status != ReturnStatus.submitted:
            print("Return already claimed or processed")
            return

        # Claim the job and start the timer for the cron monitor
        ret.status = ReturnStatus.processing
        ret.started_processing_at = datetime.now(timezone.utc)
        
        # Pre-load the order for the graph
        order = await session.get(Order, ret.order_id)
        if order is None:
            raise ValueError(f"Order {ret.order_id} not found")

        order_user_id = order.user_id
        order_product_name = order.product_name
        order_product_category = order.product_category
        order_amount = order.amount
        order_ordered_at = order.ordered_at
        
        # Save return reason and photo_url before closing session
        ret_reason = ret.reason
        ret_photo_url = ret.photo_url
        
        await session.commit()

    await broadcast_update(return_id, "processing")

    # ── 2. Gather data for the AI agents ─────────────────────────────────────
    async with async_session() as session:
        thirty_days_ago = datetime.now(timezone.utc) - timedelta(days=30)

        total_orders_count = await session.scalar(
            select(func.count(Order.id)).where(Order.user_id == order_user_id)
        ) or 0

        past_return_count = await session.scalar(
            select(func.count(ReturnRequest.id))
            .join(Order, ReturnRequest.order_id == Order.id)
            .where(
                Order.user_id == order_user_id,
                ReturnRequest.id != uuid.UUID(return_id),
            )
        ) or 0

        recent_return_count = await session.scalar(
            select(func.count(ReturnRequest.id))
            .join(Order, ReturnRequest.order_id == Order.id)
            .where(
                Order.user_id == order_user_id,
                ReturnRequest.id != uuid.UUID(return_id),
                ReturnRequest.created_at >= thirty_days_ago,
            )
        ) or 0

    return_rate = round(past_return_count / max(total_orders_count, 1), 2)
    days_since_order = (datetime.now(timezone.utc) - order_ordered_at.replace(tzinfo=timezone.utc)).days

    initial_state = {
        "return_id": return_id,
        "reason": ret_reason,
        "photo_url": ret_photo_url,
        "product_name": order_product_name,
        "product_category": order_product_category,
        "amount": order_amount,
        "days_since_order": days_since_order,
        "past_return_count": past_return_count,
        "total_orders_count": total_orders_count,
        "recent_return_count": recent_return_count,
        "return_rate": return_rate,
        "data_quality_ok": True,
        "image_analysis": "",
        "image_consistent": True,
        "behavior_summary": "",
        "behavior_risk_boost": 0.0,
        "fraud_score": 0.0,
        "policy_ok": True,
        "policy_error": False,
        "final_decision": None,
        "found_policy": "",
        "critic_approved": True,
        "explanation": "",
        "customer_email_draft": None,
    }

    # ── 3. Run the LangGraph pipeline with Checkpointer ──────────────────────
    print(f"🤖 Running LangGraph for return {return_id}...")
    
    # The checkpointer needs a psycopg3 connection string (not asyncpg)
    psycopg_url = settings.database_url.replace("+asyncpg", "")
    
    agent_trace_id = None
    langfuse_handler = create_langfuse_handler(return_id, "return_review_pipeline")

    pipeline_start = time.perf_counter()
    try:
        # Create connection pool for checkpointer
        # autocommit=True is required so checkpointer.setup() can run
        # CREATE INDEX CONCURRENTLY, which cannot run inside a transaction
        async with AsyncConnectionPool(
            conninfo=psycopg_url,
            max_size=10,
            kwargs={"autocommit": True},
        ) as pool:
            # In langgraph-checkpoint-postgres v2+, AsyncPostgresSaver is NOT a context manager
            checkpointer = AsyncPostgresSaver(pool)
            # This creates the checkpoint tables if they don't exist
            await checkpointer.setup()
            
            # Compile graph with memory
            # 1. Add the interrupt_before argument!
            graph = return_graph_builder.compile(checkpointer=checkpointer, interrupt_before=["governance_gate"])
            
            # We use the return_id as the thread_id so memory is tied to this specific return
            config = {"configurable": {"thread_id": return_id}}
            if langfuse_handler is not None:
                config["callbacks"] = [langfuse_handler]
            
            # ainvoke runs async!
            result_state = await graph.ainvoke(initial_state, config)

            # 2. Check if the graph is currently paused
            snapshot = await graph.aget_state(config)

            if snapshot.next and "governance_gate" in snapshot.next:
                print(f"⏸️ Return {return_id} paused at Governance Gate for human review!")

                # Override the status to escalated so it appears on the human Reviewer Dashboard
                final_decision = "escalated"
                explanation = "AI proposed DENY. Waiting for human confirmation at the Governance Gate."
                email_body = explanation

                # We pull the actual fraud score from the paused state
                fraud_score = snapshot.values.get("fraud_score", 50.0)
            else:
                # The graph finished successfully (it was approved or naturally escalated)
                final_decision = result_state["final_decision"]
                explanation = result_state.get("explanation", "")
                fraud_score = result_state.get("fraud_score", 0.0)
                email_body = result_state.get("customer_email_draft") or explanation
                

    except Exception as e:
        print(f"❌ LangGraph error: {e}")
        result_state = {
            **initial_state,
            "final_decision": "escalated",
            "explanation": "An error occurred during automated review. This return has been escalated for manual inspection.",
            "fraud_score": 50.0,
        }
        final_decision = result_state["final_decision"]
        explanation = result_state["explanation"]
        fraud_score = result_state["fraud_score"]
        email_body = explanation

    finally:
        agent_trace_id = finalize_langfuse(langfuse_handler)
        PIPELINE_DURATION.observe(time.perf_counter() - pipeline_start)


    # ── 4. Map decision → ReturnStatus ────────────────────────────────────────
    status_map = {
        "approved": ReturnStatus.approved,
        "denied": ReturnStatus.denied,
        "escalated": ReturnStatus.escalated,
    }
    outcome_map = {
        "approved": DecisionOutcome.approve,
        "denied": DecisionOutcome.deny,
        "escalated": DecisionOutcome.escalate,
    }
    new_status = status_map.get(final_decision, ReturnStatus.escalated)
    outcome = outcome_map.get(final_decision, DecisionOutcome.escalate)

    # ── 5. Save decision to database ─────────────────────────────────────────
    async with async_session() as session:
        ret = await session.get(ReturnRequest, return_id)
        ret.status = new_status
        ret.risk_score = round(fraud_score / 100, 4)
        ret.started_processing_at = None # Clear the timer so cron ignores it!

        decision = Decision(
            id=uuid.uuid4(),
            return_id=uuid.UUID(return_id),
            outcome=outcome,
            explanation=explanation,
            agent_trace_id = agent_trace_id,
            prev_hash=await get_prev_hash(session),
        )
        session.add(decision)
        await session.commit()

        RETURNS_PROCESSED.labels(decision=new_status.value).inc()

    print(f"✅ LangGraph decided: {final_decision.upper()} for return {return_id}")
    print(f"   Fraud score: {fraud_score:.1f}/100")
    print(f"   Explanation: {explanation[:80]}...")

    # ── 6. Send automated email notification ──────────────────────────────────
    # Use a placeholder email since Keycloak user info isn't available in the worker.
    # In production you'd look up the user's email from the user_id.
    customer_email = f"customer-{str(order_user_id)[:8]}@returnguard.io"
    try:
        await asyncio.to_thread(
            send_decision_email,
            to_email=customer_email,
            decision=final_decision,
            product_name=order_product_name,
            amount=order_amount,
            explanation=email_body,
            return_id=return_id,
        )
    except Exception as e:
        print(f"⚠️  Email send failed: {e}")

    # ── 7. Broadcast live update to the frontend ──────────────────────────────
    await broadcast_update(return_id, new_status.value, round(fraud_score / 100, 4))
    
    # ── 8. The Cron Rescue Monitor ──────────────────────────────────────────────
async def check_stalled_jobs(ctx):
    """Scans for jobs stuck in 'processing' for > 5 minutes and rescues them."""
    print("🧹 Running cron rescue monitor...")
    redis = ctx['redis']

    async with async_session() as session:
        stale_threshold = datetime.now(timezone.utc) - timedelta(minutes=5)
        
        # Find rows stuck in processing where the timer expired
        stmt = select(ReturnRequest).where(
            ReturnRequest.status == ReturnStatus.processing,
            ReturnRequest.started_processing_at < stale_threshold
        )
        result = await session.execute(stmt)
        stalled_returns = result.scalars().all()
        
        for ret in stalled_returns:
            print(f"🚑 Rescuing crashed job: {ret.id}. Re-enqueueing to Redis.")
            # Reset state so a healthy worker can grab it
            ret.status = ReturnStatus.submitted
            ret.started_processing_at = None
            
            # Re-inject into the queue
            await redis.enqueue_job('process_return', str(ret.id))
            
        await session.commit()


async def startup(ctx):
    start_http_server(8001)
    print("📈 Worker Prometheus metrics listening on :8001")


class WorkerSettings:
    functions = [process_return]
    on_startup = startup
    # Run the rescue sweep every 60 seconds
    cron_jobs = [cron(check_stalled_jobs, second=0)]
    redis_settings = RedisSettings.from_dsn(settings.redis_url)

    # Stop Redis from unlocking the message for 5 minutes during heavy AI tasks
    job_timeout = 300