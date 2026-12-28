import langchain_google_genai
import base64
import httpx
from typing import TypedDict
from langgraph.graph import StateGraph, END
from langchain_core.messages import SystemMessage, HumanMessage
from langchain_groq import ChatGroq
from app.config import settings
import asyncio
from qdrant_client import QdrantClient  # sync client for use in sync node functions
from app.qdrant_client import COLLECTION_NAME, embed_query
import mimetypes
from langchain_google_genai import ChatGoogleGenerativeAI
from app.minio_client import get_minio_client

qdrant_client = QdrantClient(url=settings.qdrant_url)

class AgentState(TypedDict):
    return_id: str
    reason: str
    photo_url: str | None
    product_name: str
    product_category: str
    amount: float
    days_since_order: int
    past_return_count: int
    total_orders_count: int
    recent_return_count: int
    return_rate: float
    data_quality_ok: bool
    image_analysis: str
    image_consistent: bool
    behavior_summary: str
    behavior_risk_boost: float
    fraud_score: float
    policy_ok: bool
    policy_error: bool
    final_decision: str | None
    found_policy: str
    critic_approved: bool
    explanation: str
    customer_email_draft: str | None


# 1. Initialize Groq (we use llama3-8b for speed and cost efficiency)
llm = ChatGroq(
    api_key=settings.groq_api_key,
    model_name="openai/gpt-oss-20b",
    temperature=0
)

vision_llm = ChatGoogleGenerativeAI(
    model="gemini-2.5-flash",
    google_api_key=settings.gemini_api_key,
    temperature=0,
) if settings.gemini_api_key else None

def data_quality_gate_node(state: AgentState):
    print("🧪 Running Data-Quality Gate...")
    reason = (state.get("reason") or "").strip()
    issues = []
    if len(reason) < 10:
        issues.append("return reason is too brief (< 10 chars)")
    if not (state.get("product_name") or "").strip():
        issues.append("missing product name")
    if (state.get("amount") or 0) <= 0:
        issues.append("invalid order amount")
    if (state.get("days_since_order") or 0) < 0:
        issues.append("negative days_since_order")

    if issues:
        msg = f"Data Quality Gate: {', '.join(issues)}. Escalated for manual review."
        print(f"⚠️ {msg}")
        return {
            "data_quality_ok": False,
            "final_decision": "escalated",
            "explanation": msg,
        }
    return {"data_quality_ok": True}

def route_after_data_quality(state: AgentState):
    if not state.get("data_quality_ok", True):
        return "explanation_agent"
    return "image_inspector"

def image_inspector_node(state: AgentState):
    photo_url = state.get("photo_url")
    if not photo_url:
        return {
            "image_analysis": "No photo provided.",
            "image_consistent": True,
        }

    if not vision_llm:
        return {
            "image_analysis": "Photo provided, but GEMINI_API_KEY is missing for visual check.",
            "image_consistent": True,
        }

    print("🖼️ Inspecting uploaded return photo via Gemini Vision...")
    marker = f"/{settings.minio_bucket}/"
    object_name = photo_url.split(marker, 1)[-1] if marker in photo_url else photo_url.rsplit("/", 1)[-1]

    resp = None
    try:
        minio_client = get_minio_client()
        resp = minio_client.get_object(settings.minio_bucket, object_name)
        image_bytes = resp.read()
        mime_type = resp.headers.get("Content-Type") or mimetypes.guess_type(object_name)[0] or "image/jpeg"
        b64 = base64.b64encode(image_bytes).decode("utf-8")

        prompt = (
            f"Product: {state['product_name']} ({state['product_category']}). "
            f"Customer return reason: {state['reason']}. "
            "Does this photo look like a real photo of the item matching the claim? "
            "Reply starting with 'CONSISTENT:' or 'SUSPICIOUS:' followed by one brief sentence."
        )
        msg = HumanMessage(
            content=[
                {"type": "text", "text": prompt},
                {"type": "image_url", "image_url": {"url": f"data:{mime_type};base64,{b64}"}},
            ]
        )
        ai_resp = vision_llm.invoke([msg])
        text = str(ai_resp.content).strip()
        is_consistent = not text.upper().startswith("SUSPICIOUS")
        return {"image_analysis": text, "image_consistent": is_consistent}
    except Exception as e:
        print(f"⚠️ Image inspection failed: {e}")
        return {
            "image_analysis": "Photo uploaded, but automated visual inspection failed.",
            "image_consistent": True,
        }
    finally:
        if resp is not None:
            resp.close()
            resp.release_conn()


def behavior_analyzer_node(state: AgentState):
    print("📊 Analyzing customer return behavior...")
    total_orders = max(state.get("total_orders_count", 1), 1)
    past_returns = state.get("past_return_count", 0)
    recent_returns = state.get("recent_return_count", 0)
    return_rate = state.get("return_rate", round(past_returns / total_orders, 2))

    flags = []
    boost = 0.0
    if past_returns >= 2 and return_rate >= 0.5:
        flags.append(f"high return rate ({return_rate:.0%})")
        boost += 20.0
    if recent_returns >= 3:
        flags.append(f"high 30-day velocity ({recent_returns} recent returns)")
        boost += 20.0

    summary = (
        f"Orders: {total_orders}, Past returns: {past_returns}, "
        f"30d returns: {recent_returns}, Return rate: {return_rate:.0%}"
        + (f" [FLAGS: {', '.join(flags)}]" if flags else " [Normal]")
    )
    return {"behavior_summary": summary, "behavior_risk_boost": boost}

# 2. Fraud Detector Node
def fraud_detector_node(state: AgentState):
    prompt = f"""
    You are a fraud detection AI for an e-commerce store.
    Analyze this return request and assign a risk score from 0 (completely safe) to 100 (highly suspicious).
    Return ONLY a number.

    Item: {state['product_name']} ({state['product_category']})
    Price: ${state['amount']}
    Days since order: {state['days_since_order']}
    Return reason given: {state['reason']}
    Behavior profile: {state.get('behavior_summary', 'N/A')}
    Image analysis: {state.get('image_analysis', 'No photo provided.')}
    """

    try:
        response = llm.invoke([SystemMessage(content=prompt)])
        score_text = response.content.strip().replace("%", "")
        score = float(''.join(filter(lambda x: x.isdigit() or x == '.', score_text)))
    except Exception as e:
        print(f"Error calling Groq: {e}")
        score = 50.0  # Safe default fallback

    score += state.get("behavior_risk_boost", 0.0)
    if not state.get("image_consistent", True):
        score = max(score, 80.0)
    score = min(max(score, 0.0), 100.0)

    return {"fraud_score": score}

# 3. Policy Engine Node (Deterministic)
def policy_engine_node(state: AgentState):
    print("📜 Searching Qdrant for policy...")
    search_query = f"Return policy for {state['product_name']} ({state['product_category']}): {state['reason']}"

    try:
        vector = embed_query(search_query)
        search_result = qdrant_client.search(
            collection_name=COLLECTION_NAME,
            query_vector=vector,
            limit=2,
        )
        policies = [hit.payload["text"] for hit in search_result]
        context = " ".join(policies) if policies else "Default: 30 day return window."


    except Exception as e:
        print(f"⚠️ Qdrant search failed: {e}")
        context = "Default: 30 day return window."

    prompt = f"""You are a strict policy adherence engine.
    Read the following company policy excerpts and determine if the customer's request is allowed.
    
    Policy Excerpts:
    {context}
    
    Customer Request:
    Item: {state['product_name']} ({state['product_category']})
    Days since order: {state['days_since_order']}
    Reason: {state['reason']}
    
    Return exactly one word: 'YES' if it complies with the policy, or 'NO' if it violates it."""

    policy_error = False
    try:    
        response = llm.invoke([SystemMessage(content=prompt)])
        result = response.content.strip().upper()

        if result == 'YES':
            is_ok = True
        elif result == "NO":
            is_ok = False
        else:
            # Unexpected LLM response
            policy_error = True
            is_ok = False

    except Exception as e:
        print(f"Error calling Groq in policy node: {e}")
        is_ok = False
        policy_error = True

    return {
        "policy_ok": is_ok,
        "policy_error": policy_error,
        "found_policy": context
    }
    
# 4. Decision Maker Node
def decision_maker_node(state: AgentState):
    if state.get("policy_error"):
        return {
            "final_decision": "escalated",
            "explanation": "Return escalated: Automated policy check failed and requires human review."
        }
    if not state['policy_ok']:
        return {
            "final_decision": "denied",
            "explanation": f"Return denied: Outside the 30-day return window (ordered {state['days_since_order']} days ago)."
        }
        
    if state['fraud_score'] >= 75:
        return {
            "final_decision": "escalated",
            "explanation": "Return escalated for human review due to suspicious patterns."
        }
        
    return {
        "final_decision": "approved",
        "explanation": "Return automatically approved. Your refund will be processed shortly."
    }

def critic_agent_node(state: AgentState):
    print("⚖️ Critic Agent reviewing decision...")
        
    prompt = f"""You are the Critic Agent. Your job is to double-check the Decision Maker's output for safety.
        
    Item: {state['product_name']} (${state['amount']})
    Fraud Score: {state['fraud_score']}/100
    Policy OK: {state['policy_ok']}
    Decision Maker proposed: {state['final_decision']}
    
    RULES:
    1. If the item is over $1000 and the decision is 'approved', you MUST override to 'escalated'.
    2. If the fraud score is > 85 and the decision is 'approved', you MUST override to 'escalated'.
    3. Otherwise, accept the decision.
    
    Return exactly one word: 'ACCEPT' or 'OVERRIDE'.
    """
    
    try:
        response = llm.invoke([SystemMessage(content=prompt)])
        result = response.content.strip().upper()
    except Exception as e:
        print(f"Error calling Groq in critic node: {e}")
        return {
            "critic_approved": False,
            "final_decision": "escalated",
            "explanation": "Critic Agent unavailable: Escalated for human review."
        }
        
    if "OVERRIDE" in result or result != "ACCEPT":
        print("🚨 Critic OVERRODE (or gave unexpected response) → escalated!")
        return {
            "critic_approved": False,
            "final_decision": "escalated",
            "explanation": "Critic Agent override: High value or high risk item requires human review."
        }
        
    return {"critic_approved": True, "final_decision": state["final_decision"]}

def opa_enforcement_node(state: AgentState):
    print("🛡️ Checking Open Policy Agent (OPA) for compliance...")
    
    # We only care if the AI is trying to approve it. Denials and escalations are already safe.
    if state['final_decision'] != 'approved':
        return {"final_decision": state["final_decision"]}

        payload = {
        "input": {
            "days_since_order": state['days_since_order'],
            "fraud_score": state['fraud_score'],
            "product_name": state['product_name'],
            "amount": state['amount'],
            "past_return_count": state['past_return_count'],
            "return_rate": state.get('return_rate', 0.0),
        }
    }
    
    try:
        # Use http://opa:8181 (the internal docker network hostname)
        response = httpx.post("http://opa:8181/v1/data/returnguard/policy", json=payload, timeout=2.0)
        if response.status_code != 200:
            print(f"🛑 OPA returned HTTP {response.status_code}; failing closed to escalated.")
            return {
                "final_decision": "escalated",
                "explanation": f"OPA Governance Fail-Closed: Policy server returned HTTP {response.status_code}. Escalated for human review."
            }

        result = response.json()
        allow = result.get("result", {}).get("allow", False)
        violations = result.get("result", {}).get("violations", [])
        
        if not allow:
            print(f"🛑 OPA OVERRIDE! AI tried to approve, but OPA denied. Violations: {violations}")
            return {
                "final_decision": "escalated",
                "explanation": f"OPA Governance Override: Hard policy violation ({', '.join(violations)}). Escalated for human review."
            }
    except Exception as e:
        print(f"⚠️ OPA check failed or OPA is unreachable: {e}")
        return {
            "final_decision": "escalated",
            "explanation": "OPA Governance Fail-Closed: Policy engine unreachable. Escalated for human review."
        }

    return {"final_decision": state["final_decision"]}

def explanation_agent_node(state: AgentState):
    print("✉️ Drafting customer email...")
    
    if state['final_decision'] == 'escalated':
        draft = f"Hi, your return for {state['product_name']} is currently under manual review. We will update you shortly."
    elif state['final_decision'] == 'approved':
        draft = f"Great news! Your return for {state['product_name']} has been approved. Please expect your refund within 3-5 business days."
    else:
        draft = f"We're sorry, but your return for {state['product_name']} cannot be accepted because it violates our return policy ({state['found_policy']})."
        
    return {"customer_email_draft": draft}

def governance_gate_node(state: AgentState):
    print("🔒 Human approved the denial! Governance Gate passed.")
    return {"final_decision": state["final_decision"]}

def route_after_explanation(state: AgentState):
    if state['final_decision'] == 'denied':
        return "governance_gate"

    return END


# 5. Build and compile the graph (without compiling checkpointer here, we do it at runtime)
builder = StateGraph(AgentState)

builder.add_node("data_quality_gate", data_quality_gate_node)
builder.add_node("image_inspector", image_inspector_node)
builder.add_node("behavior_analyzer", behavior_analyzer_node)
builder.add_node("fraud_detector", fraud_detector_node)
builder.add_node("policy_engine", policy_engine_node)
builder.add_node("decision_maker", decision_maker_node)
builder.add_node("critic_agent", critic_agent_node)
builder.add_node("opa_enforcement", opa_enforcement_node)
builder.add_node("explanation_agent", explanation_agent_node)
builder.add_node("governance_gate", governance_gate_node)

builder.set_entry_point("data_quality_gate")
builder.add_conditional_edges("data_quality_gate", route_after_data_quality)
builder.add_edge("image_inspector", "behavior_analyzer")
builder.add_edge("behavior_analyzer", "fraud_detector")
builder.add_edge("fraud_detector", "policy_engine")
builder.add_edge("policy_engine", "decision_maker")
builder.add_edge("decision_maker", "critic_agent")
builder.add_edge("critic_agent", "opa_enforcement")
builder.add_edge("opa_enforcement", "explanation_agent")
builder.add_conditional_edges("explanation_agent", route_after_explanation)
builder.add_edge("governance_gate", END)


# Note: We just export the builder now, the worker will compile it with the checkpointer!
return_graph_builder = builder
