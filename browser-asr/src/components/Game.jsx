// JEOPARDY_CATEGORY_SYNC_V2
import "../styles/Game.css";
import "../styles/WhitePanel.css";
import React, { useState, useEffect, useReducer, useRef } from "react";
import { useRecoilValue, useSetRecoilState } from "recoil";
import {
  SCREEN,
  PLAY_SCREEN,
  LOBBY_CODE,
  SOCKET,
  AUTHTOKEN,
  PROFILE,
  URLS,
  GAMESETTINGS,
} from "../store";
import AnswerBox from "./AnswerBox.jsx";
import { getCategoryLabel } from "../questionCategories";
import { requestReplay } from "../voice/replayRequest";
import {
  useVoiceCommands,
  setPostgameVoiceAllowed
} from "../voice/registry";
import {
  speakSystemMessage,
  stopSystemSpeech
} from "../voice/systemSpeech";


// import axios from 'axios';

// icons
import PersonIcon from "@material-ui/icons/Person";
import CloseIcon from '@material-ui/icons/Close';
import ThumbUpIcon from '@material-ui/icons/ThumbUp';
import ThumbDownIcon from '@material-ui/icons/ThumbDown';
import StarIcon from '@material-ui/icons/Star';
import StarBorderIcon from '@material-ui/icons/StarBorder';
import { canSeeQuestionQuality } from "../featureFlags";
import CheckIcon from '@material-ui/icons/Check';
import VolumeUpIcon from '@material-ui/icons/VolumeUp';

import useTrackedQuestion from "./useTrackedQuestion";
import { Tooltip } from "react-tippy";
import {
  ProgressBarVariant,
  StackedProgressBar,
} from "../pkg/StackedProgressBar";
import Confetti from "react-confetti";
import { useWindowSize } from "react-use";

const TRANSITION_CATEGORY_COLORS = {
  geo: "#43A047",
  name: "#2196F3",
  person: "#9C27B0",
  element: "#F44336",
  pop: "#FF9800",
  sound: "#795548",
};

function KeybindControlsInstructions(props) {
  return (
    <div class="game-keybinds-card-wrapper">
      Keybinds:
      <div class="game-keybinds-keybind">
        <div class="game-keybinds-key-wrapper-space">
          <div class="game-keybinds-key-space">␣</div>
        </div>
        <div class="game-keybinds-key-text">
          to buzz
        </div>
      </div>
      <div class="game-keybinds-keybind">
        <div class="game-keybinds-key-wrapper-enter">
          <div class="game-keybinds-key-enter">Enter ↵</div>
        </div>
        <div class="game-keybinds-key-text">
          to submit
        </div>
      </div>
    </div>
  );
}

function PreviousAnswerCard(props) {
  return (
    <div class="game-prevanswers-card-wrapper">
      {props.correct && 
        <CheckIcon style={{ color:"#B0F5AB" }}/>
      }
      {!props.correct && 
        <CloseIcon style={{ color:"#FC94A1" }}/>
      }
      <div class="game-prevanswers-card-answer">
        {props.answer}
      </div>
    </div>
  )
}

function PreviousAnswers(props) {
  return (
    <div class="game-team-wrapper game-team-standings game-prevanswers-wrapper">
      <div class="game-team-title">Answers</div>
        <div class="game-team-body">
          {props.answers.map(([answer, correct]) => (
            <PreviousAnswerCard
              answer={answer}
              correct={correct}
            />
          ))}
        </div>
    </div>
  )
}

// 1-5 stars for the question (not the recording) that just ended, for the question-quality
// leaderboard. Unreleased: only admins see it until featureFlags.QUESTION_QUALITY_PUBLIC is on.
// The socket server rates its game.last_question_idx, so this needs no question id of its own.
function QuestionStarRating() {
  const socket = useRecoilValue(SOCKET);
  const authtoken = useRecoilValue(AUTHTOKEN);
  const profile = useRecoilValue(PROFILE);
  const [stars, setStars] = useState(0);
  const [hoverStars, setHoverStars] = useState(0);

  if (!canSeeQuestionQuality(profile)) return null;

  function rate(value) {
    setStars(value);
    if (socket) socket.emit("ratequestion", { auth: authtoken, rating: value });
  }

  return (
    <div className="game-rate-popup-box">
      <div className="game-rate-wrapper">
        <div className="game-rate-header">
          <div className="game-rate-header-title">
            {stars ? "Thanks! Rating saved." : "Rate this question"}
          </div>
        </div>
        <div className="game-rate-stars" onMouseLeave={() => setHoverStars(0)}>
          {[1, 2, 3, 4, 5].map(n => (
            <button
              key={n}
              type="button"
              className="game-rate-star"
              aria-label={n + " star" + (n === 1 ? "" : "s")}
              aria-pressed={stars === n}
              onMouseEnter={() => setHoverStars(n)}
              onClick={() => rate(n)}
            >
              {n <= (hoverStars || stars)
                ? <StarIcon style={{ color: "#F5C451" }}/>
                : <StarBorderIcon style={{ color: "lightgray" }}/>}
            </button>
          ))}
        </div>
      </div>
    </div>
  );
}

// HUMAN_READING_RATINGS_V1

function GameRatePopup({ target }) {
  const socket = useRecoilValue(SOCKET);
  const authtoken = useRecoilValue(AUTHTOKEN);

  const [savedVote, setSavedVote] = useState(null);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState("");
  const pendingRef = useRef(false);
  const timerRef = useRef(null);
  const attemptRef = useRef(0);

  useEffect(() => {
    return () => {
      attemptRef.current += 1;
      clearTimeout(timerRef.current);
    };
  }, []);

  function submitRating(vote) {
    if (!target || !socket || pendingRef.current) return;

    if (!socket.connected) {
      setError("Not connected. Please try again.");
      return;
    }

    pendingRef.current = true;
    setPending(true);
    setError("");

    const attempt = ++attemptRef.current;

    function finish(result) {
      if (attempt !== attemptRef.current) return;

      attemptRef.current += 1;
      clearTimeout(timerRef.current);

      pendingRef.current = false;
      setPending(false);

      if (
        result &&
        result.saved === true &&
        result.streamId === target.streamId &&
        result.vote === vote
      ) {
        setSavedVote(vote);
      } else {
        setError(
          result?.error || "Rating could not be confirmed. Try again."
        );
      }
    }

    timerRef.current = setTimeout(() => {
      finish({
        saved: false,
        error: "Rating confirmation timed out. Please try again."
      });
    }, 15000);

    socket.emit(
      "feedback",
      {
        auth: authtoken,
        ratingToken: target.ratingToken,
        vote: vote
      },
      finish
    );
  }

  if (!target) return null;

  return (
    <div id="game-rate-popup">
      <div className="game-rate-wrapper">
        <div className="game-rate-header">
          <div className="game-rate-header-title">
            {pending
              ? "Saving feedback..."
              : savedVote
                ? "Thank you! Feedback saved."
                : "How was that recording?"}
          </div>
        </div>

        <div className="game-rate-btn-wrapper">
          <button
            type="button"
            className="game-rate-btn"
            aria-label="Good recording"
            aria-pressed={savedVote === "good"}
            disabled={pending}
            onClick={() => submitRating("good")}
          >
            <ThumbUpIcon
              style={{
                color: savedVote === "good"
                  ? "#2e9d3a"
                  : "lightgray"
              }}
            />
          </button>

          <button
            type="button"
            className="game-rate-btn"
            aria-label="Poor recording"
            aria-pressed={savedVote === "bad"}
            disabled={pending}
            onClick={() => submitRating("bad")}
          >
            <ThumbDownIcon
              style={{
                color: savedVote === "bad"
                  ? "#d64545"
                  : "lightgray"
              }}
            />
          </button>
        </div>

        {error && (
          <div role="alert" style={{ color: "#d64545" }}>
            {error}
          </div>
        )}
      </div>
    </div>
  );
}

// player display w/ score in-game
function PlayerCard(props) {
  const profile = useRecoilValue(PROFILE);
  const username = profile["username"];
  return (
    <div
      className={
        "game-playercard-wrapper " +
        (props.name === username ? "game-playercard-self " : "") +
        (props.currentlyBuzzed ? "game-playercard-buzzed-outline " : "")
      }
    >
      <div class="game-playercard-username-wrapper">
        {props.name}
        {props.name === username && (
          <Tooltip
            // options
            title="This is you"
            position="top"
            trigger="mouseenter"
            unmountHTMLWhenHide="true"
          >
            <PersonIcon style={{ color: "blue", marginLeft: "0.25rem" }} />
          </Tooltip>
        )}
      </div>
      <div class="game-playercard-username-wrapper">
        {props.currentlyBuzzed && (
          <div class="game-playercard-buzzed-timer">
            {props.buzzTime}
            <div class="game-playercard-buzzed-divider"></div>
          </div>
        )}
        <div class="game-playercard-points">{props.points}</div>
      </div>
    </div>
  );
}

// player display w/ score post-game
function PostgamePlayerCard(props) {
  const profile = useRecoilValue(PROFILE);
  const username = profile["username"];

  return (
    <div className={"game-postgame-playercard-wrapper"}>
      <div
        className={
          "game-playercard-username-wrapper" +
          (props.name === username ? " game-postgame-color-blue" : "")
        }
      >
        {props.name}
        {props.name === username && (
          <Tooltip
            // options
            title="This is you"
            position="top"
            trigger="mouseenter"
            unmountHTMLWhenHide="true"
          >
            <PersonIcon style={{ color: "blue", marginLeft: "0.25rem" }} />
          </Tooltip>
        )}
      </div>
      <div class="game-playercard-username-wrapper">
        <div class="game-playercard-points">{props.points}</div>
      </div>
    </div>
  );
}

// teamcard wrapping playercards
function TeamCard(props) {
  const setScreen = useSetRecoilState(SCREEN);
  const setPlayScreen = useSetRecoilState(PLAY_SCREEN);
  const socket = useRecoilValue(SOCKET);
  const authtoken = useRecoilValue(AUTHTOKEN);
  if (props.points[0] === undefined) {
    const pointsArray = [];
    for (const key in props.points) {
      pointsArray.push([key, props.points[key]]);
    }
    return (
      <div
        className={
          "game-team-wrapper " +
          (props.color === "red" ? "game-team-red " : "") +
          (props.color === "yellow" ? "game-team-yellow " : "") +
          (props.color === "standings" ? "game-team-standings " : "")
        }
      >
        <div class="game-team-title">Scoreboard</div>
        <div class="game-team-body">
          {pointsArray.map(([uname, pts]) => (
            <PlayerCard
              name={uname}
              points={pts}
              currentlyBuzzed={props.buzzer === uname}
              buzzTime={props.buzzTime}
            />
          ))}
        </div>
        <KeybindControlsInstructions/>
        <div
          onClick={() => {
            socket.emit("leavelobby", {
              auth: authtoken
            });
            setPlayScreen("home");
            setScreen(3);
          }}
          class="game-quitbtn"
        >
          Quit
        </div>
      </div>
    );
  } else {
    const pointsArray1 = [];
    let team1pts = 0;
    let team2pts = 0;
    for (const key in props.points[0]) {
      pointsArray1.push([key, props.points[0][key]]);
      team1pts += props.points[0][key];
    }
    const pointsArray2 = [];
    for (const key in props.points[1]) {
      pointsArray2.push([key, props.points[1][key]]);
      team2pts += props.points[1][key];
    }
    return (
      <div
        className={
          "game-team-wrapper " +
          (props.color === "red" ? "game-team-red " : "") +
          (props.color === "yellow" ? "game-team-yellow " : "") +
          (props.color === "standings" ? "game-team-standings " : "")
        }
      >
        <div class="game-team-title">Scoreboard</div>
        <div class="game-team-body">
          <div>
            Team 1 - {team1pts}
            {pointsArray1.map(([uname, pts]) => (
              <PlayerCard
                name={uname}
                points={pts}
                currentlyBuzzed={props.buzzer === uname}
                buzzTime={props.buzzTime}
              />
            ))}
          </div>
          <div>
            Team 2 - {team2pts}
            {pointsArray2.map(([uname, pts]) => (
              <PlayerCard
                name={uname}
                points={pts}
                currentlyBuzzed={props.buzzer === uname}
                buzzTime={props.buzzTime}
              />
            ))}
          </div>
        </div>
        <KeybindControlsInstructions/>
        <div
          onClick={() => {
            socket.emit("leavelobby", {
              auth: authtoken
            });
            setPlayScreen("home");
            setScreen(3);
          }}
          class="game-quitbtn"
        >
          Quit
        </div>
      </div>
    );
  }
}

function QuestionTransition({ transition, finalScore }) {
  if (!transition) return null;

  const color =
    TRANSITION_CATEGORY_COLORS[transition.next_category] ||
    "#6287f7";

  const heading = transition.final_question
    ? "Game complete!"
    : transition.first_question
      ? "Get ready for your first question"
      : "Moving to the next question";

  const remaining = Math.max(
    0,
    Math.ceil(Number(transition.remaining) || 0)
  );

  const progress = Math.max(
    0,
    Math.min(
      100,
      Number(transition.remaining) /
        Math.max(1, transition.duration) * 100
    )
  );

  return (
    <div
      className="game-question-transition"
      style={{ "--transition-color": color }}
    >
      <div className="game-transition-eyebrow">
        {transition.final_question
          ? "FINAL QUESTION"
          : `ROUND ${transition.next_round} · QUESTION ${transition.next_question}`}
      </div>

      <div
        className="game-transition-heading"
        role="status"
      >
        {heading}
      </div>

      {transition.final_question && finalScore != null && (
        <div className="game-transition-category">
          Final score: {finalScore} points
        </div>
      )}

      {transition.next_category && (
        <div className="game-transition-category">
          {transition.next_modality === "audio"
            ? "Audio Trivia — "
            : transition.next_modality === "text"
              ? "Text Trivia — "
              : ""}
          {transition.next_dataset === "jeopardy"
            ? transition.next_category
            : getCategoryLabel(transition.next_category)}
        </div>
      )}

      {transition.waiting_for_audio ? (
        <div className="game-transition-waiting">
          Preparing the next audio clip...
        </div>
      ) : (
        <>
          <div className="game-transition-countdown">
            {remaining}
          </div>

          <div className="game-transition-progress">
            <div
              className="game-transition-progress-fill"
              style={{ width: progress + "%" }}
            />
          </div>

          <div className="game-transition-description">
            {transition.final_question
              ? "Preparing your game results..."
              : "Get ready to listen."}
          </div>
        </>
      )}

      <div className="game-transition-disabled-note">
        {transition.final_question
          ? "All questions completed."
          : "Buzzing is paused until the next question begins."}
      </div>
    </div>
  );
}

// game hook
function Game() {
  const profile = useRecoilValue(PROFILE);
  const username = profile["username"];
  const [state, setState] = useReducer(
    (state, newState) => ({ ...state, ...newState }),
    {
      round: 0,
      question: 0,
      buzzer: "",
      username: username,
      questionTime: 0,
      buzzTime: 0,
      gapTime: 0,
      transition: null,
      inGame: true,
      answerText: "",
      prevAnswers: [],
      // Canonical answer for the question that just ended, sent by the server for the whole gap.
      correctAnswer: "",
      socket: useRecoilValue(SOCKET),
      points: new Map([[username, 0]]),
      lobby: useRecoilValue(LOBBY_CODE),
    }
  );
    
  // Headset / media-key handlers (play, pause, mute) are registered in AnswerBox, where they buzz.
  // They used to be set to no-ops here during render, ~10x a second, which overwrote them.

  const authtoken = useRecoilValue(AUTHTOKEN);
  const [gameScreen, setGameScreen] = useState("ingame");
  const setScreen = useSetRecoilState(SCREEN);
  const setPlayScreen = useSetRecoilState(PLAY_SCREEN);
  const gameSettings = useRecoilValue(GAMESETTINGS);
  // console.log(gameSettings);
  const [totalTime, setTotalTime] = useState(40);
  // A REF, not state. gameStateListener is registered once (see the socket effect's deps), so it
  // closes over whatever this was on the first render forever. As state, `totalTimeBeenSet` was
  // therefore permanently false inside the listener, so setTotalTime(data[3]) ran on EVERY
  // gamestate tick — ~10 times a second — and `totalTime` tracked the time REMAINING instead of
  // the question's total. That made the question progress bar's own denominator shrink with the
  // numerator, so its blue segment sat near 100% and never visibly drained. The gap bar was
  // unaffected because it divides by gameSettings.gap_time, which is stable — which is exactly
  // why one timer worked and the other did not.
  const totalTimeSetRef = useRef(false);
  const [showConffeti, setShowConfetti] = useState(false);

  const { width, height } = useWindowSize();

  // for HLS
  const [token, setToken] = useState("");
  const [rid, setRid] = useState("");
  const currentRatingTargetRef = useRef(null);
  const [ratingTarget, setRatingTarget] = useState(null);

  const [classifiable, setClassifiable] = useState(true);
  // Question mode, per question, from the server's hlsupdate. In the read-aloud modes the prompt is
  // spoken before the clip and its text stays hidden until the question ends.
  const [showText, setShowText] = useState(true);
  const [reader, setReader] = useState(null);
  const [questionModality, setQuestionModality] = useState(null);
  const [questionTranscript, setQuestionTranscript] = useState("");
  const [questionCategory, setQuestionCategory] = useState(null);
  const [questionDataset, setQuestionDataset] = useState(null);

  const [announcementsEnabled, setAnnouncementsEnabled] = useState(() => {
    try {
      return window.localStorage.getItem(
        "earudite_transition_announcements"
      ) !== "off";
    } catch (e) {
      return true;
    }
  });

  const announcedTransitionRef = useRef(null);
  const announcementTimerRef = useRef(null);
  const announcementStartRef = useRef(null);
  const announcementGenerationRef = useRef(0);

  const questionPlaybackBlockedRef = useRef(true);

  function blockQuestionPlayback() {
    questionPlaybackBlockedRef.current = true;

    const video = document.getElementById("hls");

    if (video) {
      video.muted = true;
      video.pause();
    }
  }

  function unblockQuestionPlayback() {
    questionPlaybackBlockedRef.current = false;

    const video = document.getElementById("hls");

    if (video) {
      video.muted = false;
    }
  }

  const personalScore = Array.isArray(state.points)
    ? state.points.find(
        team => team && Object.prototype.hasOwnProperty.call(team, username)
      )?.[username]
    : state.points?.[username];

  const transitionId = state.transition
    ? state.transition.id
    : null;

  function cancelAnnouncement() {
    announcementGenerationRef.current += 1;
    if (announcementStartRef.current !== null) {
      clearTimeout(announcementStartRef.current);
      announcementStartRef.current = null;
    }

    if (announcementTimerRef.current !== null) {
      clearTimeout(announcementTimerRef.current);
      announcementTimerRef.current = null;
    }

    if ("speechSynthesis" in window) {
      window.speechSynthesis.cancel();
    }
  }

  function toggleAnnouncements() {
    const enabled = !announcementsEnabled;

    setAnnouncementsEnabled(enabled);

    try {
      window.localStorage.setItem(
        "earudite_transition_announcements",
        enabled ? "on" : "off"
      );
    } catch (e) {
      // Preference remains available for this session.
    }

    if (!enabled) cancelAnnouncement();
  }

  useEffect(() => {
    if (!transitionId) {
      cancelAnnouncement();
      return;
    }

    // Question audio must remain silent throughout feedback,
    // even when spoken announcements are disabled.
    blockQuestionPlayback();

    if (!announcementsEnabled) return;

    if (!("speechSynthesis" in window)) return;
    if (!("SpeechSynthesisUtterance" in window)) return;

    if (announcedTransitionRef.current === transitionId) return;

    // Do not start an announcement when joining a gap late
    // or when a custom lobby has a very short gap.
    const remaining = Number(state.transition.remaining);

    if (remaining < 3.5) return;

    announcedTransitionRef.current = transitionId;

    const parts = [];

    const canonical = String(state.correctAnswer || "").trim();
    const submitted = String(lastSubmittedAnswer || "").trim();

    if (state.transition.first_question) {
      parts.push("Get ready for your first question.");
    } else {
      if (lastAnswerEvaluationFailed) {
        parts.push(
          "Your answer could not be evaluated. No points were deducted."
        );
      } else if (lastBuzzTimedOut && !submitted) {
        parts.push("Time is up.");
      } else if (submitted) {
        if (lastAnswerCorrect === true) {
          parts.push("Your answer is correct.");
        } else {
          if (lastAnswerCorrect === false) {
            parts.push("Incorrect.");
          }

          parts.push(`Your submitted answer was ${submitted}.`);
        }
      } else {
        parts.push("No answer submitted.");
      }

      if (canonical) {
        if (submitted && lastAnswerCorrect === true) {
          parts.push(`The answer is ${canonical}.`);
        } else {
          parts.push(`The correct answer is ${canonical}.`);
        }
      }

      if (state.transition.final_question) {
        parts.push("Game over.");

        if (Number.isFinite(personalScore)) {
          parts.push(
            `Your final score is ${personalScore} points.`
          );
        }
      } else {
        parts.push(
          `Moving to question ${state.transition.next_question}.`
        );
      }
    }

    if (
      state.transition.next_dataset !== "jeopardy" &&
      state.transition.next_category &&
      (
        state.transition.first_question ||
        state.transition.category_changed
      )
    ) {
      parts.push(
        `${
          state.transition.next_modality === "audio"
            ? "Audio Trivia. "
            : state.transition.next_modality === "text"
              ? "Text Trivia. "
              : ""
        }Category: ${getCategoryLabel(state.transition.next_category)}.`
      );
    }

    const fullMessage = parts.join(" ");

    const wordCount = fullMessage.trim().split(/\s+/).length;
    const estimatedSeconds = wordCount / 2.3 + 1.5;

    // Short custom-lobby gaps cannot accommodate
    // the complete answer reveal.
    const shortMessage = state.transition.final_question
      ? Number.isFinite(personalScore)
        ? `Game over. Your score is ${personalScore} points.`
        : "Game over."
      : state.transition.first_question
        ? "Get ready."
        : "Moving to the next question.";

    const completionDriven =
      state.transition.speech_completion === true;

    const message = completionDriven ||
      estimatedSeconds <= remaining
      ? fullMessage
      : shortMessage;

    const generation =
      ++announcementGenerationRef.current;

    const reportCompletion = () => {
      if (
        generation !== announcementGenerationRef.current
      ) return;

      if (completionDriven) {
        state.socket.emit("spokenfeedbackcomplete", {
          auth: authtokenRef.current,
          gamecode: state.lobby,
          transition_id: transitionId
        });
      }
    };

    // Give AnswerBox time to suspend its ASR processing.
    announcementStartRef.current = setTimeout(() => {
      announcementStartRef.current = null;

      const utterance = new SpeechSynthesisUtterance(message);

      utterance.lang = "en-US";
      utterance.rate = 1.05;
      utterance.pitch = 1;
      utterance.volume = 0.85;

      utterance.onend = () => {
        if (
          generation !== announcementGenerationRef.current
        ) return;

        if (announcementTimerRef.current !== null) {
          clearTimeout(announcementTimerRef.current);
          announcementTimerRef.current = null;
        }

        reportCompletion();
      };

      window.speechSynthesis.speak(utterance);

      // Reserve approximately one second of silence before
      // the next question begins.
      announcementTimerRef.current = setTimeout(() => {
        announcementGenerationRef.current += 1;
        window.speechSynthesis.cancel();
        announcementTimerRef.current = null;
      }, Math.max(0, remaining * 1000 - 1200));

    }, 200);

    return () => {
      cancelAnnouncement();
    };

    // Run once per transition, not on every countdown update.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [transitionId, announcementsEnabled]);

  // URLS
  const urls = useRecoilValue(URLS);

  // ANSWER BOX
  const [answerText, setAnswerText] = useState("");
  const [lastSubmittedAnswer, setLastSubmittedAnswer] = useState("");
  const [lastAnswerCorrect, setLastAnswerCorrect] = useState(null);
  const [
    lastAnswerEvaluationFailed,
    setLastAnswerEvaluationFailed
  ] = useState(false);
  // True when this player's buzz expired before they sent anything.
  const [lastBuzzTimedOut, setLastBuzzTimedOut] = useState(false);

  // The socket listeners are registered ONCE (see the effect below). These refs give them current
  // values without putting those values in the effect's dependency list. Declared here, ahead of
  // that effect, so the reference order reads correctly.
  const stateRef = useRef(state);
  const gameSettingsRef = useRef(gameSettings);
  const usernameRef = useRef(username);
  const authtokenRef = useRef(authtoken);
  useEffect(() => { authtokenRef.current = authtoken; }, [authtoken]);
  useEffect(() => { stateRef.current = state; }, [state]);
  useEffect(() => { gameSettingsRef.current = gameSettings; }, [gameSettings]);
  useEffect(() => { usernameRef.current = username; }, [username]);

  // The reveal panel describes one question. Clear it when the next one starts, otherwise the
  // previous question's "Your answer" lingers through the whole of the next question.
  // Answer feedback is cleared by hlsListener when
  // the next question actually begins. Preserve it
  // throughout the server-controlled transition.

  useEffect(() => {
    const buzzerListener = (data) => {
      // Guard the pause: if the <video> is momentarily absent this used to throw, and the
      // setState below — the line that actually puts the UI into the buzzed-in state — never ran.
      var video = document.getElementById("hls");
      if (video) video.pause();
      setState({ buzzer: data });
    };

    const gameStateListener = (data) => {
      const transition = data[10];

      if (
        data[0] === false ||
        (transition && !transition.first_question)
      ) {
        const target = currentRatingTargetRef.current;

        if (target) {
          currentRatingTargetRef.current = null;
          setRatingTarget(target);
        }
      }

      // Stop the previous question immediately during feedback.
      if (data[10] || data[0] === false) {
        blockQuestionPlayback();
      }

      if (data[0] === false) {
        setGameScreen("postgame");
      }
      if (!totalTimeSetRef.current) {
        totalTimeSetRef.current = true;
        setTotalTime(data[3]);
      }
      setState({
        inGame: data[0],
        round: data[1],
        question: data[2],
        questionTime: data[3].toFixed(1), // rounds to nearest tenth
        buzzTime: data[4].toFixed(1),
        gapTime: data[5].toFixed(1),
        buzzer: data[6],
        points: data[7],
        prevAnswers: data[8] || [],
        correctAnswer: data[9] || "",
        transition: data[10] || null,
      });
    };

    // These two are broadcast to the entire room. Only adopt the verdict when it is about this
    // player — otherwise another player answering flipped your "Correct answer" line.
    const isMine = (data) => !data || !data.username || data.username === usernameRef.current;

    const answeredIncorrectlyListener = (data) => {
      var video = document.getElementById("hls");
      if (
        video &&
        !questionPlaybackBlockedRef.current &&
        !stateRef.current.transition &&
        stateRef.current.questionTime >
          gameSettingsRef.current['post_buzz_time']
      ) {
        video.play().catch(() => {});
      }
      if (isMine(data)) {

        if (data && data.evaluationFailed === true) {
          setLastAnswerCorrect(null);
          setLastAnswerEvaluationFailed(true);
          setLastBuzzTimedOut(false);
        } else {
          setLastAnswerEvaluationFailed(false);
          setLastAnswerCorrect(false);
          if (data && data.timedOut) setLastBuzzTimedOut(true);
        }

      }
    };

    const answeredCorrectlyListener = (data) => {
      if (isMine(data)) {
        setLastAnswerEvaluationFailed(false);
        setLastAnswerCorrect(true);
        setLastBuzzTimedOut(false);
      }
    };

    const hlsListener = (data) => {
      // Clear the previous recording's rating target
      // when a new question stream arrives.
      setRatingTarget(null);
      cancelAnnouncement();

      currentRatingTargetRef.current = (
        data.reader === "human" &&
        typeof data.ratingToken === "string" &&
        data.ratingToken &&
        data.rid
      ) ? {
        streamId: data.rid,
        ratingToken: data.ratingToken
      } : null;



      // Keep the old recording paused until HLS loads
      // the recording for the new question.
      const video = document.getElementById("hls");

      if (video) {
        delete video.dataset.rq1LoadedStreamId;
        video.pause();
      }

      unblockQuestionPlayback();
      var div = document.getElementById("transcript-box");
      if (div) div.textContent = "";
      lastCueRef.current = "";
      // console.log(data["token"]);
      // console.log(data["rid"]);
      setToken(data["token"]);
      setRid(data["rid"]);
      setClassifiable(data["classifiable"]);
      setShowText(data["show_text"] !== false);
      setReader(data["reader"] || null);

      setQuestionModality(
        ["audio", "text"].includes(data["modality"])
          ? data["modality"]
          : null
      );

      setQuestionTranscript(
        typeof data["transcript"] === "string"
          ? data["transcript"]
          : ""
      );
      setQuestionCategory(data["category"] || null);
      setQuestionDataset(data["dataset"] || null);
      setAnswerText("");
      setLastSubmittedAnswer("");
      setLastAnswerCorrect(null);
      setLastAnswerEvaluationFailed(false);
      setLastBuzzTimedOut(false);
      totalTimeSetRef.current = false;
    };

    const hlsPlayListener = (data) => {
      const video = document.getElementById("hls");

      if (video && !questionPlaybackBlockedRef.current) {
        video.play().catch(() => {});
      }
    };

    // Socket.IO reconnects on its own after any blip (backgrounded tab, network hiccup, laptop
    // lid), but the new connection is not in the game room, so gamestate and buzz events stop
    // arriving and the game looks frozen. Ask the server to put this connection back in.
    const reconnectListener = () => {
      state.socket.emit("rejoin", { auth: authtokenRef.current });
    };

    state.socket.on("connect", reconnectListener);
    state.socket.on("buzzed", buzzerListener);
    state.socket.on("gamestate", gameStateListener);
    state.socket.on("answeredincorrectly", answeredIncorrectlyListener);
    state.socket.on("answeredcorrectly", answeredCorrectlyListener);
    state.socket.on("hlsupdate", hlsListener);
    state.socket.on("hlsplay", hlsPlayListener);

    return function cleanSockets() {
      state.socket.off("connect", reconnectListener);
      state.socket.off("buzzed", buzzerListener);
      state.socket.off("gamestate", gameStateListener);
      state.socket.off("answeredincorrectly", answeredIncorrectlyListener);
      state.socket.off("answeredcorrectly", answeredCorrectlyListener);
      state.socket.off("hlsupdate", hlsListener);
      state.socket.off("hlsplay", hlsPlayListener);
    };
    // Registered once per socket. This effect previously had NO dependency array, so it tore down
    // and re-attached all six handlers on every single render — and the server emits gamestate
    // roughly ten times a second, so that was ~10 full re-registrations per second for the whole
    // game, on top of leaking two <video> listeners each time (they were added here but only ever
    // removed by the socket cleanup, which did not cover them). The accumulated listeners and
    // churn are what made the page progressively less responsive to a Buzz click.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [state.socket]);

  // The media-session hooks belong to the <video>, not to the socket, and need their own cleanup.
  useEffect(() => {
    const video = document.getElementById("hls");
    if (!video) return;
    const onPlay = () => {
      if (questionPlaybackBlockedRef.current) {
        video.muted = true;
        video.pause();
        return;
      }

      if (navigator.mediaSession) {
        navigator.mediaSession.playbackState = "playing";
      }
    };

    const onPause = () => {
      if (navigator.mediaSession) {
        navigator.mediaSession.playbackState = "paused";
      }
    };
    video.addEventListener("play", onPlay);
    video.addEventListener("playing", onPlay);
    video.addEventListener("pause", onPause);
    return () => {
      video.removeEventListener("play", onPlay);
      video.removeEventListener("playing", onPlay);
      video.removeEventListener("pause", onPause);
    };
  }, []);

  //Confetti
  const [prevState, setPrevState] = useState(state);
  useEffect(() => {
    if (prevState.points[username] < state.points[username]) {
      setShowConfetti(true);
      setTimeout(() => {
        setShowConfetti(false);
      }, 5000);
    }
    setPrevState(state);
  }, [username, state, prevState.points]);

  // const [hls, isParsed] =
  useTrackedQuestion({
    backend_url: urls["HLS"] + "/hls",
    recording_id: rid,
    token: token,
    header: "x-gostreamer-token",
    mediaId: "hls",
    listeners: {
      seeking: false,
    },
  });

  // Last cue rendered into the transcript box, so a repeated cuechange does not duplicate it.
  const lastCueRef = useRef("");


  // Attach cuechange listeners via addtrack so they survive hls.js detach/reattach
  // between questions. useQuestion's loadedmetadata approach is removed on pause,
  // breaking text display for question 2+.
  useEffect(() => {
    const video = document.getElementById("hls");
    if (!video) return;

    function onCueChange(e) {
      const raw = e.currentTarget?.activeCues?.[0]?.text;
      if (!raw) return;
      const div = document.getElementById("transcript-box");
      if (!div) return;
      // Strip WebVTT markup ("<v Speaker 0>", <b>, <i>, timestamps). innerHTML used to hide these
      // by parsing them as unknown elements; textContent would print them verbatim.
      const cue = raw.replace(/<[^>]*>/g, "").trim();
      if (!cue) return;
      // Dedupe against the whole previous cue. The old check split on spaces and compared only
      // the final word, so any multi-word cue slipped through and was appended repeatedly.
      if (cue === lastCueRef.current) return;
      lastCueRef.current = cue;
      // textContent, not innerHTML: cue text is dataset content, and 687 of the sound-captioning
      // prompts contain bracketed answer-format examples. The box is white-space: pre-wrap, so
      // the newlines inside a multi-line cue render as real line breaks.
      div.textContent = div.textContent ? div.textContent + "\n" + cue : cue;
    }

    function onAddTrack(e) {
      e.track.mode = "showing";
      e.track.addEventListener("cuechange", onCueChange);
    }

    video.textTracks.addEventListener("addtrack", onAddTrack);
    return () => video.textTracks.removeEventListener("addtrack", onAddTrack);
  }, []);

  function buzz(playback = null) {
    if (stateRef.current.transition) return;

    state.socket.emit("buzz", {
      auth: authtoken,
      playback: playback ? {
        ...playback,
        streamId: rid || null,
        round: stateRef.current.round,
        question: stateRef.current.question,
      } : null,
    });
  }

  function answer(txt, asrMetadata = null) {
    // console.log("answered",txt);
    setLastSubmittedAnswer(txt);

    const payload = {
      auth: authtoken,
      answer: txt,
    };

    if (
      asrMetadata &&
      typeof asrMetadata.rawASRTranscript === "string" &&
      ["web_speech", "local_whisper"].includes(asrMetadata.asrSource)
    ) {
      payload.rawASRTranscript = asrMetadata.rawASRTranscript;
      payload.asrSource = asrMetadata.asrSource;
    }

    // n-best transcripts of a spoken answer, for the DAN answer judge (see AnswerBox.voiceAlternatives)
    if (asrMetadata && Array.isArray(asrMetadata.alternatives) && asrMetadata.alternatives.length) {
      payload.alternatives = asrMetadata.alternatives;
    }

    state.socket.emit("answer", payload);
  }

  function leavePostgame() {
    stopSystemSpeech();

    state.socket.emit("leavelobby", {
      auth: authtoken
    });

    setPostgameVoiceAllowed(false);
    setPlayScreen("home");
    setScreen(3);
  }

  function replayGame(autoStart) {
    requestReplay(gameSettings, autoStart);
    leavePostgame();
  }

  function announcePostgameHelp() {
    speakSystemMessage(
      "Your game is complete. " +
      "Say play again to start another Quick Play game, " +
      "change category or change mode to customize your next game, " +
      "my score to hear your final score, " +
      "or back to home to return to the play menu."
    );
  }

  function announcePostgameScore() {
    if (Number.isFinite(personalScore)) {
      speakSystemMessage(
        `Your final score is ${personalScore} points.`
      );
    } else {
      speakSystemMessage(
        "Your final score is not available."
      );
    }
  }

  useEffect(() => {
    const finished = gameScreen === "postgame";

    setPostgameVoiceAllowed(finished);

    let instructionTimer = null;
    let voiceNavigationEnabled = false;

    try {
      voiceNavigationEnabled =
        window.localStorage.getItem(
          "earudite_voice_nav_enabled"
        ) === "1";
    } catch (e) {
      // Do not assume microphone permission.
    }

    if (
      finished &&
      announcementsEnabled &&
      voiceNavigationEnabled
    ) {
      instructionTimer = setTimeout(() => {
        speakSystemMessage(
          "You can say play again to start another game, " +
          "change category or change mode to customize your next game, " +
          "my score to hear your final score, " +
          "or back to home to return to the play menu."
        );
      }, 800);
    }

    return () => {
      clearTimeout(instructionTimer);

      setPostgameVoiceAllowed(false);

      if (finished) stopSystemSpeech();
    };

    // Announce instructions once when entering postgame.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [gameScreen]);

  useVoiceCommands(
    "game.postgame",
    gameScreen === "postgame"
      ? [
          {
            id: "postgame.replay",
            label: "Play again",
            phrases: [
              "play again",
              "another game",
              "replay",
              "new game"
            ],
            run: () => replayGame(true)
          },
          {
            id: "postgame.configure",
            label: "Change game settings",
            phrases: [
              "change category",
              "change mode",
              "change trivia mode",
              "change audio category",
              "change text category",
              "change format",
              "change question format",
              "change game settings",
              "different category"
            ],
            run: () => replayGame(false)
          },
          {
            id: "postgame.score",
            label: "My score",
            phrases: [
              "my score",
              "final score",
              "repeat score",
              "what is my score"
            ],
            run: announcePostgameScore
          },
          {
            id: "postgame.home",
            label: "Back to home",
            phrases: [
              "back to home",
              "go home",
              "back to play",
              "return to play",
              "exit game"
            ],
            run: leavePostgame
          },
          {
            id: "postgame.help",
            label: "Postgame help",
            phrases: [
              "help",
              "what can i say",
              "list commands",
              "voice help"
            ],
            run: announcePostgameHelp
          }
        ]
      : []
  );

  if (gameScreen === "ingame") {
    return (
      <React.Fragment>
        {showConffeti && <Confetti width={width} height={height} />}
        <div class="game1-big-white-panel-wrapper">
          <div>
            <div>
              <video id="hls" controls hidden></video>
            </div>
          </div>

          {state.transition &&
            !state.transition.first_question && (
              <div className="game-rate-stack">
                {ratingTarget && (
                  <GameRatePopup
                    key={ratingTarget.streamId}
                    target={ratingTarget}
                  />
                )}
                <QuestionStarRating key={state.round + ":" + state.question}/>
              </div>
          )}

          <div class="game1-big-white-panel">
            <div class="game1-content-wrapper">
              <div class="game-content-wrapper">
                <div class="game-header-wrapper">
                  <div class="game-header-rq">
                    R: {state.round} / Q: {state.question}
                  </div>

                  {state.transition && (
                    <div className="game-header-time">
                      <span style={{
                        color: "#6287f7",
                        fontWeight: 600,
                        fontSize: "0.95rem"
                      }}>
                        Between questions
                      </span>
                    </div>
                  )}

                  {!state.transition && (
                    <div class="game-header-time">
                      <div class="game-header-time-sep">
                        {state.questionTime}s
                      </div>
                      <div style={{ width: "21rem" }}>
                        {(() => {
                          // questionTime arrives as a string (data[3].toFixed(1)), so coerce
                          // before any arithmetic that isn't already doing it implicitly.
                          const remaining = Number(state.questionTime);
                          const postBuzz = gameSettings.post_buzz_time;
                          // Both denominators can legitimately reach zero — post_buzz_time is a
                          // lobby slider that goes down to 0, and totalTime equals it on a very
                          // short question. Dividing there produced Infinity/NaN and the bar
                          // rendered blank, so clamp to 1 and let the segment simply sit empty.
                          const readSpan = Math.max(1, totalTime - postBuzz);
                          const buzzSpan = Math.max(1, postBuzz);
                          const readPct = Math.round((readSpan / Math.max(1, totalTime)) * 100);
                          const pct = (v) => Math.max(0, Math.min(100, Math.round(v)));
                          return (
                            <StackedProgressBar
                              barData={[
                                { width: 100 - readPct, color: ProgressBarVariant.red },
                                { width: readPct, color: ProgressBarVariant.blue },
                              ]}
                              progressData={[
                                pct((Math.min(remaining, postBuzz) / buzzSpan) * 100),
                                pct(((remaining - postBuzz) / readSpan) * 100),
                              ]}
                              striped={true}
                              animated={true}
                            ></StackedProgressBar>
                          );
                        })()}
                      </div>
                    </div>
                  )}
                </div>

                {questionCategory && !state.transition && (
                  <div style={{
                    margin: "10px 0",
                    padding: "10px 14px",
                    backgroundColor: "#eef2ff",
                    borderLeft: "4px solid #6287f7",
                    borderRadius: "6px",
                    color: "#344675",
                    fontSize: "14px",
                    lineHeight: 1.5
                  }}>
                    <span style={{ fontWeight: 600 }}>
                      {questionModality === "audio"
                        ? "Audio Trivia"
                        : questionModality === "text"
                          ? "Text Trivia"
                          : "Category"}
                      :
                    </span>{" "}
                    {questionDataset === "jeopardy"
                      ? questionCategory
                      : getCategoryLabel(questionCategory)}
                  </div>
                )}

                {/* Read-aloud modes: the cues still land in #transcript-box (so the prompt is there to
                    reveal once the question ends), it is just not shown while the question runs. */}
                {!state.transition && !showText && !state.correctAnswer && (
                  <div className="game-transcriptbox game-readaloud-note">
                    <VolumeUpIcon style={{ verticalAlign: "middle", marginRight: "0.4rem" }} />
                    Listen: this question is read aloud
                    {reader === "human" ? " by a person" : reader === "tts" ? " by a computer voice" : ""}
                    , then the clip plays.
                  </div>
                )}
                {questionModality && !state.transition && (
                  <div
                    className={
                      "game-transcriptbox " +
                      (state.buzzer !== "" ? "game-buzzedin-blur" : "")
                    }
                    style={{
                      whiteSpace: "pre-wrap",
                      overflowWrap: "anywhere",
                      height: "auto",
                      maxHeight: "35vh",
                      overflowY: "auto",
                      flexShrink: 0,
                      lineHeight: 1.6
                    }}
                  >
                    {questionTranscript}
                  </div>
                )}

                <div
                  class="game-transcriptbox"
                  id="transcript-box"
                  style={
                    questionModality ||
                    state.transition ||
                    (!showText && !state.correctAnswer)
                      ? { display: "none" }
                      : undefined
                  }
                  className={
                    "game-transcriptbox " +
                    (state.buzzer !== "" ? "game-buzzedin-blur" : "")
                  }
                ></div>

                {/* Shown for the whole gap after each question, directly above the buzz/answer box —
                    that is where the player is already looking, so the reveal sits in the middle
                    column instead of the standings sidebar. It is driven by the server's
                    canonical answer (gamestate data[9]) rather than by whether this player happened
                    to answer, so the reveal appears every time the countdown ends — including for
                    players who never buzzed. "Your answer" is the only part that depends on having
                    submitted something. */}
                {(
                  state.correctAnswer ||
                  lastSubmittedAnswer ||
                  lastBuzzTimedOut ||
                  lastAnswerEvaluationFailed
                ) && (
                  <div className="game-submitted-answer-panel">
                    {lastAnswerEvaluationFailed && (
                      <div
                        className="game-submitted-answer-row"
                        role="status"
                        aria-live="polite"
                      >
                        <span className="game-submitted-answer-text">
                          Answer could not be evaluated.
                          No points were deducted.
                        </span>
                      </div>
                    )}
                    {lastBuzzTimedOut && !lastSubmittedAnswer && (
                      <div className="game-submitted-answer-row">
                        <span className="game-submitted-answer-label">Your answer:</span>
                        <span className="game-submitted-answer-text">
                          Buzz timed out — no answer sent
                        </span>
                      </div>
                    )}
                    {lastSubmittedAnswer && (
                      <div className="game-submitted-answer-row">
                        <span className="game-submitted-answer-label">Your answer:</span>
                        <span className="game-submitted-answer-text">{lastSubmittedAnswer}</span>
                        {lastAnswerCorrect === true && (
                          <CheckIcon style={{ color: "#2e9d3a" }} />
                        )}
                        {lastAnswerCorrect === false &&
                          !lastAnswerEvaluationFailed && (
                            <CloseIcon style={{ color: "#d64545" }} />
                          )}
                      </div>
                    )}
                    {(() => {
                      // Never echo the player's own text here: answers are judged by fuzzy match, so
                      // a "correct" answer is often only a partial of the real one.
                      const canonical =
                        state.correctAnswer ||
                        ([...state.prevAnswers].reverse().find(([, correct]) => correct) || [])[0];
                      if (!canonical) return null;
                      return (
                        <div className="game-submitted-answer-row">
                          <span className="game-submitted-answer-label">Correct answer:</span>
                          <span className="game-submitted-answer-text">{canonical}</span>
                        </div>
                      );
                    })()}
                  </div>
                )}

                {!Array.isArray(state.points) &&
                  Object.keys(state.points || {}).length === 1 &&
                  Object.prototype.hasOwnProperty.call(
                    state.points || {}, username
                  ) &&
                  lastAnswerCorrect !== null &&
                  !lastAnswerEvaluationFailed &&
                  !lastBuzzTimedOut &&
                  !state.buzzer &&
                  !state.transition?.final_question &&
                  !state.transition?.first_question && (
                    <div style={{
                      display: "flex",
                      justifyContent: "center",
                      margin: "12px 0"
                    }}>
                      <button
                        type="button"
                        style={{
                          padding: "10px 24px",
                          borderRadius: "8px",
                          cursor: "pointer",
                          fontWeight: 600
                        }}
                        onClick={() => {
                          state.socket.emit("next_question", {
                            auth: authtoken,
                            round: state.round,
                            question: state.question,
                            inTransition: !!state.transition
                          });
                        }}
                      >
                        Next Question →
                      </button>
                    </div>
                )}

                {state.transition && (
                  <>
                    <QuestionTransition
                      transition={state.transition}
                      finalScore={personalScore}
                    />

                    {"speechSynthesis" in window && (
                      <div className="game-announcement-preference">
                        <label>
                          <input
                            type="checkbox"
                            checked={announcementsEnabled}
                            onChange={toggleAnnouncements}
                          />
                          Spoken game feedback
                        </label>
                      </div>
                    )}
                  </>
                )}

                <div
                  className="game-menubox"
                  style={state.transition
                    ? { display: "none" }
                    : undefined}
                >
                  <AnswerBox
                    retryAuth={authtoken}
                    buzz={buzz}
                    transitionActive={!!state.transition}
                    buzzer={state.buzzer}
                    submit={answer}
                    questionTime={state.questionTime}
                    state={state}
                    classifiable={classifiable}
                    answer={answerText}
                    setAnswer={setAnswerText}
                    question={state.question}
                  />
                </div>
              </div>
            </div>
          </div>
          <div class="game-right-wrapper">
            <TeamCard
              color="standings"
              points={state.points}
              buzzer={state.buzzer}
              buzzTime={state.buzzTime}
            />
          </div>
        </div>
      </React.Fragment>
    );
  } else {
    if (state.points[0] === undefined) {
      const pointsArray = [];

      for (const key in state.points) {
        pointsArray.push([key, state.points[key]]);
      }

      return (
        <div class="big-white-panel-wrapper">
          <div className="game-rate-stack">
            <GameRatePopup
              key={ratingTarget?.streamId || "no-rating"}
              target={ratingTarget}
            />
            <QuestionStarRating key="final"/>
          </div>
          <div class="big-white-panel">
            <div class="game-postgame-content-wrapper">
              <div class="game-postgame-standings-title">Final Standings</div>
              <div class="game-postgame-standings-wrapper">
                {pointsArray.map(([uname, pts]) => (
                  <PostgamePlayerCard name={uname} points={pts} />
                ))}
              </div>
              <div
                onClick={() => {
                  state.socket.emit("leavelobby", {
                    auth: authtoken
                  });
                  setPlayScreen("home");
                  setScreen(3);
                }}
                class="game-postgame-return-btn"
              >
                Back to home
              </div>
            </div>
          </div>
        </div>
      );
    } else {
      const pointsArray1 = [];
      const pointsArray2 = [];
      let team1pts = 0;
      let team2pts = 0;
      for (const key in state.points[0]) {
        pointsArray1.push([key, state.points[0][key]]);
        team1pts += state.points[0][key];
      }
      for (const key in state.points[1]) {
        pointsArray2.push([key, state.points[1][key]]);
        team2pts += state.points[1][key];
      }

      return (
        <div class="big-white-panel-wrapper">
          <div className="game-rate-stack">
            <GameRatePopup
              key={ratingTarget?.streamId || "no-rating"}
              target={ratingTarget}
            />
            <QuestionStarRating key="final"/>
          </div>
          <div class="big-white-panel">
            <div class="game-postgame-content-wrapper">
              <div class="game-postgame-standings-title">Final Standings</div>
              <div class="game-postgame-standings-wrapper">
                Team 1 - {team1pts}
                {pointsArray1.map(([uname, pts]) => (
                  <PostgamePlayerCard name={uname} points={pts} />
                ))}
                Team 2 - {team2pts}
                {pointsArray2.map(([uname, pts]) => (
                  <PostgamePlayerCard name={uname} points={pts} />
                ))}
              </div>
              <div
                onClick={() => {
                  state.socket.emit("leavelobby", {
                    auth: authtoken
                  });
                  setPlayScreen("home");
                  setScreen(3);
                }}
                class="game-postgame-return-btn"
              >
                Back to home
              </div>
            </div>
          </div>
        </div>
      );
    }
  }
}

export default Game;
