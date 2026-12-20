// JEOPARDY_ADMIN_PRESENTATION_OVERRIDE_UI_V1
// JEOPARDY_ADMIN_WARNING_OVERRIDE_UI_V1
// JEOPARDY_ADMIN_REVIEW_UI_V1
import React, { useState, useEffect, useCallback } from "react";
import axios from "axios";
import firebase from "firebase";
import { useRecoilValue } from "recoil";
import { PROFILE, URLS } from "../store";
import "../styles/RecordingReviews.css";

async function authenticatedRequest(config) {
    const user = firebase.auth().currentUser;

    if (!user) {
        throw new Error("Please sign in again.");
    }

    const token = await user.getIdToken();

    return axios({
        ...config,
        headers: {
            ...(config.headers || {}),
            Authorization: token
        }
    });
}

function SentenceAudio({ sentence, baseUrl }) {
    const [audioUrl, setAudioUrl] = useState(null);
    const [loading, setLoading] = useState(false);
    const [error, setError] = useState("");

    useEffect(() => {
        return () => {
            if (audioUrl) {
                URL.revokeObjectURL(audioUrl);
            }
        };
    }, [audioUrl]);

    async function loadAudio() {
        setLoading(true);
        setError("");

        try {
            const response = await authenticatedRequest({
                method: "GET",
                url: sentence.audioSource === "local"
                    ? `${baseUrl}/admin/local-recording-reviews/${sentence.batchId}/audio/${sentence.index}`
                    : sentence.audioSource === "jeopardy"
                    ? `${baseUrl}/admin/jeopardy-recordings/${encodeURIComponent(sentence.audioId)}/audio`
                    : sentence.audioSource === "qbasr"
                        ? `${baseUrl}/admin/qbasr-recordings/${encodeURIComponent(sentence.audioId)}/audio`
                        : `${baseUrl}/audio/${encodeURIComponent(sentence.audioId)}`,
                responseType: "blob"
            });

            setAudioUrl(URL.createObjectURL(response.data));
        } catch {
            setError("Unable to load recording.");
        } finally {
            setLoading(false);
        }
    }

    return (
        <div className="review-sentence">
            <div className="review-sentence-heading">
                {["qbasr", "jeopardy"].includes(sentence.audioSource)
                    ? "Complete human recording"
                    : `Sentence ${sentence.index + 1}`}
            </div>

            <p className="review-reference">
                {sentence.reference || "Reference text unavailable"}
            </p>

            <div className="review-metadata">
                Duration: {typeof sentence.duration === "number"
                    ? `${sentence.duration.toFixed(2)} seconds`
                    : "Unknown"}

                {" | "}

                {sentence.audioSource === "jeopardy" ? (
                    <>Audio integrity checked; manual listening required for approval.</>
                ) : sentence.audioSource === "qbasr" ? (
                    <>
                        Full-question WER: {
                            typeof sentence.fullWER === "number"
                                ? `${(sentence.fullWER * 100).toFixed(2)}%`
                                : "Unavailable"
                        }
                        {" | "}
                        Maximum segment WER: {
                            typeof sentence.maxSegmentWER === "number"
                                ? `${(sentence.maxSegmentWER * 100).toFixed(2)}%`
                                : "Unavailable"
                        }
                    </>
                ) : (
                    <>
                        Alignment: {
                            typeof sentence.alignmentAccuracy === "number"
                                ? `${(sentence.alignmentAccuracy * 100).toFixed(1)}%`
                                : "Not evaluated"
                        }
                    </>
                )}
            </div>

            {!sentence.audioAvailable ? (
                <p className="review-error">Audio file unavailable.</p>
            ) : audioUrl ? (
                <audio controls preload="metadata" src={audioUrl}/>
            ) : (
                <button
                    onClick={loadAudio}
                    disabled={loading}
                >
                    {loading ? "Loading..." : "Load recording"}
                </button>
            )}

            {error && <p className="review-error">{error}</p>}
        </div>
    );
}

function ReviewBatch({
    batch,
    baseUrl,
    onDecision,
    onModeration,
    busy
}) {
    const [reason, setReason] = useState("");
    const [moderationReason, setModerationReason] = useState("");
    const [expanded, setExpanded] = useState(false);
    const [manualListeningConfirmed, setManualListeningConfirmed] = useState(false);

    // Distinguish imported recordings from participant contributions.
    const batchId = String(batch.batchId || "");
    const isLocal = batchId.startsWith("local:");

    const isQBASR = batch.dataset === "qbasr"
        && batchId.startsWith("qbasr:");
    const isJeopardy = batch.dataset === "jeopardy"
        && batchId.startsWith("jeopardy:");
    const isExternal = isQBASR || isJeopardy;

    const [questionSuitabilityConfirmed,
        setQuestionSuitabilityConfirmed] = useState(false);

    const [warningOverrideConfirmed,
        setWarningOverrideConfirmed] = useState(false);

    const [warningOverrideReason,
        setWarningOverrideReason] = useState("");

    const approvalBlocked =
        isJeopardy && batch.approvalAvailable !== true;

    const overrideRequired =
        isJeopardy &&
        batch.warningOverrideRequired === true;

    const mandatoryRestrictions =
        Array.isArray(batch.mandatoryRestrictions)
            ? batch.mandatoryRestrictions
            : [];

    const presentationRequired =
        isJeopardy &&
        batch.presentationOverrideRequired === true;

    const [
        presentationChoice,
        setPresentationChoice
    ] = useState("");

    const [
        presentationOverrideConfirmed,
        setPresentationOverrideConfirmed
    ] = useState(false);

    const [
        additionalNarration,
        setAdditionalNarration
    ] = useState(
        batch.suggestedAdditionalNarration || ""
    );

    const presentationComplete =
        !presentationRequired || (
            presentationOverrideConfirmed &&
            (
                presentationChoice === "original" ||
                (
                    presentationChoice === "supplemented" &&
                    additionalNarration.trim().length > 0
                )
            )
        );

    const overrideComplete =
        !overrideRequired || (
            warningOverrideConfirmed &&
            warningOverrideReason.trim().length > 0
        );

    const indices = new Set(batch.sentences.map(s => s.index));

    const complete =
        batch.sentenceCount === batch.expectedSentenceCount &&
        indices.size === batch.expectedSentenceCount &&
        Array.from(
            { length: batch.expectedSentenceCount },
            (_, i) => i
        ).every(i => indices.has(i)) &&
        batch.sentences.every(s => s.audioAvailable);

    return (
        <section className="review-batch">
            <div className="review-batch-header">
                <div>
                    <strong>
                        {String(batch.dataset || "Unknown").toUpperCase()}
                        {" — "}
                        {batch.category || "Uncategorized"}
                    </strong>

                    <p className="review-metadata">
                        Question {batch.questionId}
                        {" | "}
                        {isExternal
                            ? "Complete question recording"
                            : `${batch.sentenceCount}/${batch.expectedSentenceCount} sentences`}
                    </p>

                    {isJeopardy && (
                        <>
                            <p className="review-metadata">
                                Source: QBASR — Jeopardy
                                {" | "}
                                Recording: {batch.sourceAudioId}
                            </p>

                            <p className="review-metadata">
                                Broad category: {
                                    batch.broadCategory || "Random only"
                                }
                                {" | "}
                                Recording points: 0
                            </p>
                        </>
                    )}

                    {isQBASR && (
                        <>
                            <p className="review-metadata">
                                Source: QBASR research dataset
                                {" | "}
                                Speaker: {batch.speakerIndex}
                            </p>

                            <p className="review-metadata">
                                Recording points: 0
                            </p>
                        </>
                    )}

                    <p className="review-metadata">
                        {isExternal ? "Imported:" : "Submitted:"} {batch.submittedAt
                            ? new Date(batch.submittedAt + (
                                batch.submittedAt.endsWith("Z") ||
                                /[+-]\d{2}:\d{2}$/.test(batch.submittedAt)
                                    ? "" : "Z"
                            )).toLocaleString()
                            : "Unknown"}
                    </p>
                </div>

                <button onClick={() => setExpanded(v => !v)}>
                    {expanded ? "Collapse" : "Inspect recording"}
                </button>
            </div>

            <span className={`review-status ${batch.reviewStatus}`}>
                {batch.reviewStatus}
            </span>

            {batch.reviewStatus === "approved" && (
                <div style={{ margin: "12px 0" }}>
                    <strong>
                        Gameplay: {
                            batch.adminGameplayDisabled
                                ? "Disabled by administrator"
                                : batch.gameplayEligible
                                    ? "Eligible for gameplay"
                                    : "Not currently eligible"
                        }
                    </strong>

                    {batch.adminGameplayDisabled && (
                        <p className="review-error">
                            Removal reason: {
                                batch.adminGameplayDisabledReason
                                || "No reason recorded"
                            }
                        </p>
                    )}

                    {!isExternal && (
                        <div className="review-metadata">
                            <p>
                                ASR quality check: {
                                    isLocal
                                        ? ({
                                            pending: "Pending",
                                            passed: "Passed",
                                            mismatch: "Mismatch — human approval retained"
                                        }[batch.asrQualityStatus] || "Unknown")
                                        : batch.gameplayVerificationRegistered
                                        ? "Verified"
                                        : String(
                                            batch.gameplayVerificationStatus
                                            || "Not registered"
                                        ).replace(/_/g, " ")
                                }
                            </p>

                            {batch.gameplayVerification && (
                                <>
                                    <p>
                                        Full-question WER: {
                                            typeof batch.gameplayVerification.fullWER === "number"
                                                ? `${(batch.gameplayVerification.fullWER * 100).toFixed(2)}%`
                                                : "Unavailable"
                                        }
                                    </p>

                                    <p>
                                        Verification model: {
                                            batch.gameplayVerification.model
                                            || "Unknown"
                                        }
                                    </p>

                                    <p>
                                        Transcript matched: {
                                            batch.gameplayVerification.transcriptMatched === true
                                                ? "Yes"
                                                : batch.gameplayVerification.transcriptMatched === false
                                                    ? "No"
                                                    : "Unknown"
                                        }
                                        {" | "}
                                        Complete recording: {
                                            batch.gameplayVerification.completeRecording === true
                                                ? "Yes"
                                                : batch.gameplayVerification.completeRecording === false
                                                    ? "No"
                                                    : "Unknown"
                                        }
                                    </p>
                                </>
                            )}
                        </div>
                    )}
                </div>
            )}

            {isJeopardy &&
                Array.isArray(batch.reviewWarnings) &&
                batch.reviewWarnings.length > 0 && (
                    <div style={{
                        margin: "12px 0",
                        padding: "12px",
                        border: "1px solid #c58a30",
                        borderRadius: "6px"
                    }}>
                        <strong>Question review warnings</strong>

                        <ul>
                            {batch.reviewWarnings.map((warning, index) => (
                                <li key={index}>{warning}</li>
                            ))}
                        </ul>

                        {batch.reviewStatus === "pending" &&
                            overrideRequired &&
                            !approvalBlocked && (
                                <p className="review-metadata">
                                    Administrator approval is available.
                                    Review the warnings and provide an
                                    explanation if you determine that
                                    this question is suitable for gameplay.
                                </p>
                            )}

                        {approvalBlocked &&
                            batch.reviewStatus === "pending" && (
                                <div className="review-error">
                                    <strong>
                                        Approval currently unavailable
                                    </strong>

                                    {mandatoryRestrictions.length > 0 && (
                                        <ul>
                                            {mandatoryRestrictions.map(
                                                (restriction, index) => (
                                                    <li key={index}>
                                                        {restriction}
                                                    </li>
                                                )
                                            )}
                                        </ul>
                                    )}

                                    <p>
                                        You can still listen, reject,
                                        or leave this recording pending.
                                    </p>
                                </div>
                            )}
                    </div>
                )}

            {isJeopardy &&
                batch.presentationOverrideApplied === true && (
                    <div style={{
                        margin: "12px 0",
                        padding: "12px",
                        border: "1px solid #888",
                        borderRadius: "6px"
                    }}>
                        <strong>
                            Approved presentation
                        </strong>

                        <p>
                            {batch.supplementalSyntheticNarration
                                ? "Original human recording with supplemental synthesized narration."
                                : "Original human recording without additional narration."}
                        </p>

                        {batch.additionalNarration && (
                            <p>
                                Additional narration: {
                                    batch.additionalNarration
                                }
                            </p>
                        )}

                        <p className="review-metadata">
                            Authorized for human gameplay only.
                            Original canonical question and audio
                            preserved.
                        </p>
                    </div>
                )}

            {isJeopardy &&
                batch.warningOverrideConfirmed === true && (
                    <div style={{
                        margin: "12px 0",
                        padding: "12px",
                        border: "1px solid #c58a30",
                        borderRadius: "6px"
                    }}>
                        <strong>
                            Approved with administrator override
                        </strong>

                        <p className="review-metadata">
                            Override explanation: {
                                batch.warningOverrideReason
                                || "No explanation available"
                            }
                        </p>

                        {Array.isArray(batch.overriddenWarnings) &&
                            batch.overriddenWarnings.length > 0 && (
                                <ul>
                                    {batch.overriddenWarnings.map(
                                        (warning, index) => (
                                            <li key={index}>
                                                {warning}
                                            </li>
                                        )
                                    )}
                                </ul>
                            )}
                    </div>
                )}

            {isJeopardy && batch.reviewReason && (
                <p className="review-metadata">
                    Reviewer notes: {batch.reviewReason}
                </p>
            )}

            {!complete && (
                <p className="review-error">
                    Incomplete submission or missing audio.
                </p>
            )}

            {expanded && (
                <div className="review-sentences">

                    {isQBASR && (
                        <>
                            <p className="review-reference">
                                <strong>Correct answer:</strong> {batch.answer}
                            </p>

                            <p className="review-metadata">
                                Reference reconstructed from multiple speakers.
                                Compare the entire recording with the reference text.
                                WER scores measure agreement with that reference
                                and are not a substitute for manual listening.
                            </p>
                        </>
                    )}

                    {isJeopardy && (
                        <>
                            <p className="review-reference">
                                <strong>Original category:</strong>{" "}
                                {batch.category}
                            </p>

                            <p className="review-reference">
                                <strong>Canonical question:</strong>{" "}
                                {batch.canonicalQuestion}
                            </p>

                            <p className="review-reference">
                                <strong>Correct answer:</strong>{" "}
                                {batch.answer}
                            </p>

                            <p className="review-metadata">
                                Listen to the original human recording
                                and compare it with the spoken reference.
                                Confirm that the question can be answered
                                from its category and audio alone.
                            </p>
                        </>
                    )}

                    {batch.sentences.map(sentence => (
                        <SentenceAudio
                            key={sentence.audioId}
                            sentence={sentence}
                            baseUrl={baseUrl}
                        />
                    ))}

                    {batch.reviewStatus === "approved" &&
                        batch.gameplayModerationAvailable && (
                        <div className="review-actions">
                            <label>
                                {batch.adminGameplayDisabled
                                    ? "Restoration notes (optional)"
                                    : "Removal reason (required)"}

                                <textarea
                                    value={moderationReason}
                                    maxLength={2000}
                                    disabled={busy}
                                    onChange={e =>
                                        setModerationReason(e.target.value)
                                    }
                                    placeholder={
                                        batch.adminGameplayDisabled
                                            ? "Explain why this recording can be restored..."
                                            : "Explain why this recording should be removed..."
                                    }
                                />
                            </label>

                            <div className="review-action-buttons">

                                {batch.adminGameplayDisabled ? (
                                    <button
                                        className="review-approve"
                                        disabled={busy}
                                        onClick={() => {
                                            if (window.confirm(
                                                "Restore this recording to gameplay? Eligibility and audio integrity will be checked again."
                                            )) {
                                                onModeration(
                                                    batch.gameplaySourceType,
                                                    batch.gameplayReadingId,
                                                    "restore",
                                                    moderationReason
                                                );
                                            }
                                        }}
                                    >
                                        Restore to Gameplay
                                    </button>
                                ) : (
                                    <button
                                        className="review-reject"
                                        disabled={
                                            busy ||
                                            !moderationReason.trim()
                                        }
                                        onClick={() => {
                                            if (window.confirm(
                                                "Remove this recording from gameplay? The recording and previously earned points will be preserved."
                                            )) {
                                                onModeration(
                                                    batch.gameplaySourceType,
                                                    batch.gameplayReadingId,
                                                    "disable",
                                                    moderationReason
                                                );
                                            }
                                        }}
                                    >
                                        Remove from Gameplay
                                    </button>
                                )}

                            </div>

                            <p className="review-metadata">
                                Moderation does not delete the recording,
                                change its approval status, or deduct
                                previously earned recording points.
                            </p>
                        </div>
                    )}

                    {!isExternal &&
                        batch.reviewReversalAvailable === true &&
                        ["approved", "rejected"].includes(batch.reviewStatus) && (
                        <div className="review-actions">
                            <label>
                                Reason for reversing the review (required)
                                <textarea
                                    value={reason}
                                    maxLength={2000}
                                    disabled={busy}
                                    onChange={e => setReason(e.target.value)}
                                    placeholder="Explain why the previous decision is being reversed..."
                                />
                            </label>

                            <div className="review-action-buttons">
                                <button
                                    className={
                                        batch.reviewStatus === "approved"
                                            ? "review-reject"
                                            : "review-approve"
                                    }
                                    disabled={
                                        busy ||
                                        !reason.trim() ||
                                        (
                                            batch.reviewStatus === "rejected" &&
                                            !complete
                                        )
                                    }
                                    onClick={() => {
                                        const reversingApproval =
                                            batch.reviewStatus === "approved";

                                        const decision = reversingApproval
                                            ? "rejected"
                                            : "approved";

                                        const confirmation = reversingApproval
                                            ? "Reverse this approval? Recording points will be revoked and gameplay eligibility will be removed."
                                            : "Reapprove this recording? Recording points will be awarded and fresh ASR verification will be required.";

                                        if (window.confirm(confirmation)) {
                                            onDecision(
                                                batch.batchId,
                                                decision,
                                                reason.trim()
                                            );
                                        }
                                    }}
                                >
                                    {batch.reviewStatus === "approved"
                                        ? "Reverse Approval"
                                        : "Reapprove Recording"}
                                </button>
                            </div>

                            <p className="review-metadata">
                                This action preserves the original recording
                                and administrative review history.
                            </p>
                        </div>
                    )}

                    {batch.reviewStatus === "pending" && (
                        <div className="review-actions">
                            <label>
                                Reviewer notes (optional)
                                <textarea
                                    value={reason}
                                    maxLength={2000}
                                    onChange={e => setReason(e.target.value)}
                                    placeholder="Add a reason or quality notes..."
                                />
                            </label>

                            {isExternal && (
                                <div style={{ margin: "12px 0" }}>
                                    <label style={{
                                        display: "flex",
                                        alignItems: "flex-start",
                                        gap: "10px"
                                    }}>
                                        <input
                                            type="checkbox"
                                            checked={manualListeningConfirmed}
                                            disabled={busy}
                                            onChange={e =>
                                                setManualListeningConfirmed(
                                                    e.target.checked
                                                )
                                            }
                                        />
                                        <span>
                                            I listened to the complete recording
                                            and confirmed that it is audible,
                                            correctly ordered, complete,
                                            matches the reference text,
                                            and contains no unwanted extra speech.
                                        </span>
                                    </label>
                                </div>
                            )}

                            {isJeopardy && (
                                <div style={{ margin: "12px 0" }}>
                                    <label style={{
                                        display: "flex",
                                        alignItems: "flex-start",
                                        gap: "10px"
                                    }}>
                                        <input
                                            type="checkbox"
                                            checked={questionSuitabilityConfirmed}
                                            disabled={busy || approvalBlocked}
                                            onChange={e =>
                                                setQuestionSuitabilityConfirmed(
                                                    e.target.checked
                                                )
                                            }
                                        />
                                        <span>
                                            I confirmed that the clue and its
                                            answer are appropriate and that
                                            the question can be answered using
                                            the spoken category and clue alone,
                                            without visual information or
                                            written formatting.
                                        </span>
                                    </label>
                                </div>
                            )}

                            {presentationRequired &&
                                !approvalBlocked && (
                                    <div style={{
                                        margin: "16px 0",
                                        padding: "16px",
                                        border: "1px solid #c58a30",
                                        borderRadius: "6px"
                                    }}>
                                        <strong>
                                            Presentation review
                                        </strong>

                                        <p>
                                            Choose how this question
                                            should be presented during
                                            human-narrated gameplay.
                                        </p>

                                        <ul>
                                            {(batch.presentationWarnings || [])
                                                .map((warning, index) => (
                                                    <li key={index}>
                                                        {warning}
                                                    </li>
                                                ))}
                                        </ul>

                                        <label style={{
                                            display: "flex",
                                            gap: "10px",
                                            margin: "12px 0"
                                        }}>
                                            <input
                                                type="radio"
                                                checked={
                                                    presentationChoice ===
                                                    "original"
                                                }
                                                disabled={busy}
                                                onChange={() => {
                                                    setPresentationChoice(
                                                        "original"
                                                    );
                                                    setPresentationOverrideConfirmed(
                                                        false
                                                    );
                                                }}
                                            />

                                            <span>
                                                <strong>
                                                    Approve as recorded
                                                </strong>

                                                <p>
                                                    The existing human
                                                    recording is sufficient.
                                                    No additional instructions
                                                    are necessary.
                                                </p>
                                            </span>
                                        </label>

                                        <label style={{
                                            display: "flex",
                                            gap: "10px",
                                            margin: "12px 0"
                                        }}>
                                            <input
                                                type="radio"
                                                checked={
                                                    presentationChoice ===
                                                    "supplemented"
                                                }
                                                disabled={busy}
                                                onChange={() => {
                                                    setPresentationChoice(
                                                        "supplemented"
                                                    );
                                                    setPresentationOverrideConfirmed(
                                                        false
                                                    );
                                                }}
                                            />

                                            <span>
                                                <strong>
                                                    Approve with additional
                                                    narration
                                                </strong>

                                                <p>
                                                    Add synthesized
                                                    instructions before the
                                                    original human recording.
                                                </p>
                                            </span>
                                        </label>

                                        {presentationChoice ===
                                            "supplemented" && (
                                                <div style={{
                                                    margin: "12px 0"
                                                }}>
                                                    <label>
                                                        Additional narration

                                                        <textarea
                                                            value={
                                                                additionalNarration
                                                            }
                                                            maxLength={2000}
                                                            rows={4}
                                                            disabled={busy}
                                                            onChange={e => {
                                                                setAdditionalNarration(
                                                                    e.target.value
                                                                );
                                                                setPresentationOverrideConfirmed(
                                                                    false
                                                                );
                                                            }}
                                                            placeholder="Enter instructions or spelling assistance..."
                                                        />
                                                    </label>

                                                    <p className="review-metadata">
                                                        These instructions
                                                        will be read aloud
                                                        before the original
                                                        recording. Do not
                                                        reveal the answer.
                                                    </p>

                                                    <button
                                                        type="button"
                                                        disabled={busy}
                                                        onClick={() => {
                                                            setAdditionalNarration(
                                                                batch.suggestedAdditionalNarration
                                                                || ""
                                                            );
                                                            setPresentationOverrideConfirmed(
                                                                false
                                                            );
                                                        }}
                                                    >
                                                        Restore suggested
                                                        narration
                                                    </button>
                                                </div>
                                            )}

                                        {presentationChoice && (
                                            <div style={{
                                                margin: "12px 0",
                                                padding: "12px",
                                                border: "1px solid #aaa",
                                                borderRadius: "6px"
                                            }}>
                                                <strong>
                                                    Gameplay narration preview
                                                </strong>

                                                <p>
                                                    Category: {
                                                        batch.category
                                                    }.
                                                </p>

                                                {presentationChoice ===
                                                    "supplemented" && (
                                                        <p>
                                                            {
                                                                additionalNarration
                                                                || "(Additional instructions)"
                                                            }
                                                        </p>
                                                    )}

                                                <p>Question.</p>

                                                <p>
                                                    [Original human recording]
                                                </p>

                                                <p className="review-metadata">
                                                    Text preview only.
                                                    The original recording
                                                    remains unchanged.
                                                </p>
                                            </div>
                                        )}

                                        <label style={{
                                            display: "flex",
                                            alignItems: "flex-start",
                                            gap: "10px",
                                            margin: "12px 0"
                                        }}>
                                            <input
                                                type="checkbox"
                                                checked={
                                                    presentationOverrideConfirmed
                                                }
                                                disabled={
                                                    busy ||
                                                    !presentationChoice ||
                                                    (
                                                        presentationChoice ===
                                                        "supplemented" &&
                                                        !additionalNarration.trim()
                                                    )
                                                }
                                                onChange={e =>
                                                    setPresentationOverrideConfirmed(
                                                        e.target.checked
                                                    )
                                                }
                                            />

                                            <span>
                                                I confirm that the selected
                                                presentation is sufficient
                                                for audio-only gameplay and
                                                does not reveal the answer.
                                            </span>
                                        </label>
                                    </div>
                                )}

                            {overrideRequired &&
                                !approvalBlocked && (
                                    <div style={{
                                        margin: "16px 0",
                                        padding: "12px",
                                        border: "1px solid #c58a30",
                                        borderRadius: "6px"
                                    }}>
                                        <strong>
                                            Administrator override
                                        </strong>

                                        <label style={{
                                            display: "flex",
                                            alignItems: "flex-start",
                                            gap: "10px",
                                            margin: "12px 0"
                                        }}>
                                            <input
                                                type="checkbox"
                                                checked={
                                                    warningOverrideConfirmed
                                                }
                                                disabled={busy}
                                                onChange={e =>
                                                    setWarningOverrideConfirmed(
                                                        e.target.checked
                                                    )
                                                }
                                            />

                                            <span>
                                                I have reviewed the warnings
                                                and determined that they do
                                                not prevent this question
                                                from being suitable for
                                                gameplay.
                                            </span>
                                        </label>

                                        <label>
                                            Override explanation (required)

                                            <textarea
                                                value={warningOverrideReason}
                                                maxLength={2000}
                                                disabled={busy}
                                                onChange={e =>
                                                    setWarningOverrideReason(
                                                        e.target.value
                                                    )
                                                }
                                                placeholder="Explain why the question is suitable despite the warnings..."
                                            />
                                        </label>

                                        <p className="review-metadata">
                                            Your explanation will be saved
                                            with the review decision.
                                        </p>
                                    </div>
                                )}

                            <div className="review-action-buttons">
                                <button
                                    className="review-approve"
                                    disabled={
                                        busy ||
                                        !complete ||
                                        (isExternal && !manualListeningConfirmed) ||
                                        (isJeopardy && (
                                            approvalBlocked ||
                                            !questionSuitabilityConfirmed ||
                                            !overrideComplete ||
                                            !presentationComplete
                                        ))
                                    }
                                    onClick={() => {
                                        if (window.confirm(
                                            isJeopardy
                                                ? (
                                                    presentationRequired
                                                        ? (
                                                            presentationChoice ===
                                                            "supplemented"
                                                                ? "Approve this recording with additional synthesized narration? Your presentation decision will be saved."
                                                                : "Approve this recording as originally recorded? Your presentation override will be saved."
                                                        )
                                                        : (
                                                            overrideRequired
                                                                ? "Approve this Jeopardy recording with an administrator override? Your explanation will be recorded. No recording points will be awarded."
                                                                : "Approve this Jeopardy human recording for gameplay? No recording points will be awarded."
                                                        )
                                                )
                                                : isQBASR
                                                    ? "Approve this QBASR recording for gameplay? No recording points will be awarded."
                                                    : "Approve this entire recording batch?"
                                        )) {
                                            onDecision(
                                                batch.batchId,
                                                "approved",
                                                reason,
                                                isExternal
                                                    ? manualListeningConfirmed
                                                    : undefined,
                                                isJeopardy
                                                    ? questionSuitabilityConfirmed
                                                    : undefined,
                                                isJeopardy && overrideRequired
                                                    ? warningOverrideConfirmed
                                                    : undefined,
                                                isJeopardy && overrideRequired
                                                    ? warningOverrideReason.trim()
                                                    : undefined,
                                                presentationRequired
                                                    ? presentationOverrideConfirmed
                                                    : undefined,
                                                presentationRequired
                                                    ? (
                                                        presentationChoice ===
                                                        "supplemented"
                                                            ? additionalNarration.trim()
                                                            : ""
                                                    )
                                                    : undefined
                                            );
                                        }
                                    }}
                                >
                                    {presentationRequired
                                        ? (
                                            presentationChoice ===
                                            "supplemented"
                                                ? "Approve with additional narration"
                                                : (
                                                    presentationChoice ===
                                                    "original"
                                                        ? "Approve as recorded"
                                                        : "Approve presentation"
                                                )
                                        )
                                        : (
                                            overrideRequired
                                                ? "Approve with override"
                                                : "Approve recording"
                                        )}
                                </button>

                                <button
                                    className="review-reject"
                                    disabled={busy}
                                    onClick={() => {
                                        if (window.confirm(
                                            "Reject this entire recording batch?"
                                        )) {
                                            onDecision(
                                                batch.batchId,
                                                "rejected",
                                                reason
                                            );
                                        }
                                    }}
                                >
                                    Reject recording
                                </button>
                            </div>
                        </div>
                    )}
                </div>
            )}
        </section>
    );
}

function QuestionRecordingReviews() {
    const profile = useRecoilValue(PROFILE);
    const urls = useRecoilValue(URLS);
    const baseUrl = urls.dataflow;

    const isAdmin = profile?.permLevel === "admin";

    const [status, setStatus] = useState("pending");
    const reviewEndpoint = "/admin/unified-recording-reviews";
    const [page, setPage] = useState(1);
    const [batches, setBatches] = useState([]);
    const [total, setTotal] = useState(0);
    const [sourceCounts, setSourceCounts] = useState({});
    const [loading, setLoading] = useState(true);
    const [busy, setBusy] = useState(false);
    const [error, setError] = useState("");
    const [message, setMessage] = useState("");

    const limit = 10;

    const refresh = useCallback(async () => {
        if (!isAdmin) return;

        setLoading(true);
        setError("");
        setBatches([]);

        try {
            const response = await authenticatedRequest({
                method: "GET",
                url: `${baseUrl}${reviewEndpoint}`,
                params: { status, page, limit }
            });

            setBatches(response.data.results || []);
            setTotal(response.data.total || 0);
            setSourceCounts(response.data.sourceCounts || {});
        } catch (err) {
            setError(
                err.response?.status === 403
                    ? "Administrator access required."
                    : "Unable to retrieve recordings."
            );
        } finally {
            setLoading(false);
        }
    }, [baseUrl, reviewEndpoint, status, page, isAdmin]);

    useEffect(() => {
        refresh();
    }, [refresh]);

    async function submitDecision(
        batchId,
        decision,
        reason,
        manualListeningConfirmed,
        questionSuitabilityConfirmed,
        warningOverrideConfirmed,
        warningOverrideReason,
        presentationOverrideConfirmed,
        additionalNarration
    ) {
        if (busy) return;

        setBusy(true);
        setError("");
        setMessage("");

        try {
            await authenticatedRequest({
                method: "POST",
                url: batchId.startsWith("local:")
                    ? `${baseUrl}/admin/local-recording-reviews/${encodeURIComponent(batchId.slice(6))}`
                    : batchId.startsWith("jeopardy:")
                    ? `${baseUrl}/admin/jeopardy-recording-reviews/${encodeURIComponent(batchId.slice(9))}`
                    : batchId.startsWith("qbasr:")
                        ? `${baseUrl}/admin/qbasr-recording-reviews/${encodeURIComponent(batchId.slice(6))}`
                        : `${baseUrl}/admin/recording-reviews/${encodeURIComponent(batchId)}`,
                data: batchId.startsWith("local:")
                    ? {
                        decision,
                        reason,
                        previous: batches.find(
                            batch => batch.batchId === batchId
                        )?.reviewStatus
                    }
                    : batchId.startsWith("jeopardy:")
                    ? {
                        decision,
                        reason,
                        manualListeningConfirmed,
                        questionSuitabilityConfirmed,
                        warningOverrideConfirmed,
                        warningOverrideReason,
                        presentationOverrideConfirmed,
                        additionalNarration
                    }
                    : batchId.startsWith("qbasr:")
                        ? { decision, reason, manualListeningConfirmed }
                        : {
                            decision,
                            reason,
                            expectedReviewStatus: batches.find(
                                batch => batch.batchId === batchId
                            )?.reviewStatus,
                            expectedReviewRevision: batches.find(
                                batch => batch.batchId === batchId
                            )?.reviewRevision ?? null
                        }
            });

            setMessage(
                batchId.startsWith("jeopardy:") && decision === "approved"
                    ? (
                        warningOverrideConfirmed
                            ? "Jeopardy recording approved with administrator override. No recording points awarded."
                            : "Jeopardy recording approved and available for gameplay. No recording points awarded."
                    )
                    : batchId.startsWith("qbasr:") && decision === "approved"
                        ? "QBASR recording approved and available for gameplay. No recording points awarded."
                        : `Recording ${decision}.`
            );
            if (batches.length === 1 && page > 1) {
                setPage(p => p - 1);
            } else {
                await refresh();
            }
        } catch (err) {
            setError(
                err.response?.data?.error ||
                "Unable to save the review decision."
            );
        } finally {
            setBusy(false);
        }
    }

    async function submitModeration(
        sourceType,
        readingId,
        action,
        reason
    ) {
        if (busy || !readingId) return;

        setBusy(true);
        setError("");
        setMessage("");

        try {
            await authenticatedRequest({
                method: "POST",
                url: `${baseUrl}/admin/human-recordings/${encodeURIComponent(sourceType)}/${encodeURIComponent(readingId)}/gameplay`,
                data: {
                    action,
                    reason: reason.trim()
                }
            });

            setMessage(
                action === "disable"
                    ? "Recording removed from gameplay. Recording points are unchanged."
                    : sourceType === "participant_batch"
                        ? "Recording returned to automatic verification. It will become playable only after successful verification."
                        : "Recording restored to gameplay."
            );

            await refresh();

        } catch (err) {

            setError(
                err.response?.data?.error ||
                "Unable to update gameplay eligibility."
            );

        } finally {

            setBusy(false);
        }
    }

    if (!isAdmin) {
        return <p>Administrator access required.</p>;
    }

    return (
        <div className="recording-reviews">
            <p className="review-intro">
                Listen to the complete recording and compare it with
                the reference text before approving.
                Alignment and ASR verification scores are informational only.
                External QBASR and Jeopardy recordings do not
                award recording points.
            </p>

            <div className="review-toolbar">
                {["pending", "approved", "rejected"].map(tab => (
                    <button
                        key={tab}
                        disabled={loading || busy}
                        className={status === tab ? "active" : ""}
                        onClick={() => {
                            setStatus(tab);
                            setPage(1);
                            setMessage("");
                        }}
                    >
                        {tab.charAt(0).toUpperCase() + tab.slice(1)}
                    </button>
                ))}

                <button
                    disabled={loading || busy}
                    onClick={refresh}
                >
                    Refresh
                </button>
            </div>

            {error && <p className="review-error">{error}</p>}
            {message && <p className="review-success">{message}</p>}

            {loading ? (
                <p>Loading recordings...</p>
            ) : (
                <>
                    <p>{total} {status} submission(s)</p>

                    <p className="review-metadata">
                        Participant: {sourceCounts.participant ?? 0}
                        {" | "}
                        QBASR: {sourceCounts.qbasr ?? 0}
                        {" | "}
                        Jeopardy: {sourceCounts.jeopardy ?? 0}
                    </p>

                    {!error && batches.length === 0 && (
                        <p>No recordings on this page.</p>
                    )}

                    {batches.map(batch => (
                        <ReviewBatch
                            key={batch.batchId}
                            batch={batch}
                            baseUrl={baseUrl}
                            busy={busy}
                            onDecision={submitDecision}
                            onModeration={submitModeration}
                        />
                    ))}
                </>
            )}

            <div className="review-pagination">
                <button
                    disabled={loading || busy || page <= 1}
                    onClick={() => setPage(p => p - 1)}
                >
                    Previous
                </button>

                <span>
                    Page {page} of {Math.max(1, Math.ceil(total / limit))}
                </span>

                <button
                    disabled={loading || busy || page * limit >= total}
                    onClick={() => setPage(p => p + 1)}
                >
                    Next
                </button>
            </div>
        </div>
    );
}


function AnswerAnnotation({ baseUrl }) {
    const endpoint = `${baseUrl}/admin/answer-annotations`;
    const [item, setItem] = useState(null);
    const [transcript, setTranscript] = useState("");
    const [judgment, setJudgment] = useState("");
    const [audioUrl, setAudioUrl] = useState("");
    const [busy, setBusy] = useState(false);
    const [error, setError] = useState("");
    const [audioError, setAudioError] = useState("");

    const loadNext = useCallback(async () => {
        setBusy(true);
        setError("");
        setItem(null);
        setTranscript("");
        setJudgment("");

        try {
            const response = await authenticatedRequest({
                method: "GET",
                url: `${endpoint}/next`
            });
            setItem(response.data.item || null);
        } catch (err) {
            setError("Unable to load answer recordings.");
        } finally {
            setBusy(false);
        }
    }, [endpoint]);

    useEffect(() => {
        loadNext();
    }, [loadNext]);

    const recordingId = item?.id;

    useEffect(() => {
        let cancelled = false;
        let objectUrl = "";

        setAudioUrl("");
        setAudioError("");

        if (!recordingId) return;

        authenticatedRequest({
            method: "GET",
            url: `${endpoint}/${encodeURIComponent(recordingId)}/audio`,
            responseType: "blob"
        }).then(response => {
            if (cancelled) return;
            objectUrl = URL.createObjectURL(response.data);
            setAudioUrl(objectUrl);
        }).catch(() => {
            if (!cancelled)
                setAudioError("Unable to load audio.");
        });

        return () => {
            cancelled = true;
            if (objectUrl) URL.revokeObjectURL(objectUrl);
        };
    }, [endpoint, recordingId]);

    async function submitTranscript() {
        setBusy(true);
        setError("");

        try {
            const response = await authenticatedRequest({
                method: "POST",
                url: `${endpoint}/${encodeURIComponent(item.id)}/transcript`,
                data: { transcript: transcript.trim() }
            });
            setItem(response.data.item);
        } catch (err) {
            setError("Unable to save transcript.");
        } finally {
            setBusy(false);
        }
    }

    async function submitJudgment() {
        setBusy(true);
        setError("");

        try {
            await authenticatedRequest({
                method: "POST",
                url: `${endpoint}/${encodeURIComponent(item.id)}/judgment`,
                data: { judgment }
            });
            await loadNext();
        } catch (err) {
            setError("Unable to save judgment.");
        } finally {
            setBusy(false);
        }
    }

    return (
        <div className="recording-reviews">
            <h2>Answer Annotation</h2>

            {error && <p className="review-error">{error}</p>}
            {audioError && <p className="review-error">{audioError}</p>}

            {!item ? (
                <div>
                    <p>{busy ? "Loading..." :
                        error ? "Loading failed." :
                        "No answers awaiting annotation."}</p>
                    <button disabled={busy} onClick={loadNext}>
                        Refresh
                    </button>
                </div>
            ) : (
                <section>
                    <h3>
                        {item.stage === 1
                            ? "Step 1 of 2: Transcription"
                            : "Step 2 of 2: Correctness Judgment"}
                    </h3>

                    {audioUrl && (
                        <audio controls src={audioUrl} />
                    )}

                    {item.stage === 1 ? (
                        <div className="review-actions">
                            <p>Listen and type exactly what the
                               player said. Use [inaudible] when
                               speech cannot be understood.</p>

                            <textarea
                                rows={5}
                                value={transcript}
                                disabled={busy}
                                onChange={e =>
                                    setTranscript(e.target.value)
                                }
                                placeholder="Verbatim transcript..."
                            />

                            <button
                                className="review-approve"
                                disabled={busy || !audioUrl ||
                                    !transcript.trim()}
                                onClick={submitTranscript}
                            >
                                Submit Transcript & Continue
                            </button>
                        </div>
                    ) : (
                        <div className="review-actions">
                            <p><strong>Question:</strong>{" "}
                                {item.question}</p>

                            <p><strong>Expected answer:</strong>{" "}
                                {item.expectedAnswer}</p>

                            <p><strong>Your transcript:</strong>{" "}
                                {item.transcript}</p>

                            {[
                                ["correct", "Correct"],
                                ["incorrect", "Incorrect"],
                                ["uncertain", "Unable to determine"]
                            ].map(([value, label]) => (
                                <label key={value}>
                                    <input
                                        type="radio"
                                        name="answer-judgment"
                                        checked={judgment === value}
                                        disabled={busy}
                                        onChange={() =>
                                            setJudgment(value)
                                        }
                                    />
                                    {" "}{label}
                                </label>
                            ))}

                            <button
                                className="review-approve"
                                disabled={busy || !judgment}
                                onClick={submitJudgment}
                            >
                                Save & Next Recording
                            </button>
                        </div>
                    )}
                </section>
            )}
        </div>
    );
}

export default function RecordingReviews() {
    const profile = useRecoilValue(PROFILE);
    const urls = useRecoilValue(URLS);
    const [tab, setTab] = useState("questions");

    if (profile?.permLevel !== "admin") {
        return <p>Administrator access required.</p>;
    }

    return (
        <div>
            <div className="review-toolbar">
                <button
                    className={tab === "questions" ? "active" : ""}
                    onClick={() => setTab("questions")}
                >
                    Question Recording Reviews
                </button>

                <button
                    className={tab === "answers" ? "active" : ""}
                    onClick={() => setTab("answers")}
                >
                    Answer Annotation
                </button>
            </div>

            {tab === "questions"
                ? <QuestionRecordingReviews />
                : <AnswerAnnotation baseUrl={urls.dataflow} />}
        </div>
    );
}
