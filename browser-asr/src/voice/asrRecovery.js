import SpeechRecognition from "react-speech-recognition";
import { isMicSuspended } from "./micOwner";

export const ASR_RETRY_MESSAGE =
  "I didn't quite catch that. Could you say it again?";

export function watchSpeechCaptureFailure({
  isActive,
  hasAnswer,
  onFailure
}) {
  const recognition = SpeechRecognition.getRecognition();

  if (!recognition || !recognition.addEventListener) {
    return () => {};
  }

  let speechDetected = false;
  let usableResult = false;
  let timer = null;
  let disposed = false;

  function clearPending() {
    clearTimeout(timer);
    timer = null;
  }

  function eligible() {
    return (
      !disposed &&
      !isMicSuspended() &&
      isActive() &&
      !hasAnswer()
    );
  }

  function reset() {
    clearPending();
    speechDetected = false;
    usableResult = false;
  }

  function speechStart() {
    reset();

    if (eligible()) {
      speechDetected = true;
    }
  }

  function result(event) {
    const results = event.results;

    if (!results) return;

    for (
      let i = event.resultIndex || 0;
      i < results.length;
      i++
    ) {
      const alternative = results[i][0];

      if (
        alternative &&
        String(alternative.transcript || "").trim()
      ) {
        usableResult = true;
        clearPending();
        return;
      }
    }
  }

  function scheduleFailure(delay, trigger) {
    if (!speechDetected || usableResult) return;

    clearPending();

    timer = setTimeout(() => {
      if (
        eligible() &&
        speechDetected &&
        !usableResult
      ) {
        reset();
        onFailure(trigger);
      }
    }, delay);
  }

  function speechEnd() {
    // Allow late recognition results to arrive before
    // deciding that the utterance was not captured.
    scheduleFailure(1400, "speechend");
  }

  function noMatch() {
    if (!eligible()) return;

    speechDetected = true;
    scheduleFailure(400, "nomatch");
  }

  function error(event) {
    // Silence, permission failures, intentional aborts,
    // and network errors are not missed utterances.
    if (event.error === "no-speech") {
      if (speechDetected && !usableResult) {
        scheduleFailure(400, "no_speech");
      } else {
        reset();
      }
      return;
    }

    reset();
  }

  recognition.addEventListener("speechstart", speechStart);
  recognition.addEventListener("speechend", speechEnd);
  recognition.addEventListener("result", result);
  recognition.addEventListener("nomatch", noMatch);
  recognition.addEventListener("error", error);

  return () => {
    disposed = true;
    reset();

    recognition.removeEventListener("speechstart", speechStart);
    recognition.removeEventListener("speechend", speechEnd);
    recognition.removeEventListener("result", result);
    recognition.removeEventListener("nomatch", noMatch);
    recognition.removeEventListener("error", error);
  };
}
