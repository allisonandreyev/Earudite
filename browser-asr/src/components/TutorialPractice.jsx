import { useEffect, useRef, useState } from "react";
import { useSpeechRecognition } from "react-speech-recognition";

import {
    claimMic,
    releaseMic,
    suspendMic,
    resumeMic,
    isMicSuspended
} from "../voice/micOwner";

const BASE = "/assets/tutorial";
const OWNER = "tutorial-practice";

function normalize(value) {
    return String(value || "")
        .toLowerCase()
        .replace(/[^a-z0-9\s]/g, "")
        .replace(/\s+/g, " ")
        .trim();
}

export default function TutorialPractice({ pauseTutorialMedia }) {

    const [config, setConfig] = useState(null);
    const [phase, setPhase] = useState("idle");
    const [answer, setAnswer] = useState("");
    const [submitted, setSubmitted] = useState("");
    const [remaining, setRemaining] = useState(15);
    const [result, setResult] = useState(null);
    const [error, setError] = useState("");

    const [voiceEnabled, setVoiceEnabled] = useState(() => {
        try {
            return localStorage.getItem(
                "earudite_voice_nav_enabled"
            ) === "1";
        } catch (e) {
            return false;
        }
    });

    const audioRef = useRef(null);
    const phaseRef = useRef("idle");
    const answerRef = useRef("");
    const generationRef = useRef(0);
    const deadlineRef = useRef(0);
    const resumeTimerRef = useRef(null);
    const mountedRef = useRef(true);
    const speechBaselineRef = useRef("");

    const {
        transcript,
        finalTranscript,
        resetTranscript,
        browserSupportsSpeechRecognition
    } = useSpeechRecognition();

    const transcriptRef = useRef("");
    transcriptRef.current = transcript;

    function changePhase(next) {
        phaseRef.current = next;
        setPhase(next);

        const audio = audioRef.current;

        if (audio) {
            audio.dataset.practiceActive =
                ["idle", "result"].includes(next)
                    ? "false"
                    : "true";
        }
    }

    function updateAnswer(value) {
        answerRef.current = value;
        setAnswer(value);
    }

    useEffect(() => {
        mountedRef.current = true;

        fetch(`${BASE}/practice.json`)
            .then(response => {
                if (!response.ok) throw new Error("Load failed");
                return response.json();
            })
            .then(data => {
                if (mountedRef.current) setConfig(data);
            })
            .catch(() => {
                if (mountedRef.current) {
                    setError("Could not load the practice question.");
                }
            });

        return () => {
            mountedRef.current = false;
            generationRef.current += 1;

            clearTimeout(resumeTimerRef.current);

            releaseMic(OWNER);
            resumeMic(OWNER);
        };
    }, []);

    function stopAudio() {
        generationRef.current += 1;
        clearTimeout(resumeTimerRef.current);

        const audio = audioRef.current;

        if (audio) {
            audio.onended = null;
            audio.pause();
        }

        resumeMic(OWNER);
    }

    function enableListening() {
        speechBaselineRef.current = transcriptRef.current;

        resetTranscript();

        if (
            voiceEnabled &&
            browserSupportsSpeechRecognition
        ) {
            claimMic(OWNER);
        }

        resumeMic(OWNER);
    }

    function playAudio(url, narration, onComplete) {
        stopAudio();

        const audio = audioRef.current;

        if (!audio) return;

        const generation = generationRef.current;

        if (narration) {
            suspendMic(OWNER);
        }

        audio.src = url;
        audio.currentTime = 0;

        audio.onended = () => {
            if (
                !mountedRef.current ||
                generation !== generationRef.current
            ) return;

            audio.onended = null;

            resumeTimerRef.current = setTimeout(() => {
                if (
                    !mountedRef.current ||
                    generation !== generationRef.current
                ) return;

                resumeMic(OWNER);

                if (onComplete) onComplete();

            }, narration ? 400 : 0);
        };

        audio.play().catch(() => {
            if (
                !mountedRef.current ||
                generation !== generationRef.current
            ) return;

            resumeMic(OWNER);

            setError(
                "Audio playback failed. Please try the practice again."
            );

            changePhase("idle");
            releaseMic(OWNER);
        });
    }

    function startPractice() {
        if (!config) return;

        pauseTutorialMedia();

        stopAudio();

        releaseMic(OWNER);

        setError("");
        setResult(null);
        setSubmitted("");
        updateAnswer("");

        setRemaining(config.answer_time || 15);

        changePhase("prompt");

        playAudio(config.spoken_question, true, () => {

            changePhase("listening");
            enableListening();

            playAudio(config.audio, false, () => {
                if (phaseRef.current === "listening") {
                    finish("", true);
                }
            });
        });
    }

    function buzz() {
        if (phaseRef.current !== "listening") return;

        changePhase("buzzed");

        stopAudio();
        releaseMic(OWNER);

        updateAnswer("");

        playAudio(config.feedback.buzzed, true, () => {

            const seconds = config.answer_time || 15;

            deadlineRef.current =
                Date.now() + seconds * 1000;

            setRemaining(seconds);

            changePhase("answering");

            enableListening();
        });
    }

    function finish(value, timedOut = false) {

        if (
            !["listening", "answering"].includes(
                phaseRef.current
            )
        ) return;

        const cleaned = String(value || "").trim();

        if (!timedOut && !cleaned) return;

        const correct = !timedOut &&
            config.accepted_answers.some(
                accepted =>
                    normalize(accepted) === normalize(cleaned)
            );

        const verdict = timedOut
            ? "timeout"
            : correct
                ? "correct"
                : "incorrect";

        changePhase("feedback");

        stopAudio();
        releaseMic(OWNER);

        setSubmitted(cleaned);
        setResult(verdict);

        playAudio(config.feedback[verdict], true, () => {

            changePhase("result");

            releaseMic(OWNER);
            resumeMic(OWNER);
        });
    }

    function resetPractice() {

        changePhase("idle");

        stopAudio();

        releaseMic(OWNER);

        resetTranscript();

        updateAnswer("");
        setResult(null);
        setSubmitted("");
        setError("");

        setRemaining(config?.answer_time || 15);
    }

    // Stop practice if the player starts another tutorial video.
    useEffect(() => {

        function interrupt() {
            if (
                !["idle", "result"].includes(phaseRef.current)
            ) {
                resetPractice();
            }
        }

        window.addEventListener(
            "earudite-tutorial-media-start",
            interrupt
        );

        return () => window.removeEventListener(
            "earudite-tutorial-media-start",
            interrupt
        );

        // eslint-disable-next-line react-hooks/exhaustive-deps
    }, [config]);

    // Answer countdown.
    useEffect(() => {

        if (phase !== "answering") return;

        const timer = setInterval(() => {

            const seconds = Math.max(
                0,
                Math.ceil(
                    (deadlineRef.current - Date.now()) / 1000
                )
            );

            setRemaining(seconds);

            if (seconds === 0) {
                clearInterval(timer);
                finish(answerRef.current, true);
            }

        }, 150);

        return () => clearInterval(timer);

        // eslint-disable-next-line react-hooks/exhaustive-deps
    }, [phase]);

    // Voice recognition. Reuse Earudite's singleton recognizer.
    useEffect(() => {

        if (
            !voiceEnabled ||
            !browserSupportsSpeechRecognition ||
            isMicSuspended()
        ) return;

        if (transcript === speechBaselineRef.current) return;

        const heard = normalize(transcript);

        if (
            phaseRef.current === "listening" &&
            /\bbuzz$/.test(heard)
        ) {
            buzz();
            return;
        }

        if (phaseRef.current !== "answering") return;

        if (!heard) return;

        const finalHeard = normalize(finalTranscript);

        if (/\bsubmit$/.test(finalHeard)) {

            const spokenAnswer = finalHeard
                .replace(/\bsubmit$/, "")
                .trim();

            finish(spokenAnswer || answerRef.current);

            return;
        }

        if (!/\bsubmit$/.test(heard)) {
            updateAnswer(transcript);
        }

        // eslint-disable-next-line react-hooks/exhaustive-deps
    }, [transcript, finalTranscript, voiceEnabled]);

    // Keyboard buzzing.
    useEffect(() => {

        function onKeyDown(event) {

            if (event.repeat) return;

            const tag = event.target?.tagName;

            if (
                ["INPUT", "TEXTAREA", "BUTTON", "VIDEO", "AUDIO"]
                    .includes(tag)
            ) return;

            if (
                event.code === "Space" &&
                phaseRef.current === "listening"
            ) {
                event.preventDefault();
                buzz();
            }
        }

        window.addEventListener("keydown", onKeyDown);

        return () =>
            window.removeEventListener("keydown", onKeyDown);

        // eslint-disable-next-line react-hooks/exhaustive-deps
    }, [config]);

    const active = !["idle", "result"].includes(phase);

    const status = {
        idle: "Ready to practice",
        prompt: "Listen to the question",
        listening: "Listen to the sound and buzz in",
        buzzed: "You buzzed in!",
        answering: "Speak or type your answer",
        feedback: "Listening to feedback",
        result: "Practice complete"
    }[phase];

    return (
        <div className="tutorial-practice-card">

            <audio
                ref={audioRef}
                preload="none"
                data-practice-active="false"
            />

            <div className="tutorial-practice-top">
                <span>ENVIRONMENTAL SOUNDS</span>
                <span>UNSCORED PRACTICE</span>
            </div>

            <h3>
                {config?.question || "Loading question..."}
            </h3>

            <div
                className="tutorial-practice-wave"
                aria-hidden="true"
            >
                {Array.from({ length: 35 }, (_, i) => (
                    <span
                        key={i}
                        className={
                            phase === "listening"
                                ? "wave-active"
                                : ""
                        }
                        style={{
                            height: `${
                                10 + Math.abs(
                                    Math.sin(i * 1.41)
                                ) * 48
                            }px`,
                            animationDelay: `${i * 0.04}s`
                        }}
                    />
                ))}
            </div>

            <div
                className="tutorial-practice-status"
                role="status"
                aria-live="polite"
            >
                {status}
            </div>

            {error && (
                <p role="alert" className="tutorial-v2-error">
                    {error}
                </p>
            )}

            {phase === "idle" && (
                <>
                    {browserSupportsSpeechRecognition && (
                        <label className="tutorial-practice-voice">
                            <input
                                type="checkbox"
                                checked={voiceEnabled}
                                onChange={event =>
                                    setVoiceEnabled(
                                        event.target.checked
                                    )
                                }
                            />
                            Enable microphone for practice
                        </label>
                    )}

                    <button
                        className="tutorial-v2-primary"
                        onClick={startPractice}
                        disabled={!config}
                    >
                        ▶ Start practice
                    </button>
                </>
            )}

            {phase === "listening" && (
                <button
                    className="tutorial-practice-buzz"
                    onClick={buzz}
                >
                    BUZZ
                </button>
            )}

            {phase === "answering" && (
                <>
                    <div className="tutorial-practice-timer">

                        <div>
                            Time remaining: {remaining}s
                        </div>

                        <div className="tutorial-practice-timer-track">
                            <div
                                style={{
                                    width: `${
                                        remaining /
                                        (config.answer_time || 15) *
                                        100
                                    }%`
                                }}
                            />
                        </div>
                    </div>

                    <form
                        className="tutorial-practice-answer"
                        onSubmit={event => {
                            event.preventDefault();
                            finish(answerRef.current);
                        }}
                    >
                        <input
                            type="text"
                            aria-label="Practice answer"
                            placeholder="Speak or type your answer"
                            value={answer}
                            onChange={event =>
                                updateAnswer(event.target.value)
                            }
                            autoComplete="off"
                        />

                        <button
                            type="submit"
                            className="tutorial-v2-primary"
                            disabled={!answer.trim()}
                        >
                            Submit
                        </button>
                    </form>
                </>
            )}

            {result && (
                <div
                    className={
                        "tutorial-practice-result " +
                        result
                    }
                    role="status"
                >
                    <h3>
                        {result === "correct"
                            ? "Correct! +10 points"
                            : result === "timeout"
                                ? "Time is up"
                                : "Incorrect — minus 5 points"}
                    </h3>

                    <p>
                        Your answer: {submitted || "No answer"}
                    </p>

                    <p>
                        Correct answer: {config.answer}
                    </p>

                    <small>
                        Practice only. No actual points were recorded.
                    </small>
                </div>
            )}

            {phase === "result" && (
                <button
                    className="tutorial-v2-primary"
                    onClick={startPractice}
                >
                    Practice again
                </button>
            )}

            {active && (
                <button
                    className="tutorial-v2-secondary"
                    onClick={resetPractice}
                >
                    Stop practice
                </button>
            )}

            <div className="tutorial-practice-help">
                Buzz: {voiceEnabled ? "say Buzz, " : ""}
                press Space, or click.

                Submit: {voiceEnabled ? "say Submit, " : ""}
                press Enter, or click.
            </div>

        </div>
    );
}
