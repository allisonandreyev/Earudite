// Unreleased features. Admins (profile.permLevel === "admin") always see them so they can be tested on the
// live site; flip a flag to true to release to everyone. The backend enforces its own checks
// (e.g. GET /leaderboard/questions is admin-only regardless of this file).

// In-game 1–5 star question rating + the "Question Quality" leaderboard tab.
export const QUESTION_QUALITY_PUBLIC = false;

export function canSeeQuestionQuality(profile) {
  return QUESTION_QUALITY_PUBLIC || (profile && profile.permLevel === "admin");
}
