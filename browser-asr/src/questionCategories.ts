// Single source of truth for the question-recording category picker. Must stay in sync with
// the bucket names in quizzr-server/question_categories.py's ALL_BUCKETS — these are passed
// verbatim as the `category` query param to GET /question/unrec.
export interface QuestionCategoryOption {
    id: string;
    label: string;
}

export const ANY_CATEGORY_ID = "any";

export const QUESTION_CATEGORIES: QuestionCategoryOption[] = [
    { id: ANY_CATEGORY_ID, label: "Any category" },
    { id: "Music ID", label: "Music ID" },
    { id: "Musical Elements", label: "Musical Elements" },
    { id: "Sports/Pop Culture", label: "Sports/Pop Culture" },
    { id: "Character/Person", label: "Character/Person" },
    { id: "Geography", label: "Geography" },
    { id: "Sound/Environment", label: "Sound/Environment" },
    // Quiz bowl categories from the QANTA import.
    { id: "History", label: "History" },
    { id: "Literature", label: "Literature" },
    { id: "Science", label: "Science" },
    { id: "Fine Arts", label: "Fine Arts" },
    { id: "Social Science", label: "Social Science" },
    { id: "Religion/Myth/Philosophy", label: "Religion/Myth/Philosophy" },
    // question_categories.py also defines a "Miscellaneous" fallback bucket, deliberately omitted
    // here: it only holds QANTA's 438 "Current Events" questions.
];
