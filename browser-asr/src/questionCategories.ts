export interface QuestionCategoryOption {
    id: string;
    label: string;
}

export const ANY_CATEGORY_ID = "any";

// Original AUDITA categories used for gameplay.
export const GAME_QUESTION_CATEGORIES: QuestionCategoryOption[] = [
    { id: ANY_CATEGORY_ID, label: "Any category" },
    { id: "geo", label: "Cultural Geography in Sound" },
    { id: "name", label: "Name The Music: Songs, Artists & Composers" },
    { id: "person", label: "Who's Who? Name That Persona" },
    { id: "element", label: "Elements of Musical Works" },
    { id: "pop", label: "Pop culture and media" },
    { id: "sound", label: "Environmental and Acoustic Sound Recognition" },
];

// Preserve existing backend identifiers for the recording interface.
const RECORDING_CATEGORY_IDS: Record<string, string> = {
    any: "any",
    geo: "Geography",
    name: "Music ID",
    person: "Character/Person",
    element: "Musical Elements",
    pop: "Sports/Pop Culture",
    sound: "Sound/Environment",
};

export const QUESTION_CATEGORIES: QuestionCategoryOption[] =
    GAME_QUESTION_CATEGORIES.map((category) => ({
        id: RECORDING_CATEGORY_IDS[category.id],
        label: category.label,
    }));

export function getCategoryLabel(id: string): string {
    // QANTA retains its original internal category identifier.
    if (id === "Trash") {
        return "Pop Culture & Miscellaneous";
    }

    return GAME_QUESTION_CATEGORIES.find(
        (category) => category.id === id
    )?.label || id;
}
