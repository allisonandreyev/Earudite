import SpeechRecognition from "react-speech-recognition";

// Arbiter for the ONE Web Speech recognizer the whole app shares.
//
// react-speech-recognition exposes a singleton: every useSpeechRecognition() subscriber reads the
// same recognizer, and any caller's abortListening() stops it for everybody. That is what broke
// the in-game buzz. VoiceNav is mounted at the app root (index.tsx) and never unmounts, so on the
// game screen — where voice NAVIGATION is deliberately disallowed — its effect took the `else`
// branch and called abortListening(). AnswerBox had just started the same recognizer for the wake
// word, so whichever effect ran last decided, and the game usually lost. VoiceNav kept working
// everywhere else because there it is the only consumer.
//
// So consumers no longer start and stop the recognizer directly. They register interest, and this
// module runs it while at least one of them wants it. A screen where one consumer hands over to
// another (leaving the lobby for a game) never stops listening at all.
// The app only works in English, whatever language the browser is set to. Left unset, Web Speech
// falls back to the page/browser locale, so a user with e.g. a Spanish browser got Spanish
// recognition and nothing matched. Pin it once here: react-speech-recognition keeps
// recognition.lang unless a caller passes a different `language`, and none do — including
// asr-answering's own startListening({continuous: true}) in speech mode 1.
export const RECOGNITION_LANGUAGE = "en-US";
export const MAX_ALTERNATIVES = 5;

// Every result of the current recognizer session, each as its alternatives [{text, conf}], indexed
// by result index (which restarts at 0 per session). AnswerBox reads it at submit to send the
// n-best transcripts of the answer. A buzz always restarts the recognizer, so the session holds the
// answer (plus a trailing "submit"), not the question audio before it.
let sessionResults = [];

// The current session as up to `max` whole-utterance transcripts, best first. Transcript k takes
// alternative k of every result (the best one where a result has fewer), and its confidence is the
// mean of those alternatives' confidences (0 when the recognizer doesn't report one).
export function sessionHypotheses(max = MAX_ALTERNATIVES) {
  const results = sessionResults.filter(Boolean);
  if (!results.length) return [];
  const depth = Math.min(max, Math.max(...results.map((r) => r.length)));
  const out = [];
  for (let k = 0; k < depth; k++) {
    const parts = results.map((r) => r[Math.min(k, r.length - 1)]);
    const text = parts.map((p) => p.text.trim()).filter(Boolean).join(" ");
    const conf = parts.reduce((s, p) => s + (p.conf || 0), 0) / parts.length;
    if (text && !out.some((h) => h.text.toLowerCase() === text.toLowerCase())) out.push({ text, conf });
  }
  return out;
}
try {
  const recognition = SpeechRecognition.getRecognition();
  if (recognition) {
    recognition.lang = RECOGNITION_LANGUAGE;
    // Ask for the recognizer's runner-up transcripts too (each with a confidence). The answer judge
    // weighs them (quizzr-server/asr_noise.py, dan_judge.py): the right word is often the
    // second guess ("copland" behind "copeland"). Only alternative [0] feeds the transcript, so
    // nothing else changes. Browsers that ignore it (Safari) return one transcript, as before.
    recognition.maxAlternatives = MAX_ALTERNATIVES;
  }
} catch (e) {
  // no Web Speech support in this browser — nothing to configure
}

// The recognizer hears the room, and in a game the room includes the question clip playing from
// the speakers. Left to open the microphone itself, Web Speech gets no echo cancellation, so clip
// speech was transcribed as if the player had said it — and a clip word that sounds like "buzz"
// buzzed them in. Chrome's echo canceller removes what the page itself is playing, but only from a
// getUserMedia stream that asks for it. So capture one here and hand its track to the recognizer:
// recognition.start(track) is supported in current Chrome. Browsers that don't support the
// argument ignore it (extra WebIDL arguments are dropped) and keep using their own capture, which
// is no worse than before.
const PROCESSED_AUDIO = { echoCancellation: true, noiseSuppression: true, autoGainControl: true };
let processedStream = null;
let processedRequest = null;

function processedTrack() {
  const track = processedStream && processedStream.getAudioTracks()[0];
  return track && track.readyState === "live" ? track : null;
}

function requestProcessedStream() {
  if (processedTrack()) return Promise.resolve();
  if (!processedRequest) {
    processedRequest = navigator.mediaDevices.getUserMedia({ audio: PROCESSED_AUDIO })
      .then((stream) => {
        processedStream = stream;
        // The OS or the user can end the track (device unplugged, permission revoked). Fall back
        // to the recognizer's own capture rather than feeding it a dead track.
        stream.getAudioTracks().forEach((t) => t.addEventListener("ended", () => { processedStream = null; }));
      })
      .catch(() => { processedStream = null; })
      .finally(() => { processedRequest = null; });
  }
  return processedRequest;
}

function releaseProcessedStream() {
  if (processedStream) processedStream.getTracks().forEach((t) => t.stop());
  processedStream = null;
}

// react-speech-recognition calls recognition.start() itself, both on startListening() and on
// every automatic restart in continuous mode, so the track is passed in at that one call site.
try {
  const recognition = SpeechRecognition.getRecognition();
  if (recognition && !recognition.__earuditeTrackStart) {
    const nativeStart = recognition.start.bind(recognition);
    recognition.start = (...args) => {
      const track = processedTrack();
      return track && args.length === 0 ? nativeStart(track) : nativeStart(...args);
    };
    recognition.__earuditeTrackStart = true;
  }
} catch (e) {
  // no Web Speech support in this browser — nothing to patch
}

// Replace react-speech-recognition's result handler (RecognitionManager.updateTranscript, 3.9.0).
//
// Its duplicate filter drops any result that arrives final-only (no interim words) when the
// previous result was ALSO final-only. Ordinary speech always streams interim results first, which
// resets that flag, so it never trips. A lone short word like "buzz" frequently comes back from the
// recognizer as a single final result with no interim preview — and so it was discarded as a
// "duplicate" of whatever sentence came before it. Nothing reached the transcript or the debug box,
// while every longer phrase worked. Whether the recognizer sends interim results for a short word
// varies by Chrome version, network and server, which is why it failed on some machines only.
//
// Here a result is a duplicate only if it is the same final text at the same result index in the
// same recognizer session (the double delivery the original filter was written for, on Android).
let lastFinalOnlyKey = null;
try {
  const manager = SpeechRecognition.getRecognitionManager();
  const recognition = manager && manager.getRecognition();
  if (manager && recognition && !manager.__earuditeResultPatch) {
    const isAndroid = /android/i.test(navigator.userAgent || "");
    const concat = (a, b) => [a, b].map((t) => t.trim()).filter(Boolean).join(" ");
    manager.updateTranscript = function ({ results, resultIndex }) {
      const from = resultIndex === undefined ? results.length - 1 : resultIndex;
      let interim = "";
      let final = "";
      for (let i = from; i < results.length; ++i) {
        const alt = results[i][0];
        sessionResults[i] = Array.from(results[i]).map((a) => ({ text: a.transcript, conf: a.confidence || 0 }));
        if (voiceDebugOn()) {
          console.log("[voice] raw result", i, results[i].isFinal ? "FINAL" : "interim",
            JSON.stringify(alt.transcript), "conf", alt.confidence);
        }
        if (results[i].isFinal && (!isAndroid || alt.confidence > 0)) final = concat(final, alt.transcript);
        else interim = concat(interim, alt.transcript);
      }
      this.interimTranscript = interim;
      this.finalTranscript = final;
      if (interim === "" && final !== "") {
        const key = from + "|" + final;
        if (key === lastFinalOnlyKey) return;
        lastFinalOnlyKey = key;
      } else {
        lastFinalOnlyKey = null;
      }
      this.emitTranscriptChange(interim, final);
    };
    // The handler was bound when the manager was built; point the recognizer at the new one.
    recognition.onresult = manager.updateTranscript.bind(manager);
    // Result indexes restart at 0 with each recognizer session.
    recognition.addEventListener("start", () => { lastFinalOnlyKey = null; sessionResults = []; });
    manager.__earuditeResultPatch = true;
  }
} catch (e) {
  // no Web Speech support in this browser — nothing to patch
}

function voiceDebugOn() {
  return typeof window !== "undefined" && !!window.EARUDITE_VOICE_DEBUG;
}

const claims = new Set();
const watchers = new Set();
let listening = false;
let flushQueued = false;

function apply() {
  const want = claims.size > 0;
  if (want === listening) { notify(); return; }
  listening = want;
  if (!want) {
    try { SpeechRecognition.abortListening(); } catch (e) { /* nothing to stop */ }
    releaseProcessedStream();
    notify();
    return;
  }
  // Get the echo-cancelled track before the first start, so even the first words are clean.
  // Without mic permission this resolves with no track and the recognizer uses its own capture.
  requestProcessedStream().then(() => {
    if (!listening) { releaseProcessedStream(); return; }  // released while we waited
    try {
      SpeechRecognition.startListening({ continuous: true, language: RECOGNITION_LANGUAGE });
    } catch (e) {
      // A recognizer that refuses to start is reported through the status, not thrown at the caller.
      listening = false;
    }
    notify();
  });
  notify();
}

// Coalesce to a microtask so a hand-off within one React commit — one consumer releasing while
// another claims — does not abort and immediately restart, which would drop whatever was being
// said across the gap.
function sync() {
  if (flushQueued) return;
  flushQueued = true;
  Promise.resolve().then(() => { flushQueued = false; apply(); });
}

function notify() {
  watchers.forEach((fn) => { try { fn(); } catch (e) { /* a bad watcher must not break others */ } });
}

export function claimMic(owner) { claims.add(owner); sync(); }
export function releaseMic(owner) { claims.delete(owner); sync(); }

// For the debug overlay: who wants the mic, and is it actually running.
export function micStatus() {
  return { owners: Array.from(claims), listening: listening, echoCancelled: !!processedTrack() };
}

export function watchMic(fn) {
  watchers.add(fn);
  return () => watchers.delete(fn);
}
