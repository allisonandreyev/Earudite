import firebase from "firebase";
import { useTriviaChoices } from "../triviaAvailability";
import {
    loadRecordingDraft,
    saveRecordingDraft,
    deleteRecordingDraft
} from "../recordingDraftStorage";

import "../styles/Shop.css";
import { useState, useRef, useEffect } from "react";
import { useAlert } from 'react-alert';
// import CoinIcon from '../assets/coin_transparent.png';
import 'react-tippy/dist/tippy.css';
import axios from 'axios';
import { useRecoilState, useRecoilValue } from "recoil";
import { TRANSCRIPTS, URLS, MODEL_PREFERENCES } from "../store";
import { useVoiceCommands } from "../voice/registry";
import { suspendMic, resumeMic } from "../voice/micOwner";
import {
    TRIVIA_CHOICES,
    AUDIO_TRIVIA_CATEGORIES,
    getQuestionFormatLabel,
    getTextCategories,
    normalizeTextCategory,
    hasAudioTrivia,
    hasTextTrivia,
    getTriviaModeLabel,
    getAudioCategoryLabel,
    getTextCategoryLabel
} from "../triviaModes";
import AudioRecorder from './AudioRecorder.jsx';
import RecordingGuide from './RecordingGuide.jsx';
import RecordingProgress from "./RecordingProgress.jsx";



//ASSETS
import LoopIcon from '@material-ui/icons/Loop';

// displays bounty in coins for a single task
// function Taskbounty(props) {
//     return (
//         <div class="shop-taskbounty-wrapper">
//             Bounty: 
//             <img class="shop-taskbounty-coin-icon" src={CoinIcon} alt="Coins: "/>
//             {props.bounty}
//         </div>
//     );
// }


// coming soon card under the spending section
// function SpendComingSoon() {
//     return (
//         <div class="shop-spend-comingsoon-wrapper">
//             Coming Soon!
//         </div>
//     );
// }

// hook for displaying transcript options
function TranscriptOption(props) {

    function handleRecord() {
        props.setTranscript(props.transcript);
        props.setAudios(Array.apply(null, Array(props.transcript['tokenizations'].length)).map(function () {return undefined}));
        props.setShopScreen("recording");
    }

    return (
        <div class="shop-selectingtranscript-transcript-wrapper">
            <div class="shop-selectingtranscript-transcript-body-wrapper">
                <div class="shop-selectingtranscript-transcript-body">
                    {props.transcript.originalCategory && (
                        <div style={{
                            fontWeight: 600,
                            marginBottom: "0.5rem"
                        }}>
                            Category: {props.transcript.originalCategory}
                        </div>
                    )}
                    {props.transcript['transcript']}
                </div>
            </div>
            <div class="shop-selectingtranscript-transcript-footer">
                <div class="shop-selectingtranscript-pool-badge">
                    {props.transcript.modality === "audio"
                        ? "Audio Trivia"
                        : "Text Trivia"}
                    {" · "}
                    {props.transcript.modality === "audio"
                        ? getAudioCategoryLabel(props.transcript.category)
                        : getTextCategoryLabel(props.transcript.category)}
                    {props.transcript.modality === "text" && (
                        " · " + getQuestionFormatLabel(
                            props.transcript.questionFormat
                            || "pyramidal"
                        )
                    )}
                    {" · "}
                    {props.transcript.recorded
                        ? "Re-recording"
                        : "New question"}
                </div>

                <div onClick={handleRecord} class="shop-selectingtranscript-record-btn">
                    Record &#187;
                </div>
            </div>
        </div>
    );
}

// hook that formats recording into sentence by sentence
function Sentence(props) {
    return (
        <div class="shop-sentence-wrapper">
            <div class="shop-sentence-transcript-wrapper">
                {props.transcript}
            </div>
            <AudioRecorder
                setAudio={props.setAudio}
                index={props.index}
                onStatusChange={props.onStatusChange}
                disabled={props.disabled}
            />
        </div>
    );
}

// hook for the shop
const RECORDING_TYPES = TRIVIA_CHOICES;

function validateRecordingSettings(settings) {
    if (!settings || !RECORDING_TYPES.some(
        choice =>
            choice.mode === settings.recordingMode &&
            choice.format === settings.questionFormat
    )) {
        return null;
    }

    if (!["recommended", "all"].includes(
        settings.recordingPreference
    )) {
        return null;
    }

    const audioValid = AUDIO_TRIVIA_CATEGORIES.some(
        category => category.id === settings.audioCategory
    );

    const textValid = !hasTextTrivia(settings.recordingMode) ||
        getTextCategories(settings.questionFormat).some(
            category => category.id === settings.textCategory
        );

    if (!audioValid || !textValid) return null;

    return {
        recordingMode: settings.recordingMode,
        questionFormat: settings.questionFormat,
        audioCategory: settings.audioCategory,
        textCategory: hasTextTrivia(settings.recordingMode)
            ? settings.textCategory : "any",
        recordingPreference: settings.recordingPreference
    };
}


function Shop() {
    const recordingTypes = useTriviaChoices();
    const [shopScreen, setShopScreen] = useState("home");
    const [recordingPreference, setRecordingPreference] =
        useState("recommended");

    const [savedAnswer, setSavedAnswer] = useState("");
    const [answerRevealed, setAnswerRevealed] = useState(false);

    const [showRecordingGuide, setShowRecordingGuide] = useState(false);

    const [recorderStatuses, setRecorderStatuses] = useState({});
    const recorderStatusesRef = useRef({});

    const busyStatuses = [
        "requesting",
        "recording",
        "paused",
        "processing"
    ];

    const recordingBusy = Object.values(
        recorderStatuses
    ).some(status => busyStatuses.includes(status));

    function handleRecorderStatus(index, status) {
        const next = {
            ...recorderStatusesRef.current,
            [index]: status
        };

        recorderStatusesRef.current = next;
        setRecorderStatuses(next);

        if (Object.values(next).some(
            status => busyStatuses.includes(status)
        )) {
            suspendMic("shop-question-recording");
        } else {
            resumeMic("shop-question-recording");
        }
    }

    function hasBusyRecorder() {
        return Object.values(
            recorderStatusesRef.current
        ).some(status => busyStatuses.includes(status));
    }

    useEffect(() => {
        if (shopScreen !== "recording") {
            recorderStatusesRef.current = {};
            setRecorderStatuses({});
            resumeMic("shop-question-recording");
        }
    }, [shopScreen]);

    useEffect(() => {
        return () => resumeMic("shop-question-recording");
    }, []);

    function openRecordingGuide() {
        if (hasBusyRecorder()) return;
        setShowRecordingGuide(true);
    }

    function recordingHelp() {
        return (
            <>
                <button
                    type="button"
                    className="play-howto-btn"
                    onClick={openRecordingGuide}
                    disabled={
                        shopScreen === "recording" &&
                        recordingBusy
                    }
                    title={
                        recordingBusy
                            ? "Stop or redo the current recording before opening the tutorial."
                            : "Learn how to record questions"
                    }
                    style={{ alignSelf: "flex-end", marginBottom: "1rem" }}
                >
                    How to Record
                </button>

                {showRecordingGuide && (
                    <RecordingGuide
                        onClose={() => setShowRecordingGuide(false)}
                    />
                )}
            </>
        );
    }
    const [recordingMode, setRecordingMode] = useState("audio_trivia");
    const [audioCategory, setAudioCategory] = useState("any");
    const [textCategory, setTextCategory] = useState("any");
    const [questionFormat, setQuestionFormat] = useState(
        "any"
    );

    function changeQuestionFormat(format) {
        setQuestionFormat(format);
        setTextCategory(previous =>
            normalizeTextCategory(previous, format)
        );
    }
    const recordingType = RECORDING_TYPES.find(
        choice => choice.mode === recordingMode &&
            choice.format === questionFormat
    )?.id;

    function changeRecordingType(type) {
        const choice = RECORDING_TYPES.find(
            item => item.id === type
        );

        if (!choice) return;

        setRecordingMode(choice.mode);
        changeQuestionFormat(choice.format);
    }

    const requestPendingRef = useRef(false);
    const [transcripts, setTranscripts] = useRecoilState(TRANSCRIPTS);
    const alert = useAlert()
    const [transcript, setTranscript] = useState({"transcript": ""});
    const [audios, setAudios] = useState([]);
    const [savedDraft, setSavedDraft] = useState(null);
    const [draftChecking, setDraftChecking] = useState(true);

    const activeDraftRef = useRef(null);
    const recordingSelectionRef = useRef(null);
    const uploadPendingRef = useRef(false);

    const urls = useRecoilValue(URLS);
    const modelPreferences = useRecoilValue(MODEL_PREFERENCES);

    useEffect(() => {
        let active = true;
        let generation = 0;
        let previousUid;

        const unsubscribe = firebase.auth().onAuthStateChanged(
            async user => {
                const request = ++generation;
                const uid = user?.uid;

                if (
                    previousUid !== undefined &&
                    previousUid !== uid
                ) {
                    activeDraftRef.current = null;
                    recordingSelectionRef.current = null;
                    setSavedAnswer("");
                    setAnswerRevealed(false);
                    setAudios([]);
                    setTranscript({ transcript: "" });
                    setShopScreen("home");
                }

                previousUid = uid;

                setSavedDraft(null);
                setDraftChecking(true);

                try {
                    const draft = uid
                        ? await loadRecordingDraft(uid)
                        : null;

                    if (active && request === generation) {
                        setSavedDraft(draft);
                    }
                } catch {
                    // Regular recording still works without IndexedDB.
                } finally {
                    if (active && request === generation) {
                        setDraftChecking(false);
                    }
                }
            }
        );

        return () => {
            active = false;
            unsubscribe();
        };
    }, []);

    function resumeSavedDraft() {
        const user = firebase.auth().currentUser;

        if (!savedDraft || savedDraft.uid !== user?.uid) {
            return;
        }

        activeDraftRef.current = savedDraft;

        const settings = validateRecordingSettings(
            savedDraft.recordingSettings
        );

        recordingSelectionRef.current = settings;

        if (settings) {
            setRecordingMode(settings.recordingMode);
            setQuestionFormat(settings.questionFormat);
            setAudioCategory(settings.audioCategory);
            setTextCategory(settings.textCategory);
            setRecordingPreference(settings.recordingPreference);
        }

        setTranscript(savedDraft.question);
        setAudios(savedDraft.audios);
        setShopScreen("retryUpload");
    }

    async function discardSavedDraft() {
        const user = firebase.auth().currentUser;

        if (!savedDraft || savedDraft.uid !== user?.uid) {
            return;
        }

        if (!window.confirm(
            "Permanently discard this unfinished recording?"
        )) return;

        try {
            await deleteRecordingDraft(user.uid, savedDraft.id);

            activeDraftRef.current = null;
            setSavedDraft(null);
            setAudios([]);
            setTranscript({ transcript: "" });
        } catch {
            alert.error("Unable to discard the saved recording.");
        }
    }


    useEffect(() => {
        function returnToRecordingHome() {
            if (requestPendingRef.current ||
                shopScreen === "submitting") {
                return;
            }

            if (shopScreen === "home") {
                return;
            }

            if (shopScreen === "recording") {
                const confirmed = window.confirm(
                    "Return to recording selection? " +
                    "Unsaved recordings will be discarded."
                );

                if (!confirmed) return;
            }

            setShowRecordingGuide(false);
            setAudios([]);
            setTranscript({ transcript: "" });
            setShopScreen("home");
        }

        window.addEventListener(
            "earudite:record-home",
            returnToRecordingHome
        );

        return () => {
            window.removeEventListener(
                "earudite:record-home",
                returnToRecordingHome
            );
        };
    }, [shopScreen]);

    function setAudio(index, audio) {
        setAudios((previous) => {
            const next = [...previous];
            next[index] = audio;
            return next;
        });
    }

    function currentRecordingSettings() {
        return {
            recordingMode,
            questionFormat,
            audioCategory,
            textCategory,
            recordingPreference
        };
    }

    function rerollTranscripts() {
        return requestRecordingQuestions(
            currentRecordingSettings()
        );
    }

    function changeRecordingSettings() {
        if (requestPendingRef.current) return;

        setSavedAnswer("");
        setAnswerRevealed(false);
        setShopScreen("home");
    }

    function continueRecording() {
        if (!recordingSelectionRef.current) {
            changeRecordingSettings();
            return;
        }

        return requestRecordingQuestions(
            recordingSelectionRef.current
        );
    }

    async function requestRecordingQuestions(selection) {
        if (requestPendingRef.current || draftChecking) return;

        const settings = validateRecordingSettings(selection);

        if (!settings) {
            alert.error("Please choose your recording settings.");
            setShopScreen("home");
            return;
        }

        const user = firebase.auth().currentUser;

        if (!user) {
            alert.error("Please sign in again.");
            return;
        }

        if (savedDraft) {
            alert.error(
                "Resume or discard your unfinished recording first."
            );
            return;
        }

        requestPendingRef.current = true;
        setSavedAnswer("");
        setAnswerRevealed(false);
        setShopScreen("loading");

        const params = {
            questionMode: settings.recordingMode,
            questionFormat: hasTextTrivia(settings.recordingMode)
                ? settings.questionFormat
                : "any",
            audioCategory: settings.audioCategory,
            textCategory: settings.textCategory,
            recordingPreference: settings.recordingPreference,
            batchSize: 4,
            pool: Math.random() < 0.5
                ? "recorded"
                : "unrecorded"
        };

        try {
            const token = await user.getIdToken();

            if (firebase.auth().currentUser?.uid !== user.uid) {
                return;
            }

            const response = await axios.get(
                urls["dataflow"] + "/question/unrec",
                {
                    params,
                    headers: { Authorization: token },
                    timeout: 30000
                }
            );

            if (firebase.auth().currentUser?.uid !== user.uid) {
                return;
            }

            const results = response.data.results;

            if (!Array.isArray(results) || !results.length) {
                throw new Error("No questions available");
            }

            recordingSelectionRef.current = settings;

            setTranscripts([results, [], []]);
            setShopScreen("selectingtranscript");

        } catch (error) {
            if (firebase.auth().currentUser?.uid !== user.uid) {
                return;
            }

            setShopScreen("home");

            if (error.response?.status === 404) {
                alert.error(
                    "No questions available for this selection. " +
                    "Try another category."
                );
            } else if (
                error.code === "ECONNABORTED" ||
                error.code === "ETIMEDOUT"
            ) {
                alert.error(
                    "Loading recording questions timed out. " +
                    "Please try again."
                );
            } else {
                alert.error("Could not load recording questions.");
            }
        } finally {
            requestPendingRef.current = false;
        }
    }

    function submitAudios() {
        if (showRecordingGuide || hasBusyRecorder()) {
            alert.error(
                "Finish the current recording before submitting."
            );
            return;
        }

        const expected = transcript.tokenizations?.length || 0;

        if (
            expected === 0 ||
            audios.length !== expected ||
            Array.from(audios).some(
                audio => !(audio instanceof Blob) ||
                    audio.size <= 44
            )
        ) {
            alert.error(
                "Please record all sentences before submitting."
            );
            return;
        }

        submitAudios2();
    }

    // Voice commands for the recording flow. The list is rebuilt per sub-screen rather than
    // guarded, because the registry scopes commands by mount: "reroll" simply does not exist
    // unless the transcript picker is showing, so it can't fire from the difficulty screen.
    const voiceCommands = [];
    if (shopScreen === 'home') {

        voiceCommands.push({
            id: "shop.startRecording",
            label: "Start Recording",
            phrases: [
                "start recording",
                "record questions",
                "find questions"
            ],
            run: rerollTranscripts
        });

        RECORDING_TYPES.forEach((type) => {
            voiceCommands.push({
                id: "shop.type." + type.id,
                label: type.label,
                phrases: type.phrases,
                run: () => changeRecordingType(type.id),
            });
        });

        if (hasAudioTrivia(recordingMode)) {
            AUDIO_TRIVIA_CATEGORIES.forEach((c) => {
                const name = c.label.toLowerCase();

                voiceCommands.push({
                    id: "shop.audio.cat." + c.id,
                    label: "Audio category: " + c.label,
                    phrases: [
                        "audio category " + name,
                        name + " audio category",
                        ...(recordingMode === "audio_trivia"
                            ? ["category " + name, name + " category"]
                            : [])
                    ],
                    run: () => setAudioCategory(c.id),
                });
            });
        }

        if (hasTextTrivia(recordingMode)) {
            getTextCategories(questionFormat).forEach((c) => {
                const name = c.label.toLowerCase();

                voiceCommands.push({
                    id: "shop.text.cat." + c.id,
                    label: "Text category: " + c.label,
                    phrases: [
                        "text category " + name,
                        name + " text category",
                        ...(recordingMode === "text_trivia"
                            ? ["category " + name, name + " category"]
                            : [])
                    ],
                    run: () => setTextCategory(c.id),
                });
            });
        }
    } else if (shopScreen === 'selectingtranscript') {
        voiceCommands.push(
            // "refresh" is what the circular-arrow icon reads as to most people; the button's only
            // name is aria-label="Reroll", so without these the word matched nothing at all here.
            { id: 'shop.reroll', label: 'Reroll', phrases: ['reroll', 'refresh', 'reload', 'shuffle', 'update', 'different questions', 'new questions'], run: rerollTranscripts },
            { id: 'shop.back', label: 'Back', phrases: ['go back', 'back', 'cancel'], run: () => setShopScreen('home') },
        );
    } else if (shopScreen === 'recording') {
        voiceCommands.push(
            // Confirmed: submitting uploads every recorded sentence and ends the session, and it
            // cannot be undone from the UI.
            { id: 'shop.submit', label: 'Submit recording', phrases: ['submit recording', 'submit recordings', 'upload recording', 'done recording'], run: submitAudios, confirm: true },
            { id: 'shop.backToPick', label: 'Back', phrases: ['go back', 'back', 'cancel'], run: () => setShopScreen('selectingtranscript') },
        );
    } else if (shopScreen === "recordingSaved") {
        if (recordingSelectionRef.current) {
            voiceCommands.push({
                id: "shop.continueRecording",
                label: "Continue Recording",
                phrases: [
                    "continue recording",
                    "more questions",
                    "record another question"
                ],
                run: continueRecording
            });
        }

        voiceCommands.push({
            id: "shop.changeRecordingSettings",
            label: "Change Recording Settings",
            phrases: [
                "change recording settings",
                "change question type",
                "change category",
                "back to recording menu"
            ],
            run: changeRecordingSettings
        });
    }
    useVoiceCommands(
        'shop',
        showRecordingGuide || recordingBusy
            ? []
            : voiceCommands
    );

    async function clearSubmittedDraft(uid) {
        const draft = activeDraftRef.current;

        if (!draft || draft.uid !== uid) return;

        try {
            await deleteRecordingDraft(uid, draft.id);

            setSavedDraft(previous =>
                previous?.id === draft.id ? null : previous
            );
        } catch {
            alert.error(
                "Recording saved, but the browser backup " +
                "could not be cleared."
            );
        }

        activeDraftRef.current = null;
    }

    async function submitAudios2() {
        if (uploadPendingRef.current) return;

        if (
            !audios.length ||
            audios.length !== transcript.tokenizations?.length ||
            !Array.from(audios).every(
                audio => audio instanceof Blob && audio.size > 0
            )
        ) {
            alert.error("Complete all recording segments first.");
            return;
        }

        uploadPendingRef.current = true;
        setShopScreen("submitting");

        const preferredModel =
            activeDraftRef.current?.preferredModel ??
            modelPreferences.questionModel;
        const formdata = new FormData();
        const qb_ids = Array.apply(null, Array(audios.length)).map(function () { return transcript.id; });
        const recTypes = Array.apply(null, Array(audios.length)).map(function () { return "normal"; });
        const sentenceIds = Array.apply(null, Array(audios.length)).map(function (x, i) { return i; });
        const diarMetadatas = Array.apply(null, Array(audios.length)).map(function () { return ""; });
        // Not transcribed live — tagged so a future accuracy pipeline can find these by model.
        const preferredModels = Array.apply(null, Array(audios.length)).map(function () { return preferredModel; });
        audios.forEach((element) => {
            formdata.append("audio", element);
        });
        qb_ids.forEach((element) => {
            formdata.append("qb_id", element);
        });
        recTypes.forEach((element) => {
            formdata.append("recType", element);
        });
        preferredModels.forEach((element) => {
            formdata.append("preferredModel", element);
        });
        if(transcript.hasOwnProperty('sentenceId')) {
            sentenceIds.forEach((element) => {
                formdata.append("sentenceId", element);
            }); 
        }
        diarMetadatas.forEach((element) => {
            formdata.append("diarMetadata", element);
        });
        const config = {
            headers: { 'content-type': 'multipart/form-data' },
            timeout: 120000
        }
        let uploadAcknowledged = false;

        try {
            const user = firebase.auth().currentUser;

            if (!user) {
                throw new Error("Please sign in again");
            }

            if (
                activeDraftRef.current &&
                activeDraftRef.current.uid !== user.uid
            ) {
                throw new Error("Recording account changed");
            }

            try {
                const draft = await saveRecordingDraft(
                    user.uid,
                    transcript,
                    audios,
                    preferredModel,
                    activeDraftRef.current?.id,
                    recordingSelectionRef.current
                );

                activeDraftRef.current = draft;
                setSavedDraft(draft);
            } catch {
                alert.error(
                    "Browser backup unavailable. Keep this " +
                    "page open until your upload succeeds."
                );
            }

            if (firebase.auth().currentUser?.uid !== user.uid) {
                throw new Error("Please sign in again");
            }

            const freshToken = await user.getIdToken(true);
            config.headers.Authorization = freshToken;
            axios.defaults.headers.common["Authorization"] = freshToken;

            const response = await axios.post(
                urls['dataflow'] + "/audio",
                formdata,
                config
            );

            uploadAcknowledged = true;
            if (response.data?.localStored === true &&
                response.data?.batchId) {
                await clearSubmittedDraft(user.uid);
                setAudios([]);
                setSavedAnswer(
                    typeof response.data.expectedAnswer === "string"
                        ? response.data.expectedAnswer
                        : ""
                );
                setAnswerRevealed(false);
                setShopScreen("recordingSaved");
                return;
            }


            const pointers = response.data?.prescreenPointers;

            if (
                !Array.isArray(pointers) ||
                pointers.length !== audios.length ||
                new Set(pointers).size !== audios.length
            ) {
                throw new Error("Invalid submission confirmation");
            }

            const remaining = new Set(pointers);
            const deadline = Date.now() + 180000;

            while (remaining.size > 0 && Date.now() < deadline) {
                const results = await Promise.all(
                    Array.from(remaining).map(async (pointer) => {
                        const statusResponse = await axios.get(
                            urls['dataflow'] +
                            "/prescreen/" +
                            encodeURIComponent(pointer),
                            { timeout: 10000 }
                        );

                        return {
                            pointer,
                            ...statusResponse.data
                        };
                    })
                );

                for (const result of results) {
                    if (
                        result.status === "err" ||
                        (
                            result.status === "finished" &&
                            result.accepted === false
                        )
                    ) {
                        throw new Error("recording_processing_failed");
                    }

                    if (
                        result.status === "finished" &&
                        result.accepted === true
                    ) {
                        remaining.delete(result.pointer);
                    }
                }

                if (remaining.size > 0) {
                    await new Promise(
                        resolve => setTimeout(resolve, 2000)
                    );
                }
            }

            if (remaining.size > 0) {
                throw new Error("processing_confirmation_timeout");
            }

            await clearSubmittedDraft(user.uid);
            setAudios([]);
            setShopScreen("home");

            alert.success(
                "Recording submitted successfully. Pending manual review."
            );

        } catch (error) {
            setShopScreen("retryUpload");

            if (error.message === "recording_processing_failed") {
                alert.error(
                    "Recording processing failed. Please check your recording history before trying again."
                );
            } else if (
                uploadAcknowledged ||
                !error.response ||
                error.response.status >= 500
            ) {
                alert.error(
                    "Submission could not be confirmed. Please check your recording history before submitting again."
                );
            } else {
                alert.error(
                    "Recording upload was rejected. Please try again."
                );
            }
        } finally {
            uploadPendingRef.current = false;
        }

      };

    if(shopScreen === "home") {
        return (
            <div className="shop-content-wrapper shop-home-content">
                {recordingHelp()}

                {savedDraft && (
                    <section className="shop-draft-notice">
                        <h3>Unfinished recording found</h3>

                        <p>
                            {savedDraft.audios.length} recorded {
                                savedDraft.audios.length === 1
                                    ? "segment is"
                                    : "segments are"
                            } saved in this browser.
                        </p>

                        <div className="shop-draft-actions">
                        <button
                            type="button"
                            className="shop-draft-button primary"
                            onClick={resumeSavedDraft}
                        >
                            Resume Upload
                        </button>

                        <button
                            type="button"
                            className="shop-draft-button danger"
                            onClick={discardSavedDraft}
                        >
                            Discard Draft
                        </button>
                        </div>
                    </section>
                )}

                {/* <div class="shop-title">Spend</div>
                <div class="shop-title-divider"></div>
                <div class="shop-spend-wrapper">
                    <SpendComingSoon/>
                    <SpendComingSoon/>
                    <SpendComingSoon/>
                    <SpendComingSoon/>
                </div>
                <div class="shop-title">Earn</div>
                <div class="shop-title-divider"></div> */}
                <RecordingProgress baseURL={urls["dataflow"]}/>

                <div className="shop-recording-mode-section">
                    <div className="shop-recording-mode-heading">
                        Choose your question type
                    </div>

                    <div className="shop-recording-mode-options" style={{
                        display: "grid",
                        gridTemplateColumns: "repeat(2, minmax(0, 1fr))"
                    }}>
                        {recordingTypes.map((type) => (
                            <button
                                type="button"
                                key={type.id}
                                aria-pressed={recordingType === type.id}
                                className={
                                    "shop-recording-mode-option " +
                                    (recordingType === type.id
                                        ? "selected"
                                        : "")
                                }
                                onClick={() => changeRecordingType(type.id)}
                            >
                                <strong>{type.label}</strong>
                                <span>{type.help}</span>
                            </button>
                        ))}
                    </div>

                    {hasAudioTrivia(recordingMode) && (
                        <div className="shop-category-picker-wrapper">
                            <label
                                className="shop-category-picker-label"
                                htmlFor="shop-audio-category"
                            >
                                Audio category
                            </label>

                            <select
                                id="shop-audio-category"
                                className="shop-category-picker-select"
                                value={audioCategory}
                                onChange={(e) => setAudioCategory(e.target.value)}
                            >
                                {AUDIO_TRIVIA_CATEGORIES.map((c) => (
                                    <option key={c.id} value={c.id}>
                                        {c.label}
                                    </option>
                                ))}
                            </select>
                        </div>
                    )}

                    {hasTextTrivia(recordingMode) && (
                        <div className="shop-category-picker-wrapper">
                            <label
                                className="shop-category-picker-label"
                                htmlFor="shop-text-category"
                            >
                                Text category
                            </label>

                            <select
                                id="shop-text-category"
                                className="shop-category-picker-select"
                                value={textCategory}
                                onChange={(e) => setTextCategory(e.target.value)}
                            >
                                {getTextCategories(questionFormat).map((c) => (
                                    <option key={c.id} value={c.id}>
                                        {c.label}
                                    </option>
                                ))}
                            </select>
                        </div>
                    )}

                    {hasTextTrivia(recordingMode) &&
                        questionFormat !== "single_clue" && (
                        <div className="shop-category-picker-wrapper">
                            <label
                                className="shop-category-picker-label"
                                htmlFor="shop-recording-preference"
                            >
                                Pyramidal question pool
                            </label>

                            <select
                                id="shop-recording-preference"
                                className="shop-category-picker-select"
                                value={recordingPreference}
                                onChange={e =>
                                    setRecordingPreference(e.target.value)
                                }
                            >
                                <option value="recommended">
                                    Recommended (newer, easy/medium)
                                </option>
                                <option value="all">
                                    All difficulties and tournaments
                                </option>
                            </select>
                        </div>
                    )}

                </div>

                <div className="shop-earn-wrapper">
                    <button
                        type="button"
                        className="shop-recording-mode-option selected"
                        onClick={rerollTranscripts}
                        disabled={draftChecking || Boolean(savedDraft)}
                    >
                        <strong>Start Recording</strong>
                    </button>
                </div>
            </div>
        );
    } else if(shopScreen === "selectingtranscript") {
        const candidates = transcripts[0] || [];

        return (
            <div class="shop-content-wrapper">
                {recordingHelp()}
                <div class="shop-selectingtranscript-title">
                    Select a question to record
                </div>
                <div className="shop-recording-selection-summary">
                    {getTriviaModeLabel(recordingMode)}
                    {hasTextTrivia(recordingMode) &&
                        " · " + getQuestionFormatLabel(questionFormat)}
                    {hasAudioTrivia(recordingMode) &&
                        " · Audio: " + getAudioCategoryLabel(audioCategory)}
                    {hasTextTrivia(recordingMode) &&
                        " · Text: " + getTextCategoryLabel(textCategory)}
                </div>

                {candidates.length < 4 && (
                    <div className="shop-recording-selection-summary">
                        {candidates.length} matching questions available in this batch.
                    </div>
                )}

                <div className="shop-recording-candidate-grid">
                    {candidates.map((candidate) => (
                        <TranscriptOption
                            key={candidate.dataset + "-" + candidate.id}
                            bounty={50}
                            setShopScreen={setShopScreen}
                            setTranscript={setTranscript}
                            transcript={candidate}
                            setAudios={setAudios}
                        />
                    ))}
                </div>
                <div class="shop-selectingtranscript-footer-wrapper">
                    <div class="shop-selectingtranscript-placeholder"></div>
                    <div onClick={() => {setShopScreen("home")}} class="shop-selectingtranscript-cancel-btn">
                        Back
                    </div>
                    <div onClick={rerollTranscripts} aria-label="Reroll" title="Reroll" class="shop-selectingtranscript-reroll-btn shop-selectingtranscript-reroll-btn-hvr-rotate">
                        <LoopIcon style={{color: "white", height: "2.5rem"}}/>
                    </div>
                </div>
                
            </div>
        );
    } else if(shopScreen === "loading") {
        return (
            <div class="shop-content-wrapper">
                <div class="shop-selectingtranscript-loading-wrapper">
                    Loading, please wait...
                </div>
            </div>
        );
    
    } else if (shopScreen === "recordingSaved") {
        return (
            <div className="shop-content-wrapper">
                <section style={{
                    padding: "40px 24px",
                    textAlign: "center",
                    maxWidth: "720px",
                    margin: "0 auto"
                }}>
                    <h2>Recording saved successfully!</h2>

                    <p>Your recording is pending manual review.</p>

                    {savedAnswer && (
                        <button
                            type="button"
                            onClick={() => setAnswerRevealed(
                                previous => !previous
                            )}
                            aria-expanded={answerRevealed}
                            style={{
                                padding: "12px 24px",
                                margin: "16px",
                                cursor: "pointer"
                            }}
                        >
                            {answerRevealed
                                ? "Hide Answer"
                                : "Reveal Answer"}
                        </button>
                    )}

                    {answerRevealed && savedAnswer && (
                        <div
                            aria-live="polite"
                            style={{
                                padding: "20px",
                                background: "#eef2ff",
                                borderRadius: "12px",
                                margin: "12px 0 24px"
                            }}
                        >
                            <strong>Answer</strong>
                            <p>{savedAnswer}</p>
                        </div>
                    )}

                    <div className="shop-draft-actions">
                        {recordingSelectionRef.current && (
                            <button
                                type="button"
                                className="shop-draft-button primary"
                                onClick={continueRecording}
                            >
                                Continue Recording
                            </button>
                        )}

                        <button
                            type="button"
                            className={
                                "shop-draft-button" +
                                (!recordingSelectionRef.current
                                    ? " primary" : "")
                            }
                            onClick={changeRecordingSettings}
                        >
                            Change Recording Settings
                        </button>
                    </div>

                    <p style={{
                        color: "#66738b",
                        fontSize: "0.85rem"
                    }}>
                        {recordingSelectionRef.current
                            ? "Continue with the same question type and category, or change your settings."
                            : "Choose the settings for your next recording."}
                    </p>
                </section>
            </div>
        );

    } else if (shopScreen === "retryUpload") {
        return (
            <div className="shop-content-wrapper">
                <section className="shop-draft-notice shop-draft-retry">
                <h2>Upload unfinished</h2>
                <p>
                    {savedDraft &&
                        activeDraftRef.current?.id === savedDraft.id
                        ? "Your recording is saved in this browser. " +
                          "You can refresh and resume this upload."
                        : "Your recordings are still available. " +
                          "Please retry without refreshing the page."}
                </p>
                <div className="shop-draft-actions">
                <button
                    type="button"
                    className="shop-draft-button primary"
                    onClick={submitAudios2}
                >
                    Retry Upload
                </button>

                {savedDraft &&
                    activeDraftRef.current?.id === savedDraft.id && (
                    <button
                        type="button"
                        className="shop-draft-button"
                        onClick={() => {
                            activeDraftRef.current = null;
                            setAudios([]);
                            setTranscript({ transcript: "" });
                            setShopScreen("home");
                        }}
                    >
                        Back to Recording Menu
                    </button>
                )}
                </div>
                </section>
            </div>
        );
    } else if (shopScreen === "submitting") {

        return (
            <div class="shop-content-wrapper">
                <div class="shop-selectingtranscript-loading-wrapper">
                    Submitting, please wait...
                </div>
            </div>
        );
    } else if(shopScreen === "recording") {
        let sentences = [];
        transcript['tokenizations'].forEach(element => {
            sentences.push(transcript['transcript'].substring(element[0], element[1]));
        });
    
        return (
            <div class="shop-content-wrapper">
                
                {recordingHelp()}

                <div class="shop-sentences-wrapper">
                    <div class="shop-recording-instructions">
                        <b>Instructions:</b> Read through the sentence before recording to ensure you are prepared to speak smoothly and consistently. All sentences must be recorded to submit, and upon submission they will pass through a pre-screening process.
                    </div>
                    {transcript.modality === "audio" && (
                        <div
                            role="note"
                            style={{
                                background: "#eff2fc",
                                border: "1px solid #6287f7",
                                borderRadius: "0.75rem",
                                padding: "1rem",
                                margin: "0 0 1rem 0",
                                color: "#243049",
                                lineHeight: 1.6,
                                textAlign: "left"
                            }}
                        >
                            <strong>Audio Question Recording:</strong>{" "}
                            Record only the written text of the question.
                            You do not need to record or reproduce the
                            original audio clue. The original audio clip
                            will be played separately during gameplay.
                        </div>
                    )}

                    {sentences.map((sentence, index) =>
                        <Sentence
                            transcript={sentence}
                            key={transcript.id + "-" + index}
                            setAudio={setAudio}
                            index={index}
                            onStatusChange={handleRecorderStatus}
                            disabled={
                                showRecordingGuide ||
                                Object.entries(recorderStatuses).some(
                                    ([otherIndex, status]) =>
                                        Number(otherIndex) !== index &&
                                        busyStatuses.includes(status)
                                )
                            }
                        />
                    )}
                    <div class="shop-sentences-btn-wrapper">
                        <div
                            onClick={submitAudios}
                            class="shop-sentences-submit"
                            aria-disabled={
                                recordingBusy || showRecordingGuide
                            }
                            style={{
                                opacity:
                                    recordingBusy || showRecordingGuide
                                        ? 0.5
                                        : 1,
                                cursor:
                                    recordingBusy || showRecordingGuide
                                        ? "not-allowed"
                                        : "pointer"
                            }}
                        >
                            Submit
                        </div>
                        <div onClick={() => {setShopScreen("selectingtranscript")}} class="shop-sentences-cancel">
                            Back
                        </div>
                    </div>
                </div>
            </div>
        );
    } else {
        return (
            <div>

            </div>
        );
    }
    
}

export default Shop;