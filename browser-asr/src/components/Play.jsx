import {
    PYRAMIDAL_DIFFICULTIES,
    normalizeDifficultyRange,
    supportsDifficulty
} from "../pyramidalDifficulty";
// JEOPARDY_FRONTEND_FORMAT_V1

import {
    useHumanReadingAvailability,
    getHumanReadingAvailability
} from "../useHumanReadingAvailability";
import {
    normalizeQuestionFormat,
    getQuestionFormatLabel,
    getTextCategories
} from "../triviaModes";

import "../styles/Play.css";
import { useState, useRef } from "react";
import {
    peekReplayRequest,
    consumeReplayRequest
} from "../voice/replayRequest";
import { useRecoilValue, useSetRecoilState } from "recoil";
import { SOCKET, LOBBY_CODE, PLAY_SCREEN, GAMESETTINGS, AUTHTOKEN, SCREEN } from "../store";

import { useVoiceCommands } from "../voice/registry";
import {
    speakSystemMessage,
    stopSystemSpeech,
    repeatSystemMessage
} from "../voice/systemSpeech";
import { useEffect } from "react";
import { useAlert } from 'react-alert'
import Tutorial, { tutorialSeen } from "./Tutorial.jsx";
import {
    TRIVIA_CHOICES,
    READER_MODES,
    normalizeReaderMode,
    getReaderModeLabel,
    AUDIO_TRIVIA_CATEGORIES,
    TEXT_TRIVIA_CATEGORIES,
    normalizeTriviaMode,
    normalizeAudioCategory,
    normalizeTextCategory,
    hasAudioTrivia,
    hasTextTrivia,
    getTriviaModeLabel,
    getAudioCategoryLabel,
    getTextCategoryLabel
} from "../triviaModes";
import FlashOnIcon from '@material-ui/icons/FlashOn';
import { useTriviaChoices } from "../triviaAvailability";
import MenuBookIcon from '@material-ui/icons/MenuBook';
import LibraryBooksIcon from '@material-ui/icons/LibraryBooks';
import HeadsetIcon from '@material-ui/icons/Headset';
import ShuffleIcon from '@material-ui/icons/Shuffle';
import MicIcon from '@material-ui/icons/Mic';
import ComputerIcon from '@material-ui/icons/Computer';



// ASSETS
import GamemodeIcon1 from '../assets/gamemode-icon-1.svg';
import GamemodeIcon2 from '../assets/gamemode-icon-2.svg';
import GamemodeIcon3 from '../assets/gamemode-icon-3.svg';
import GamemodeIcon4 from '../assets/gamemode-icon-4.svg';
import GamemodeIcon5 from '../assets/gamemode-icon-5.svg';
import GamemodeIcon6 from '../assets/gamemode-icon-6.svg';
import GamemodeIcon7 from '../assets/gamemode-icon-7.svg';

// Icon for each TRIVIA_CHOICES entry (triviaModes.ts), by id.
const TRIVIA_CHOICE_ICONS = {
    single_clue_text: MenuBookIcon,
    pyramidal_text: LibraryBooksIcon,
    audio_trivia: HeadsetIcon,
    mixed_trivia: ShuffleIcon,
};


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
                'question_mode': normalizeTriviaMode(data['question_mode']),
                'reader_mode': normalizeReaderMode(data['reader_mode']),
                'question_format': normalizeQuestionFormat(data['question_format']),
                'difficulty_range': normalizeDifficultyRange(data['difficulty_range']),
                'audio_category': normalizeAudioCategory(
                    data['audio_category'] || data['question_category']
                ),
                'text_category': normalizeTextCategory(data['text_category'], normalizeQuestionFormat(data['question_format'])),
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
                'question_mode': normalizeTriviaMode(data['question_mode']),
                'reader_mode': normalizeReaderMode(data['reader_mode']),
                'question_format': normalizeQuestionFormat(data['question_format']),
                'difficulty_range': normalizeDifficultyRange(data['difficulty_range']),
                'audio_category': normalizeAudioCategory(
                    data['audio_category'] || data['question_category']
                ),
                'text_category': normalizeTextCategory(data['text_category'], normalizeQuestionFormat(data['question_format'])),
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
        const mode = normalizeTriviaMode(
            window.localStorage.getItem(QUICK_MODE_KEY)
        );

        window.localStorage.setItem(
            QUICK_MODE_KEY,
            mode
        );

        return mode;

    } catch (e) {
        return "audio_trivia";
    }
}

// Set while a Quick Play lobby is being created, so only Quick Play's listener acts on the reply.
let quickPlayPending = false;

const CATEGORY_VOICE_PHRASES = {
    any: [
        "any category", "all categories",
        "random category", "random"
    ],
    geo: [
        "geography", "cultural geography",
        "cultural geography in sound"
    ],
    name: [
        "music", "songs", "name the music",
        "music identification"
    ],
    person: [
        "people", "person", "persona",
        "who's who", "whos who", "name that persona"
    ],
    element: [
        "musical elements", "music elements",
        "elements of musical works"
    ],
    pop: [
        "pop culture", "pop culture and media",
        "entertainment"
    ],
    sound: [
        "environmental sounds", "environment",
        "sound recognition", "acoustic sounds"
    ]
};

function QuickPlayCard({ setupOpen, setSetupOpen }) {
    const triviaChoices = useTriviaChoices();
    const socket = useRecoilValue(SOCKET);
    const setLobbyCode = useSetRecoilState(LOBBY_CODE);
    const setPlayScreen = useSetRecoilState(PLAY_SCREEN);
    const setGameSettings = useSetRecoilState(GAMESETTINGS);
    const authtoken = useRecoilValue(AUTHTOKEN);
    const replayRef = useRef(peekReplayRequest());

    const [mode, setMode] = useState(() => {
        const requested = replayRef.current?.mode;

        return requested
            ? normalizeTriviaMode(requested)
            : loadQuickMode();
    });

    const [readerMode, setReaderMode] = useState(() =>
        normalizeReaderMode(
            replayRef.current?.readerMode
        )
    );

    const [questionFormat, setQuestionFormat] = useState(() =>
        mode === "text_trivia"
            ? (replayRef.current?.questionFormat === "single_clue"
                ? "single_clue" : "pyramidal")
            : "any"
    );

    const [difficultyRange, setDifficultyRange] = useState(() =>
        normalizeDifficultyRange(
            replayRef.current?.difficultyRange
        )
    );

    const textCategories = getTextCategories(
        questionFormat
    );

    const humanAvailability = useHumanReadingAvailability();


    const [audioCategory, setAudioCategory] = useState(() =>
        normalizeAudioCategory(
            replayRef.current?.audioCategory
            || replayRef.current?.category
        )
    );

    const [textCategory, setTextCategory] = useState(() =>
        normalizeTextCategory(
            replayRef.current?.textCategory,
            questionFormat
        )
    );

    const humanReadingState = getHumanReadingAvailability(
        mode,
        humanAvailability,
        questionFormat,
        audioCategory,
        textCategory,
        difficultyRange
    );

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
                'question_mode': normalizeTriviaMode(data['question_mode']),
                'reader_mode': normalizeReaderMode(data['reader_mode']),
                'question_format': normalizeQuestionFormat(data['question_format']),
                'difficulty_range': normalizeDifficultyRange(data['difficulty_range']),
                'audio_category': normalizeAudioCategory(
                    data['audio_category'] || data['question_category']
                ),
                'text_category': normalizeTextCategory(data['text_category'], normalizeQuestionFormat(data['question_format'])),
                'question_category': data['question_category'] || 'any',
                // Lobby opens straight on its loading screen instead of the settings.
                'quickstart': true,
                'spoken_feedback': data['spoken_feedback'] === true,
            });
            setLobbyCode(data['code']);
            setPlayScreen("custom");
            // Lobby.jsx starts the game after
            // registering all response listeners.
        };
        socket.on("lobbystate", lobbyStateListener);
        return () => socket.off("lobbystate", lobbyStateListener);
    });

    function chooseQuestionFormat(value) {

        const format = normalizeQuestionFormat(value);

        setQuestionFormat(format);

        setTextCategory(
            previous => normalizeTextCategory(
                previous, format
            )
        );
    }

    function quickPlay() {

        if (
            readerMode === "human" &&
            !humanReadingState.available
        ) {
            window.alert(
                humanReadingState.message
            );
            return;
        }

        if (quickPlayPending) return;

        stopSystemSpeech();

        let spokenFeedback = true;

        try {
            spokenFeedback = window.localStorage.getItem(
                "earudite_transition_announcements"
            ) !== "off";
        } catch (e) {
            // Use the default preference.
        }

        spokenFeedback = spokenFeedback &&
            ("speechSynthesis" in window) &&
            ("SpeechSynthesisUtterance" in window);

        quickPlayPending = true;
        // If the reply never comes, stop treating the next lobbystate as Quick Play's.
        setTimeout(() => { quickPlayPending = false; }, LOBBY_REQUEST_WINDOW_MS);
        requestLobby();
        socket.emit("startlobby", {
            auth: authtoken,
            gamemode: "custom",
            settings: {
                ...QUICK_PLAY_SETTINGS,
                question_mode: mode,
                reader_mode: readerMode,
                question_format: questionFormat,
                difficulty_range: supportsDifficulty(mode, questionFormat)
                    ? difficultyRange
                    : "any",
                question_category: audioCategory,
                audio_category: audioCategory,
                text_category: normalizeTextCategory(
                    textCategory, questionFormat
                ),
                spoken_feedback: spokenFeedback,
            },
        });
    }

    useEffect(() => {
        if (!replayRef.current) return;

        const request = consumeReplayRequest();
        replayRef.current = null;

        if (!request) return;

        setSetupOpen(true);

        if (request.autoStart) {
            if (!quickPlayPending) quickPlay();
        } else {
            speakSystemMessage(
                "Your previous settings have been restored. " +
                "Choose a trivia mode, narrator, or category, " +
                "or say current settings."
            );
        }

        // A replay request is consumed only once.
        // eslint-disable-next-line react-hooks/exhaustive-deps
    }, []);

    function pickMode(m) {
        setMode(m);
        try { window.localStorage.setItem(QUICK_MODE_KEY, m); } catch (e) { /* private mode */ }
    }

    useEffect(() => {
        if (!setupOpen) return;

        return () => stopSystemSpeech();
    }, [setupOpen]);

    function speakSetup(message) {
        speakSystemMessage(message);
    }

    function openVoiceSetup() {
        setSetupOpen(true);

        speakSetup(
            "Welcome to Quick Play. Choose Audio Trivia, " +
            "Single-Clue Text Trivia, Pyramidal Text Trivia, or Mixed Trivia. " +
            "Then say Read by Humans or Read by Computer. " +
            "Computer narration is the default. " +
            "Say list modes to hear your options."
        );
    }

    function chooseVoiceMode(selected) {
        pickMode(selected.mode);
        chooseQuestionFormat(selected.format);

        if (selected.id === "mixed_trivia") {
            speakSetup(
                "Mixed Trivia selected. " +
                "Choose Read by Humans or Read by Computer. " +
                "Choose an audio category and a text category. " +
                "Both are Random by default in a new setup. " +
                "Say list categories or start game."
            );
        } else {
            speakSetup(
                `${selected.label} selected. ` +
                "Choose Read by Humans or Read by Computer. " +
                "Choose a category, say list categories, " +
                "or say start game."
            );
        }
    }

    function chooseReaderMode(selected, announce = false) {
        setReaderMode(
            normalizeReaderMode(selected.id)
        );

        if (announce) {
            speakSetup(
                `${selected.label} selected. ` +
                "Choose your categories or say start game."
            );
        }
    }

    function chooseVoiceCategory(category, kind) {
        if (kind === "audio") {
            setAudioCategory(category.id);
        } else {
            setTextCategory(category.id);
        }

        speakSetup(
            `${kind === "audio" ? "Audio" : "Text"} category: ` +
            `${category.label} selected. ` +
            "Say current settings or start game."
        );
    }

    function announceCategories() {
        const descriptions = [];

        if (hasAudioTrivia(mode)) {
            descriptions.push(
                "Audio categories: " +
                "Random, Geography, Music, People, " +
                "Musical Elements, Pop Culture, and Environmental Sounds."
            );
        }

        if (hasTextTrivia(mode)) {
            descriptions.push(
                "Text categories: " +
                textCategories.map(
                    item => item.label
                ).join(", ") + "."
            );
        }

        if (mode === "mixed_trivia") {
            descriptions.push(
                "Say audio category followed by its name, " +
                "or text category followed by its name."
            );
        }

        speakSetup(descriptions.join(" "));
    }

    function announceFormats() {
        speakSetup(
            "Available trivia modes are Audio Trivia, " +
            "Text Trivia, and Mixed Trivia. " +
            "All four support human or computer narration. " +
            "Audio Trivia includes original audio clips. " +
            "Text Trivia supports pyramidal or single clue questions. " +
            "Mixed Trivia combines both."
        );
    }

    function announceSettings() {
        const descriptions = [
            `Trivia mode: ${getTriviaModeLabel(mode)}.`,
            `Narration: ${getReaderModeLabel(readerMode)}.`
        ];

        if (hasAudioTrivia(mode)) {
            descriptions.push(
                `Audio category: ${getAudioCategoryLabel(audioCategory)}.`
            );
        }

        if (hasTextTrivia(mode)) {
            descriptions.push(
                `Question format: ${getQuestionFormatLabel(questionFormat)}.`,
                `Text category: ${getTextCategoryLabel(textCategory)}.`
            );
        }

        descriptions.push(
            "Five questions. Say start game when you are ready."
        );

        speakSetup(descriptions.join(" "));
    }

    function announceHelp() {
        speakSetup(
            "Choose Single-Clue Text Trivia, Pyramidal Text Trivia, Audio Trivia, or Mixed Trivia. " +
            "Say Read by Humans or Read by Computer. " +
            "Then choose your categories. " +
            "Say list modes, list categories, current settings, " +
            "repeat, start game, or cancel setup."
        );
    }

    function makeCategoryCommands(categories, kind) {
        return categories.map(category => {
            const aliases = kind === "audio"
                ? CATEGORY_VOICE_PHRASES[category.id] || []
                : category.id === "Trash"
                    ? ["pop culture", "miscellaneous"]
                    : category.id === "any"
                        ? ["random", "any category"]
                        : [];

            const names = Array.from(new Set([
                category.label,
                ...aliases
            ]));

            return {
                id: `quick.category.${kind}.${category.id}`,
                label: `${kind} category: ${category.label}`,

                phrases: names.flatMap(name => [
                    `${kind} category ${name}`,
                    `select ${kind} ${name}`,
                    ...(mode !== "mixed_trivia"
                        ? [name, `select ${name}`]
                        : [])
                ]),

                run: () => chooseVoiceCategory(
                    category,
                    kind
                )
            };
        });
    }

    const categoryCommands = [
        ...(hasAudioTrivia(mode)
            ? makeCategoryCommands(
                AUDIO_TRIVIA_CATEGORIES,
                "audio"
            )
            : []),

        ...(hasTextTrivia(mode)
            ? makeCategoryCommands(
                textCategories,
                "text"
            )
            : [])
    ];

    const formatCommands = TRIVIA_CHOICES.map(item => ({
        id: `quick.mode.${item.id}`,
        label: item.label,
        phrases: item.phrases,
        run: () => chooseVoiceMode(item)
    }));

    useVoiceCommands('play.quickPlay', setupOpen
        ? [
            ...categoryCommands,
            ...formatCommands,
            ...READER_MODES.map(item => ({
                id: `quick.reader.${item.id}`,
                label: item.label,
                phrases: item.phrases,
                run: () => chooseReaderMode(item, true)
            })),
            {
                id: 'quick.listCategories',
                label: 'List categories',
                phrases: [
                    'list categories',
                    'available categories',
                    'what categories'
                ],
                run: announceCategories
            },
            {
                id: 'quick.listFormats',
                label: 'List trivia modes',
                phrases: [
                    'list trivia modes',
                    'available modes',
                    'list formats',
                    'list modes',
                    'question formats',
                    'available formats'
                ],
                run: announceFormats
            },
            {
                id: 'quick.settings',
                label: 'Current settings',
                phrases: [
                    'current settings',
                    'my selections',
                    'selected settings'
                ],
                run: announceSettings
            },
            {
                id: 'quick.repeat',
                label: 'Repeat instruction',
                phrases: [
                    'repeat',
                    'repeat instruction',
                    'say that again'
                ],
                run: () => repeatSystemMessage()
            },
            {
                id: 'quick.help',
                label: 'Setup help',
                phrases: [
                    'help',
                    'setup help',
                    'what can i say',
                    'list commands',
                    'voice help'
                ],
                run: announceHelp
            },
            {
                id: 'quick.start',
                label: 'Start game',
                phrases: [
                    'start game',
                    'start the game',
                    'begin game',
                    'begin quiz',
                    'start quiz',
                    'ready to play'
                ],
                run: () => {
                    if (!quickPlayPending) {
                        stopSystemSpeech();
                        quickPlay();
                    }
                }
            },
            {
                id: 'quick.back',
                label: 'Back to Play',
                phrases: [
                    'back to play',
                    'cancel setup',
                    'close setup'
                ],
                run: () => {
                    stopSystemSpeech();
                    setSetupOpen(false);
                }
            }
        ]
        : [
            {
                id: 'play.quick',
                label: 'Quick play',
                phrases: [
                    'quick play',
                    'quickplay',
                    'play now',
                    'quick game',
                    'jump in'
                ],
                run: openVoiceSetup
            }
        ]
    );

    if (setupOpen) {
        return (
            <div className="quick-setup-page">
                <div className="quick-setup-topline">
                    <button
                        type="button"
                        className="quick-setup-back"
                        onClick={() => setSetupOpen(false)}
                    >
                        ← Back to Play
                    </button>

                    <div className="quick-setup-heading">
                        Quick Play
                    </div>
                </div>

                <div className="quick-setup-section-title">
                    1. Choose a trivia mode
                </div>

                <div className="quick-format-grid quick-mode-grid">
                    {triviaChoices.map(item => (
                        <button
                            key={item.id}
                            type="button"
                            aria-pressed={(mode === item.mode && questionFormat === item.format)}
                            className={
                                "quick-format-card " +
                                ((mode === item.mode && questionFormat === item.format)
                                    ? "quick-format-selected"
                                    : "")
                            }
                            onClick={() => {
                                pickMode(item.mode);
                                chooseQuestionFormat(item.format);
                            }}
                        >
                            <div className="quick-setup-option-icon">
                                {(() => {
                                    const Icon = TRIVIA_CHOICE_ICONS[item.id];
                                    return Icon ? <Icon fontSize="inherit"/> : null;
                                })()}
                            </div>

                            <div className="quick-format-title">
                                {item.label}
                            </div>

                            <div className="quick-format-description">
                                {item.help}
                            </div>
                        </button>
                    ))}
                </div>

                <div className="quick-setup-section-title">
                    2. Choose {mode === "mixed_trivia"
                        ? "your categories"
                        : "a category"}
                </div>

                <div className="quick-setup-filters">

                    {[
                        {
                            visible: hasAudioTrivia(mode),
                            key: "audio",
                            label: "Audio category",
                            categories: AUDIO_TRIVIA_CATEGORIES,
                            value: audioCategory,
                            onChange: setAudioCategory
                        },
                        {
                            visible: hasTextTrivia(mode),
                            key: "text",
                            label: "Text category",
                            categories: textCategories,
                            value: textCategory,
                            onChange: setTextCategory
                        },
                        {
                            visible: supportsDifficulty(mode, questionFormat),
                            key: "difficulty",
                            label: "Difficulty range",
                            categories: PYRAMIDAL_DIFFICULTIES,
                            value: difficultyRange,
                            onChange: setDifficultyRange
                        }
                    ].filter(item => item.visible).map(item => (
                        <label
                            key={item.key}
                            className="quick-setup-filter"
                        >
                            <span className="quick-setup-filter-label">
                                {item.label}
                            </span>

                            <select
                                aria-label={item.label}
                                value={item.value}
                                onChange={event =>
                                    item.onChange(event.target.value)
                                }
                                className="quick-setup-filter-select"
                            >
                                {item.categories.map(category => (
                                    <option
                                        key={category.id}
                                        value={category.id}
                                    >
                                        {category.label}
                                    </option>
                                ))}
                            </select>
                        </label>
                    ))}
                </div>

                <div className="quick-setup-section-title">
                    3. Choose question narration
                </div>

                <div className="quick-narration-grid">
                    {READER_MODES.map(item => (
                        <button
                            key={item.id}
                            type="button"
                            aria-pressed={readerMode === item.id}
                            className={
                                "quick-format-card " +
                                (readerMode === item.id
                                    ? "quick-format-selected"
                                    : "")
                            }
                            onClick={() => chooseReaderMode(item)}
                        >
                            <div className="quick-setup-option-icon">
                                {item.id === "human"
                                    ? <MicIcon fontSize="inherit"/>
                                    : <ComputerIcon fontSize="inherit"/>}
                            </div>

                            <div className="quick-format-title">
                                {item.label}
                            </div>

                            <div className="quick-format-description">
                                {item.help}
                            </div>

                            {item.id === "human" && (
                                <div
                                    aria-live="polite"
                                    className="quick-narration-availability"
                                    style={{
                                        color: humanReadingState.available
                                            ? "#21864b"
                                            : "#69758c"
                                    }}
                                >
                                    {humanReadingState.message}
                                </div>
                            )}
                        </button>
                    ))}
                </div>

                {readerMode === "human" && (
                    <p className="quick-setup-note">
                        Only verified recordings are used.
                        The game will not automatically switch to
                        computer narration.

                        {humanReadingState.available &&
                            mode !== "mixed_trivia" &&
                            humanReadingState.count <
                                QUICK_PLAY_SETTINGS.questions_num && (
                            <span className="quick-setup-short-pool">
                                Quick Play may use fewer than
                                {" "}
                                {QUICK_PLAY_SETTINGS.questions_num}
                                {" "}
                                questions because the human recording
                                collection is still growing.
                            </span>
                        )}
                    </p>
                )}

                {mode === "mixed_trivia" && (
                    <p className="quick-setup-note">
                        Audio and text questions are approximately
                        balanced and presented in randomized order.
                    </p>
                )}

                <div className="quick-setup-footer">
                    <button
                        type="button"
                        className="quick-setup-start"
                        onClick={quickPlay}
                    >
                        START GAME
                    </button>
                </div>
            </div>
        );
    }

    return (
        <div className="play-gamemodecard-wrapper play-quickplay-card">
            <div className="play-quickplay-icon">
                <FlashOnIcon style={{
                    fontSize: "3.5rem",
                    color: "#6287f7"
                }}/>
            </div>

            <div className="play-gamemodecard-title">
                Quick Play
            </div>

            <div className="play-gamemodecard-description">
                Start a solo mini-game!
            </div>

            <div
                className="play-gamemodecard-start play-hvr-grow"
                onClick={() => setSetupOpen(true)}
            >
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
                'question_mode': normalizeTriviaMode(data['question_mode']),
                'reader_mode': normalizeReaderMode(data['reader_mode']),
                'question_format': normalizeQuestionFormat(data['question_format']),
                'difficulty_range': normalizeDifficultyRange(data['difficulty_range']),
                'audio_category': normalizeAudioCategory(
                    data['audio_category'] || data['question_category']
                ),
                'text_category': normalizeTextCategory(data['text_category'], normalizeQuestionFormat(data['question_format'])),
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






// play page hook
function Play() {
    // Only Custom is live; the casual/ranked/solo branches below are kept for when those return.
    const gamemode = "custom";

    const [quickSetupOpen, setQuickSetupOpen] = useState(
        () => !!peekReplayRequest()
    );
    // The how-to-play demo opens by itself the first time someone reaches the Play page.
    const [showTutorial, setShowTutorial] = useState(() => !tutorialSeen());

    return (
        <div class="play-content-wrapper">
            <div class="play-gamemode-wrapper">


                <div class="play-howto-btn" onClick={() => setShowTutorial(true)}>How to play</div>
            </div>
            {showTutorial && <Tutorial onClose={() => setShowTutorial(false)}/>}



            <div className={
                quickSetupOpen
                    ? "quick-setup-wrapper"
                    : "play-gamemodecards-wrapper"
            }>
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
                        <QuickPlayCard
                            setupOpen={quickSetupOpen}
                            setSetupOpen={setQuickSetupOpen}
                        />

                        {!quickSetupOpen && (
                            <>
                                <GamemodeCard
                                    icon={GamemodeIcon4}
                                    gamesettings={gameSettingsList[5]}
                                    gamemode="custom"
                                />
                                <JoinCustomLobbyCard icon={GamemodeIcon7}/>
                            </>
                        )}
                    </>
                }

            </div>
        </div>
    );
}

export default Play;