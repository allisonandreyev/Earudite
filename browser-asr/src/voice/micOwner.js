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
// n-best transcripts of a spoken answer to the DAN answer judge (quizzr-server/dan_judge.py).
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
    // Ask for the recognizer's runner-up transcripts too (each with a confidence). The DAN answer
    // judge weighs them: the right word is often the second guess ("copland" behind "copeland").
    // Only alternative [0] feeds the transcript, so nothing else changes. Browsers that ignore it
    // (Safari) return one transcript, as before.
    recognition.maxAlternatives = MAX_ALTERNATIVES;
    // Recorded by listeners of our own, so react-speech-recognition's handling is untouched.
    recognition.addEventListener("start", () => { sessionResults = []; });
    recognition.addEventListener("result", (event) => {
      const results = event.results;
      for (let i = event.resultIndex || 0; i < results.length; ++i) {
        sessionResults[i] = Array.from(results[i]).map((a) => ({ text: a.transcript, conf: a.confidence || 0 }));
      }
    });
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
const PROCESSED_AUDIO = {
  echoCancellation: true,
  noiseSuppression: true,
  autoGainControl: true
};

export async function captureProcessedMicrophone() {
  let stream = null;

  try {
    stream = await navigator.mediaDevices.getUserMedia({
      audio: {
        ...PROCESSED_AUDIO,
        echoCancellation: { exact: "all" }
      }
    });

    const track = stream.getAudioTracks()[0];
    const settings = track?.getSettings?.() || {};

    if (
      settings.echoCancellation === "all" ||
      settings.echoCancellation === true
    ) {
      return stream;
    }

    stream.getTracks().forEach(t => t.stop());

  } catch (error) {
    if (stream) {
      stream.getTracks().forEach(t => t.stop());
    }

    if (
      error.name === "NotAllowedError" ||
      error.name === "NotFoundError"
    ) {
      throw error;
    }
  }

  return navigator.mediaDevices.getUserMedia({
    audio: PROCESSED_AUDIO
  });
}
let processedStream = null;
let processedRequest = null;

function processedTrack() {
  const track = processedStream && processedStream.getAudioTracks()[0];
  return track && track.readyState === "live" ? track : null;
}

function requestProcessedStream() {
  if (processedTrack()) return Promise.resolve();
  if (!processedRequest) {
    processedRequest = captureProcessedMicrophone()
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

// Track native recognition events independently of requested state.
const recognitionDiagnostics = {
  active: false,
  audioActive: false,
  speechActive: false,
  lastEvent: "initializing",
  lastError: "",
  lastResultAt: 0,
  starts: 0,
  ends: 0,
  errors: 0
};

try {
  const recognition = SpeechRecognition.getRecognition();

  if (recognition) {
    const events = [
      "start",
      "end",
      "audiostart",
      "audioend",
      "speechstart",
      "speechend",
      "result",
      "nomatch",
      "error"
    ];

    events.forEach(name => {
      recognition.addEventListener(name, event => {
        recognitionDiagnostics.lastEvent = name;

        if (name === "start") {
          recognitionDiagnostics.active = true;
          recognitionDiagnostics.lastError = "";
          recognitionDiagnostics.starts += 1;
        }

        if (name === "end") {
          recognitionDiagnostics.active = false;
          recognitionDiagnostics.audioActive = false;
          recognitionDiagnostics.speechActive = false;
          recognitionDiagnostics.ends += 1;
        }

        if (name === "audiostart") {
          recognitionDiagnostics.audioActive = true;
        }

        if (name === "audioend") {
          recognitionDiagnostics.audioActive = false;
          recognitionDiagnostics.speechActive = false;
        }

        if (name === "speechstart") {
          recognitionDiagnostics.speechActive = true;
        }

        if (name === "speechend") {
          recognitionDiagnostics.speechActive = false;
        }

        if (name === "result") {
          recognitionDiagnostics.lastResultAt = Date.now();
        }

        if (name === "error") {
          recognitionDiagnostics.lastError =
            event.error || "unknown";
          recognitionDiagnostics.errors += 1;
        }

        notify();
      });
    });
  }
} catch (error) {
  recognitionDiagnostics.lastError =
    "diagnostics unavailable";
}

const claims = new Set();
const suspensions = new Set();
const suspensionWatchers = new Set();

export function isMicSuspended() {
  return suspensions.size > 0;
}

export function watchMicSuspension(fn) {
  suspensionWatchers.add(fn);
  return () => suspensionWatchers.delete(fn);
}

function notifySuspension() {
  suspensionWatchers.forEach(fn => {
    try { fn(isMicSuspended()); } catch (e) {}
  });
}

export function suspendMic(owner) {
  const wasSuspended = isMicSuspended();
  suspensions.add(owner);

  if (!wasSuspended) notifySuspension();

  sync();
}

export function resumeMic(owner) {
  const wasSuspended = isMicSuspended();
  suspensions.delete(owner);

  if (wasSuspended && !isMicSuspended()) {
    notifySuspension();
  }

  sync();
}
const watchers = new Set();
let listening = false;
let flushQueued = false;

let recoveryPending = false;
let inactiveSince = 0;
let lastRecoveryAt = 0;
let recoveryAttempts = 0;

const RECOVERY_INTERVAL_MS = 1000;
const INACTIVE_GRACE_MS = 2500;
const RECOVERY_COOLDOWN_MS = 5000;

async function recoverRecognition() {
  const want = claims.size > 0 && !isMicSuspended();

  if (
    !want ||
    !listening ||
    recoveryPending ||
    processedRequest
  ) {
    inactiveSince = 0;
    return;
  }

  if (recognitionDiagnostics.active) {
    inactiveSince = 0;
    return;
  }

  const fatalErrors = [
    "not-allowed",
    "service-not-allowed",
    "audio-capture",
    "language-not-supported"
  ];

  if (
    fatalErrors.includes(
      recognitionDiagnostics.lastError
    )
  ) return;

  const now = Date.now();

  if (!inactiveSince) {
    inactiveSince = now;
    return;
  }

  if (
    now - inactiveSince < INACTIVE_GRACE_MS ||
    now - lastRecoveryAt < RECOVERY_COOLDOWN_MS
  ) return;

  recoveryPending = true;
  lastRecoveryAt = now;
  recoveryAttempts += 1;

  try {
    const manager =
      SpeechRecognition.getRecognitionManager();

    if (!manager || !manager.getRecognition()) return;

    // Ask the installed library to recover its session.
    // Do not abort a healthy active recognizer.
    if (manager.listening) {
      await Promise.race([
        SpeechRecognition.abortListening(),
        new Promise(resolve =>
          setTimeout(resolve, 1500)
        )
      ]);
    }

    if (
      !claims.size ||
      isMicSuspended()
    ) return;

    await requestProcessedStream();

    if (
      !claims.size ||
      isMicSuspended()
    ) return;

    await SpeechRecognition.startListening({
      continuous: true,
      language: RECOGNITION_LANGUAGE
    });

  } catch (error) {
    recognitionDiagnostics.lastError =
      error.name || "recovery-failed";
  } finally {
    recoveryPending = false;
    inactiveSince = 0;
    notify();
  }
}

setInterval(
  recoverRecognition,
  RECOVERY_INTERVAL_MS
);

function apply() {
  const want = claims.size > 0 && !isMicSuspended();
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
    if (!listening || isMicSuspended()) {
      releaseProcessedStream();
      return;
    }  // released while we waited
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
  const track = processedTrack();

  const settings = track && track.getSettings
    ? track.getSettings()
    : {};

  return {
    owners: Array.from(claims),
    listening,
    requested: claims.size > 0 && !isMicSuspended(),
    suspended: isMicSuspended(),
    suspensions: Array.from(suspensions),
    trackLive: !!track,
    echoCancelled:
      settings.echoCancellation === true ||
      settings.echoCancellation === "all" ||
      settings.echoCancellation === "remote-only",
    echoCancellationMode: settings.echoCancellation ?? "unknown",
    noiseSuppression: settings.noiseSuppression === true,
    autoGainControl: settings.autoGainControl === true,
    recoveryAttempts,
    recoveryPending,
    ...recognitionDiagnostics
  };
}

export function watchMic(fn) {
  watchers.add(fn);
  return () => watchers.delete(fn);
}
