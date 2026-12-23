import { useState, useEffect, useCallback, useRef } from "react";
import type Keycloak from "keycloak-js";
import ReturnCard from "../components/ReturnCard";
import { listReturns } from "../lib/api";
import { subscribeWS } from "../lib/ws";
import type { ReturnRequest } from "../lib/api";

interface Props { kc: Keycloak; }

export default function ReviewerPage({ kc }: Props) {
    const [returns, setReturns] = useState<ReturnRequest[]>([]);
    const returnsRef = useRef<ReturnRequest[]>([]);
    returnsRef.current = returns;
    const [loading, setLoading] = useState(true);

    const isReviewer = kc.hasRealmRole("reviewer") || kc.hasRealmRole("admin");

    const loadReturns = useCallback(async () => {
        try {
            await kc.updateToken(30);
            if (!kc.token) return;
            const data = await listReturns(kc.token, isReviewer ? "all" : "own");
            setReturns(data);
        } catch (err) {
            console.error(err);
        } finally {
            setLoading(false);
        }
    }, [kc, isReviewer]);

    // Subscribe to live WebSocket status updates from Redis pub/sub
    useEffect(() => {
        const unsubscribe = subscribeWS((id, status, riskScore) => {
            const exists = returnsRef.current.some(r => r.id === id);
            if (!exists || status !== "processing") {
                loadReturns();
                return;
            }
            setReturns(prev =>
                prev.map(r =>
                    r.id === id
                        ? {
                            ...r,
                            status: status as ReturnRequest["status"],
                            risk_score: riskScore !== undefined ? riskScore : r.risk_score,
                        }
                        : r
                )
            );
        });
        return () => { unsubscribe(); };
    }, [loadReturns]);

    // Initial load + 15s fallback sync
    useEffect(() => {
        loadReturns();
        const interval = setInterval(loadReturns, 15000);
        return () => clearInterval(interval);
    }, [loadReturns]);

    const counts = {
        total: returns.length,
        escalated: returns.filter(r => r.status === "escalated").length,
        approved: returns.filter(r => r.status === "approved").length,
        denied: returns.filter(r => r.status === "denied").length,
    };

    return (
        <div>
            <h1 style={{ fontSize: "1.75rem", fontWeight: 700, marginBottom: "0.5rem" }}>Reviewer Dashboard</h1>
            <p style={{ color: "var(--text-muted)", marginBottom: "2rem" }}>All return requests — AI decisions shown when available.</p>

            <div style={{ display: "grid", gridTemplateColumns: "repeat(4, 1fr)", gap: "1rem", marginBottom: "2rem" }}>
                {[
                    { label: "Total", value: counts.total, color: "var(--accent)" },
                    { label: "Escalated", value: counts.escalated, color: "var(--warning)" },
                    { label: "Approved", value: counts.approved, color: "var(--success)" },
                    { label: "Denied", value: counts.denied, color: "var(--danger)" },
                ].map(stat => (
                    <div key={stat.label} className="card" style={{ textAlign: "center" }}>
                        <div style={{ fontSize: "2rem", fontWeight: 700, color: stat.color }}>{stat.value}</div>
                        <div style={{ fontSize: "0.85rem", color: "var(--text-muted)" }}>{stat.label}</div>
                    </div>
                ))}
            </div>

            {loading ? (
                <div className="card" style={{ textAlign: "center", color: "var(--text-muted)", padding: "3rem" }}>Loading...</div>
            ) : returns.length === 0 ? (
                <div className="card" style={{ textAlign: "center", color: "var(--text-muted)", padding: "3rem" }}>No returns yet. Submit one from the shop!</div>
            ) : (
                <div style={{ display: "flex", flexDirection: "column", gap: "1rem" }}>
                    {returns.map(ret => <ReturnCard key={ret.id} ret={ret} kc={kc} onUpdate={loadReturns} />)}
                </div>
            )}
        </div>
    );
}
