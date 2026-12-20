const DB_NAME = "earudite-recording-drafts";
const STORE = "drafts";

const MAX_BYTES = 64000000;
const MAX_AGE = 24 * 60 * 60 * 1000;

function openDatabase() {
    return new Promise((resolve, reject) => {
        if (!window.indexedDB) {
            reject(new Error("Browser storage unavailable"));
            return;
        }

        const request = window.indexedDB.open(DB_NAME, 1);

        request.onupgradeneeded = () => {
            const db = request.result;

            if (!db.objectStoreNames.contains(STORE)) {
                db.createObjectStore(STORE, {
                    keyPath: "uid"
                });
            }
        };

        request.onsuccess = () => {
            resolve(request.result);
        };

        request.onerror = () => {
            reject(request.error);
        };
    });
}

async function transaction(work) {
    const db = await openDatabase();

    try {
        return await new Promise((resolve, reject) => {
            const tx = db.transaction(STORE, "readwrite");
            const store = tx.objectStore(STORE);

            let result;
            let failure;

            tx.oncomplete = () => resolve(result);

            tx.onabort = () => {
                reject(failure || tx.error ||
                    new Error("Draft transaction failed"));
            };

            tx.onerror = () => {
                reject(failure || tx.error);
            };

            const fail = error => {
                failure = error;
                tx.abort();
            };

            try {
                work(
                    store,
                    value => { result = value; },
                    fail
                );
            } catch (error) {
                fail(error);
            }
        });
    } finally {
        db.close();
    }
}

function validDraft(draft) {
    if (
        !draft ||
        typeof draft.uid !== "string" ||
        typeof draft.id !== "string" ||
        !Number.isFinite(draft.savedAt) ||
        !draft.question ||
        draft.question.id == null ||
        !Array.isArray(draft.question.tokenizations) ||
        !Array.isArray(draft.audios) ||
        !draft.audios.length ||
        draft.audios.length !==
            draft.question.tokenizations.length
    ) {
        return false;
    }

    const clips = Array.from(draft.audios);

    return clips.every(
        clip => clip instanceof Blob && clip.size > 0
    ) && clips.reduce(
        (total, clip) => total + clip.size, 0
    ) <= MAX_BYTES;
}

function expired(draft) {
    return Date.now() - draft.savedAt >= MAX_AGE;
}

export async function loadRecordingDraft(uid) {
    return transaction((store, done) => {
        const request = store.get(uid);

        request.onsuccess = () => {
            const draft = request.result;

            if (!validDraft(draft) ||
                draft.uid !== uid ||
                expired(draft)) {

                if (draft) store.delete(uid);
                done(null);
                return;
            }

            done(draft);
        };
    });
}

export async function saveRecordingDraft(
    uid, question, audios, preferredModel, draftId,
    recordingSettings = null
) {
    const reference = {
        id: question.id,
        transcript: question.transcript,
        tokenizations: question.tokenizations
    };

    if (Object.prototype.hasOwnProperty.call(
        question, "sentenceId"
    )) {
        reference.sentenceId = question.sentenceId;
    }

    const draft = {
        uid,
        id: draftId || (
            Date.now().toString(36) + "-" +
            Math.random().toString(36).slice(2)
        ),
        question: reference,
        audios: Array.from(audios),
        preferredModel,
        recordingSettings,
        savedAt: Date.now()
    };

    if (!validDraft(draft)) {
        throw new Error("Incomplete or oversized recording draft");
    }

    return transaction((store, done, fail) => {
        const request = store.get(uid);

        request.onsuccess = () => {
            const previous = request.result;

            if (
                validDraft(previous) &&
                !expired(previous) &&
                previous.id !== draft.id
            ) {
                fail(new Error("Another unfinished recording exists"));
                return;
            }

            store.put(draft);
            done(draft);
        };
    });
}

export async function deleteRecordingDraft(uid, draftId) {
    return transaction((store, done) => {
        const request = store.get(uid);

        request.onsuccess = () => {
            if (
                request.result &&
                request.result.id === draftId
            ) {
                store.delete(uid);
                done(true);
            } else {
                done(false);
            }
        };
    });
}
