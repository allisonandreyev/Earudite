import { suspendMic, resumeMic } from "./micOwner";

const OWNER = "system-speech";

let generation = 0;
let startTimer = null;
let safetyTimer = null;
let resumeTimer = null;
let lastMessage = "";

export function speechSupported() {
  return (
    "speechSynthesis" in window &&
    "SpeechSynthesisUtterance" in window
  );
}

function clearTimers() {
  clearTimeout(startTimer);
  clearTimeout(safetyTimer);
  clearTimeout(resumeTimer);

  startTimer = null;
  safetyTimer = null;
  resumeTimer = null;
}

export function stopSystemSpeech() {
  generation += 1;
  clearTimers();

  if (speechSupported()) {
    window.speechSynthesis.cancel();
  }

  resumeMic(OWNER);
}

export function speakSystemMessage(message) {
  if (!speechSupported()) return false;

  const text = String(message || "").trim();
  if (!text) return false;

  generation += 1;
  const current = generation;

  clearTimers();
  suspendMic(OWNER);

  window.speechSynthesis.cancel();

  lastMessage = text;

  function finish() {
    if (current !== generation) return;

    clearTimers();

    // Give residual speaker audio time to disappear.
    resumeTimer = setTimeout(() => {
      if (current === generation) {
        resumeMic(OWNER);
        resumeTimer = null;
      }
    }, 500);
  }

  startTimer = setTimeout(() => {
    if (current !== generation) return;

    try {
      const utterance = new SpeechSynthesisUtterance(text);

      utterance.lang = "en-US";
      utterance.rate = 1.05;
      utterance.pitch = 1;
      utterance.volume = 0.85;

      utterance.onend = finish;
      utterance.onerror = finish;

      const words = text.split(/\s+/).length;

      // Recover if the browser fails to send an end event.
      safetyTimer = setTimeout(() => {
        if (current !== generation) return;

        window.speechSynthesis.cancel();
        finish();
      }, Math.max(12000, words * 900 + 5000));

      window.speechSynthesis.speak(utterance);

    } catch (e) {
      finish();
    }

  }, 250);

  return true;
}

export function repeatSystemMessage() {
  if (!lastMessage) return false;

  return speakSystemMessage(lastMessage);
}
