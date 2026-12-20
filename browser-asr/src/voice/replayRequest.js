// JEOPARDY_FRONTEND_FORMAT_V1
import { normalizeQuestionFormat } from "../triviaModes";
import { normalizeDifficultyRange } from "../pyramidalDifficulty";
// One-time handoff from the completed game to Quick Play.
// Kept in memory so refreshing the browser never starts a game.

let pendingRequest = null;

export function requestReplay(settings, autoStart = false) {
  pendingRequest = {
    category: settings?.audio_category
      || settings?.question_category
      || "any",

    audioCategory: settings?.audio_category
      || settings?.question_category
      || "any",

    textCategory: settings?.text_category || "any",

    questionFormat: normalizeQuestionFormat(
        settings?.question_format
    ),

    difficultyRange: normalizeDifficultyRange(
        settings?.difficulty_range
    ),

    mode: settings?.question_mode || "audio_trivia",
    readerMode: settings?.reader_mode === "human"
      ? "human" : "tts",
    autoStart: !!autoStart,
    createdAt: Date.now()
  };
}

export function peekReplayRequest() {
  if (
    pendingRequest &&
    Date.now() - pendingRequest.createdAt > 30000
  ) {
    pendingRequest = null;
  }

  return pendingRequest;
}

export function consumeReplayRequest() {
  const request = peekReplayRequest();

  pendingRequest = null;

  return request;
}

export function clearReplayRequest() {
  pendingRequest = null;
}
