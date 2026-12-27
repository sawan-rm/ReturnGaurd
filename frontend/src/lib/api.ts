const BASE = "/api";  // Vite proxy handles this

export class ApiError extends Error {
    status: number;
    constructor(message: string, status: number) {
        super(message);
        this.name = "ApiError";
        this.status = status;
    }
}

async function readErrorDetail(res: Response): Promise<string | null> {
    const body = await res.json().catch(() => null);
    if (!body || body.detail == null) return null;
    if (typeof body.detail === "string" && body.detail.trim()) {
        return body.detail;
    }
    if (Array.isArray(body.detail)) {
        const msgs = body.detail
            .map((item: { msg?: unknown }) => (typeof item?.msg === "string" ? item.msg : null))
            .filter((msg: string | null): msg is string => Boolean(msg));
        if (msgs.length > 0) return msgs.join(", ");
    }
    return null;
}

export interface Decision {
    id: string;
    return_id: string;
    outcome: "approve" | "escalate" | "deny";
    explanation: string;
    human_override: boolean | null;
    decided_at: string;
}

export interface ReturnRequest {
    id: string; order_id: string; reason: string;
    photo_url: string | null;
    status: "submitted" | "processing" | "approved" | "escalated" | "denied" | "completed";
    risk_score: number | null;
    created_at: string; updated_at: string;
    decision?: Decision | null;
}

export interface Order {
    id: string; user_id: string; product_name: string;
    product_category: string; amount: number; ordered_at: string;
}

export async function listOrders(token: string, scope: "own" | "all" = "all"): Promise<Order[]> {
    const res = await fetch(`${BASE}/orders/?scope=${scope}`, {
        headers: { Authorization: `Bearer ${token}` },
    });
    if (!res.ok) throw new Error("Failed to fetch orders");
    return res.json();
}

export async function listReturns(token: string, scope: "own" | "all" = "own"): Promise<ReturnRequest[]> {
    const res = await fetch(`${BASE}/returns/?scope=${scope}`, {
        headers: { Authorization: `Bearer ${token}` },
    });
    if (!res.ok) throw new Error("Failed to fetch returns");
    return res.json();
}

export async function createReturn(order_id: string, reason: string, token: string, photo?: File): Promise<ReturnRequest> {
    const formData = new FormData();
    formData.append("order_id", order_id);
    formData.append("reason", reason);
    if (photo) {
        formData.append("photo", photo);
    }

    const res = await fetch(`${BASE}/returns/`, {
        method: "POST",
        headers: { Authorization: `Bearer ${token}` },
        body: formData,
    });
    if (!res.ok) {
        const detail = await readErrorDetail(res);
        throw new ApiError(
            detail ? `Failed to create return: ${detail}` : `Failed to create return (${res.status})`,
            res.status
        );
    }
    return res.json();
}

export async function resumeReturn(
    return_id: string,
    action: "confirm_deny" | "override_approve",
    token: string
): Promise<{ status: string; decision: string }> {
    const res = await fetch(`${BASE}/returns/${return_id}/resume`, {
        method: "POST",
        headers: {
            Authorization: `Bearer ${token}`,
            "Content-Type": "application/json",
        },
        body: JSON.stringify({ action }),
    });
    if (!res.ok) {
        const detail = await readErrorDetail(res);
        throw new ApiError(detail ?? `Failed to resume return (${res.status})`, res.status);
    }
    return res.json();
}
