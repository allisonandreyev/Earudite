import { useState, useEffect, useLayoutEffect, useRef } from "react";
import MicOffIcon from "@material-ui/icons/MicOff";
import { useRecoilValue } from "recoil";
import { PROFILE, SOCKET } from "../store";
import { useAlert } from "react-alert";
import { ProgressBar } from "react-bootstrap";
import * as localWhisper from "../asr/localWhisper";
import { useSpeechRecognition } from "react-speech-recognition";
import {
  ASR_RETRY_MESSAGE,
  watchSpeechCaptureFailure
} from "../voice/asrRecovery";
import {
  speakSystemMessage as speakRetryMessage
} from "../voice/systemSpeech";
import {
  isMicSuspended as retryMicSuspended,
  watchMicSuspension as watchRetryMic
} from "../voice/micOwner";
import {
  claimMic,
  releaseMic,
  captureProcessedMicrophone,
  sessionHypotheses
} from "../voice/micOwner";
import LegacyVoiceAnswering from "./LegacyVoiceAnswering.jsx";
import "../pkg/StackedProgressBar.css";
import "../styles/AnswerBox.css";

function useKeyPress(targetKey, fnCall, deps, condition) {
  const [keyPressed, setKeyPressed] = useState(false);
  function downHandler({ key }) {
    if (key === targetKey) {
      setKeyPressed(true);
    }
  }
  const upHandler = ({ key }) => {
    if ((key === targetKey) && condition) {
      fnCall();
      setKeyPressed(false);
    }
  };
  useEffect(() => {
    window.addEventListener("keydown", downHandler);
    window.addEventListener("keyup", upHandler);
    return () => {
      window.removeEventListener("keydown", downHandler);
      window.removeEventListener("keyup", upHandler);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [deps]);
  return keyPressed;
}

function VoiceButtonVolume(props) {
  const volumeRange = [20,80];
  return (
    <div class="answerbox-voicebutton-volume-wrapper">
      <div class="answerbox-voicebutton-volume-slider" style={{"height":((Math.min(Math.max(volumeRange[0],props.volume),volumeRange[1])-volumeRange[0])/(volumeRange[1]-volumeRange[0])*0.3+0.4).toString()+"rem"}}></div>
      <div class="answerbox-voicebutton-volume-slider" style={{"height":((Math.min(Math.max(volumeRange[0],props.volume),volumeRange[1])-volumeRange[0])/(volumeRange[1]-volumeRange[0])*1.1+0.4).toString()+"rem"}}></div>
      <div class="answerbox-voicebutton-volume-slider" style={{"height":((Math.min(Math.max(volumeRange[0],props.volume),volumeRange[1])-volumeRange[0])/(volumeRange[1]-volumeRange[0])*0.3+0.4).toString()+"rem"}}></div>
    </div>
  )
}

function VoiceButton(props) {

  function handleChange() {
    if(props.canClassify) props.setMode(m => ((m+1)%3));
    else props.setMode(m => ((m+1)%2));
  }

  if(props.mode === 0) {
    return (
      <div class="answerbox-voicebutton-wrapper answerbox-hvr-grow" onClick={handleChange}>
        <MicOffIcon
          style={{
            color: "white",
            width: "60%",
            height: "60%",
          }}
        />
      </div>
    )
  } else if(props.mode === 1) {
    return (
      <div class="answerbox-voicebutton-wrapper answerbox-hvr-grow" style={{"background-color":"#6287F6"}} onClick={handleChange}>
        <VoiceButtonVolume volume={props.volume}/>
      </div>
    )
  } else {
    return (
      <div class="answerbox-voicebutton-wrapper answerbox-hvr-grow" style={{"background-color":"#90E99C"}} onClick={handleChange}>
        <VoiceButtonVolume volume={props.volume}/>
      </div>
    )
  }

}

function downsampleTo16k(buffer, fromRate) {
  if (fromRate === 16000) return new Float32Array(buffer);
  const ratio = fromRate / 16000;
  const out = new Float32Array(Math.round(buffer.length / ratio));
  for (let i = 0; i < out.length; i++) out[i] = buffer[Math.round(i * ratio)];
  return out;
}

// Local-transcription tuning — mirrors the tuning the server used to apply when it ran
// faster_whisper on this same stream.
const STREAM_SAMPLE_RATE = 16000;
const MIN_STREAM_SAMPLES = 0.5 * STREAM_SAMPLE_RATE;  // start after 0.5s of audio
const MAX_PARTIAL_SAMPLES = 10 * STREAM_SAMPLE_RATE;  // cap the transcribed window at 10s
const STREAM_INTERVAL_MS = 500;                       // throttle between local transcriptions

// Window transcribed while WAITING to buzz, as opposed to the full 10s used once buzzed in.
//
// The wake word is one short token. Handing whisper the whole 10s buffer meant that token sat
// inside ten seconds of whatever else the mic picked up — and since every question is now an audio
// clip playing through the speakers, that is ten seconds of music leaking past echo cancellation.
// Whisper transcribes the lot, the wake word lands somewhere in the middle of it, and the
// short trailing-word check never sees it. Detection "worked" in a quiet room and failed in a
// real game, which is exactly the reported behaviour.
//
// A short tail fixes it at the source: over ~2.5s a shouted "buzz" IS most of the audio, so it
// dominates the transcript instead of being buried in it. Inference cost is unchanged — whisper
// pads every input to 30s regardless — so this is purely a signal-to-noise improvement.
const WAKE_WINDOW_SAMPLES = 2.5 * STREAM_SAMPLE_RATE;

// "buzz" wake-word matching.
//
// The old rule was an exact /^buzz[.!?]?$/ on the last 3 words. Measured against whisper-tiny.en
// transcribing a shouted "buzz" across 17 macOS voices x 4 acoustic conditions, that exact match
// caught only 36/68 — it silently dropped nearly half of real buzzes AFTER paying the ~1.1s
// inference cost. Whisper rarely renders a lone shouted "buzz" cleanly, especially with echo
// cancellation stripping the surrounding speech context; "bus" and "buss" are common outputs.
//
// This list is every token whisper-tiny.en actually produced for a real "buzz" in that sweep. It
// scores 63/68 (93%) with ZERO false positives on silence (60 trials) and on question audio
// (19 rolling windows). Deliberately excluded: "thus", "us" and "was" — they would add ~4 points
// of recall but fire on ordinary quiz-bowl prose leaking in through the speakers.
//
// Note this is the OPPOSITE bias to SUBMIT matching elsewhere: a false buzz only buzzes you in
// early, so over-triggering is the cheaper error here.
const BUZZ_TOKENS = new Set([
  'buzz', 'buzzed', 'buzzes', 'buzzer', 'buzzy',
  'buss', 'busses', 'bus', 'bos', 'boss',
  'fuzz', 'fuzzed', 'bub', 'buh', 'bud',
  'buns', 'bun', 'bubble', 'bass', 'baz', 'fast',
]);
// Upper bound on how much of a wake-window transcript is scanned. The window is short enough that
// this is rarely reached; it only guards against whisper hallucinating a long run on noise.
const BUZZ_SCAN_WORDS = 8;
const BUZZ_COOLDOWN_MS = 2000;

// Wake-word tokens for the Web Speech recognizer (see the wake-word effect below).
//
// Much tighter than BUZZ_TOKENS. That list is an accept-list of everything whisper-tiny.en
// MANGLES a shouted "buzz" into, and it has to be permissive because whisper is bad at short
// isolated words. Web Speech is not: it returns "buzz" as "buzz". Reusing the loose list here
// would only invite false buzzes on question audio leaking through the speakers, since these are
// ordinary English words.
const WEB_SPEECH_BUZZ_TOKENS = new Set([
  'buzz', 'buzzed', 'buzzer', 'buzzes', 'buzzing', 'buss', 'bus',
]);
// How long a sent buzz blocks another one while the server's reply is on its way. Cleared early
// by the reply itself (buzzed / buzzrejected), so this only matters if the reply is lost.
const BUZZ_PENDING_MS = 1500;

// Web Speech transcript -> tokens. The raw tokens are kept (they become the answer text); matching
// normalises each one on its own, so indexes line up between the two.
function speechTokens(text) {
  return text ? text.trim().split(/\s+/).filter(Boolean) : [];
}
function normToken(token) {
  return token.toLowerCase().replace(/[^a-z']/g, '');
}

// Set window.EARUDITE_VOICE_DEBUG = true in the console to trace what whisper heard and why a
// keyword did or did not fire. Off by default so a normal game logs nothing.
//
// Read live, not captured at module load. As a `const` evaluated when the bundle first ran, the
// flag could only ever be false — the console does not exist to type into until long after that —
// so the one tool for diagnosing voice problems could not actually be switched on.
function voiceDebug() {
  return typeof window !== 'undefined' && !!window.EARUDITE_VOICE_DEBUG;
}

// "submit" keyword matching — same method as BUZZ_TOKENS above (accept-list built from measured
// whisper-tiny.en output), but with two deliberate differences.
//
// 1. END-ANCHORED. Only the last SUBMIT_TAIL_TOKENS tokens count. The old rule tested
//    /\bsubmit\b/ anywhere in the transcript and stripped every occurrence, so an answer that
//    merely contained the word would send itself and arrive mangled.
// 2. CONSERVATIVE, where the buzz list is permissive. A false buzz just buzzes you in early; a
//    false submit sends an unfinished answer and loses the question. So here a missed keyword is
//    the cheaper error — you can always press Enter.
//
// Measured over 192 trials ("<answer> submit", 8 voices x 4 conditions): whisper emitted `submit`
// 161 times plus the near-misses below. This list scores 87% recall with 0 false positives across
// 364 negatives. `mid` (11 misses), `admit` (3), `met` (2) and `myth` (3) would raise recall to
// 98% and show zero false positives against ordinary answers — which is the trap. Against answers
// that genuinely END in those words ("the mid-Atlantic ridge", "the Sisyphus myth", "they finally
// met"), `mid` alone submits 22/108 of them and all four together submit 77/108.
const SUBMIT_TOKENS = new Set([
  'submit', 'submits', 'submitted', 'submitting',
  'sumit', 'submid', 'submitt', 'supmit',
]);
const SUBMIT_TAIL_TOKENS = 2;

// Voice-activity gate. Without it the pipeline transcribes pure silence continuously, which pegs
// a core for the whole question (whisper's encoder cost is flat regardless of content) and invites
// its well-known silence hallucinations. Gating means a real utterance finds the worker free and
// starts inference immediately instead of queueing behind a pointless pass.
//
// This is ADAPTIVE rather than a fixed threshold. The first version used a fixed RMS of 0.012,
// which was far too high — ordinary speech sits around 0.01-0.1 depending on mic gain and
// distance, so anything softly spoken fell below the gate, was never transcribed at all, and the
// keyword inside it could never be detected. That cost recall on both "buzz" and "submit".
//
// Instead: track the ambient noise floor and treat anything clearly above it as speech. The gate
// only has to reject dead air — a false "speech" reading merely spends an inference pass, which
// is what the code did unconditionally before, so it is much better to be permissive here.
const VAD_MIN_RMS = 0.0035;         // absolute floor; below this it is digital silence
const VAD_NOISE_MULTIPLIER = 2.2;   // how far above ambient counts as speech
// Keep treating the mic as active this long after speech stops.
//
// This was 700ms, which is SHORTER than a whisper pass (~1.1s), and that single fact is why a
// spoken "submit" so often did nothing: a pass would be in flight over audio recorded before the
// word, the hangover would expire while it ran, and when the worker freed up the gate was already
// closed — so the audio containing "submit" was captured, buffered, and never transcribed.
// Simulated over realistic answer lengths, that lost the final word 42% of the time.
// Raising this above the inference cost drops it to 0. The trailing-pass gate in the audio
// callback covers the case where inference is slower still (a busy or slower machine).
const VAD_HANGOVER_MS = 1400;
const VAD_FLOOR_ATTACK = 0.05;      // how fast the ambient estimate tracks upward

function emptyPcm() {
  return new Float32Array(0);
}

// Whisper annotates non-speech audio instead of returning nothing, so silence comes back as
// markers like "[BLANK_AUDIO]", "(water splashing)", "[wind blowing]" or "*sigh*". Measured on
// 60 silence/room-tone trials, whisper-tiny.en emitted [BLANK_AUDIO] 40 times. Those strings were
// landing in the answer box as if the player had said them.
//
// Strip every bracketed/parenthesised/asterisked annotation. If nothing but annotation was
// returned this yields '', and applyLocalTranscription's early return then leaves the previous
// good text alone rather than blanking the box — important because each pass re-transcribes the
// whole rolling buffer and overwrites the field wholesale.
function stripNonSpeech(text) {
  if (!text) return '';
  return text
    .replace(/\[[^\]]*\]/g, ' ')   // [BLANK_AUDIO], [wind blowing], [MUSIC]
    .replace(/\([^)]*\)/g, ' ')    // (water splashing), (upbeat music)
    .replace(/\*[^*]*\*/g, ' ')    // *sigh*
    .replace(/\s+/g, ' ')
    .trim();
}

function AnswerBox(props) {
  const profile = useRecoilValue(PROFILE);
  const username = profile["username"];
  const alert = useAlert();
  const socket = useRecoilValue(SOCKET);
  const [speechMode, setSpeechMode] = useState(2);
  const speechModeRef = useRef(2);

  const socketRef = useRef(socket);
  // Read from the audio callback, which is created once and cannot see later renders' values.
  const webSpeechRef = useRef(false);
  const alertRef = useRef(alert);
  const usernameRef = useRef(username);
  useEffect(() => { socketRef.current = socket; }, [socket]);
  useEffect(() => { alertRef.current = alert; }, [alert]);
  useEffect(() => { usernameRef.current = username; }, [username]);

  const lastBuzzDetectRef = useRef(0);

  // Web Speech bookkeeping — see the transcript effect below.
  //
  // The recognizer produces ONE running transcript for the whole question. Each phase (waiting to
  // buzz, answering) only looks at the tokens from consumedWordsRef onwards; moving that index is
  // how a phase "clears" the transcript. The old code called resetTranscript() instead, and that
  // is not a clear: react-speech-recognition implements it as abort() + restart, and words spoken
  // while the recognizer restarts are lost. It ran on buzz detection AND again when the server
  // echoed the buzz, which landed right as the player started answering — so their first words
  // vanished, and rapid Buzz/Submit clicking churned the recognizer until it stopped responding.
  const consumedWordsRef = useRef(0);
  const wakeTranscriptRef = useRef('');
  // Set when this client chose where the answer starts as it sent its buzz, so the server's echo
  // does not move that point again.
  const phaseMarkedRef = useRef(false);
  const buzzSentAtRef = useRef(0);
  // We paused the clip ourselves on buzzing; resume it if the server refuses that buzz.
  const pausedForBuzzRef = useRef(false);
  // One submit per buzz. A second one (double click, Enter plus spoken "submit") could only be
  // refused by the server, with an error alert.
  const submittedRef = useRef(false);

  const asrRetryUsedRef = useRef(false);

  const retryRequestRef = useRef(null);

  const quietSpeechRef = useRef({
    startedAt: 0,
    lastVoiceAt: 0,
    voicedMs: 0,
    noiseFloor: 0.0005,
    detected: false,
    lastFrameAt: 0
  });
  const asrRetryPendingRef = useRef(false);
  const asrRetrySpeakingRef = useRef(false);
  const asrRetryGenerationRef = useRef(0);

  const [asrRetryNotice, setAsrRetryNotice] = useState("");
  const rawASRRef = useRef(null);

  // Local (in-browser) Whisper transcription scratch buffer — separate from the PCM stream sent
  // to the server, which is storage-only now (the raw answer recording still needs to reach the
  // backend as labeled training data; only the transcription itself moved client-side).
  const localBufferRef = useRef(emptyPcm());
  const lastLocalTranscribeRef = useRef(0);
  // Bumped every time the buffer is discarded. A transcription pass runs against a COPY of the
  // buffer and takes ~1.1s, so a pass started before a reset would otherwise land afterwards and
  // be applied as if it were current. That is what put the pre-buzz audio — "buzz buzz buzz" —
  // into the answer box the moment you clicked Buzz.
  const transcribeEpochRef = useRef(0);
  const lastVoiceAtRef = useRef(0);       // last time input RMS looked like speech
  // Wall-clock time the most recent pass's audio reached. Compared against lastVoiceAtRef to tell
  // whether any speech has happened that no pass has covered yet — see the trailing-pass gate.
  const passCoversUpToRef = useRef(0);
  const noiseFloorRef = useRef(0.002);    // running estimate of ambient level (see VAD_ constants)

  const audioStreamRef = useRef(null);
  const audioContextRef = useRef(null);
  const audioSourceRef = useRef(null);
  const processorRef = useRef(null);
  const buzzerRef = useRef(props.buzzer);

  const transitionActiveRef = useRef(!!props.transitionActive);
  transitionActiveRef.current = !!props.transitionActive;
  const answerRef = useRef(props.answer);
  const actionRef = useRef({});

  // WAKE WORD: Web Speech, not whisper.
  //
  // Measured on this machine, one whisper-tiny.en pass costs 4.1-4.9s warm and 9.8s on the first
  // call of a page load (26.8s with a cold HTTP cache) — not the ~1.07s the constants above were
  // written against. The page is not cross-origin isolated (server/server.js explains why COOP was
  // reverted: it broke Google sign-in), so ORT runs single-threaded and that is the real cost.
  //
  // At 4.5s a pass, whisper cannot do a wake word at all. Passes are serialised by
  // isTranscribing(), so one starts roughly every 4.5s and looks at the last 2.5s of audio —
  // leaving ~2s of every 4.5s that NO pass ever examines. A "buzz" landing in one of those gaps is
  // not heard late, it is never heard. Add the ~10s of dead air while the model compiles at the
  // start of a game and "it never responds" is exactly right.
  //
  // Web Speech has none of that cost and is already proven on this word by the voice-nav bar. It
  // runs its own browser-managed capture, independent of our getUserMedia stream (see the note in
  // LegacyVoiceAnswering.jsx), so it does not fight the recorder for the microphone.
  //
  // Scope is deliberately narrow: it listens only while waiting to buzz, and is aborted the moment
  // a buzz lands. Answer transcription stays entirely on local whisper, where a multi-second pass
  // is affordable against a 15s answer window and the audio never leaves the machine.
  const {
    transcript: wakeTranscript,
    resetTranscript: resetWakeTranscript,
    browserSupportsSpeechRecognition,
  } = useSpeechRecognition();

  // The live transcript readout lives in VoiceDebug (bottom-left, app-wide) rather than here, so
  // it survives the screen change into a game and shows who owns the recognizer as well.
  const [asrError, setAsrError] = useState('');
  useEffect(() => { buzzerRef.current = props.buzzer; }, [props.buzzer]);
  wakeTranscriptRef.current = wakeTranscript;
  useEffect(() => { answerRef.current = props.answer; }, [props.answer]);

  function complete(answer) {
    props.setAnswer(answer.substr(answer.indexOf(" ") + 1).replace("stop", ""));
  }

  function setAnswer2(event) {
    props.setAnswer(event.target.value);
  }

  const textAnswer = useRef(null);

  // Discard the rolling buffer and invalidate any transcription already in flight over it.
  function resetLocalBuffer() {
    localBufferRef.current = emptyPcm();
    transcribeEpochRef.current += 1;
    // The discarded audio is no longer owed a pass.
    passCoversUpToRef.current = Date.now();
  }

  // Everything heard so far belongs to the phase that is ending.
  function markConsumed() {
    consumedWordsRef.current = speechTokens(wakeTranscriptRef.current).length;
  }

  // A real restart of the recognizer, for when the in-progress utterance must be thrown away.
  function resetSpeech() {
    resetWakeTranscript();
    wakeTranscriptRef.current = '';
    consumedWordsRef.current = 0;
  }

  function buzzin() {
    if (transitionActiveRef.current) return;
    // Someone holds the buzz, or ours is still in flight: another emit could only come back as a
    // "can't buzz" alert.
    if (buzzerRef.current) return;
    const now = Date.now();
    if (now - buzzSentAtRef.current < BUZZ_PENDING_MS) return;
    buzzSentAtRef.current = now;

    // Silence the question clip NOW rather than when the server's "buzzed" echo arrives. Waiting
    // for the echo left a full round trip of clip speech playing into the mic just as the answer
    // phase began.
    const video = document.getElementById("hls");

    // RQ1: Capture media ranges for timeline validation.
    const snapshotRanges = (ranges) => {
      if (!ranges) return [];

      const result = [];

      for (let i = 0; i < Math.min(ranges.length, 100); i++) {
        result.push({
          start: ranges.start(i),
          end: ranges.end(i),
        });
      }

      return result;
    };

    // RQ1: Snapshot the browser media timeline at the buzz.
    const buzzPlayback = {
      schemaVersion: 1,
      capturedAtMs: now,
      loadedStreamId: video
        ? (video.dataset.rq1LoadedStreamId || null)
        : null,
      currentTime: video && Number.isFinite(video.currentTime)
        ? video.currentTime : null,
      duration: video && Number.isFinite(video.duration)
        ? video.duration : null,
      playbackRate: video && Number.isFinite(video.playbackRate)
        ? video.playbackRate : null,
      paused: video ? video.paused : null,
      ended: video ? video.ended : null,
      seeking: video ? video.seeking : null,
      muted: video ? video.muted : null,
      readyState: video ? video.readyState : null,
      networkState: video ? video.networkState : null,
      seekableRanges: video
        ? snapshotRanges(video.seekable) : [],
      bufferedRanges: video
        ? snapshotRanges(video.buffered) : [],
      playedRanges: video
        ? snapshotRanges(video.played) : [],
      volume: video ? video.volume : null,
    };

    if (video && !video.paused) {
      video.pause();
      pausedForBuzzRef.current = true;
    }

    if (webSpeechRef.current) {
      // The answer gets a fresh recognizer session, every time. Marking an index in the running
      // transcript is not enough: the utterance in progress at the buzz is usually the clip, and
      // the recognizer keeps revising it — and appending to it — so clip words leaked into the
      // start of the answer. A restart throws that utterance away. Because the clip is already
      // paused above, the new session can only hear the player. Words said in the fraction of a
      // second the restart takes are lost, so the flow is "buzz", a beat, then the answer.
      resetSpeech();
    }
    phaseMarkedRef.current = true;
    props.buzz(buzzPlayback);
    setTimeout(()=>{ if (textAnswer.current) textAnswer.current.focus(); }, 100);
  }

  function submit1(textOverride) {
    if (transitionActiveRef.current) return;
    if (!(buzzerRef.current && buzzerRef.current === usernameRef.current)) return;
    if (submittedRef.current) return;
    submittedRef.current = true;
    markConsumed();
    const answer = textOverride !== undefined ? textOverride : props.answer;
    // Discard the audio this answer was transcribed from, on EVERY submit path.
    //
    // Only the spoken-"submit" path used to do this. Clicking Submit (or pressing Enter) left the
    // rolling buffer intact, so the next pass re-transcribed the same speech and called
    // setAnswer() again — repopulating the box that submit had just cleared. It looks exactly
    // like the submit was ignored, and a second click then gets rejected server-side because the
    // first one already ended the buzz.
    resetLocalBuffer();
    lastLocalTranscribeRef.current = Date.now();
    // Preserve server-side audio until the answer handler captures it.
    const alternatives = voiceAlternatives(answer, rawASRRef.current);
    props.submit(
      answer,
      alternatives.length ? { ...rawASRRef.current, alternatives } : rawASRRef.current
    );
    rawASRRef.current = null;
    props.setAnswer("");
  }

  // The recognizer's alternative transcripts of this answer (for the DAN answer judge), cleaned the
  // same way as the answer itself: words before the answer start and the "submit" keyword removed.
  // Empty when the answer was typed or edited by hand, or the browser gives no alternatives.
  function voiceAlternatives(answer, raw) {
    if (!answer || !raw || raw.asrSource !== "web_speech" || typeof raw.from !== "number") return [];
    const norm = (t) => speechTokens(t).map(normToken).filter(Boolean).join(' ');
    if (norm(answer) !== norm(processTranscription(raw.rawASRTranscript || "").cleaned)) return [];
    const out = [];
    for (const h of sessionHypotheses()) {
      const tokens = speechTokens(h.text);
      const { cleaned } = processTranscription(tokens.slice(Math.min(raw.from, tokens.length)).join(' '));
      if (cleaned && !out.some((o) => norm(o.text) === norm(cleaned))) out.push({ text: cleaned, conf: h.conf });
    }
    // The best hypothesis must be the answer itself; if it isn't, the recognizer session and the
    // transcript are out of step and the alternatives can't be trusted.
    if (!out.length || norm(out[0].text) !== norm(answer)) return [];
    return out;
  }

  // Detect the spoken "submit" keyword at the end of an answer and strip it plus anything after
  // it. See SUBMIT_TOKENS for why this is end-anchored and why the list is short.
  function processTranscription(text) {
    const tokens = text.trim().split(/\s+/).filter(Boolean);
    if (!tokens.length) return { cleaned: '', hasSubmit: false };
    const from = Math.max(0, tokens.length - SUBMIT_TAIL_TOKENS);
    for (let i = from; i < tokens.length; i++) {
      const w = tokens[i].toLowerCase().replace(/[^a-z']/g, '');
      if (SUBMIT_TOKENS.has(w)) {
        return { cleaned: tokens.slice(0, i).join(' ').trim(), hasSubmit: true };
      }
    }
    return { cleaned: tokens.join(' ').trim(), hasSubmit: false };
  }

  actionRef.current.buzzin = buzzin;
  actionRef.current.submit1 = submit1;

  // After each Whisper answer update, scroll the input to show the newest text
  // and move the cursor to the end. useLayoutEffect runs after the DOM is updated
  // but before the browser paints, so scrollLeft is set on the correct layout.
  useLayoutEffect(() => {
    const el = textAnswer.current;
    if (!el || props.buzzer !== username) return;
    el.scrollLeft = el.scrollWidth;
    try { el.setSelectionRange(el.value.length, el.value.length); } catch (_) {}
  }, [props.answer, props.buzzer, username]);

  // On question change: reset server buffer and ASR state
  useEffect(() => {
    resetLocalBuffer();
    // The one place the recognizer is restarted routinely: between questions nobody is speaking
    // an answer, so nothing is lost, and it keeps the running transcript from growing all game.
    if (webSpeechRef.current) resetSpeech();
    if (speechModeRef.current === 2) {
      socketRef.current.emit('reset_audio_stream', {});
    } else if (processorRef.current) {
      processorRef.current.disconnect();
      processorRef.current = null;
      socketRef.current.emit('stop_audio_stream', {});
    }
    // eslint-disable-next-line
  }, [props.question]);

  // Sync speechMode into ref
  useEffect(()=> {
    speechModeRef.current = speechMode;

    // Start or stop the PCM stream based on mode
    if (speechMode === 2) {
      if (audioContextRef.current && audioSourceRef.current && !processorRef.current) {
        startPCMStream();
      }
    } else {
      if (processorRef.current) {
        processorRef.current.disconnect();
        processorRef.current = null;
        socketRef.current.emit('stop_audio_stream', {});
        resetLocalBuffer();
      }
    }
    // eslint-disable-next-line
  },[speechMode]);

  useEffect(() => {
    if (props.buzzer !== "" && props.buzzer !== username) props.setAnswer("");
    // eslint-disable-next-line
  }, [props.buzzer, username])

  // Local whisper is only the fallback for browsers without Web Speech. Warming it up anyway
  // downloaded and compiled the model on every game start, pegging a core for ~10s right when the
  // first question starts — a large part of why the game felt laggy early on.
  useEffect(()=> {
    if (!browserSupportsSpeechRecognition) localWhisper.warmup();
    // eslint-disable-next-line
  },[]);

  // In Whisper mode: reset the local buffer on buzz-in so answer transcription starts fresh;
  // on buzz-out, run one last local transcription over what was buffered, then restart for
  // keyword detection. The server-side stream is storage-only now (see main.py) but still
  // needs its own reset/stop/start so the raw recording keeps landing in the training data set.
  useEffect(() => {
    if (speechMode !== 2) return;
    if (props.buzzer === username) {
      // Buzzing in starts a fresh answer: nothing captured before this moment belongs in the
      // answer box, including the spoken "buzz" itself.
      resetLocalBuffer();
      socketRef.current.emit('reset_audio_stream', {});
    } else {
      if (localBufferRef.current.length >= MIN_STREAM_SAMPLES) {
        runLocalTranscription(localBufferRef.current, true);
      }
      resetLocalBuffer();
      socketRef.current.emit('stop_audio_stream', {});
      socketRef.current.emit('start_audio_stream', {});
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [props.buzzer, username, speechMode]);

  // Apply a locally-transcribed chunk: update the answer box when buzzed in, detect the "buzz"
  // keyword otherwise. Mirrors the old partial_transcription/final_transcription socket handlers.
  function applyLocalTranscription(text, isFinal, rawText = text) {
    if (transitionActiveRef.current) return;
    if (!text) return;
    // The truthiness check matters: buzzerRef is '' when nobody has buzzed, so if the profile
    // has not loaded yet and usernameRef is also '', this comparison was true and every pass
    // took the answer branch — writing speech into the box while making the "buzz" wake word
    // permanently undetectable.
    if (buzzerRef.current && buzzerRef.current === usernameRef.current) {
      if (submittedRef.current || isFinal) return;
      rawASRRef.current = {
        rawASRTranscript: rawText,
        asrSource: "local_whisper"
      };
      const { cleaned, hasSubmit } = processTranscription(text);
      if (voiceDebug()) console.log('[voice] answer pass', JSON.stringify(text), '| submit:', hasSubmit);
      props.setAnswer(cleaned);
      if (hasSubmit) {
        // submit1() clears the buffer for every path now, so the spoken route just calls it.
        actionRef.current.submit1(cleaned);
      }
    } else if (!isFinal && !buzzerRef.current) {
      // These passes now cover only the last WAKE_WINDOW_SAMPLES of audio, so the entire
      // transcript is by definition recent — a few words at most. Scan all of it rather than a
      // fixed tail: whisper regularly renders a shouted "buzz" with a leading filler it invented
      // ("uh, buzz", "the buzz"), which pushed the real token out of a 3-word tail even when the
      // window was short. Over-triggering is the cheap error here (it just buzzes you in early),
      // which is the same reasoning behind BUZZ_TOKENS being permissive.
      const words = text.trim().toLowerCase().replace(/[^a-z\s']/g, ' ').split(/\s+/).filter(Boolean);
      const scanned = words.length > BUZZ_SCAN_WORDS ? words.slice(-BUZZ_SCAN_WORDS) : words;
      const now = Date.now();
      const hit = scanned.find(w => BUZZ_TOKENS.has(w));
      if (hit && now - lastBuzzDetectRef.current > BUZZ_COOLDOWN_MS) {
        if (voiceDebug()) console.log('[voice] BUZZ on', JSON.stringify(hit), 'from', JSON.stringify(text));
        lastBuzzDetectRef.current = now;
        resetLocalBuffer();
        socketRef.current.emit('reset_audio_stream', {});
        actionRef.current.buzzin();
      } else if (voiceDebug() && text) {
        console.log('[voice] no buzz in', JSON.stringify(text), '| scanned:', scanned);
      }
    }
  }

  async function runLocalTranscription(pcm, isFinal) {
    const epoch = transcribeEpochRef.current;
    const rawText = await localWhisper.transcribe(pcm);
    const text = stripNonSpeech(rawText);
    // The buffer was thrown away while this pass was running (buzz-in, submit, new question),
    // so `text` describes audio that no longer applies. Dropping it here is what stops stale
    // pre-buzz speech from being written into the answer box.
    //
    // Only partials are dropped. The buzz-out flush is deliberately a final pass over a buffer
    // that is being torn down in the same tick, so it would always look stale.
    if (!isFinal && transcribeEpochRef.current !== epoch) return;
    applyLocalTranscription(text, isFinal, rawText);
  }

  // ONE recognizer for the whole voice flow: the wake word AND the spoken answer.
  //
  // Answering used to run on local whisper, and whisper is simply too slow to do it here — a warm
  // pass measures 4-5s on this (un-isolated, single-threaded) page, so an answer appeared seconds
  // after it was spoken and a trailing "submit" routinely missed the buzz window entirely. Web
  // Speech is the recognizer already proven on this app, in the voice-nav bar: it streams
  // interim results continuously, so the answer box fills in as you speak and "submit" fires the
  // moment you say it.
  //
  // Start on mount and listen continuously. Each phase reads the transcript from its own boundary
  // (consumedWordsRef) rather than restarting the recognizer; what changes between the two phases
  // is what those words are scanned for — a wake word before a buzz, a submit keyword after one.
  //
  // Note the raw microphone audio still streams to the backend as labelled training data exactly
  // as before (see the 'audio_chunk' emit in startPCMStream); that path is untouched by this.
  const voiceOn =
    speechMode === 2 &&
    !!browserSupportsSpeechRecognition &&
    !props.transitionActive;
  const buzzedInByMe = !!props.buzzer && props.buzzer === username;
  webSpeechRef.current = voiceOn;

  useEffect(() => {
    quietSpeechRef.current = {
      startedAt: Date.now(),
      lastVoiceAt: 0,
      voicedMs: 0,
      noiseFloor: quietSpeechRef.current.noiseFloor,
      detected: false,
      lastFrameAt: 0
    };

    retryRequestRef.current = null;

    asrRetryGenerationRef.current += 1;
    asrRetryUsedRef.current = false;
    asrRetryPendingRef.current = false;
    asrRetrySpeakingRef.current = false;

    setAsrRetryNotice("");

    const generation = asrRetryGenerationRef.current;

    if (!voiceOn || !buzzedInByMe) return;

    function eligible() {
      return (
        generation === asrRetryGenerationRef.current &&
        webSpeechRef.current &&
        speechModeRef.current === 2 &&
        buzzerRef.current === usernameRef.current &&
        !!buzzerRef.current &&
        !transitionActiveRef.current &&
        !submittedRef.current &&
        !asrRetryUsedRef.current &&
        !asrRetryPendingRef.current &&
        !asrRetrySpeakingRef.current
      );
    }

    function requestRetry(trigger = "unknown") {
      if (!eligible()) return;

      if (String(answerRef.current || "").trim()) return;

      asrRetryPendingRef.current = true;

      socketRef.current.emit(
        "asr_retry",
        {
          trigger,
          auth: props.retryAuth,
          round: props.state.round,
          question: props.question
        },
        response => {
          if (generation !== asrRetryGenerationRef.current) {
            return;
          }

          asrRetryPendingRef.current = false;

          if (!response || !response.granted) return;

          asrRetryUsedRef.current = true;

          if (
            submittedRef.current ||
            transitionActiveRef.current ||
            buzzerRef.current !== usernameRef.current ||
            speechModeRef.current !== 2 ||
            String(answerRef.current || "").trim()
          ) {
            return;
          }

          asrRetrySpeakingRef.current = true;

          resetLocalBuffer();
          resetSpeech();

          rawASRRef.current = null;
          props.setAnswer("");

          setAsrRetryNotice(ASR_RETRY_MESSAGE);

          const started = speakRetryMessage(
            ASR_RETRY_MESSAGE
          );

          if (!started) {
            asrRetrySpeakingRef.current = false;
            setAsrRetryNotice(
              "Please repeat your answer."
            );
          }
        }
      );
    }

    retryRequestRef.current = requestRetry;

    const removeCaptureWatcher =
      watchSpeechCaptureFailure({
        isActive: eligible,
        hasAnswer: () =>
          !!String(answerRef.current || "").trim(),
        onFailure: requestRetry
      });

    const removeMicWatcher = watchRetryMic(
      suspended => {
        if (
          !suspended &&
          asrRetrySpeakingRef.current &&
          generation === asrRetryGenerationRef.current
        ) {
          asrRetrySpeakingRef.current = false;

          markConsumed();

          if (
            !submittedRef.current &&
            !transitionActiveRef.current &&
            buzzerRef.current === usernameRef.current &&
            !!buzzerRef.current &&
            asrRetryUsedRef.current
          ) {
            socketRef.current.emit(
              "asr_retry_resumed",
              {
                auth: props.retryAuth,
                round: props.state.round,
                question: props.question
              }
            );
          }

          setAsrRetryNotice(
            "Listening again. Please repeat your answer."
          );
        }
      }
    );

    return () => {
      asrRetryGenerationRef.current += 1;
      retryRequestRef.current = null;
      removeCaptureWatcher();
      removeMicWatcher();
    };

    // The refs intentionally hold changing answer state.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [
    voiceOn,
    buzzedInByMe,
    props.question,
    props.state.round,
    props.retryAuth
  ]);

  // Final fallback: one retry if the answer is still empty
  // when five seconds remain on the buzz timer.
  useEffect(() => {
    const remaining = Number(props.state.buzzTime);

    if (
      !voiceOn ||
      !buzzedInByMe ||
      !Number.isFinite(remaining) ||
      remaining <= 0 ||
      remaining > 5 ||
      transitionActiveRef.current ||
      submittedRef.current ||
      asrRetryUsedRef.current ||
      asrRetryPendingRef.current ||
      asrRetrySpeakingRef.current ||
      retryMicSuspended() ||
      String(answerRef.current || "").trim() ||
      !retryRequestRef.current
    ) {
      return;
    }

    retryRequestRef.current("empty_answer_timeout");

  }, [
    props.state.buzzTime,
    voiceOn,
    buzzedInByMe,
    props.question,
    props.state.round
  ]);

  useEffect(() => {
    if (asrRetryNotice) {
      alertRef.current.show(asrRetryNotice);
    }
  }, [asrRetryNotice]);


  useEffect(() => {
    if (voiceOn) {
      markConsumed();
      claimMic('answerbox');
    } else {
      // Released rather than merely ignored: on Chrome this audio goes to Google's servers, so
      // once the player switches the mic off nothing here should keep it open. micOwner stops the
      // recognizer as soon as no one is claiming it.
      releaseMic('answerbox');
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [voiceOn]);

  useEffect(() => () => { releaseMic('answerbox'); }, []);

  useEffect(() => {
    resetLocalBuffer();
    markConsumed();

    rawASRRef.current = null;
    buzzSentAtRef.current = 0;
    phaseMarkedRef.current = false;
    pausedForBuzzRef.current = false;

    if (props.transitionActive) {
      props.setAnswer("");
    }

    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [props.transitionActive]);

  // Move the phase boundary on every buzz transition, so the wake word is never treated as the
  // first word of the answer and a previous answer never bleeds into the next one.
  useEffect(() => {
    submittedRef.current = false;
    rawASRRef.current = null;
    buzzSentAtRef.current = 0;
    pausedForBuzzRef.current = false;
    if (!(props.buzzer && props.buzzer === username && phaseMarkedRef.current)) markConsumed();
    phaseMarkedRef.current = false;
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [props.buzzer]);

  useEffect(() => {
    if (!voiceOn || !wakeTranscript) return;
    const tokens = speechTokens(wakeTranscript);
    const from = Math.min(consumedWordsRef.current, tokens.length);

    if (buzzedInByMe) {
      if (
        submittedRef.current ||
        asrRetrySpeakingRef.current ||
        retryMicSuspended()
      ) return;
      // Buzzed in: everything after the boundary IS the answer. Interim results mean this updates
      // as you talk.
      const rawText = tokens.slice(from).join(' ');
      rawASRRef.current = {
        rawASRTranscript: rawText,
        asrSource: "web_speech",
        from  // word index where the answer starts, for voiceAlternatives()
      };
      const { cleaned, hasSubmit } = processTranscription(rawText);
      if (voiceDebug()) console.log('[voice] answer', JSON.stringify(cleaned), '| submit:', hasSubmit);
      props.setAnswer(cleaned);
      if (hasSubmit) actionRef.current.submit1(cleaned);
      return;
    }

    if (props.buzzer) return;   // someone else has it; nothing to listen for

    // Scan every word since the boundary, not a fixed tail. The recognizer often delivers "buzz"
    // in the same update as the words that follow it — including the question clip's own speech
    // coming through the speakers — which pushed it out of the old 3-word tail before it was ever
    // looked at. That is the "buzz doesn't work when the audio has other words in it" report.
    for (let i = from; i < tokens.length; i++) {
      if (!WEB_SPEECH_BUZZ_TOKENS.has(normToken(tokens[i]))) continue;
      if (voiceDebug()) console.log('[voice] BUZZ (web speech) on', JSON.stringify(tokens[i]));
      // buzzin() pauses the clip and restarts the recognizer, so nothing heard up to here —
      // including the wake word and any clip speech around it — reaches the answer.
      actionRef.current.buzzin();
      break;
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [wakeTranscript, voiceOn, buzzedInByMe, props.buzzer]);

  // The server refuses a buzz during the gap, or a second one on the same question. Let the next
  // attempt through at once instead of waiting out BUZZ_PENDING_MS.
  useEffect(() => {
    const onRejected = () => {
      buzzSentAtRef.current = 0;
      phaseMarkedRef.current = false;
      // Nobody has the buzz, so the question should carry on playing.
      if (
        pausedForBuzzRef.current &&
        !buzzerRef.current &&
        !transitionActiveRef.current
      ) {
        const video = document.getElementById("hls");
        if (video) video.play().catch(() => {});
      }
      pausedForBuzzRef.current = false;
    };
    // A reconnect gets a new sid, and the server keeps answer audio per sid. Re-open the stream so
    // the recording keeps landing in the training data.
    const onConnect = () => { if (processorRef.current) socket.emit('start_audio_stream', {}); };
    socket.on('buzzrejected', onRejected);
    socket.on('connect', onConnect);
    return () => {
      socket.off('buzzrejected', onRejected);
      socket.off('connect', onConnect);
    };
  }, [socket]);

  // Surface a recogniser failure rather than letting it look like the mic simply isn't hearing
  // you. localWhisper recovers on its own now (it rebuilds the worker), so this clears itself.
  useEffect(() => {
    if (speechMode !== 2) { setAsrError(''); return; }
    const t = setInterval(() => setAsrError(localWhisper.getLastError()), 1000);
    return () => clearInterval(t);
  }, [speechMode]);


  // Buzz from a headset button. Earbuds and headphones send their play/pause (and, on some
  // headsets and browsers, mute) presses to the page as Media Session actions. The question clip
  // is a <video>, so this page is the active media session while a game runs. Every one of these
  // actions buzzes (or submits, see onPress); none of them pauses or resumes the clip, which also stops a stray press from
  // pausing the question for this player. The press is ignored when someone already holds the
  // buzz, the same as Space. Handlers go through actionRef so they always call the current buzzin.
  useEffect(() => {
    const ms = typeof navigator !== 'undefined' ? navigator.mediaSession : null;
    // First press buzzes. A press while this player holds the buzz submits what is in the answer
    // box, so a whole turn works hands-free: press, speak, press. An empty box is not submitted, so
    // a double press right after buzzing cannot throw the turn away before anything was said.
    const onPress = () => {
      const a = actionRef.current;
      const mine = buzzerRef.current && buzzerRef.current === usernameRef.current;
      if (mine) {
        if ((answerRef.current || '').trim() && a.submit1) a.submit1();
      } else if (a.buzzin) {
        a.buzzin();
      }
    };
    const actions = ['play', 'pause', 'togglemicrophone'];
    if (ms) {
      for (const a of actions) {
        // Browsers throw on actions they do not know (togglemicrophone is Chromium-only).
        try { ms.setActionHandler(a, onPress); } catch (e) { /* unsupported action */ }
      }
    }
    // Media keys on a keyboard, or a headset, reach the page as key events when no media session
    // claims them.
    const onKey = (e) => {
      if (e.key === 'MediaPlayPause' || e.key === 'MediaPlay' || e.key === 'MediaPause') {
        e.preventDefault();
        onPress();
      }
    };
    window.addEventListener('keydown', onKey);
    return () => {
      window.removeEventListener('keydown', onKey);
      if (ms) {
        for (const a of actions) {
          try { ms.setActionHandler(a, null); } catch (e) { /* unsupported action */ }
        }
      }
    };
  }, []);

  useKeyPress("Enter", submit1, [props.answer], true);
  useKeyPress(" ", buzzin, [], document.activeElement !== textAnswer.current);

  const [volume, setVolume] = useState(0);

  function detectQuietSpeech(pcm) {
    const state = quietSpeechRef.current;
    const now = Date.now();

    if (!pcm || !pcm.length) return;

    if (
      transitionActiveRef.current ||
      asrRetrySpeakingRef.current ||
      retryMicSuspended()
    ) return;

    let sumSquares = 0;

    for (let i = 0; i < pcm.length; i++) {
      sumSquares += pcm[i] * pcm[i];
    }

    const rms = Math.sqrt(sumSquares / pcm.length);

    const myBuzz =
      !!buzzerRef.current &&
      buzzerRef.current === usernameRef.current;

    const threshold = Math.max(
      0.0008,
      state.noiseFloor * 1.8
    );

    // Update the ambient estimate only on quiet frames.
    if (rms < threshold) {
      state.noiseFloor = Math.max(
        0.0001,
        state.noiseFloor +
          (rms - state.noiseFloor) * 0.025
      );
    }

    if (
      !myBuzz ||
      speechModeRef.current !== 2 ||
      !webSpeechRef.current ||
      !retryRequestRef.current ||
      submittedRef.current ||
      asrRetryUsedRef.current ||
      asrRetryPendingRef.current
    ) return;

    // A captured or manually entered answer needs no retry.
    if (String(answerRef.current || "").trim()) {
      state.detected = false;
      state.voicedMs = 0;
      state.lastVoiceAt = 0;
      state.lastFrameAt = 0;
      return;
    }

    // Exclude the immediate post-buzz echo.
    if (now - state.startedAt < 350) return;

    const frameMs = pcm.length / 16000 * 1000;

    if (
      state.lastFrameAt &&
      now - state.lastFrameAt > 500
    ) {
      state.voicedMs = 0;
    }

    state.lastFrameAt = now;

    if (rms >= threshold) {
      state.voicedMs += frameMs;
      state.lastVoiceAt = now;

      // Reject isolated clicks and very brief noises.
      if (state.voicedMs >= 220) {
        state.detected = true;
      }
    } else if (
      state.lastVoiceAt &&
      now - state.lastVoiceAt > 350
    ) {
      state.voicedMs = 0;
    }

    // Give speech recognition time to deliver late text.
    if (
      state.detected &&
      state.lastVoiceAt &&
      now - state.lastVoiceAt >= 1800
    ) {
      state.detected = false;
      state.voicedMs = 0;

      if (voiceDebug()) {
        console.log(
          "[voice] Microphone activity without transcription; requesting ASR retry"
        );
      }

      retryRequestRef.current("microphone_activity");
    }
  }

  function startPCMStream() {
    const ctx = audioContextRef.current;
    socketRef.current.emit('start_audio_stream', {});
    const processor = ctx.createScriptProcessor(4096, 1, 1);
    processor.onaudioprocess = (e) => {
      if (
        transitionActiveRef.current ||
        asrRetrySpeakingRef.current ||
        retryMicSuspended()
      ) return;
      const pcm = downsampleTo16k(e.inputBuffer.getChannelData(0), ctx.sampleRate);
      // Check for quiet speech even when Web Speech
      // does not produce speechstart or nomatch events.
      detectQuietSpeech(pcm);

      // Send microphone audio only during the player's answer window.
      // Local wake-word detection remains available before buzzing.
      if (
        buzzerRef.current &&
        buzzerRef.current === usernameRef.current &&
        !submittedRef.current &&
        socketRef.current.connected
      ) {
        socketRef.current.emit('audio_chunk', pcm.buffer);
      }

      // With Web Speech handling recognition nothing reads the local buffer. Building it anyway
      // allocated and copied up to 10s of audio on the main thread every ~85ms, all game.
      if (webSpeechRef.current) return;

      const merged = new Float32Array(localBufferRef.current.length + pcm.length);
      merged.set(localBufferRef.current);
      merged.set(pcm, localBufferRef.current.length);
      // The rolling buffer has to hold everything the next pass might need. Pre-buzz that is now
      // "whatever accumulated since the last pass started" rather than a fixed 2.5s (see wakeSpan
      // below), and post-buzz it is the whole answer, so both cases want the same 10s cap.
      const keep = MAX_PARTIAL_SAMPLES;
      localBufferRef.current = merged.length > keep
        ? merged.slice(merged.length - keep)
        : merged;

      const now = Date.now();

      // Voice-activity gate: only spend an inference pass when something was actually said
      // recently. RMS over this 85ms chunk, compared against a running estimate of the room's
      // ambient level so it adapts to mic gain instead of assuming one.
      let sumSquares = 0;
      for (let i = 0; i < pcm.length; i++) sumSquares += pcm[i] * pcm[i];
      const rms = pcm.length ? Math.sqrt(sumSquares / pcm.length) : 0;

      const speechThreshold = Math.max(VAD_MIN_RMS, noiseFloorRef.current * VAD_NOISE_MULTIPLIER);
      if (rms >= speechThreshold) {
        lastVoiceAtRef.current = now;
      } else {
        // Only let quiet chunks teach the noise floor, so sustained speech can't drag the
        // threshold up behind itself and gate out the rest of the sentence.
        noiseFloorRef.current += (rms - noiseFloorRef.current) * VAD_FLOOR_ATTACK;
      }
      const recentlyVoiced = now - lastVoiceAtRef.current < VAD_HANGOVER_MS;

      // Is there speech that no pass has transcribed yet? This is what makes the LAST utterance
      // reliably reach whisper.
      //
      // The gate used to be `recentlyVoiced` alone, and VAD_HANGOVER_MS (700ms) is shorter than a
      // whisper pass (~1.1s). Saying "<answer> submit" and stopping therefore went: a pass is
      // already in flight over audio that predates "submit"; the hangover expires while it runs;
      // by the time the worker frees up, recentlyVoiced is false, so no further pass ever starts.
      // The audio containing "submit" was captured, buffered — and never transcribed. Same for a
      // wake word spoken right before falling silent.
      //
      // Tracking how far the last pass reached fixes it precisely: exactly one trailing pass runs
      // after speech ends, and once it has covered that speech the condition goes false again.
      const hasUncoveredSpeech = lastVoiceAtRef.current > passCoversUpToRef.current;

      const buzzedIn = buzzerRef.current && buzzerRef.current === usernameRef.current;

      // How much audio the next pre-buzz pass must cover.
      //
      // A fixed 2.5s window silently assumed a pass costs about that much. Passes actually cost
      // 4-5s here, so consecutive windows did not touch: roughly 2s of every 4.5s was never looked
      // at by anything. Covering everything since the last pass started closes that gap, so
      // whisper remains a complete (if slow) backstop behind the Web Speech wake word above.
      const sinceLastPass = Math.ceil(((now - passCoversUpToRef.current) / 1000) * STREAM_SAMPLE_RATE);
      const wakeSpan = Math.min(
        MAX_PARTIAL_SAMPLES,
        Math.max(WAKE_WINDOW_SAMPLES, sinceLastPass)
      );

      // Waiting to buzz, passes run back-to-back; once buzzed in they stay throttled.
      //
      // STREAM_INTERVAL_MS exists so a long answer is not re-transcribed far more often than it
      // changes. Before a buzz there is no answer — the only thing being looked for is one wake
      // word, over a 2.5s window, and every millisecond between saying "buzz" and the pass that
      // spots it is latency the player feels directly. isTranscribing() already caps this at one
      // pass at a time (they cannot overlap), so the extra half-second on top bought nothing and
      // added up to 500ms to every voice buzz.
      const minInterval = buzzedIn ? STREAM_INTERVAL_MS : 0;

      if (
        // Only when Web Speech is unavailable. Where it works it handles both the wake word and
        // the answer, and running whisper as well would burn a core for the whole question on
        // passes nothing reads — and, post-buzz, would fight it for the answer box.
        !webSpeechRef.current &&
        (recentlyVoiced || hasUncoveredSpeech) &&
        localBufferRef.current.length >= MIN_STREAM_SAMPLES &&
        !localWhisper.isTranscribing() &&
        now - lastLocalTranscribeRef.current >= minInterval
      ) {
        lastLocalTranscribeRef.current = now;
        passCoversUpToRef.current = now;
        // Buzzed in: the whole buffer, because the answer may be a long sentence.
        // Waiting to buzz: only the recent tail, so the wake word is not buried (see
        // WAKE_WINDOW_SAMPLES).
        const buf = localBufferRef.current;
        const pass = buzzedIn || buf.length <= wakeSpan
          ? buf.slice()
          : buf.slice(buf.length - wakeSpan);
        runLocalTranscription(pass, false);
      }
    };
    audioSourceRef.current.connect(processor);
    processor.connect(ctx.destination);
    processorRef.current = processor;
  }

  const voiceActive = speechMode > 0;
  useEffect(() => {
    if (!voiceActive) return;

    let stream = null;
    let audioContext = null;
    let volumeInterval = null;
    let disposed = false;

    async function init() {
      try {
        stream = await captureProcessedMicrophone();

        if (disposed) {
          stream.getTracks().forEach(t => t.stop());
          return;
        }

        audioStreamRef.current = stream;

        audioContext = new AudioContext();
        const audioSource = audioContext.createMediaStreamSource(stream);
        audioContextRef.current = audioContext;
        audioSourceRef.current = audioSource;

        // In Whisper mode, start PCM streaming immediately for keyword detection
        if (speechModeRef.current === 2) {
          startPCMStream();
        }

        const analyser = audioContext.createAnalyser();
        analyser.fftSize = 512;
        analyser.minDecibels = -127;
        analyser.maxDecibels = 0;
        analyser.smoothingTimeConstant = 0.4;
        audioSource.connect(analyser);
        const volumes = new Uint8Array(analyser.frequencyBinCount);
        volumeInterval = setInterval(() => {
          analyser.getByteFrequencyData(volumes);
          let volumeSum = 0;
          for (const v of volumes) volumeSum += v;
          setVolume(volumeSum / volumes.length);
        }, 100);
      } catch (e) {
        if (disposed) return;

        setSpeechMode(0);
        console.error("Microphone not detected: ", e);
        alertRef.current.error("Microphone: " + (e.name || e.message || "not detected"));
      }
    }

    init();

    return () => {
      disposed = true;

      if (volumeInterval) clearInterval(volumeInterval);
      if (processorRef.current) { processorRef.current.disconnect(); processorRef.current = null; }
      socketRef.current.emit('stop_audio_stream', {});
      resetLocalBuffer();
      if (stream) stream.getTracks().forEach((t) => t.stop());
      if (audioContext) audioContext.close();
      audioStreamRef.current = null;
      audioContextRef.current = null;
      audioSourceRef.current = null;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [voiceActive]);

  return (
    <div class="answerbox-answering-bigger-wrapper">
      <div class="answerbox-answering-wrapper">
        <input
          disabled={props.transitionActive || props.buzzer !== username}
          type="text"
          name="name"
          value={props.answer}
          onChange={setAnswer2}
          className={"answerbox-textbox-text"}
          ref={textAnswer}
          autocomplete="off"
        />
        <div class="answerbox-switch-wrapper">
          <VoiceButton mode={speechMode} setMode={setSpeechMode} volume={volume} canClassify={true}/>
        </div>

        <div
          className="answerbox-button"
          aria-disabled={!!props.transitionActive}
          style={props.transitionActive
            ? { opacity: 0.4, cursor: "not-allowed" }
            : undefined}
          onClick={buzzin}
        >
          Buzz
        </div>
        <div
          className="answerbox-button"
          aria-disabled={!!props.transitionActive}
          style={props.transitionActive
            ? { opacity: 0.4, cursor: "not-allowed" }
            : undefined}
          onClick={() => submit1()}
        >
          Submit
        </div>
      </div>
      {speechMode === 2 && props.buzzer === username &&
        <div className="answerbox-asr-progressbar-wrapper">
          <ProgressBar now={100} variant={"danger"} striped={true} animated={true} label="Listening..."/>
        </div>
      }
      {/* Mode 1 owns its own recognizer, progress bar and instructions. It is mounted only in
          mode 1 so that asr-answering's unconditional startListening() (see
          LegacyVoiceAnswering.jsx) cannot keep Web Speech open in mode 0 or mode 2. */}
      {speechMode === 1 && !props.transitionActive &&
        <LegacyVoiceAnswering
          question={props.question}
          inGame={props.state.inGame}
          onComplete={complete}
          onSubmit={() => submit1()}
          onBuzzin={buzzin}
        />
      }
      {speechMode === 2 && !props.transitionActive &&
        <div class="answerbox-answering-voice-instructions">
          Say <div class="answerbox-answering-voice-instructions-highlight">"buzz"</div> or click Buzz → speak → click
          <div class="answerbox-answering-voice-instructions-btn-highlight">Submit</div>
        </div>
      }
      {speechMode === 2 && asrError &&
        <div className="answerbox-voice-heard-error">
          Speech recognition problem: {asrError} — retrying
        </div>
      }
    </div>
  );
}

export default AnswerBox;
