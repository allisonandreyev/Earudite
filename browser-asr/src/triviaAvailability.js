// Which trivia choices this server can actually serve. Single-Clue (Jeopardy) questions come from
// a question bank that lives outside the repo; on a machine without it the server answers every
// Single-Clue request with 404, so the choice is hidden instead of offered and failing.
import { useEffect, useState } from "react";
import { useRecoilValue } from "recoil";
import axios from "axios";
import { URLS } from "./store";
import { TRIVIA_CHOICES } from "./triviaModes";

let known = null;        // null until the server has answered
let request = null;
const listeners = new Set();

function load(baseURL) {
    if (!request) {
        request = axios.get(baseURL + "/question/human_count", { timeout: 30000 })
            .then(response => {
                known = response.data.singleClueAvailable !== false;
                listeners.forEach(fn => fn(known));
            })
            .catch(() => { request = null; });   // try again on the next mount
    }
}

// TRIVIA_CHOICES without the ones this server can't serve. Everything is shown until the server
// has answered, so a slow or failed check never hides a working mode.
export function useTriviaChoices() {
    const urls = useRecoilValue(URLS);
    const [singleClue, setSingleClue] = useState(known);

    useEffect(() => {
        listeners.add(setSingleClue);
        if (known !== null) setSingleClue(known);
        else load(urls["dataflow"]);
        return () => { listeners.delete(setSingleClue); };
    }, [urls]);

    return singleClue === false
        ? TRIVIA_CHOICES.filter(choice => choice.format !== "single_clue")
        : TRIVIA_CHOICES;
}
