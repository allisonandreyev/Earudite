// JEOPARDY_FRONTEND_FORMAT_V1

import { useState, useEffect } from "react";
import { useRecoilValue } from "recoil";
import axios from "axios";
import { URLS } from "./store";
import {
    normalizeDifficultyRange,
    supportsDifficulty
} from "./pyramidalDifficulty";

export function useHumanReadingAvailability() {
    const urls = useRecoilValue(URLS);
    const baseURL = urls["dataflow"];

    const [availability, setAvailability] = useState({
        audio: null,
        text: null,
        pyramidal: null,
        single_clue: null,
        count: null,
        loading: true,
        error: false
    });

    useEffect(() => {
        let active = true;
        let inFlight = false;
        let lastSuccessAt = 0;

        async function refresh() {
            if (!active || inFlight) return;

            inFlight = true;

            try {
                const response = await axios.get(
                    baseURL + "/question/human_count",
                    { timeout: 30000 }
                );

                const { audio, text, count } = response.data;

                // Older API versions only return aggregate counts.
                // Treat those text recordings as pyramidal.

                const pyramidal =
                    response.data.pyramidal ?? text;

                const single_clue =
                    response.data.single_clue ?? 0;

                if (
                    !Number.isInteger(pyramidal) ||
                    !Number.isInteger(single_clue) ||
                    pyramidal < 0 ||
                    single_clue < 0 ||
                    pyramidal + single_clue !== text
                ) {
                    throw new Error(
                        "Invalid format-specific human reading counts"
                    );
                }

                if (
                    !Number.isInteger(audio) ||
                    !Number.isInteger(text) ||
                    !Number.isInteger(count) ||
                    audio < 0 ||
                    text < 0 ||
                    count !== audio + text
                ) {
                    throw new Error(
                        "Invalid human reading counts"
                    );
                }

                lastSuccessAt = Date.now();

                if (active) {
                    setAvailability({
                        audio,
                        text,
                        count,
                        pyramidal,
                        single_clue,
                        byCategory: response.data.byCategory ?? null,
                        byDifficulty: response.data.byDifficulty ?? null,
                        loading: false,
                        error: false
                    });
                }

            } catch {
                if (active) {
                    setAvailability(previous => (
                        Number.isInteger(previous.count) &&
                        Date.now() - lastSuccessAt < 180000
                            ? { ...previous, loading: false }
                            : {
                                audio: null,
                                text: null,
                                pyramidal: null,
                                single_clue: null,
                                count: null,
                                loading: false,
                                error: true
                            }
                    ));
                }

            } finally {
                inFlight = false;
            }
        }

        refresh();

        const timer = setInterval(
            refresh,
            30000
        );

        return () => {
            active = false;
            clearInterval(timer);
        };

    }, [baseURL]);

    return availability;
}


export function getHumanReadingAvailability(
    mode,
    availability,
    questionFormat = "any",
    audioCategory = "any",
    textCategory = "any",
    difficultyRange = "any"
) {
    if (availability.loading) {
        return {
            available: false,
            count: null,
            message: "Checking human recording availability..."
        };
    }

    if (availability.error) {
        return {
            available: false,
            count: null,
            message: "Unable to check human recording availability."
        };
    }

    function categoryCount(group, category, total) {
        if (category === "any") return total;

        const counts = availability.byCategory?.[group];

        if (!counts) return null;

        const count = counts[category] ?? 0;

        return Number.isInteger(count) && count >= 0
            ? count : null;
    }

    const audio = categoryCount(
        "audio", audioCategory, availability.audio
    );

    const legacyToJeopardy = {
        "Science": "Science & Technology",
        "Mythology": "Mythology & Folklore",
        "Trash": "Pop Culture & Entertainment"
    };

    const jeopardyToLegacy = Object.fromEntries(
        Object.entries(legacyToJeopardy).map(
            ([legacy, modern]) => [modern, legacy]
        )
    );

    const pyramidalCategory = questionFormat === "any"
        ? (jeopardyToLegacy[textCategory] ?? textCategory)
        : textCategory;

    const singleClueCategory = questionFormat === "any"
        ? (legacyToJeopardy[textCategory] ?? textCategory)
        : textCategory;

    let pyramidal = categoryCount(
        "pyramidal", pyramidalCategory,
        availability.pyramidal ?? availability.text
    );

    const range = normalizeDifficultyRange(difficultyRange);

    if (
        supportsDifficulty(mode, questionFormat)
        && range !== "any"
    ) {
        const [low, high] = range.split(",").map(Number);
        const tiers = availability.byDifficulty?.pyramidal;

        if (!tiers) {
            return {
                available: false,
                count: null,
                message: "Difficulty availability is not available yet."
            };
        }

        pyramidal = 0;

        for (let level = low; level <= high; level++) {
            const categoryCounts = tiers[String(level)];

            if (!categoryCounts) {
                pyramidal = null;
                break;
            }

            const count = categoryCounts[pyramidalCategory] ?? 0;

            if (!Number.isInteger(count) || count < 0) {
                pyramidal = null;
                break;
            }

            pyramidal += count;
        }
    }

    const singleClue = categoryCount(
        "single_clue", singleClueCategory,
        availability.single_clue ?? 0
    );

    const text = questionFormat === "single_clue"
        ? singleClue
        : questionFormat === "pyramidal"
            ? pyramidal
            : pyramidal === null || singleClue === null
                ? null
                : pyramidal + singleClue;

    if (
        (mode !== "text_trivia" && audio === null) ||
        (mode !== "audio_trivia" && text === null)
    ) {
        return {
            available: false,
            count: null,
            message: "Category availability is not available yet."
        };
    }

    const questionLabel = count =>
        count === 1 ? "question" : "questions";

    if (mode === "audio_trivia") {
        return {
            available: audio > 0,
            count: audio,
            message: audio > 0
                ? `${audio} verified human-recorded audio ${questionLabel(audio)} available.`
                : "No human-recorded audio questions available for this selection."
        };
    }

    if (mode === "text_trivia") {
        return {
            available: text > 0,
            count: text,
            message: text > 0
                ? `${text} verified human-recorded text ${questionLabel(text)} available.`
                : "No human-recorded text questions available for this selection."
        };
    }

    if (mode === "mixed_trivia") {
        return {
            available: audio > 0 && text > 0,
            count: audio + text,
            message:
                `${audio} audio and ${text} text questions available.` +
                (
                    audio === 0 || text === 0
                        ? " Mixed Trivia requires recordings from both datasets."
                        : ""
                )
        };
    }

    return {
        available: false,
        count: null,
        message: "Unknown trivia mode."
    };
}
