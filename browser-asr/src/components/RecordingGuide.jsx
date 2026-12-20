import { useState, useRef, useEffect } from "react";
import "../styles/Tutorial.css";
import { suspendMic, resumeMic } from "../voice/micOwner";

const MIC_OWNER = "recording-tutorial-media";

const chapters = [
    {
        "id": "01_welcome",
        "title": "Getting Started",
        "narration": "Welcome to Earudite. You can help other players by contributing human recordings of trivia questions. Open the Record page to get started. Your approved recordings may be used in future games.",
        "audio": "/assets/recording_tutorial/01_welcome.mp3",
        "duration": 11.468,
        "captions": "/assets/recording_tutorial/01_welcome.vtt",
        "video": "/assets/recording_tutorial/01_welcome.mp4"
    },
    {
        "id": "02_choose_question",
        "title": "Choose a Question",
        "narration": "Choose one of three question types to record. Audio Questions contain written narration and an original audio clue. Pyramidal Questions contain progressively easier clues. Short Questions contain a single clue. Choose your preferred category and difficulty when available. Select a question, or use Reroll to see more options.",
        "audio": "/assets/recording_tutorial/02_choose_question.mp3",
        "duration": 20.062041,
        "captions": "/assets/recording_tutorial/02_choose_question.vtt",
        "video": "/assets/recording_tutorial/02_choose_question.mp4"
    },
    {
        "id": "03_record_voice",
        "title": "Record Your Voice",
        "narration": "Read the displayed sentence before recording. Click Start and allow microphone access if requested. Speak clearly and at a natural pace. Use Pause and Resume if you need a break. Click Stop when you finish the sentence. Click Redo to discard an unfinished or completed recording. Do not read the answer aloud. For audio questions, record only the written text. You do not need to record the original audio clue. The original audio clip will be played separately during gameplay.",
        "audio": "/assets/recording_tutorial/03_record_voice.mp3",
        "duration": 28.630204,
        "captions": "/assets/recording_tutorial/03_record_voice.vtt",
        "video": "/assets/recording_tutorial/03_record_voice.mp4"
    },
    {
        "id": "04_review_recording",
        "title": "Review Your Recording",
        "narration": "Listen to your recording before submitting it. Check that every word is clear and complete. If you make a mistake, click Redo. This discards the existing recording for that sentence. Click Start to record the sentence again. Your other recorded sentences will be preserved. You can reopen How to Record from the recording page after stopping or discarding the current recording.",
        "audio": "/assets/recording_tutorial/04_review_recording.mp3",
        "duration": 20.871837,
        "captions": "/assets/recording_tutorial/04_review_recording.vtt",
        "video": "/assets/recording_tutorial/04_review_recording.mp4"
    },
    {
        "id": "05_submit_recording",
        "title": "Submit Your Recording",
        "narration": "Record every required sentence in the question. Review your recordings and make sure nothing is missing. When you are ready, click Submit. Allow the system to finish processing your submission. Do not submit the same recording repeatedly.",
        "audio": "/assets/recording_tutorial/05_submit_recording.mp3",
        "duration": 13.479,
        "captions": "/assets/recording_tutorial/05_submit_recording.vtt",
        "video": "/assets/recording_tutorial/05_submit_recording.mp4"
    },
    {
        "id": "06_verification_rewards",
        "title": "Verification and Rewards",
        "narration": "Your recordings undergo automatic verification and manual review. Approved recordings may be used in future Earudite games. Eligible approved contributions earn recording points. Thank you for helping improve Earudite.",
        "audio": "/assets/recording_tutorial/06_verification_rewards.mp3",
        "duration": 13.296,
        "captions": "/assets/recording_tutorial/06_verification_rewards.vtt",
        "video": "/assets/recording_tutorial/06_verification_rewards.mp4"
    }
];

function formatTime(seconds) {
    const total = Math.round(seconds);
    return Math.floor(total / 60) + ":" +
        String(total % 60).padStart(2, "0");
}

export default function RecordingGuide({ onClose }) {
    const [started, setStarted] = useState(false);
    const [index, setIndex] = useState(0);
    const [completed, setCompleted] = useState([]);
    const [finished, setFinished] = useState(false);
    const [autoNext, setAutoNext] = useState(true);
    const [showTranscript, setShowTranscript] = useState(false);

    const videoRef = useRef(null);
    const resumeTimerRef = useRef(null);
    const activeMediaRef = useRef(null);
    const [playing, setPlaying] = useState(false);

    function releaseMicrophone() {
        clearTimeout(resumeTimerRef.current);

        resumeTimerRef.current = setTimeout(() => {
            resumeMic(MIC_OWNER);
        }, 400);
    }

    function handleMediaPlay(event) {
        clearTimeout(resumeTimerRef.current);

        suspendMic(MIC_OWNER);

        activeMediaRef.current = event.currentTarget;
        setPlaying(true);
    }

    function handleMediaPause(event) {
        if (
            activeMediaRef.current &&
            activeMediaRef.current !== event.currentTarget
        ) return;

        activeMediaRef.current = null;
        setPlaying(false);
        releaseMicrophone();
    }

    useEffect(() => {
        return () => {
            clearTimeout(resumeTimerRef.current);

            if (activeMediaRef.current) {
                activeMediaRef.current.pause();
            }

            resumeMic(MIC_OWNER);
        };
    }, []);

    useEffect(() => {
        if (!started || finished) return;

        const video = videoRef.current;

        if (video) {
            clearTimeout(resumeTimerRef.current);
            suspendMic(MIC_OWNER);

            video.play().catch(() => {
                setPlaying(false);
                releaseMicrophone();
            });
        }

        return () => {
            if (video) video.pause();
        };
    }, [started, index, finished]);

    useEffect(() => {
        function handleKey(event) {
            if (event.key === "Escape") onClose();
        }

        document.addEventListener("keydown", handleKey);

        return () => {
            document.removeEventListener(
                "keydown", handleKey
            );
        };
    }, [onClose]);

    function replayChapter() {
        const video = videoRef.current;

        if (video) {
            video.currentTime = 0;

            clearTimeout(resumeTimerRef.current);
            suspendMic(MIC_OWNER);

            video.play().catch(() => {
                setPlaying(false);
                releaseMicrophone();
            });
        }
    }

    function handleChapterEnd(event) {
        handleMediaPause(event);
        setCompleted(previous =>
            previous.includes(index)
                ? previous
                : [...previous, index]
        );

        if (index === chapters.length - 1) {
            setFinished(true);
        } else if (autoNext) {
            go(index + 1);
        }
    }

    const chapter = chapters[index];

    function go(i) {
        if (i < 0 || i >= chapters.length) return;
        setStarted(true);
        setFinished(false);
        setIndex(i);
        setShowTranscript(false);
    }

    function next() {
        setCompleted(previous =>
            previous.includes(index)
                ? previous
                : [...previous, index]
        );

        if (index === chapters.length - 1) {
            setFinished(true);
        } else {
            go(index + 1);
        }
    }

    return (
        <div
            className="tutorial-v2-overlay"
            onClick={event => {
                if (event.target === event.currentTarget) onClose();
            }}
        >
            <div
                className="tutorial-v2-overlay-card"
                role="dialog"
                aria-modal="true"
                aria-label="How to Record"
            >
                <section className="tutorial-v2">
                    <header className="tutorial-v2-header">
                        <div>
                            <div className="tutorial-v2-eyebrow">
                                GETTING STARTED
                            </div>
                            <h1>How to Record on Earudite</h1>
                            <p>Record. Review. Contribute.</p>
                        </div>

                        <button
                            className="tutorial-v2-secondary"
                            onClick={onClose}
                        >
                            {finished ? "Done" : "Skip tutorial"}
                        </button>
                    </header>

                    <div className="tutorial-v2-progress-label">
                        <span>
                            Chapter {index + 1} of {chapters.length}
                        </span>
                        <span>{completed.length} completed</span>
                    </div>

                    <div className="tutorial-v2-progress">
                        {chapters.map((item, i) => (
                            <button
                                key={item.title}
                                aria-label={item.title}
                                title={item.title}
                                className={
                                    completed.includes(i)
                                        ? "is-complete"
                                        : i === index
                                            ? "is-current"
                                            : ""
                                }
                                onClick={() => go(i)}
                            />
                        ))}
                    </div>

                    <div className="tutorial-v2-layout">
                        <main className="tutorial-v2-main">
                            {!started ? (
                                <div className="tutorial-v2-cover">
                                    <div className="tutorial-v2-cover-brand">
                                        earudite.
                                    </div>

                                    <div
                                        className="tutorial-v2-wave"
                                        aria-hidden="true"
                                    >
                                        {Array.from(
                                            { length: 35 },
                                            (_, i) => (
                                                <span
                                                    key={i}
                                                    style={{
                                                        height: `${
                                                            12 + Math.abs(
                                                                Math.sin(i * 1.31) *
                                                                Math.cos(i * 0.23)
                                                            ) * 70
                                                        }px`
                                                    }}
                                                />
                                            )
                                        )}
                                    </div>

                                    <h2>Record. Review. Contribute.</h2>

                                    <p>
                                        Learn how to contribute
                                        human-recorded trivia questions.
                                    </p>

                                    <button
                                        className="tutorial-v2-primary"
                                        onClick={() => setStarted(true)}
                                    >
                                        Start tutorial
                                    </button>

                                    <small>
                                        {formatTime(
                                            chapters.reduce(
                                                (sum, item) =>
                                                    sum + item.duration,
                                                0
                                            )
                                        )} of video
                                        · {chapters.length} chapters
                                    </small>
                                </div>
                            ) : (
                                <video
                                    key={chapter.id}
                                    ref={videoRef}
                                    className="tutorial-v2-video"
                                    src={chapter.video}
                                    controls
                                    playsInline
                                    preload="metadata"
                                    onPlay={handleMediaPlay}
                                    onPause={handleMediaPause}
                                    onError={handleMediaPause}
                                    onEnded={handleChapterEnd}
                                >
                                    <track
                                        kind="captions"
                                        src={chapter.captions}
                                        srcLang="en"
                                        label="English"
                                        default
                                    />
                                    Your browser does not support video.
                                </video>
                            )}

                            <div className="tutorial-v2-chapter-heading">
                                <h2>{chapter.title}</h2>
                                <span>
                                    {formatTime(chapter.duration)}
                                </span>
                            </div>

                            <div className="tutorial-v2-navigation">
                                <button
                                    className="tutorial-v2-secondary"
                                    disabled={index === 0}
                                    onClick={() => go(index - 1)}
                                >
                                    ← Previous
                                </button>

                                <button
                                    className="tutorial-v2-secondary"
                                    disabled={!started}
                                    onClick={replayChapter}
                                >
                                    Replay
                                </button>

                                <button
                                    className="tutorial-v2-primary"
                                    disabled={!started || finished}
                                    onClick={next}
                                >
                                    {index === chapters.length - 1
                                        ? "Finish"
                                        : "Next"}
                                </button>
                            </div>

                            <label className="tutorial-v2-autoplay">
                                <input
                                    type="checkbox"
                                    checked={autoNext}
                                    onChange={event =>
                                        setAutoNext(event.target.checked)
                                    }
                                />
                                Automatically play next chapter
                            </label>

                            <div className="tutorial-v2-transcript">
                                <button
                                    className="tutorial-v2-text-button"
                                    aria-expanded={showTranscript}
                                    onClick={() =>
                                        setShowTranscript(value => !value)
                                    }
                                >
                                    {showTranscript
                                        ? "Hide transcript"
                                        : "Show transcript"}
                                </button>

                                {showTranscript && (
                                    <p>{chapter.narration}</p>
                                )}
                            </div>

                            {finished && (
                                <div className="tutorial-v2-finished">
                                    <h2>You're ready to record!</h2>
                                    <p>
                                        Choose a question and contribute
                                        your first recording.
                                    </p>
                                    <button
                                        className="tutorial-v2-primary"
                                        onClick={onClose}
                                    >
                                        Let's record
                                    </button>
                                </div>
                            )}
                        </main>

                        <aside className="tutorial-v2-chapters">
                            <h3>Chapters</h3>

                            {chapters.map((item, i) => (
                                <button
                                    key={item.title}
                                    aria-current={
                                        index === i ? "step" : undefined
                                    }
                                    className={
                                        "tutorial-v2-chapter " +
                                        (index === i ? "active" : "")
                                    }
                                    onClick={() => go(i)}
                                >
                                    <span className="tutorial-v2-chapter-number">
                                        {completed.includes(i)
                                            ? "✓"
                                            : String(i + 1).padStart(2, "0")}
                                    </span>

                                    <span className="tutorial-v2-chapter-title">
                                        {item.title}
                                    </span>

                                    <span className="tutorial-v2-duration">
                                        {formatTime(item.duration)}
                                    </span>
                                </button>
                            ))}
                        </aside>
                    </div>
                    <footer className="tutorial-v2-hint">
                        {playing
                            ? "Voice recognition paused during tutorial playback."
                            : "Use the chapter controls to navigate the tutorial."}
                    </footer>
                </section>
            </div>
        </div>
    );
}
