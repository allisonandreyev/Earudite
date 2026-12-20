
"""Bounded audio capture for authorized game answer attempts."""

import time
import uuid
import numpy as np


SAMPLE_RATE = 16000
MAX_CAPTURE_SECONDS = 60
MAX_CAPTURE_SAMPLES = SAMPLE_RATE * MAX_CAPTURE_SECONDS


class AnswerCapture:
    def __init__(
        self,
        session_id,
        username,
        qid,
        round_num,
        question_num,
        attempt_number=1,
        buzz_id=None,
    ):
        self.attempt_id = uuid.uuid4().hex
        self.buzz_id = buzz_id or uuid.uuid4().hex

        self.metadata = {
            "attemptId": self.attempt_id,
            "buzzId": self.buzz_id,
            "sessionId": str(session_id),
            "username": username,
            "qid": int(qid),
            "round": int(round_num),
            "question": int(question_num),
            "attemptNumber": int(attempt_number),
            "startedAt": time.time(),
        }

        self.chunks = []
        self.sample_count = 0
        self.closed = False
        self.truncated = False

    def append(self, pcm):
        if self.closed:
            return False

        pcm = np.asarray(pcm, dtype=np.float32)

        if pcm.ndim != 1 or not pcm.size:
            return False

        if not np.isfinite(pcm).all():
            return False

        remaining = MAX_CAPTURE_SAMPLES - self.sample_count

        if remaining <= 0:
            self.truncated = True
            return False

        if pcm.size > remaining:
            pcm = pcm[:remaining]
            self.truncated = True

        pcm = np.clip(pcm, -1.0, 1.0).copy()

        self.chunks.append(pcm)
        self.sample_count += pcm.size

        return True

    def finish(self, outcome, **metadata):
        allowed = {
            "submitted",
            "timeout",
            "retry_requested",
            "evaluation_failed",
            "disconnected",
            "interrupted",
        }

        if outcome not in allowed:
            raise ValueError("Invalid capture outcome")

        if self.closed:
            return None

        self.closed = True

        pcm = (
            np.concatenate(self.chunks)
            if self.chunks
            else np.empty(0, dtype=np.float32)
        )

        self.chunks.clear()

        result = dict(self.metadata)

        result.update({
            "outcome": outcome,
            "endedAt": time.time(),
            "durationSeconds": (
                self.sample_count / SAMPLE_RATE
            ),
            "sampleCount": int(self.sample_count),
            "sampleRate": SAMPLE_RATE,
            "truncated": self.truncated,
        })

        for key in (
            "answer",
            "correct",
            "rawASRTranscript",
            "asrSource",
            "retryTrigger",
        ):
            if key in metadata:
                result[key] = metadata[key]

        return pcm, result
