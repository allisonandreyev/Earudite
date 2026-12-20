import FiberManualRecordIcon from "@material-ui/icons/FiberManualRecord";
import {
    useState,
    useRef,
    useEffect
} from "react";

import StopIcon from "@material-ui/icons/Stop";
import ReplayIcon from "@material-ui/icons/Replay";

import "../styles/AudioRecorder.css";

function encodeWav(buffer) {
    const channels = buffer.numberOfChannels;
    const rate = buffer.sampleRate;
    const frames = buffer.length;

    const bytes = new ArrayBuffer(
        44 + frames * channels * 2
    );

    const view = new DataView(bytes);

    function text(offset, value) {
        for (let i = 0; i < value.length; i++) {
            view.setUint8(
                offset + i,
                value.charCodeAt(i)
            );
        }
    }

    text(0, "RIFF");
    view.setUint32(4, bytes.byteLength - 8, true);
    text(8, "WAVE");
    text(12, "fmt ");
    view.setUint32(16, 16, true);
    view.setUint16(20, 1, true);
    view.setUint16(22, channels, true);
    view.setUint32(24, rate, true);
    view.setUint32(28, rate * channels * 2, true);
    view.setUint16(32, channels * 2, true);
    view.setUint16(34, 16, true);
    text(36, "data");
    view.setUint32(40, frames * channels * 2, true);

    const data = Array.from(
        { length: channels },
        (_, i) => buffer.getChannelData(i)
    );

    let offset = 44;

    for (let i = 0; i < frames; i++) {
        for (let c = 0; c < channels; c++) {
            const sample = Math.max(
                -1,
                Math.min(1, data[c][i])
            );

            view.setInt16(
                offset,
                sample < 0
                    ? sample * 32768
                    : sample * 32767,
                true
            );

            offset += 2;
        }
    }

    return new Blob([bytes], {
        type: "audio/wav"
    });
}

const Recorder = ({
    setAudio,
    index,
    onStatusChange,
    disabled = false
}) => {
    const [status, setStatus] = useState("idle");
    const [duration, setDuration] = useState(0);
    const [audioSrc, setAudioSrc] = useState(null);
    const [error, setError] = useState("");

    const statusRef = useRef("idle");
    const generationRef = useRef(0);
    const recorderRef = useRef(null);
    const streamRef = useRef(null);
    const contextRef = useRef(null);
    const timerRef = useRef(null);
    const animationRef = useRef(null);
    const urlRef = useRef(null);
    const canvasRef = useRef(null);
    const audioRef = useRef(null);
    const elapsedRef = useRef(0);
    const startedAtRef = useRef(0);

    function updateStatus(value) {
        statusRef.current = value;
        setStatus(value);

        if (onStatusChange) {
            onStatusChange(index, value);
        }
    }

    function clearPendingAudio() {
        if (setAudio) {
            setAudio(index, undefined);
        }
    }

    function drawIdle() {
        const canvas = canvasRef.current;
        if (!canvas) return;

        const ctx = canvas.getContext("2d");

        ctx.fillStyle = "#6287F7";
        ctx.fillRect(0, 0, 100, 100);

        ctx.strokeStyle = "#EFF2FC";
        ctx.lineWidth = 2;
        ctx.beginPath();
        ctx.moveTo(0, 50);
        ctx.lineTo(100, 50);
        ctx.stroke();
    }

    function stopTimer() {
        clearInterval(timerRef.current);
        timerRef.current = null;
    }

    function stopCapture() {
        stopTimer();

        cancelAnimationFrame(animationRef.current);
        animationRef.current = null;

        if (streamRef.current) {
            streamRef.current.getTracks().forEach(
                track => track.stop()
            );

            streamRef.current = null;
        }
    }

    function closeContext() {
        const context = contextRef.current;
        contextRef.current = null;

        if (context && context.state !== "closed") {
            context.close().catch(() => {});
        }
    }

    function clearPlayback() {
        if (audioRef.current) {
            audioRef.current.pause();
        }

        if (urlRef.current) {
            URL.revokeObjectURL(urlRef.current);
            urlRef.current = null;
        }

        setAudioSrc(null);
    }

    function discardRecorder() {
        const recorder = recorderRef.current;
        recorderRef.current = null;

        if (recorder) {
            recorder.ondataavailable = null;
            recorder.onstop = null;
            recorder.onerror = null;

            if (recorder.state !== "inactive") {
                try {
                    recorder.stop();
                } catch (error) {}
            }
        }

        stopCapture();
        closeContext();
    }

    function redo() {
        // Invalidate all pending microphone and decoding callbacks.
        generationRef.current += 1;

        discardRecorder();
        clearPlayback();
        clearPendingAudio();

        elapsedRef.current = 0;
        startedAtRef.current = 0;

        setDuration(0);
        setError("");
        updateStatus("idle");
        drawIdle();
    }

    function stop() {
        const recorder = recorderRef.current;

        if (!recorder || ![
            "recording",
            "paused"
        ].includes(statusRef.current)) {
            return;
        }

        updateStatus("processing");
        stopTimer();

        try {
            recorder.stop();
        } catch (err) {
            redo();
            setError("Could not finish recording. Please try again.");
        }
    }

    function startTimer() {
        stopTimer();
        startedAtRef.current = performance.now();

        timerRef.current = setInterval(() => {
            const seconds = Math.floor(
                (
                    elapsedRef.current +
                    performance.now() -
                    startedAtRef.current
                ) / 1000
            );

            setDuration(seconds);

            if (seconds >= 180) {
                stop();
            }
        }, 100);
    }


    async function start() {
        if (disabled) return;

        if (!["idle", "completed"].includes(
            statusRef.current
        )) {
            return;
        }

        redo();

        const generation = generationRef.current;

        updateStatus("requesting");

        try {
            const stream = await navigator.mediaDevices
                .getUserMedia({ audio: true });

            if (generation !== generationRef.current) {
                stream.getTracks().forEach(
                    track => track.stop()
                );

                return;
            }

            streamRef.current = stream;

            const AudioContextClass =
                window.AudioContext ||
                window.webkitAudioContext;

            const context = new AudioContextClass();
            contextRef.current = context;

            const analyser = context.createAnalyser();

            context.createMediaStreamSource(stream)
                .connect(analyser);

            const recorder = new MediaRecorder(stream);
            recorderRef.current = recorder;

            const chunks = [];

            recorder.ondataavailable = event => {
                if (
                    generation === generationRef.current &&
                    event.data.size > 0
                ) {
                    chunks.push(event.data);
                }
            };

            recorder.onerror = () => {
                if (generation !== generationRef.current) {
                    return;
                }

                redo();
                setError("Recording failed. Please try again.");
            };

            recorder.onstop = async () => {
                if (generation !== generationRef.current) {
                    return;
                }

                stopCapture();

                try {
                    const raw = new Blob(chunks, {
                        type: recorder.mimeType
                    });

                    const decoded = await context.decodeAudioData(
                        await raw.arrayBuffer()
                    );

                    if (
                        generation !== generationRef.current
                    ) return;

                    const wav = encodeWav(decoded);

                    if (decoded.length === 0) {
                        throw new Error("Empty recording");
                    }

                    const url = URL.createObjectURL(wav);

                    urlRef.current = url;
                    setAudioSrc(url);

                    if (setAudio) {
                        setAudio(index, wav);
                    }

                    setDuration(0);
                    updateStatus("completed");
                } catch (err) {
                    if (
                        generation === generationRef.current
                    ) {
                        redo();
                        setError(
                            "Could not process recording. Please try again."
                        );
                    }
                } finally {
                    if (
                        generation === generationRef.current
                    ) {
                        recorderRef.current = null;
                        closeContext();
                        drawIdle();
                    }
                }
            };

            await context.resume();

            if (generation !== generationRef.current) {
                return;
            }

            recorder.start(1000);
            updateStatus("recording");
            startTimer();

            const samples = new Uint8Array(
                analyser.fftSize
            );

            function drawWave() {
                if (
                    generation !== generationRef.current
                ) return;

                const canvas = canvasRef.current;
                if (!canvas) return;

                const ctx = canvas.getContext("2d");

                analyser.getByteTimeDomainData(samples);

                ctx.fillStyle = "#6287F7";
                ctx.fillRect(0, 0, 100, 100);

                ctx.strokeStyle = "#EFF2FC";
                ctx.lineWidth = 2;
                ctx.beginPath();

                for (let i = 0; i < samples.length; i++) {
                    const x = i * 100 / samples.length;
                    const y = samples[i] * 100 / 256;

                    if (i === 0) ctx.moveTo(x, y);
                    else ctx.lineTo(x, y);
                }

                ctx.stroke();

                animationRef.current =
                    requestAnimationFrame(drawWave);
            }

            drawWave();

        } catch (err) {
            if (generation !== generationRef.current) {
                return;
            }

            redo();

            setError(
                "Microphone unavailable or permission denied. Please try again."
            );
        }
    }

    useEffect(() => {
        drawIdle();

        return () => {
            generationRef.current += 1;

            discardRecorder();

            if (urlRef.current) {
                URL.revokeObjectURL(urlRef.current);
            }
        };

        // eslint-disable-next-line react-hooks/exhaustive-deps
    }, []);

    const formattedTime =
        Math.floor(duration / 60) + ":" +
        String(duration % 60).padStart(2, "0");

    return (
        <>
            <div className="audiorecorder-wrapper">
                <div
                    className="btn-wrapper"
                    style={{ flexWrap: "wrap" }}
                >
                    <button
                        type="button"
                        className="audiorecorder-btn"
                        style={{ boxSizing: "content-box" }}
                        onClick={
                            ["recording", "paused"].includes(status)
                                ? stop : start
                        }
                        disabled={
                            disabled ||
                            status === "requesting" ||
                            status === "processing"
                        }
                    >
                        {["recording", "paused"].includes(status) ? (
                            <>
                                <StopIcon />
                                STOP {formattedTime}
                            </>
                        ) : (
                            <>
                                <FiberManualRecordIcon />
                                <span className="iconbreak" />
                                {status === "requesting"
                                    ? "CONNECTING"
                                    : status === "processing"
                                        ? "PROCESSING"
                                        : status === "completed"
                                            ? "RECORD AGAIN"
                                            : "RECORD"}
                            </>
                        )}
                    </button>

                    {status === "completed" && (
                        <button
                            type="button"
                            className="audiorecorder-btn"
                            onClick={redo}
                            disabled={disabled}
                            title="Discard this recording"
                        >
                            <ReplayIcon />
                            REDO
                        </button>
                    )}
                </div>

                <div className="audioanalyser">
                    <canvas
                        ref={canvasRef}
                        width={100}
                        height={100}
                    />

                    {audioSrc && (
                        <audio
                            ref={audioRef}
                            controls
                            src={audioSrc}
                            style={{ maxWidth: "100%" }}
                        />
                    )}
                </div>
            </div>

            {error && (
                <div
                    role="alert"
                    style={{
                        color: "white",
                        padding: "0.5rem"
                    }}
                >
                    {error}
                </div>
            )}
        </>
    );
};

export default Recorder;
