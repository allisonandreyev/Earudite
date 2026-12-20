import { useEffect, useState } from "react";
import { useSpeechRecognition } from "react-speech-recognition";
import { micStatus, watchMic } from "./micOwner";
import "../styles/VoiceDebug.css";

const STORAGE_KEY = 'earudite_voice_debug_visible';

function loadVisible() {
  try { return window.localStorage.getItem(STORAGE_KEY) !== '0'; } catch (e) { return true; }
}

// Live readout of the shared speech recognizer, pinned to the bottom corner.
//
// Mounted app-wide, next to VoiceNav, so it spans the screen change into a game — which is exactly
// where the interesting failure was: the recognizer being running on one screen and stopped on the
// next looked identical from the inside, because nothing ever showed whether it was listening or
// who had claimed it.
//
// It shows three things, and they answer three different questions:
//   listening — is the recognizer actually running at all?
//   owner     — which component asked for it (voicenav / answerbox / nobody)?
//   heard     — what is it transcribing right now?
//
// A wake word that is heard but rejected, a recognizer that was aborted by someone else, and a
// microphone that is picking up nothing are three completely different bugs that used to look the
// same. Sibling of the router like VoiceNav, so its per-word re-renders never cascade into
// Game/AnswerBox and their main-thread audio callback.
function VoiceDebug() {
  const { transcript, browserSupportsSpeechRecognition } = useSpeechRecognition();
  const [status, setStatus] = useState(micStatus);
  const [visible, setVisible] = useState(loadVisible);

  useEffect(() => {
    const unwatch = watchMic(
      () => setStatus(micStatus())
    );

    const timer = setInterval(
      () => setStatus(micStatus()),
      500
    );

    return () => {
      unwatch();
      clearInterval(timer);
    };
  }, []);

  function hide() {
    setVisible(false);
    try { window.localStorage.setItem(STORAGE_KEY, '0'); } catch (e) { /* private mode */ }
  }

  if (!visible) return null;

  const owner = status.owners.length ? status.owners.join(' + ') : 'nobody';
  const tail = transcript ? transcript.split(' ').slice(-8).join(' ') : '';

  return (
    <div className="voicedebug-wrapper">
      <div className="voicedebug-row">
        <span className={"voicedebug-dot " + (status.active ? "voicedebug-dot-on" : "")}></span>
        <span className="voicedebug-label">
          {!browserSupportsSpeechRecognition
            ? 'no Web Speech in this browser'
            : (status.suspended
              ? 'suspended'
              : status.active
                ? 'listening'
                : status.requested
                  ? 'waiting / stopped'
                  : 'not listening')}
        </span>
        <span className="voicedebug-owner">{owner}</span>
        <span className="voicedebug-close" onClick={hide} title="Hide (localStorage)">×</span>
      </div>
      <div className="voicedebug-heard">
        {tail || <i>nothing yet</i>}
      </div>

      <div>
        Mic: {status.trackLive ? "live" : "none"}
        {" | "}AEC: {String(status.echoCancellationMode)}
        {" | "}NS: {status.noiseSuppression ? "on" : "unverified"}
        {" | "}AGC: {status.autoGainControl ? "on" : "unverified"}
      </div>

      <div>
        Audio: {status.audioActive ? "active" : "inactive"}
        {" | "}Speech: {status.speechActive ? "yes" : "no"}
      </div>

      <div>
        Event: {status.lastEvent}
        {" | "}Error: {status.lastError || "none"}
      </div>

      <div>
        Starts: {status.starts}
        {" | "}Ends: {status.ends}
        {" | "}Errors: {status.errors}
        {" | "}Recoveries: {status.recoveryAttempts}
      </div>

      <div>
        Last result: {status.lastResultAt
          ? Math.floor(
              (Date.now() - status.lastResultAt) / 1000
            ) + "s ago"
          : "never"}
      </div>

      {status.suspended && (
        <div>
          Suspended by: {status.suspensions.join(", ")}
        </div>
      )}
    </div>
  );
}

export default VoiceDebug;
