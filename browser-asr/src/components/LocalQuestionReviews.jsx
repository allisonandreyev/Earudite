import React, { useState, useEffect } from "react";

export default function LocalQuestionReviews({
    baseUrl, request, SentenceAudio
}) {
    const [status, setStatus] = useState("pending");
    const [rows, setRows] = useState([]);
    const [index, setIndex] = useState(0);
    const [busy, setBusy] = useState(false);
    const [error, setError] = useState("");

    const endpoint = `${baseUrl}/admin/local-recording-reviews`;

    useEffect(() => {
        setBusy(true);
        setError("");
        setRows([]);

        request({
            url: endpoint,
            method: "GET",
            params: { status }
        }).then(response => {
            setRows(response.data.results);
            setIndex(0);
        }).catch(() => {
            setError("Unable to load recordings.");
        }).finally(() => setBusy(false));
    }, [endpoint, status, request]);

    const item = rows[index];

    async function review(decision) {
        let reason = "";

        if (status !== "pending") {
            reason = window.prompt("Reason for changing the decision:");
            if (!reason?.trim()) return;
        }

        setBusy(true);
        setError("");

        try {
            await request({
                method: "POST",
                url: `${endpoint}/${item.batchId}`,
                data: { decision, previous: status, reason }
            });

            setRows(rows.filter(row => row.batchId !== item.batchId));
            setIndex(Math.max(0, index - 1));
        } catch {
            setError("Unable to save the review.");
        } finally {
            setBusy(false);
        }
    }

    return (
        <div>
            <div className="review-toolbar">
                <select value={status} disabled={busy}
                    onChange={e => setStatus(e.target.value)}>
                    <option value="pending">Pending</option>
                    <option value="approved">Approved</option>
                    <option value="rejected">Rejected</option>
                </select>
                <span>{rows.length} recordings</span>
            </div>

            {error && <p role="alert">{error}</p>}
            {busy && <p>Loading...</p>}

            {item && (
                <section key={item.batchId}>
                    <p>Question ID: {item.questionId}</p>
                    <p>Category: {item.category}</p>
                    {status === "pending" && (
                        <p>Listen to every clip and confirm it matches
                           the reference before approving for gameplay.</p>
                    )}
                    {status === "approved" && (
                        <p>ASR quality check: {
                            !item.verification
                                ? "Pending"
                                : item.verification.transcriptMatched
                                    ? "Passed"
                                    : "ASR mismatch — human approval retained"
                        }</p>
                    )}

                    {item.tokenizations.map(([start, end], i) => (
                        <SentenceAudio
                            key={`${item.batchId}-${i}`}
                            baseUrl={baseUrl}
                            sentence={{
                                audioSource: "local",
                                batchId: item.batchId,
                                index: i,
                                audioAvailable: true,
                                reference: item.transcript.slice(start, end)
                            }}
                        />
                    ))}

                    <div className="review-actions">
                        <button className="review-approve"
                            disabled={busy || status === "approved"}
                            onClick={() => review("approved")}>
                            Approve for gameplay
                        </button>
                        <button className="review-reject"
                            disabled={busy || status === "rejected"}
                            onClick={() => review("rejected")}>
                            Reject
                        </button>
                        <button disabled={busy || index === 0}
                            onClick={() => setIndex(index - 1)}>
                            Previous
                        </button>
                        <button disabled={busy || index >= rows.length - 1}
                            onClick={() => setIndex(index + 1)}>
                            Next
                        </button>
                    </div>
                </section>
            )}

            {!busy && !item && <p>No recordings to review.</p>}
        </div>
    );
}
