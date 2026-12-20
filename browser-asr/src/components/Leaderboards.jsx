import "../styles/Leaderboards.css";
import { Fragment, useEffect, useState } from "react";
import { useRecoilValue } from "recoil";
import { URLS, PROFILE } from "../store";
import axios from "axios";
import firebase from "firebase";
import { canSeeQuestionQuality } from "../featureFlags";
import ThumbUpIcon from '@material-ui/icons/ThumbUp';
import ThumbDownIcon from '@material-ui/icons/ThumbDown';
import StarIcon from '@material-ui/icons/Star';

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

// Question Quality board (unreleased: admins only, see featureFlags.js; the backend route is
// admin-only on its own). Questions ranked by quizzr-server/question_quality.py.
function QuestionQualityBoard({ dataflow }) {
    const [rows, setRows] = useState([]);
    const [loading, setLoading] = useState(true);
    const [error, setError] = useState("");
    const [refresh, setRefresh] = useState(0);
    const [open, setOpen] = useState(null);

    useEffect(() => {
        let active = true;
        setLoading(true);
        setError("");
        authenticatedGet(dataflow + "/leaderboard/questions", { size: 50, minPlays: 1 })
            .then(response => {
                if (active) setRows(response.data.results || []);
            })
            .catch(err => {
                if (!active) return;
                setRows([]);
                setError(err?.response?.status === 403
                    ? "The question leaderboard is admin-only for now."
                    : "Unable to load the question leaderboard.");
            })
            .finally(() => {
                if (active) setLoading(false);
            });
        return () => {
            active = false;
        };
    }, [dataflow, refresh]);

    const pct = x => (x === null || x === undefined ? "—" : Math.round(x * 100) + "%");

    return (
        <div className="unified-board">
            <h3>Question quality — All-Time</h3>
            <button
                type="button"
                className="unified-refresh"
                onClick={() => setRefresh(value => value + 1)}
                disabled={loading}
            >
                Refresh
            </button>

            {loading && <p className="unified-status">Loading question leaderboard...</p>}
            {!loading && error && <p className="unified-status" role="alert">{error}</p>}
            {!loading && !error && rows.length === 0 && (
                <p className="unified-status">
                    No question stats yet. They build up as games finish and players rate questions.
                </p>
            )}

            {!loading && !error && rows.length > 0 && (
                <table className="unified-table">
                    <thead>
                        <tr>
                            <th>Rank</th>
                            <th>Answer</th>
                            <th>Plays</th>
                            <th>Rating</th>
                            <th>Recorded by</th>
                            <th>Score</th>
                        </tr>
                    </thead>
                    <tbody>
                        {rows.map(q => (
                            <Fragment key={q.qb_id}>
                                <tr
                                    onClick={() => setOpen(open === q.qb_id ? null : q.qb_id)}
                                    style={{ cursor: "pointer" }}
                                    title={
                                        "Rating " + pct(q.components?.rating) +
                                        " · Balance " + pct(q.components?.balance) +
                                        " · Pyramidality " + pct(q.components?.pyramid) +
                                        " · Clarity " + pct(q.components?.clarity)
                                    }
                                >
                                    <td>#{q.rank}</td>
                                    <td>
                                        {q.answer || "(no answer)"}
                                        <div className="unified-note" style={{ margin: 0 }}>
                                            {[q.category, q.difficulty].filter(Boolean).join(" · ")}
                                        </div>
                                    </td>
                                    <td>{q.plays}</td>
                                    <td>
                                        {q.avgRating !== null && q.avgRating !== undefined
                                            ? <span className="unified-icon-text">
                                                <StarIcon fontSize="inherit" style={{ color: "#F5C451" }}/>
                                                {q.avgRating} ({q.ratingCount})
                                              </span>
                                            : "unrated"}
                                    </td>
                                    <td>{q.recordedBy ? (q.recordedBy.username || "unknown user") : "—"}</td>
                                    <td>{q.score}</td>
                                </tr>
                                {open === q.qb_id && (
                                    <tr>
                                        <td colSpan={6}>
                                            <div>{q.transcript}</div>
                                            <div className="unified-note">
                                                Rating {pct(q.components?.rating)}
                                                {" · "}Balance {pct(q.components?.balance)}
                                                {" · "}Pyramidality {pct(q.components?.pyramid)}
                                                {" · "}Clarity {pct(q.components?.clarity)}
                                                {" · "}Answered correctly in {pct(q.conversionRate)} of plays
                                                {q.avgCorrectBuzzPos !== null && q.avgCorrectBuzzPos !== undefined &&
                                                    <> · correct buzzes on average {pct(q.avgCorrectBuzzPos)} of the way through</>}
                                            </div>
                                        </td>
                                    </tr>
                                )}
                            </Fragment>
                        ))}
                    </tbody>
                </table>
            )}
        </div>
    );
}

function Leaderboards() {
    const urls = useRecoilValue(URLS);
    const profile = useRecoilValue(PROFILE);
    const showQuestions = canSeeQuestionQuality(profile);
    const categories = showQuestions
        ? [...CATEGORIES, ["questions", "Question Quality"]]
        : CATEGORIES;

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

        if (category === "questions") return;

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

    const title = categories.find(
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
                {categories.map(([value, label]) => (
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

            {category === "questions" && (
                <QuestionQualityBoard dataflow={dataflow}/>
            )}

            {category !== "questions" && <>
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
                                            <ThumbUpIcon fontSize="small"/>
                                        </th>
                                        <th aria-label="Poor narration ratings"
                                            title="Poor narration ratings">
                                            <ThumbDownIcon fontSize="small"/>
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
            </>}

        </div>
    );
}

export default Leaderboards;
