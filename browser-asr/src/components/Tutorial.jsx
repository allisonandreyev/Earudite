import "../styles/Tutorial.css";
import TutorialPractice from "./TutorialPractice";
import TutorialClassic from "./TutorialClassic";

import { useEffect, useRef, useState } from "react";
import { SCREEN, PREVSCREEN, INTERFACE_NAME } from "../store";
import { useRecoilValue, useSetRecoilState } from "recoil";
import { useVoiceCommands } from "../voice/registry";
import { suspendMic, resumeMic } from "../voice/micOwner";

export const TUTORIAL_SEEN_KEY = "earudite_tutorial_seen";

const BASE = "/assets/tutorial";
const MIC_OWNER = "tutorial-media";

export function markTutorialSeen() {
    try {
        window.localStorage.setItem(TUTORIAL_SEEN_KEY, "1");
    } catch (e) {}
}

export function tutorialSeen() {
    try {
        return window.localStorage.getItem(TUTORIAL_SEEN_KEY) === "1";
    } catch (e) {
        return true;
    }
}

function formatTime(seconds) {
    const value = Math.floor(Number(seconds) || 0);
    return `${Math.floor(value / 60)}:${String(value % 60).padStart(2, "0")}`;
}

function Tutorial({ onClose }) {

    const [chapters, setChapters] = useState([]);
    const [index, setIndex] = useState(0);
    const [completed, setCompleted] = useState([]);
    const [autoNext, setAutoNext] = useState(true);
    const [started, setStarted] = useState(false);
    const [finished, setFinished] = useState(false);
    const [showTranscript, setShowTranscript] = useState(false);
    const [error, setError] = useState("");
    const [playing, setPlaying] = useState(false);

    const rootRef = useRef(null);
    const videoRef = useRef(null);
    const resumeTimerRef = useRef(null);
    const autoPlayRef = useRef(false);
    const activeMediaRef = useRef(null);

    const setScreen = useSetRecoilState(SCREEN);
    const prevScreen = useRecoilValue(PREVSCREEN);
    const interfaceName = useRecoilValue(INTERFACE_NAME);

    const chapter = chapters[index];

    useEffect(() => {
        let disposed = false;

        fetch(`${BASE}/chapters.json`)
            .then(response => {
                if (!response.ok) {
                    throw new Error("Could not load tutorial chapters.");
                }
                return response.json();
            })
            .then(data => {
                if (!disposed) setChapters(data);
            })
            .catch(() => {
                if (!disposed) {
                    setError("The tutorial could not be loaded. Please refresh.");
                }
            });

        return () => {
            disposed = true;
        };
    }, []);

    function releaseMicrophone(delay = 400) {
        clearTimeout(resumeTimerRef.current);

        resumeTimerRef.current = setTimeout(() => {
            resumeMic(MIC_OWNER);
        }, delay);
    }

    function pauseAllMedia() {
        const root = rootRef.current;

        if (root) {
            root.querySelectorAll("video, audio").forEach(media => {
                media.pause();
            });
        }

        activeMediaRef.current = null;
        setPlaying(false);
        releaseMicrophone();
    }

    function handleMediaPlay(event) {
        window.dispatchEvent(
            new Event("earudite-tutorial-media-start")
        );

        const media = event.currentTarget;
        const root = rootRef.current;

        clearTimeout(resumeTimerRef.current);
        suspendMic(MIC_OWNER);

        activeMediaRef.current = media;

        if (root) {
            root.querySelectorAll("video, audio").forEach(other => {
                if (other !== media) other.pause();
            });
        }

        setPlaying(true);
    }

    function handleMediaPause(event) {
        if (activeMediaRef.current !== event.currentTarget) return;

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

    function go(nextIndex, autoplay = false) {
        if (!chapters.length) return;

        pauseAllMedia();

        autoPlayRef.current = autoplay;

        setFinished(false);
        setStarted(true);

        setIndex(
            Math.max(0, Math.min(chapters.length - 1, nextIndex))
        );
    }

    useEffect(() => {
        if (!started || !autoPlayRef.current) return;

        autoPlayRef.current = false;

        const video = videoRef.current;

        if (video) {
            clearTimeout(resumeTimerRef.current);
            suspendMic(MIC_OWNER);

            video.play().catch(() => {
                setPlaying(false);
                releaseMicrophone();
            });
        }

        // eslint-disable-next-line react-hooks/exhaustive-deps
    }, [index, started]);

    function startTutorial() {
        setStarted(true);
        autoPlayRef.current = true;
    }

    function next() {
        if (index >= chapters.length - 1) {
            pauseAllMedia();
            setFinished(true);
        } else {
            go(index + 1);
        }
    }

    function handleChapterEnd(event) {
        handleMediaPause(event);

        setCompleted(previous => (
            previous.includes(index)
                ? previous
                : [...previous, index]
        ));

        if (index >= chapters.length - 1) {
            setFinished(true);
            return;
        }

        if (autoNext) {
            go(index + 1, true);
        }
    }

    function replayChapter() {
        const video = videoRef.current;

        if (!video) return;

        pauseAllMedia();

        video.currentTime = 0;

        clearTimeout(resumeTimerRef.current);
        suspendMic(MIC_OWNER);

        video.play().catch(() => releaseMicrophone());
    }

    function togglePlayback() {
        const video = videoRef.current;

        if (!started) {
            startTutorial();
            return;
        }

        if (!video) return;

        if (video.paused) {
            clearTimeout(resumeTimerRef.current);
            suspendMic(MIC_OWNER);

            video.play().catch(() => releaseMicrophone());
        } else {
            video.pause();
        }
    }

    function exit() {
        pauseAllMedia();

        clearTimeout(resumeTimerRef.current);
        resumeMic(MIC_OWNER);

        markTutorialSeen();

        if (onClose) onClose();
        else setScreen(prevScreen);
    }

    useVoiceCommands("tutorial", [
        {
            id: "tutorial.start",
            label: "Start tutorial",
            phrases: ["start tutorial", "play tutorial"],
            run: startTutorial
        },
        {
            id: "tutorial.next",
            label: "Next chapter",
            phrases: ["next chapter", "next step", "next"],
            run: next
        },
        {
            id: "tutorial.previous",
            label: "Previous chapter",
            phrases: ["previous chapter", "previous step", "go back"],
            run: () => go(index - 1)
        },
        {
            id: "tutorial.repeat",
            label: "Repeat chapter",
            phrases: ["repeat chapter", "replay chapter", "repeat"],
            run: replayChapter
        },
        {
            id: "tutorial.play",
            label: "Play chapter",
            phrases: ["play chapter", "resume tutorial"],
            run: togglePlayback
        },
        {
            id: "tutorial.exit",
            label: "Exit tutorial",
            phrases: ["skip tutorial", "close tutorial", "exit tutorial"],
            run: exit
        }
    ]);

    const totalDuration = chapters.reduce(
        (sum, item) => sum + item.duration,
        0
    );

    const body = (
        <section
            className="tutorial-v2"
            ref={rootRef}
            aria-label="How to play tutorial"
        >

            <header className="tutorial-v2-header">
                <div>
                    <div className="tutorial-v2-eyebrow">
                        GETTING STARTED
                    </div>

                    <h1>How to play {interfaceName}</h1>

                    <p>Listen. Buzz. Answer.</p>
                </div>

                <button
                    className="tutorial-v2-secondary"
                    onClick={exit}
                >
                    {finished ? "Done" : "Skip tutorial"}
                </button>
            </header>

            {error && (
                <div role="alert" className="tutorial-v2-error">
                    {error}
                </div>
            )}

            {!error && !chapter && (
                <p>Loading tutorial...</p>
            )}

            {chapter && (
                <>
                    <div className="tutorial-v2-progress-label">
                        <span>
                            Chapter {index + 1} of {chapters.length}
                        </span>

                        <span>
                            {completed.length} completed
                        </span>
                    </div>

                    <div className="tutorial-v2-progress">
                        {chapters.map((item, i) => (
                            <button
                                key={item.id}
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

                                    <h2>Listen. Buzz. Answer.</h2>

                                    <p>
                                        Learn to play with your voice,
                                        keyboard, or mouse.
                                    </p>

                                    <button
                                        className="tutorial-v2-primary"
                                        onClick={startTutorial}
                                    >
                                        ▶ Start tutorial
                                    </button>

                                    <small>
                                        {formatTime(totalDuration)} of video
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
                                    onEnded={handleChapterEnd}
                                    onError={handleMediaPause}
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
                                    onClick={next}
                                >
                                    {index === chapters.length - 1
                                        ? "Finish"
                                        : "Next →"}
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

                            {index === 1 && (
                                <div className="tutorial-v2-examples">
                                    <h3>Hear the difference</h3>

                                    <div className="tutorial-v2-example">
                                        <strong>Audio Trivia</strong>

                                        <p>
                                            What object is making this sound?
                                            Hear the question followed by
                                            the original audio clip.
                                        </p>

                                        <audio
                                            controls
                                            preload="none"
                                            src={`${BASE}/practice_computer_question.mp3`}
                                            onPlay={handleMediaPlay}
                                            onPause={handleMediaPause}
                                            onEnded={handleMediaPause}
                                            onError={handleMediaPause}
                                        />
                                    </div>

                                    <div className="tutorial-v2-example">
                                        <strong>Text Trivia</strong>

                                        <p>
                                            Which planet is known as
                                            the Red Planet?
                                            Hear the question without
                                            an additional audio clip.
                                        </p>

                                        <audio
                                            controls
                                            preload="none"
                                            src={`${BASE}/practice_text_question.mp3`}
                                            onPlay={handleMediaPlay}
                                            onPause={handleMediaPause}
                                            onEnded={handleMediaPause}
                                            onError={handleMediaPause}
                                        />
                                    </div>

                                    <div className="tutorial-v2-example">
                                        <strong>Mixed Trivia</strong>

                                        <p>
                                            Play both types of questions
                                            in the same game. Choose
                                            separate audio and text categories.
                                        </p>
                                    </div>
                                </div>
                            )}

                            {index === 7 && (
                                <div className="tutorial-v2-practice">
                                    <h3>Practice question</h3>

                                    <p>
                                        Learn the controls in a separate,
                                        unscored exercise.
                                    </p>

                                    <TutorialPractice
                                        pauseTutorialMedia={pauseAllMedia}
                                    />
                                </div>
                            )}

                            {finished && (
                                <div className="tutorial-v2-finished">
                                    <h2>You're ready to play!</h2>

                                    <p>
                                        Put on your headphones and try
                                        your first game.
                                    </p>

                                    <button
                                        className="tutorial-v2-primary"
                                        onClick={exit}
                                    >
                                        Let's play →
                                    </button>
                                </div>
                            )}

                        </main>

                        <aside className="tutorial-v2-chapters">
                            <h3>Chapters</h3>

                            {chapters.map((item, i) => (
                                <button
                                    key={item.id}
                                    aria-current={index === i ? "step" : undefined}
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
                            ? "Microphone paused during media playback."
                            : "With voice navigation enabled, say “Next chapter”, “Repeat chapter”, or “Skip tutorial”."}
                    </footer>
                </>
            )}
        </section>
    );

    if (!onClose) return body;

    return (
        <div
            className="tutorial-v2-overlay"
            onClick={event => {
                if (event.target === event.currentTarget) exit();
            }}
        >
            <div className="tutorial-v2-overlay-card">
                {body}
            </div>
        </div>
    );
}

// The chapter tutorial needs public/assets/tutorial/ (chapters.json, practice.json, media), which isn't
// in the repo yet. Until it is, show the original animated tutorial instead of an error. Checked once
// per page load; the dev server and the Node host both answer a missing file with index.html, so the
// check is "does it parse as a chapter list", not the status code.
let chapterCheck = null;
function chaptersAvailable() {
    if (!chapterCheck) {
        chapterCheck = fetch(`${BASE}/chapters.json`)
            .then(response => (response.ok ? response.json() : null))
            .then(data => Array.isArray(data) && data.length > 0)
            .catch(() => false);
    }
    return chapterCheck;
}

function TutorialWithFallback(props) {
    const [available, setAvailable] = useState(null);

    useEffect(() => {
        let active = true;
        chaptersAvailable().then(ok => { if (active) setAvailable(ok); });
        return () => { active = false; };
    }, []);

    if (available === null) return null;
    return available ? <Tutorial {...props}/> : <TutorialClassic {...props}/>;
}

export default TutorialWithFallback;
