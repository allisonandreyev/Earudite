import { useEffect, useState } from "react";
import firebase from "firebase";
import axios from "axios";
import "../styles/RecordingProgress.css";

function validProgress(data) {
    const fields = [
        "questionsPlayed",
        "recordedCount",
        "approvedCount",
        "pendingCount",
        "targetCount",
        "remainingCount"
    ];

    return data &&
        fields.every(key =>
            Number.isInteger(data[key]) && data[key] >= 0
        ) &&
        data.recordedCount ===
            data.approvedCount + data.pendingCount &&
        data.remainingCount === Math.max(
            0, data.targetCount - data.recordedCount
        ) &&
        Number.isFinite(data.ratio) &&
        data.ratio >= 0 &&
        data.ratio <= 1;
}

export default function RecordingProgress({ baseURL }) {
    const [result, setResult] = useState(null);
    const [error, setError] = useState(false);
    const [reload, setReload] = useState(0);

    useEffect(() => {
        let active = true;
        let generation = 0;

        const unsubscribe = firebase.auth().onAuthStateChanged(
            async user => {
                const current = ++generation;

                setResult(null);
                setError(false);

                if (!user || !baseURL) {
                    setError(true);
                    return;
                }

                try {
                    const token = await user.getIdToken();

                    const response = await axios.get(
                        baseURL + "/recording/progress",
                        {
                            headers: { Authorization: token },
                            timeout: 15000
                        }
                    );

                    if (!validProgress(response.data)) {
                        throw new Error("Invalid progress response");
                    }

                    if (
                        active &&
                        current === generation &&
                        firebase.auth().currentUser?.uid === user.uid
                    ) {
                        setResult({
                            uid: user.uid,
                            data: response.data
                        });
                    }
                } catch {
                    if (active && current === generation) {
                        setError(true);
                    }
                }
            }
        );

        return () => {
            active = false;
            generation++;
            unsubscribe();
        };
    }, [baseURL, reload]);

    const progress =
        result?.uid === firebase.auth().currentUser?.uid
            ? result?.data
            : null;

    return (
        <section
            className="recording-progress-panel"
            aria-label="Recording progress"
            aria-live="polite"
        >
            <h3>Your recording progress</h3>

            {error ? (
                <div className="recording-progress-status">
                    Recording progress is temporarily unavailable.
                    <button
                        type="button"
                        onClick={() => setReload(value => value + 1)}
                    >
                        Retry
                    </button>
                </div>
            ) : !progress ? (
                <p className="recording-progress-status">
                    Checking your recording progress...
                </p>
            ) : (
                <>
                    <div className={
                        "recording-progress-remaining" +
                        (progress.remainingCount === 0
                            ? " complete" : "")
                    }>
                        {progress.remainingCount} more {
                            progress.remainingCount === 1
                                ? "recording" : "recordings"
                        } needed
                    </div>

                    <div className="recording-progress-stats">
                        <div>
                            <strong>{progress.questionsPlayed}</strong>
                            <span>Questions played since tracking began</span>
                        </div>

                        <div>
                            <strong>{progress.recordedCount}</strong>
                            <span>Recordings credited</span>
                        </div>
                    </div>

                    <p className="recording-progress-note">
                        {progress.ratio === 0.04
                            ? "1 recording per 25 completed questions."
                            : "Recording target: " +
                              new Intl.NumberFormat("en-US", {
                                  style: "percent",
                                  maximumFractionDigits: 4
                              }).format(progress.ratio) +
                              " of completed questions."
                        }
                        {" "}Approved and pending recordings,
                        including previous submissions, count toward
                        your requirement.
                    </p>
                </>
            )}
        </section>
    );
}
