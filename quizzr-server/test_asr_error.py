"""Tests for asr_error.py. Run from quizzr-server/: python -m pytest test_asr_error.py"""
import bert_matcher
import asr_error


def test_exact_answer_has_no_error():
    e = asr_error.word_error("Ludwig van Beethoven", "ludwig van beethoven.")
    assert e["wer"] == 0 and e["cer"] == 0


def test_counts_substitutions_deletions_insertions():
    e = asr_error.word_error("Richard Milhous Nixon", "richard nixen")
    assert (e["substitutions"], e["deletions"], e["insertions"]) == (1, 1, 0)
    assert e["wer"] == round(2 / 3, 4) and e["confusions"] == [["nixon", "nixen"]]
    e = asr_error.word_error("Nixon", "the nixon")
    assert (e["substitutions"], e["deletions"], e["insertions"], e["wer"]) == (0, 0, 1, 1.0)


def test_numbers_and_number_words_match():
    assert asr_error.word_error("Symphony No. 6", "symphony number six")["wer"] == 0


def test_scores_against_closest_alternate():
    answer = "Pastoral Symphony or Symphony No. 6"
    e = asr_error.answer_asr_error("symphony number 6", answer, bert_matcher.alternates(answer))
    assert e["reference"] == "Symphony No. 6" and e["wer"] == 0


def test_phonetic_match_flags_sound_alike_mishearing():
    assert asr_error.answer_asr_error("jon lenon", "John Lennon")["phoneticMatch"]
    assert not asr_error.answer_asr_error("paul mccartney", "John Lennon")["phoneticMatch"]


def test_empty_transcript_is_all_deletions():
    e = asr_error.answer_asr_error("", "Richard Nixon")
    assert e["wer"] == 1.0 and e["deletions"] == 2


def test_simulate_is_reproducible_and_never_empty():
    answers = ["Finders Keepers", "Nietzsche", "Symphony No. 6", "The Knights of the Round Table"]
    for answer in answers:
        for rate in (0.1, 0.5, 1.0):
            a = asr_error.simulate(answer, rate, seed=7, return_edits=True)
            assert a == asr_error.simulate(answer, rate, seed=7, return_edits=True)
            assert a[0].strip()


def test_simulate_changes_the_answer():
    changed = sum(asr_error.simulate("Pyotr Ilyich Tchaikovsky", 0.2, seed=s) != "pyotr ilyich tchaikovsky"
                  for s in range(50))
    assert changed >= 45


def test_rate_zero_is_clean_transcript():
    assert asr_error.simulate("Charles de Gaulle!", 0) == "charles de gaulle"


def test_string_judge_matches_old_server_behaviour():
    assert bert_matcher.string_judge("nietzsche", "Friedrich Nietzsche", 85, 90)["correct"]
    assert bert_matcher.string_judge("jon lenon", "John Lennon", 85, 90)["correct"]  # via Soundex
    assert not bert_matcher.string_judge("Mozart", "Ludwig van Beethoven", 85, 90)["correct"]
