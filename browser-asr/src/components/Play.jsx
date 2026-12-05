import "../styles/Play.css";
import { useState } from "react";
import { useRecoilValue, useSetRecoilState } from "recoil";
import { SOCKET, LOBBY_CODE, PLAY_SCREEN, GAMESETTINGS, AUTHTOKEN, SCREEN } from "../store";
import Leaderboards from "./Leaderboards.jsx";
import { useVoiceCommands } from "../voice/registry";
import { useEffect } from "react";
import { useAlert } from 'react-alert'
import Tutorial, { tutorialSeen } from "./Tutorial.jsx";
import { QUESTION_MODES, QUESTION_SETS, useHumanQuestionCount, modeState, modesFor } from "./Lobby.jsx";
import FlashOnIcon from '@material-ui/icons/FlashOn';


// ASSETS
import GamemodeIcon1 from '../assets/gamemode-icon-1.svg';
import GamemodeIcon2 from '../assets/gamemode-icon-2.svg';
import GamemodeIcon3 from '../assets/gamemode-icon-3.svg';
import GamemodeIcon4 from '../assets/gamemode-icon-4.svg';
import GamemodeIcon5 from '../assets/gamemode-icon-5.svg';
import GamemodeIcon6 from '../assets/gamemode-icon-6.svg';
import GamemodeIcon7 from '../assets/gamemode-icon-7.svg';


// class for gamesettings object
class gameSettings {
    
    constructor({
        title = "Practice",
        description = "A solo gamemode designed for individual practice.",
        cost = "1 energy per question",
        maxPlayers = "1",
        teams = "1",
        timeBetweenQuestions = "5s",
        buzzTimeAfterQuestions = "5s",
        topics = "All",
        rounds = "1",
        questionsPerRound = "20",
        isTextDisabled = "No",
        tiebreaker = "None",
        gamemode = "solopractice"
    }) {
        this.title = title;
        this.description = description;
        this.cost = cost;
        this.maxPlayers = maxPlayers;
        this.teams = teams;
        this.timeBetweenQuestions = timeBetweenQuestions;
        this.buzzTimeAfterQuestions = buzzTimeAfterQuestions;
        this.topics = topics;
        this.rounds = rounds;
        this.questionsPerRound = questionsPerRound;
        this.isTextDisabled = isTextDisabled;
        this.tiebreaker = tiebreaker;
        this.gamemode = gamemode;
    }
}

const gameSettingsList = [
    new gameSettings({}),
    new gameSettings({ // gamemode = 1 (ranked 1v1)
        title: "Ranked 1v1",
        description: "Compete against other players to climb the ladder and earn rating!",
        cost: "10 energy per game",
        maxPlayers: "2",
        teams: "2",
        timeBetweenQuestions: "5s",
        buzzTimeAfterQuestions: "5s",
        topics: "All",
        rounds: "3",
        questionsPerRound: "5",
        isTextDisabled: "No",
        tiebreaker: "Tiebreaker question"
    }),
    new gameSettings({ // gamemode = 2 (ranked 2v2)
        title: "Ranked 2v2",
        description: "Compete against other players in teams of 2 to climb the ladder and earn rating!",
        cost: "10 energy per game",
        maxPlayers: "4",
        teams: "2",
        timeBetweenQuestions: "5s",
        buzzTimeAfterQuestions: "5s",
        topics: "All",
        rounds: "3",
        questionsPerRound: "5",
        isTextDisabled: "Yes",
        tiebreaker: "Tiebreaker question"
    }),
    new gameSettings({ // gamemode = 3 (1v1 casual)
        title: "1v1",
        description: "Play casual 1v1s against others!",
        cost: "10 energy per player per game",
        maxPlayers: "2",
        teams: "2",
        timeBetweenQuestions: "5s",
        buzzTimeAfterQuestions: "5s",
        topics: "All",
        rounds: "3",
        questionsPerRound: "5",
        isTextDisabled: "Yes",
        tiebreaker: "Tiebreaker question"
    }),
    new gameSettings({ // gamemode = 4 (4v4 custom)
        title: "Casual 4v4",
        description: "Preset to play a full 20-30 minute game against friends in a casual 4v4 (all settings can be modified in the lobby)",
        cost: "40 energy per player per game",
        maxPlayers: "8",
        teams: "2",
        timeBetweenQuestions: "5s",
        buzzTimeAfterQuestions: "5s",
        topics: "All",
        rounds: "3",
        questionsPerRound: "25",
        isTextDisabled: "No",
        tiebreaker: "Tiebreaker question"
    }),
    new gameSettings({ // gamemode = 5 (Custom)
        title: "Create Lobby",
        description: "Start a new game!",
        cost: "Varies",
        maxPlayers: "2-8",
        teams: "2-4",
        timeBetweenQuestions: "0-60s",
        buzzTimeAfterQuestions: "0-20s",
        topics: "All",
        rounds: "1-7",
        questionsPerRound: "1-30",
        isTextDisabled: "No",
        tiebreaker: "Tiebreaker question",
        gamemode: "customclassic"
    }),
];


// When this client last asked to create or join a lobby. The Play page's lobbystate listeners act
// only inside this window. They used to act on ANY lobbystate, so a stale one — still in flight
// from the lobby of a game the player had just quit or finished — pulled them straight back into
// that lobby's settings screen, where START could never work.
let lobbyRequestedAt = 0;
const LOBBY_REQUEST_WINDOW_MS = 10000;
function requestLobby() { lobbyRequestedAt = Date.now(); }
function takeLobbyRequest() {
    if (Date.now() - lobbyRequestedAt > LOBBY_REQUEST_WINDOW_MS) return false;
    lobbyRequestedAt = 0;
    return true;
}

// card for a gamemode that is coming soon
function GamemodeComingSoonCard(props) {
    const alert = useAlert();

    function alertComingSoon() {
        alert.show("This gamemode is coming soon!");
    }

    return (
        <div class="play-gamemodecard-comingsoon-wrapper" onClick={alertComingSoon}>
            <div class="play-gamemodecard-pfp" style={{ backgroundImage: `url(${props.icon})` }}></div>
            <div class="play-gamemodecard-comingsoon-title">
                Coming Soon!
            </div>
        </div>
    );
}

// card for a gamemode
function GamemodeCard(props) {
    return (
        <div class="play-gamemodecard-wrapper">
            <div class="play-gamemodecard-pfp" style={{ backgroundImage: `url(${props.icon})` }}></div>
            <div class="play-gamemodecard-title">
                {props.gamesettings.title}
            </div>
            <div class="play-gamemodecard-description">
                {props.gamesettings.description}
            </div>
            {props.gamemode === 'custom' &&
                <StartCustomLobbyButton/>
            }
            {props.gamemode === 'casualsolo' &&
                <StartCasualSoloLobbyButton/>
            }
        </div>
    );
}

// CASUAL LOBBY
function StartCasualSoloLobbyButton(props) {
    const socket = useRecoilValue(SOCKET);
    const setLobbyCode = useSetRecoilState(LOBBY_CODE);
    const setPlayScreen = useSetRecoilState(PLAY_SCREEN);
    const setGameSettings = useSetRecoilState(GAMESETTINGS);
    const authtoken = useRecoilValue(AUTHTOKEN);


    useEffect(() => {
        const lobbyStateListener = (data) => {
            if (quickPlayPending || !takeLobbyRequest()) return;
            setGameSettings({
                'players': data['players'],
                'teams': data['teams'],
                'max_players': data['max_players'],
                'rounds': data['rounds'],
                'questions_num': data['questions_num'],
                'gap_time': data['gap_time'],
                'post_buzz_time': data['post_buzz_time'],
                'question_mode': data['question_mode'] || 'text',
                'question_set': data['question_set'] || 'audita',
            });
            setLobbyCode(data['code']);
            setPlayScreen("casualsolo");
        };

        socket.on("lobbystate", lobbyStateListener);

        return function cleanSockets() {
            socket.off("lobbystate", lobbyStateListener);
        }
    });

    function StartLobby() {
        requestLobby();
        socket.emit("startlobby", {
            auth: authtoken,
            gamemode: "casualsolo",
        });
    }

    return (
        <div class="play-gamemodecard-start play-hvr-grow" onClick={StartLobby}>
            START
        </div>
    )
}

// CUSTOM LOBBY
function StartCustomLobbyButton() {
    const socket= useRecoilValue(SOCKET);
    const setLobbyCode = useSetRecoilState(LOBBY_CODE);
    const setPlayScreen = useSetRecoilState(PLAY_SCREEN);
    const setGameSettings = useSetRecoilState(GAMESETTINGS);
    const authtoken = useRecoilValue(AUTHTOKEN);


    useEffect(() => {
        const lobbyStateListener = (data) => {
            if (quickPlayPending || !takeLobbyRequest()) return;
            setGameSettings({
                'players': data['players'],
                'teams': data['teams'],
                'max_players': data['max_players'],
                'rounds': data['rounds'],
                'questions_num': data['questions_num'],
                'gap_time': data['gap_time'],
                'post_buzz_time': data['post_buzz_time'],
                'question_mode': data['question_mode'] || 'text',
                'question_set': data['question_set'] || 'audita',
            });
            setLobbyCode(data['code']);
            setPlayScreen("custom");
        };

        socket.on("lobbystate", lobbyStateListener);

        return function cleanSockets() {
            socket.off("lobbystate", lobbyStateListener);
        }
    });

    function StartLobby() {
        requestLobby();
        socket.emit("startlobby", {
            auth: authtoken,
            gamemode: "custom",
        });
    }

    useVoiceCommands('play.createLobby', [
        {
            id: 'play.create',
            label: 'Create lobby',
            phrases: ['create lobby', 'create a lobby', 'create game', 'new game', 'create'],
            run: StartLobby,
        },
    ]);

    return (
        <div class="play-gamemodecard-start play-hvr-grow" onClick={StartLobby}>
            CREATE
        </div>
    )
}

// QUICK PLAY
//
// One click from the Play page to a running game: create a lobby with sensible defaults already
// applied (startlobby carries them, see main.py), then start it as soon as the lobby exists. Other
// players can still join with the code shown in-game, but nobody waits on a settings screen.
const QUICK_PLAY_SETTINGS = { teams: 0, rounds: 1, questions_num: 5, gap_time: 5, post_buzz_time: 5 };
const QUICK_MODE_KEY = 'earudite_quickplay_mode';

function loadQuickMode() {
    try {
        const m = window.localStorage.getItem(QUICK_MODE_KEY);
        return QUESTION_MODES.some((q) => q.id === m) ? m : 'text';
    } catch (e) { return 'text'; }
}

const QUICK_SET_KEY = 'earudite_quickplay_set';

function loadQuickSet() {
    try {
        const s = window.localStorage.getItem(QUICK_SET_KEY);
        return QUESTION_SETS.some((q) => q.id === s) ? s : 'audita';
    } catch (e) { return 'audita'; }
}

// Set while a Quick Play lobby is being created, so only Quick Play's listener acts on the reply.
let quickPlayPending = false;

function QuickPlayCard() {
    const socket = useRecoilValue(SOCKET);
    const setLobbyCode = useSetRecoilState(LOBBY_CODE);
    const setPlayScreen = useSetRecoilState(PLAY_SCREEN);
    const setGameSettings = useSetRecoilState(GAMESETTINGS);
    const authtoken = useRecoilValue(AUTHTOKEN);
    const [mode, setMode] = useState(loadQuickMode);
    const [questionSet, setQuestionSet] = useState(loadQuickSet);
    const humanCount = useHumanQuestionCount(questionSet);
    // A remembered "human" choice is useless once we know nothing has been recorded.
    const effectiveMode = mode === 'human' && humanCount === 0 ? 'text' : mode;

    useEffect(() => {
        const lobbyStateListener = (data) => {
            if (!quickPlayPending || !takeLobbyRequest()) return;
            quickPlayPending = false;
            setGameSettings({
                'players': data['players'],
                'teams': data['teams'],
                'max_players': data['max_players'],
                'rounds': data['rounds'],
                'questions_num': data['questions_num'],
                'gap_time': data['gap_time'],
                'post_buzz_time': data['post_buzz_time'],
                'question_mode': data['question_mode'] || 'text',
                'question_set': data['question_set'] || 'audita',
                // Lobby opens straight on its loading screen instead of the settings.
                'quickstart': true,
            });
            setLobbyCode(data['code']);
            setPlayScreen("custom");
            socket.emit("lobbyloading", { auth: authtoken });
            socket.emit("startgame", { auth: authtoken });
        };
        socket.on("lobbystate", lobbyStateListener);
        return () => socket.off("lobbystate", lobbyStateListener);
    });

    function quickPlay() {
        quickPlayPending = true;
        // If the reply never comes, stop treating the next lobbystate as Quick Play's.
        setTimeout(() => { quickPlayPending = false; }, LOBBY_REQUEST_WINDOW_MS);
        requestLobby();
        socket.emit("startlobby", {
            auth: authtoken,
            gamemode: "custom",
            settings: { ...QUICK_PLAY_SETTINGS, question_mode: effectiveMode, question_set: questionSet },
        });
    }

    function pickSet(qs) {
        setQuestionSet(qs);
        try { window.localStorage.setItem(QUICK_SET_KEY, qs); } catch (e) { /* private mode */ }
    }

    function pickMode(m) {
        setMode(m);
        try { window.localStorage.setItem(QUICK_MODE_KEY, m); } catch (e) { /* private mode */ }
    }

    useVoiceCommands('play.quickPlay', [
        {
            id: 'play.quick',
            label: 'Quick play',
            phrases: ['quick play', 'quickplay', 'play now', 'quick game', 'jump in'],
            run: quickPlay,
        },
    ]);

    return (
        <div class="play-gamemodecard-wrapper play-quickplay-card">
            <div class="play-quickplay-icon"><FlashOnIcon style={{ fontSize: "3.5rem", color: "#6287f7" }}/></div>
            <div class="play-gamemodecard-title">
                Quick Play
            </div>
            <div class="play-gamemodecard-description">
                Setup free mini-game!
            </div>
            <div class="play-quickplay-modes">
                {QUESTION_SETS.map((qs) => (
                    <div key={qs.id} title={qs.help}
                         className={"play-quickplay-mode " + (questionSet === qs.id ? "play-quickplay-mode-selected" : "")}
                         onClick={() => pickSet(qs.id)}>
                        {qs.label}
                    </div>
                ))}
            </div>
            <div class="play-quickplay-modes">
                {modesFor(questionSet).map((m) => {
                    const st = modeState(m, humanCount);
                    return (
                        <div key={m.id} title={st.help}
                             className={"play-quickplay-mode " + (st.disabled ? "play-quickplay-mode-disabled " : "") + (effectiveMode === m.id ? "play-quickplay-mode-selected" : "")}
                             onClick={() => { if (!st.disabled) pickMode(m.id); }}>
                            {st.label}
                        </div>
                    );
                })}
            </div>
            <div class="play-gamemodecard-start play-hvr-grow" onClick={quickPlay}>
                PLAY
            </div>
        </div>
    );
}

function JoinCustomLobbyCard(props) {
    const [text, setText] = useState("");
    const setPlayScreen = useSetRecoilState(PLAY_SCREEN);
    const socket = useRecoilValue(SOCKET);
    const authtoken = useRecoilValue(AUTHTOKEN);
    const setGameSettings = useSetRecoilState(GAMESETTINGS);
    const setLobbyCode = useSetRecoilState(LOBBY_CODE);

    useEffect(() => {
        const lobbyStateListener = (data) => {
            if (quickPlayPending || !takeLobbyRequest()) return;
            setGameSettings({
                'players': data['players'],
                'teams': data['teams'],
                'max_players': data['max_players'],
                'rounds': data['rounds'],
                'questions_num': data['questions_num'],
                'gap_time': data['gap_time'],
                'post_buzz_time': data['post_buzz_time'],
                'question_mode': data['question_mode'] || 'text',
                'question_set': data['question_set'] || 'audita',
            });
            setLobbyCode(data['code']);
            setPlayScreen("custom");
        };

        socket.on("lobbystate", lobbyStateListener);

        return function cleanSockets() {
            socket.off("lobbystate", lobbyStateListener);
        }
    });

    function handleText(event) {
        setText(event.target.value);
    }

    function joinLobby() {
        requestLobby();
        socket.emit("joinlobby", {
            auth: authtoken,
            lobby: text,
        });
    }

    return (
        <div class="play-gamemodecard-wrapper">
            <div class="play-gamemodecard-pfp" style={{ backgroundImage: `url(${props.icon})` }}></div>
            <div class="play-gamemodecard-title">
                Join a Lobby!
            </div>

            <input type="text" value={text} placeholder={"Room code"} onChange={handleText} class="play-joincustomlobbycard-textbox"/>
            <div class="play-gamemodecard-start play-hvr-grow" onClick={joinLobby}>
                JOIN
            </div>
        </div>
    )
}




// Top-level tab on the Play page. Leaderboards lives here rather than in the sidenav, so the tab
// is its own screen (5) with its own hash — "go to leaderboards" and a reload both land on it.
function PlayTab(props) {
    const setScreen = useSetRecoilState(SCREEN);
    return (
        <div className={"play-gamemode-btn " + (props.tab === props.self ? "play-gamemode-btn-selected" : "")} onClick={() => {
            setScreen(props.screen);
            document.location.hash = props.hash;
        }}>
            {props.name}
        </div>
    );
}

// play page hook
function Play(props) {
    // Only Custom is live; the casual/ranked/solo branches below are kept for when those return.
    const gamemode = "custom";
    const tab = props.tab || "games";
    // The how-to-play demo opens by itself the first time someone reaches the Play page.
    const [showTutorial, setShowTutorial] = useState(() => !tutorialSeen());

    return (
        <div class="play-content-wrapper">
            <div class="play-gamemode-wrapper">
                <PlayTab name={"Games"} self={"games"} tab={tab} screen={3} hash={"play"}/>
                <PlayTab name={"Leaderboards"} self={"leaderboards"} tab={tab} screen={5} hash={"leaderboards"}/>
                <div class="play-howto-btn" onClick={() => setShowTutorial(true)}>How to play</div>
            </div>
            {showTutorial && <Tutorial onClose={() => setShowTutorial(false)}/>}

            { tab === "leaderboards" &&
                <div class="play-leaderboards-wrapper">
                    <Leaderboards/>
                </div>
            }

            { tab === "games" &&
            <div class="play-gamemodecards-wrapper">
                { gamemode === "casual" && // casual
                    <>
                        <GamemodeComingSoonCard icon={GamemodeIcon1}/>
                        {/* <GamemodeCard icon={GamemodeIcon4} gamesettings={gameSettingsList[3]} gamemode="casualsolo"/> */}
                        <GamemodeComingSoonCard icon={GamemodeIcon6}/>
                    </>
                }
                { gamemode === "ranked" && // Ranked
                    <>
                        <GamemodeComingSoonCard icon={GamemodeIcon3}/>
                        <GamemodeComingSoonCard icon={GamemodeIcon2}/>
                    </>
                }
                { gamemode === "solo" && // Solo
                    <>
                        <GamemodeComingSoonCard icon={GamemodeIcon5}/>
                    </>
                }
                { gamemode === "custom" && // Custom
                    <>
                        <QuickPlayCard/>
                        <GamemodeCard icon={GamemodeIcon4} gamesettings={gameSettingsList[5]} gamemode="custom"/>
                        <JoinCustomLobbyCard icon={GamemodeIcon7}/>
                    </>
                }

            </div>
            }
        </div>
    );
}

export default Play;