import re

from human_reading_verifier import reference_segments


def merge_recording_spans(transcript, spans):
    """Merge short recording segments without changing question text."""

    merged = []
    previous_end = 0

    for span in spans:
        if (
            not isinstance(span, (list, tuple))
            or len(span) != 2
            or any(type(v) is not int for v in span)
        ):
            raise ValueError("Invalid sentence span")

        start, end = span

        if not previous_end <= start < end <= len(transcript):
            raise ValueError("Invalid sentence boundaries")

        merged.append([start, end])
        previous_end = end

    if not merged:
        raise ValueError("No recording segments")

    i = 0

    while i < len(merged) and len(merged) > 1:
        start, end = merged[i]
        fragment = transcript[start:end].strip()

        words = re.findall(r"\b\w+\b", fragment)

        initials = bool(re.fullmatch(
            r"(?:[A-Za-z]\.\s*)+",
            fragment
        ))

        ends_in_initials = bool(re.search(
            r"(?<!\w)(?:[A-Z]\.\s*){2,}$",
            fragment
        ))

        if (
            i + 1 < len(merged)
            and (initials or ends_in_initials)
        ):
            merged[i:i+2] = [
                [start, merged[i+1][1]]
            ]

        elif len(words) <= 3:

            if i == 0:
                merged[0:2] = [
                    [start, merged[1][1]]
                ]
            else:
                merged[i-1:i+1] = [
                    [merged[i-1][0], end]
                ]
                i -= 1

        else:
            i += 1

    reference_segments({
        "transcript": transcript,
        "tokenizations": merged
    })

    return merged
