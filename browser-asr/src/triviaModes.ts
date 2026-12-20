// JEOPARDY_FRONTEND_FORMAT_V1
import {
    GAME_QUESTION_CATEGORIES,
    QuestionCategoryOption
} from "./questionCategories";

export const DEFAULT_TRIVIA_MODE = "audio_trivia";

export const TRIVIA_MODES = [
    {
        id: "audio_trivia",
        label: "Audio Trivia",
        help: "Listen to the question followed by its original audio clip.",
        phrases: [
            "audio trivia",
            "audio mode",
            "audio questions"
        ]
    },
    {
        id: "text_trivia",
        label: "Text Trivia",
        help: "Listen to pyramidal or single-clue questions read aloud.",
        phrases: [
            "text trivia",
            "text mode",
            "text questions"
        ]
    },
    {
        id: "mixed_trivia",
        label: "Mixed Trivia",
        help: "Play a mixture of audio and text trivia questions.",
        phrases: [
            "mixed trivia",
            "mixed mode",
            "mixed questions"
        ]
    }
];


export const TRIVIA_CHOICES = [
    {
        id: "single_clue_text",
        mode: "text_trivia",
        format: "single_clue",
        label: "Single-Clue Text Trivia",
        help: "Short Jeopardy-style questions.",
        icon: "📖",
        phrases: ["single clue", "single clue text trivia", "jeopardy questions"]
    },
    {
        id: "pyramidal_text",
        mode: "text_trivia",
        format: "pyramidal",
        label: "Pyramidal Text Trivia",
        help: "Traditional Quiz Bowl questions.",
        icon: "📚",
        phrases: ["pyramidal", "pyramidal text trivia", "quiz bowl questions"]
    },
    {
        id: "audio_trivia",
        mode: "audio_trivia",
        format: "any",
        label: "Audio Trivia",
        help: "Questions based on original audio clips.",
        icon: "🎧",
        phrases: ["audio trivia", "audio questions", "audio mode"]
    },
    {
        id: "mixed_trivia",
        mode: "mixed_trivia",
        format: "any",
        label: "Mixed Trivia",
        help: "A mixture of text and audio questions.",
        icon: "🔀",
        phrases: ["mixed trivia", "mixed questions", "mixed mode"]
    }
];

// Retain the original AUDITA database identifiers.
export const AUDIO_TRIVIA_CATEGORIES: QuestionCategoryOption[] =
    GAME_QUESTION_CATEGORIES.map(category => ({
        ...category,
        label: category.id === "any"
            ? "Random"
            : category.label
    }));

// QANTA category identifiers are case-sensitive.
export const TEXT_TRIVIA_CATEGORIES: QuestionCategoryOption[] = [
    { id: "any", label: "Random" },
    { id: "Literature", label: "Literature" },
    { id: "History", label: "History" },
    { id: "Science", label: "Science" },
    { id: "Fine Arts", label: "Fine Arts" },
    { id: "Mythology", label: "Mythology" },
    { id: "Social Science", label: "Social Science" },
    { id: "Philosophy", label: "Philosophy" },
    { id: "Trash", label: "Pop Culture & Miscellaneous" },
    { id: "Geography", label: "Geography" },
    { id: "Religion", label: "Religion" },
    { id: "Current Events", label: "Current Events" },
];



export const DEFAULT_QUESTION_FORMAT = "any";

export const QUESTION_FORMATS = [
    {
        id: "any",
        label: "Any Format",
        help: "Traditional and single-clue questions.",
        phrases: [
            "any question format",
            "any format",
            "both question formats"
        ]
    },
    {
        id: "pyramidal",
        label: "Pyramidal",
        help: "Traditional quiz bowl questions.",
        phrases: [
            "pyramidal questions",
            "pyramidal format",
            "quiz bowl questions"
        ]
    },
    {
        id: "single_clue",
        label: "Single Clue",
        help: "Short Jeopardy-style clues.",
        phrases: [
            "single clue",
            "single clue questions",
            "jeopardy questions",
            "jeopardy format"
        ]
    }
];

export function normalizeQuestionFormat(
    value?: string
): string {
    return QUESTION_FORMATS.some(
        item => item.id === value
    ) ? value as string : DEFAULT_QUESTION_FORMAT;
}

export function getQuestionFormatLabel(
    value: string
): string {
    return QUESTION_FORMATS.find(
        item => item.id === normalizeQuestionFormat(value)
    )?.label || "Any Format";
}

const JEOPARDY_CATEGORY_NAMES = ["History", "Politics & Government", "Geography", "Science & Technology", "Literature", "Fine Arts", "Music", "Movies & Television", "Pop Culture & Entertainment", "Sports & Games", "Religion", "Mythology & Folklore", "Language & Wordplay", "Business & Economics", "Food & Lifestyle", "General Knowledge", "Animals & Nature", "Philosophy", "Social Science", "Current Events"];

export const JEOPARDY_TEXT_CATEGORIES:
    QuestionCategoryOption[] = [
        { id: "any", label: "Random" },
        ...JEOPARDY_CATEGORY_NAMES.map(
            name => ({ id: name, label: name })
        )
    ];

const LEGACY_TO_JEOPARDY: Record<string, string> = {
    "Science": "Science & Technology",
    "Mythology": "Mythology & Folklore",
    "Trash": "Pop Culture & Entertainment"
};

const JEOPARDY_TO_LEGACY: Record<string, string> = {
    "Science & Technology": "Science",
    "Mythology & Folklore": "Mythology",
    "Pop Culture & Entertainment": "Trash"
};

export function getTextCategories(
    questionFormat: string = "any"
): QuestionCategoryOption[] {

    const format = normalizeQuestionFormat(questionFormat);

    if (format === "pyramidal") {
        return TEXT_TRIVIA_CATEGORIES;
    }

    if (format === "single_clue") {
        return JEOPARDY_TEXT_CATEGORIES;
    }

    const combined = TEXT_TRIVIA_CATEGORIES.filter(
        item => !LEGACY_TO_JEOPARDY[item.id]
    );

    const existing = new Set(
        combined.map(item => item.id)
    );

    return [
        ...combined,
        ...JEOPARDY_TEXT_CATEGORIES.filter(
            item => !existing.has(item.id)
        )
    ];
}


export function normalizeTriviaMode(mode?: string): string {
    return TRIVIA_MODES.some(item => item.id === mode)
        ? mode as string
        : DEFAULT_TRIVIA_MODE;
}

export function hasAudioTrivia(mode: string): boolean {
    return mode === "audio_trivia"
        || mode === "mixed_trivia";
}

export function hasTextTrivia(mode: string): boolean {
    return mode === "text_trivia"
        || mode === "mixed_trivia";
}

export function normalizeAudioCategory(category?: string): string {
    return AUDIO_TRIVIA_CATEGORIES.some(
        item => item.id === category
    ) ? category as string : "any";
}

export function normalizeTextCategory(
    category?: string,
    questionFormat: string = "pyramidal"
): string {

    const format = normalizeQuestionFormat(questionFormat);

    let value = category || "any";

    if (format === "pyramidal") {
        value = JEOPARDY_TO_LEGACY[value] || value;
    } else {
        value = LEGACY_TO_JEOPARDY[value] || value;
    }

    return getTextCategories(format).some(
        item => item.id === value
    ) ? value : "any";
}

export function getTriviaModeLabel(mode: string): string {
    return TRIVIA_MODES.find(
        item => item.id === normalizeTriviaMode(mode)
    )?.label || "Audio Trivia";
}

export function getAudioCategoryLabel(category: string): string {
    return AUDIO_TRIVIA_CATEGORIES.find(
        item => item.id === category
    )?.label || "Random";
}

export function getTextCategoryLabel(category: string): string {
    return [
        ...TEXT_TRIVIA_CATEGORIES,
        ...JEOPARDY_TEXT_CATEGORIES
    ].find(
        item => item.id === category
    )?.label || "Random";
}


export const DEFAULT_READER_MODE = "tts";

export const READER_MODES = [
    {
        id: "human",
        label: "Read by Humans",
        help: "Listen to verified human-recorded questions.",
        phrases: [
            "read by humans",
            "read by human",
            "human narration",
            "human reader",
            "human voice"
        ]
    },
    {
        id: "tts",
        label: "Read by Computer",
        help: "Listen to questions narrated by the computer.",
        phrases: [
            "read by computer",
            "computer narration",
            "computer reader",
            "computer voice"
        ]
    }
];

export function normalizeReaderMode(mode?: string): string {
    return mode === "human" ? "human" : DEFAULT_READER_MODE;
}

export function getReaderModeLabel(mode: string): string {
    return normalizeReaderMode(mode) === "human"
        ? "Read by Humans"
        : "Read by Computer";
}
