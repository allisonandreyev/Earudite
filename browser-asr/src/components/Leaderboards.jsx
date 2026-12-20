import "../styles/Leaderboards.css";
import { useEffect, useState } from "react";
import { useRecoilValue } from "recoil";
import { URLS } from "../store";
import axios from "axios";
import firebase from "firebase";

const CATEGORIES = [
    ["recording", "Recording"],
    ["gameplay", "Gameplay"],
    ["overall", "Overall"]
];

const PERIODS = [
    ["monthly", "Monthly"],
    ["alltime", "All-Time"]
];

const MONTHS = {
    Jan: "January",
    Feb: "February",
    Mar: "March",
    Apr: "April",
    May: "May",
    Jun: "June",
    Jul: "July",
    Aug: "August",
    Sep: "September",
    Oct: "October",
    Nov: "November",
    Dec: "December"
};

const DESCRIPTIONS = {
    recording: "Points earned from approved question recordings.",
    gameplay: "Points earned from playing trivia games.",
    overall: "Recording points + Gameplay points."
};

async function authenticatedGet(url, params = {}) {
    const user = firebase.auth().currentUser;

    if (!user) {
        throw new Error("Please sign in.");
    }

    const token = await user.getIdToken();

    return axios.get(url, {
        params,
        headers: {
            Authorization: token
        },
        timeout: 15000
    });
}

function Leaderboards() {
    const urls = useRecoilValue(URLS);

    const [category, setCategory] = useState("recording");
    const [period, setPeriod] = useState("monthly");
    const [selectedMonth, setSelectedMonth] = useState("");
    const [archives, setArchives] = useState([]);
    const [archiveError, setArchiveError] = useState("");
    const [data, setData] = useState(null);
    const [loading, setLoading] = useState(true);
    const [error, setError] = useState("");
    const [refresh, setRefresh] = useState(0);

    const dataflow = urls["dataflow"];

    useEffect(() => {
        let active = true;

        authenticatedGet(
            dataflow + "/leaderboard/archive/summary"
        )
            .then(response => {
                if (active) {
                    setArchives(response.data.summary || []);
                    setArchiveError("");
                }
            })
            .catch(() => {
                if (active) {
                    setArchiveError(
                        "Unable to load older months."
                    );
                }
            });

        return () => {
            active = false;
        };
    }, [dataflow, refresh]);

    useEffect(() => {
        let active = true;

        setLoading(true);
        setError("");
        setData(null);

        const params = {
            category,
            period,
            size: 10
        };

        if (period === "monthly" && selectedMonth) {
            const [year, month] = selectedMonth.split("-");

            params.year = Number(year);
            params.month = month;
        }

        authenticatedGet(
            dataflow + "/leaderboard/unified",
            params
        )
            .then(response => {
                if (active) {
                    setData(response.data);
                }
            })
            .catch(() => {
                if (active) {
                    setError(
                        "Unable to load the leaderboard. Please try again."
                    );
                }
            })
            .finally(() => {
                if (active) {
                    setLoading(false);
                }
            });

        return () => {
            active = false;
        };
    }, [
        dataflow,
        category,
        period,
        selectedMonth,
        refresh
    ]);

    const own = data?.ownResult;
    const results = data?.results || [];

    const title = CATEGORIES.find(
        item => item[0] === category
    )[1];

    const periodTitle = period === "alltime"
        ? "All-Time"
        : data
            ? `${MONTHS[data.month] || data.month} ${data.year}`
            : "Monthly";

    function changePeriod(value) {
        setPeriod(value);
        setSelectedMonth("");
    }

    return (
        <div className="unified-leaderboard">

            <div
                className="unified-category-tabs"
                aria-label="Leaderboard category"
            >
                {CATEGORIES.map(([value, label]) => (
                    <button
                        key={value}
                        type="button"
                        aria-pressed={category === value}
                        className={
                            "unified-tab " +
                            (category === value ? "selected" : "")
                        }
                        onClick={() => setCategory(value)}
                    >
                        {label}
                    </button>
                ))}
            </div>

            <p className="unified-description">
                {DESCRIPTIONS[category]}
            </p>

            <div className="unified-toolbar">

                <div
                    className="unified-period-tabs"
                    aria-label="Leaderboard period"
                >
                    {PERIODS.map(([value, label]) => (
                        <button
                            key={value}
                            type="button"
                            aria-pressed={period === value}
                            className={
                                "unified-tab " +
                                (period === value ? "selected" : "")
                            }
                            onClick={() => changePeriod(value)}
                        >
                            {label}
                        </button>
                    ))}
                </div>

                {period === "monthly" && (
                    <select
                        aria-label="Select leaderboard month"
                        className="unified-month-select"
                        value={selectedMonth}
                        onChange={event =>
                            setSelectedMonth(event.target.value)
                        }
                    >
                        <option value="">Current month</option>

                        {archives.map(([year, months]) => (
                            <optgroup key={year} label={year}>
                                {months.map(month => (
                                    <option
                                        key={`${year}-${month}`}
                                        value={`${year}-${month}`}
                                    >
                                        {MONTHS[month] || month} {year}
                                    </option>
                                ))}
                            </optgroup>
                        ))}
                    </select>
                )}

                <button
                    type="button"
                    className="unified-refresh"
                    onClick={() => setRefresh(value => value + 1)}
                    disabled={loading}
                >
                    Refresh
                </button>
            </div>

            {archiveError && period === "monthly" && (
                <p className="unified-note">{archiveError}</p>
            )}

            <div className="unified-personal">

                <div className="unified-stat">
                    <span>Your points</span>
                    <strong>
                        {loading || !own ? "—" : own.score}
                    </strong>
                </div>

                <div className="unified-stat">
                    <span>Your rank</span>
                    <strong>
                        {loading || !own
                            ? "—"
                            : own.rank
                                ? `#${own.rank}`
                                : "Unranked"}
                    </strong>
                </div>

                <div className="unified-stat">
                    <span>Ranked participants</span>
                    <strong>
                        {data ? data.totalRanked : "—"}
                    </strong>
                </div>

            </div>

            {category === "recording" && own && !loading && (
                <div className="unified-breakdown">
                    Recorded: <b>{own.recordedCount ?? "—"}</b>
                    {" · "}
                    Approved: <b>{own.approvedRecordingCount ?? "—"}</b>
                    {" · "}
                    Pending: <b>{own.pendingRecordingCount ?? "—"}</b>
                    {" · "}
                    Rejected: <b>{own.rejectedRecordingCount ?? "—"}</b>
                </div>
            )}

            {category === "overall" && own && !loading && (
                <div className="unified-breakdown">
                    Recording: <b>{own.recordingScore}</b>
                    {" + "}
                    Gameplay: <b>{own.gameplayScore}</b>
                    {" = "}
                    Overall: <b>{own.overallScore}</b>
                </div>
            )}

            <div className="unified-board">

                <h3>{title} leaderboard — {periodTitle}</h3>

                {loading && (
                    <p className="unified-status">
                        Loading leaderboard...
                    </p>
                )}

                {!loading && error && (
                    <div className="unified-status" role="alert">
                        {error}
                        <button
                            type="button"
                            onClick={() =>
                                setRefresh(value => value + 1)
                            }
                        >
                            Try again
                        </button>
                    </div>
                )}

                {!loading && !error && results.length === 0 && (
                    <p className="unified-status">
                        No participants have positive points
                        in this category and period yet.
                    </p>
                )}

                {!loading && !error && results.length > 0 && (
                    <table className="unified-table">
                        <thead>
                            <tr>
                                <th>Rank</th>
                                <th>Participant</th>
                                {category === "recording" && (
                                    <>
                                        <th>Recorded</th>
                                        <th>Approved</th>
                                        <th aria-label="Good narration ratings"
                                            title="Good narration ratings">
                                            👍
                                        </th>
                                        <th aria-label="Poor narration ratings"
                                            title="Poor narration ratings">
                                            👎
                                        </th>
                                    </>
                                )}
                                <th>Points</th>
                            </tr>
                        </thead>

                        <tbody>
                            {results.map(row => (
                                <tr
                                    key={row.userId}
                                    className={
                                        row.userId === own?.userId
                                            ? "unified-own-row"
                                            : ""
                                    }
                                >
                                    <td>#{row.rank}</td>
                                    <td>
                                        {row.username}
                                        {row.userId === own?.userId
                                            ? " (You)"
                                            : ""}
                                    </td>
                                    {category === "recording" && (
                                        <>
                                            <td>{row.recordedCount ?? "—"}</td>
                                            <td>{row.approvedRecordingCount ?? "—"}</td>
                                            <td>{row.positiveRatingCount ?? "—"}</td>
                                            <td>{row.negativeRatingCount ?? "—"}</td>
                                        </>
                                    )}
                                    <td>{row.score}</td>
                                </tr>
                            ))}
                        </tbody>
                    </table>
                )}

            </div>

            {category === "recording" && (
                <p className="unified-note">
                    Recording counts reflect available submission history.
                    Monthly counts are based on the original submission date
                    and current review status. Only approved recordings earn
                    recording points. Thumbs-up and thumbs-down show
                    quality votes on approved narrations submitted in
                    the selected period. Votes do not affect points.
                </p>
            )}

            {period === "alltime" && (
                <p className="unified-note">
                    All-Time rankings reflect available historical
                    leaderboard records and current points.
                </p>
            )}

        </div>
    );
}

export default Leaderboards;
