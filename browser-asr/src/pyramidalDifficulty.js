export const PYRAMIDAL_DIFFICULTIES = [
    { id: "any", label: "All difficulties" },
    { id: "0,0", label: "Easy" },
    { id: "0,1", label: "Easy – Medium" },
    { id: "1,1", label: "Medium" },
    { id: "1,2", label: "Medium – Hard" },
    { id: "2,2", label: "Hard" }
];

export function normalizeDifficultyRange(value) {
    return PYRAMIDAL_DIFFICULTIES.some(
        option => option.id === value
    ) ? value : "any";
}

export function supportsDifficulty(mode, format) {
    return mode === "text_trivia" && format === "pyramidal";
}
