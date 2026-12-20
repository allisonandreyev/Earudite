
"""Manage active answer captures by authenticated socket."""

from answer_capture import AnswerCapture


class AnswerCaptureRegistry:
    def __init__(self):
        self.active = {}

    def start(
        self,
        sid,
        session_id,
        username,
        qid,
        round_num,
        question_num,
        attempt_number=1,
        buzz_id=None,
    ):
        if sid in self.active:
            return None

        capture = AnswerCapture(
            session_id=session_id,
            username=username,
            qid=qid,
            round_num=round_num,
            question_num=question_num,
            attempt_number=attempt_number,
            buzz_id=buzz_id,
        )

        self.active[sid] = capture
        return capture

    def get(self, sid):
        return self.active.get(sid)

    def matches(
        self,
        sid,
        session_id,
        username,
        round_num,
        question_num,
    ):
        capture = self.active.get(sid)

        if capture is None or capture.closed:
            return False

        meta = capture.metadata

        return (
            meta["sessionId"] == str(session_id)
            and meta["username"] == username
            and meta["round"] == int(round_num)
            and meta["question"] == int(question_num)
        )

    def append(
        self,
        sid,
        pcm,
        session_id,
        username,
        round_num,
        question_num,
    ):
        if not self.matches(
            sid,
            session_id,
            username,
            round_num,
            question_num,
        ):
            return False

        return self.active[sid].append(pcm)

    def finish(
        self,
        sid,
        outcome,
        *,
        attempt_id,
        **metadata,
    ):
        capture = self.active.get(sid)

        if capture is None:
            return None

        if capture.attempt_id != attempt_id:
            return None

        result = capture.finish(outcome, **metadata)

        self.active.pop(sid, None)

        return result

    def count(self):
        return len(self.active)
