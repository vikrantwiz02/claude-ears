"""Question detection, language-tag repair and stray-mark removal."""

import pytest

from ears import config, questions
from ears.events import Line

WAKE = ["claude", "क्लॉड", "クロード"]
ALLOWED = ["en", "hi", "ja"]


def line(text, speaker="Others-1", lang="en", status="live"):
    return Line(id="s-1", rev=0, start=1.0, end=2.0, speaker=speaker, lang=lang, text=text,
                status=status, provider="elevenlabs")


# --- classify: others' questions ---------------------------------------------------


@pytest.mark.parametrize("text,lang", [
    ("What is the capital of Japan?", "en"),
    ("When is the release going out", "en"),
    ("So how do we handle the migration", "en"),
    ("Could you send the deck after the call", "en"),
    ("We shipped the beta. What should we do next", "en"),
    ("Is it ready for the demo?", "en"),
    ("kya hum isko kal tak finish kar sakte hain", "hi"),
    ("Kaise karenge ye migration", "hi"),
    ("kitne log aa rahe hain meeting mein", "hi"),
    ("ye kab tak ho jayega?", "hi"),
    ("क्या आप कल आ सकते हैं", "hi"),
    ("कब तक यह काम पूरा होगा", "hi"),
    ("来週の会議は何時からですか", "ja"),
    ("この資料はもう共有しましたか。", "ja"),
    ("締め切りはいつかな", "ja"),
    ("どうして遅れたの？", "ja"),
    ("ok?", "en"),
    ("Others line without number, what now?", "en"),
])
def test_questions_from_others_are_accepted(text, lang):
    assert questions.classify(line(text, lang=lang), WAKE) == "question"


def test_plain_others_speaker_counts_as_others():
    assert questions.classify(line("What is the plan for today?", speaker="Others"), WAKE) == "question"


@pytest.mark.parametrize("text,lang", [
    ("We shipped the beta yesterday.", "en"),
    ("Now to answer this question, jo ki aliens ke dimag mein aayega.", "hi"),
    ("main kal aaunga", "hi"),
    ("मैं कल आऊँगा", "hi"),
    ("来週の金曜日までにお願いします", "ja"),
    ("ok", "en"),
    ("what now", "en"),
    ("", "en"),
    ("(no audio for 00:05 — recorder restarted)", "und"),
])
def test_statements_are_rejected(text, lang):
    assert questions.classify(line(text, lang=lang), WAKE) is None


@pytest.mark.parametrize("text,lang", [
    ("how are you?", "en"),
    ("How are you doing?", "en"),
    ("Hi John, how are you?", "en"),
    ("can you hear me?", "en"),
    ("Can you hear me now?", "en"),
    ("Can you see my screen?", "en"),
    ("kaise ho?", "hi"),
    ("aap kaise ho?", "hi"),
    ("聞こえますか？", "ja"),
    ("元気ですか", "ja"),
    ("そうですか", "ja"),
])
def test_small_talk_is_rejected(text, lang):
    assert questions.classify(line(text, lang=lang), WAKE) is None


def test_small_talk_followed_by_a_real_question_is_accepted():
    text = "Hi, how are you? So what is the plan for the launch next week?"
    assert questions.classify(line(text), WAKE) == "question"


def test_pending_lines_are_ignored():
    assert questions.classify(line("What?", status="pending"), WAKE) is None


# --- classify: your own lines (wake word only) --------------------------------------


@pytest.mark.parametrize("text", [
    "Claude, what's the deadline?",
    "claude what is the deadline",
    "Hey Claude, summarise the last five minutes.",
    "ok claude how many people joined",
    "Okay, Claude: give me a one-line answer.",
    "クロード、締め切りはいつ？",
    "क्लॉड, deadline kya hai",
])
def test_you_lines_with_wake_word(text):
    assert questions.classify(line(text, speaker="You"), WAKE) == "wake"


@pytest.mark.parametrize("text", [
    "What is the deadline?",          # your own question, no wake word
    "I asked Claude yesterday.",      # wake word not at the start
    "Claudette, can you share?",      # not the word claude
    "Claude.",                        # nothing asked
    "hey claude",                     # nothing asked
])
def test_you_lines_without_a_request_are_ignored(text):
    assert questions.classify(line(text, speaker="You"), WAKE) is None


def test_wake_words_come_from_the_argument():
    assert questions.classify(line("Jarvis, what time is it", speaker="You"), ["jarvis"]) == "wake"
    assert questions.classify(line("Claude, what time is it", speaker="You"), []) is None


def test_wake_word_from_others_is_not_a_wake():
    # another person addressing Claude is still judged as a meeting question
    assert questions.classify(line("Claude, what is two plus two?"), WAKE) == "question"
    assert questions.classify(line("Claude, note this down."), WAKE) is None


# --- fix_lang ------------------------------------------------------------------------


def test_unconfigured_tag_on_latin_line_becomes_configured():
    got = questions.fix_lang("Arigato, arigato.", "it", ALLOWED)
    assert got in ALLOWED and got != "it"


def test_roman_hinglish_tagged_en_becomes_hi():
    text = ("Now to answer this question, jo ki aliens ke dimag mein aayega. NASA ne sabse pehle "
            "ye image fourteen ko chuna…")
    assert questions.fix_lang(text, "en", ALLOWED) == "hi"


@pytest.mark.parametrize("text,lang", [
    ("Let's move the launch to next Friday.", "en"),
    ("I went to Ko Samui last year with friends.", "en"),  # one Hindi-looking word
    ("来週の金曜日までにお願いします", "ja"),
    ("मैं कल आऊँगा", "hi"),
    ("main kal aaunga", "hi"),
])
def test_correct_tags_stay(text, lang):
    assert questions.fix_lang(text, lang, ALLOWED) == lang


@pytest.mark.parametrize("text,want", [
    ("मैं कल आऊँगा", "hi"),
    ("来週の金曜日までにお願いします", "ja"),
    ("Let's move the launch", "en"),
    ("kya hai ye", "hi"),
])
def test_unconfigured_tag_chosen_by_script(text, want):
    assert questions.fix_lang(text, "und", ALLOWED) == want
    assert questions.fix_lang(text, "ur", ALLOWED) == want


def test_hinglish_stays_en_when_hindi_not_configured():
    text = "jo ki aliens ke dimag mein aayega, ye image ko chuna"
    assert questions.fix_lang(text, "en", ["en", "ja"]) == "en"


def test_script_guess_outside_configured_uses_first_configured():
    assert questions.fix_lang("Let's move the launch", "it", ["ja"]) == "ja"


def test_no_languages_configured_keeps_tag():
    assert questions.fix_lang("Arigato", "it", []) == "it"


def test_text_without_letters_keeps_tag():
    assert questions.fix_lang("", "und", ALLOWED) == "und"
    assert questions.fix_lang("...", "it", ALLOWED) == "it"


# --- fix_lang: ja / hi tags need evidence (0.2.1) ------------------------------------
# Real lines from a meeting: English written with full-width punctuation came back
# tagged ja.


@pytest.mark.parametrize("text", [
    "Yeah，but they will be merged，right？",
    "。OK。",
    "Right。",
    "Yeah, but they will be merged, right?",
    "OK.",
])
def test_ja_tag_without_kana_or_kanji_becomes_en(text):
    assert questions.fix_lang(text, "ja", ALLOWED) == "en"


def test_ja_tag_on_roman_hindi_becomes_hi():
    assert questions.fix_lang("kya hum isko kal tak finish kar sakte hain", "ja", ALLOWED) == "hi"


@pytest.mark.parametrize("text", [
    "来週の金曜日までにお願いします。",
    "そうですね、OK。",
    "クロード、締め切りはいつ？",
    "OK、了解です",
])
def test_ja_tag_with_kana_or_kanji_stays(text):
    assert questions.fix_lang(text, "ja", ALLOWED) == "ja"


@pytest.mark.parametrize("text", [
    "Yeah, but they will be merged, right?",
    "OK.",
    "Let's move the launch to next Friday.",
])
def test_hi_tag_without_hindi_evidence_becomes_en(text):
    assert questions.fix_lang(text, "hi", ALLOWED) == "en"


@pytest.mark.parametrize("text", [
    "main kal aaunga",
    "kya hum isko kal tak finish kar sakte hain",
    "Haan, theek hai.",
    "मैं कल meeting में join करूँगा",
    "मैं कल आऊँगा",
    "deploy kab hoga?",
])
def test_hi_tag_with_hindi_evidence_stays(text):
    assert questions.fix_lang(text, "hi", ALLOWED) == "hi"


def test_ja_tag_on_devanagari_becomes_hi():
    assert questions.fix_lang("मैं कल आऊँगा", "ja", ALLOWED) == "hi"


def test_evidence_rule_respects_configured_languages():
    assert questions.fix_lang("Right。", "ja", ["ja", "hi"]) == "ja"  # en not configured


# --- normalize_punct -------------------------------------------------------------------


@pytest.mark.parametrize("raw,want", [
    ("Yeah，but they will be merged，right？", "Yeah, but they will be merged, right?"),
    ("。OK。", "OK."),
    ("Right。", "Right."),
    ("Wait！Really？Yes。", "Wait! Really? Yes."),
    ("Note：the plan；then go", "Note: the plan; then go"),
    ("the build（nightly）passed", "the build (nightly) passed"),
    ("two\u3000spaces  here", "two spaces here"),
    ("，，Hello，", "Hello,"),
    ("。", ""),
])
def test_full_width_punctuation_becomes_ascii_in_non_cjk_lines(raw, want):
    assert questions.normalize_punct(raw) == want


@pytest.mark.parametrize("text", [
    "来週の金曜日までにお願いします。",
    "そうですね、OK。",
    "クロード、締め切りはいつ？",
    "OK、了解です（たぶん）",
    "Plain ASCII line, nothing to do.",
    "...so anyway",
    "मैं कल आऊँगा, ठीक है?",
    "",
])
def test_cjk_and_ascii_lines_untouched(text):
    assert questions.normalize_punct(text) == text


@pytest.mark.parametrize("raw,want", [
    ("Is it 3：30？", "Is it 3:30?"),
    ("About 1，000 users，right？", "About 1,000 users, right?"),
    ("ok。。", "ok."),
    ("...so，anyway", "...so, anyway"),
])
def test_normaliser_keeps_numbers_and_ascii_marks(raw, want):
    assert questions.normalize_punct(raw) == want


@pytest.mark.parametrize("text", ["I feel the hum of the fan", "Hum along to the tune."])
def test_english_hum_is_not_hindi_evidence(text):
    assert questions.fix_lang(text, "hi", ALLOWED) == "en"


def test_hum_with_other_hindi_words_stays_hi():
    assert questions.fix_lang("hum kal milenge", "hi", ALLOWED) == "hi"


def test_question_detection_sees_normalised_text():
    raw = "Yeah，but they will be merged，right？"
    assert questions.classify(line(questions.normalize_punct(raw)), WAKE) == "question"
    assert questions.classify(line("Is the build green？"), WAKE) == "question"
    assert questions.classify(line(questions.normalize_punct("Is the build green？")), WAKE) == \
        "question"


# --- strip_stray_marks -----------------------------------------------------------------


def test_stray_arabic_kasra_removed():
    assert questions.strip_stray_marks("Arigato, arigato.ِ") == "Arigato, arigato."


def test_stray_mark_mid_line_removed():
    assert questions.strip_stray_marks("helِlo there") == "hello there"


@pytest.mark.parametrize("text", [
    "मैं कल आऊँगा, ठीक है?",
    "来週の金曜日までにお願いします。ガーッ",
    "がぎぐ",                         # precomposed voiced kana
    "が",                       # combining voiced mark (inherited script)
    "café naïve résumé",
    "Let's go 👍🏽 now ❤️",
    "Arigato, arigato.",
    "",
])
def test_normal_text_untouched(text):
    assert questions.strip_stray_marks(text) == text


def test_marks_of_a_present_script_kept():
    text = "مَرْحَبًا hello"  # Arabic with harakat
    assert questions.strip_stray_marks(text) == text


# --- config ----------------------------------------------------------------------------


def test_config_live_answers_and_wake_words_defaults(ears_home):
    c = config.load()
    assert c.live_answers == "questions"
    assert c.wake_words == ["claude", "क्लॉड", "クロード"]


@pytest.mark.parametrize("value", ['"trigger"', '"off"', '"questions"'])
def test_config_live_answers_valid(ears_home, value):
    (ears_home / "config.toml").write_text(f"live_answers = {value}\n")
    assert config.load().live_answers == value.strip('"')
    assert config.last_warning() is None


@pytest.mark.parametrize("value", ['"always"', "true", "1"])
def test_config_live_answers_invalid_falls_back(ears_home, value):
    (ears_home / "config.toml").write_text(f"live_answers = {value}\n")
    assert config.load().live_answers == "questions"
    assert "live_answers" in config.last_warning()


def test_config_wake_words(ears_home):
    (ears_home / "config.toml").write_text('wake_words = ["jarvis"]\n')
    assert config.load().wake_words == ["jarvis"]
    (ears_home / "config.toml").write_text('wake_words = "jarvis"\n')
    assert config.load().wake_words == ["claude", "क्लॉड", "クロード"]
    assert "wake_words" in config.last_warning()


def test_config_roundtrip_keeps_new_fields(ears_home):
    c = config.load()
    c.live_answers = "trigger"
    config.save(c)
    assert config.load().live_answers == "trigger"


# --- fix wave: precision and recall (review I4, I5, M3, M4) ------------------------------


@pytest.mark.parametrize("text", [
    "Can't wait to see it",
    "Will do, thanks a lot",
    "Do it now please",
    "Did it yesterday, all done",
    "Should be fine, I think.",
    "Who knows, maybe later.",
    "Which reminds me, I sent the doc.",
    "When I joined, the team was small.",
    "When I joined the team was small",
    "What a great demo that was!",
    "How cool is that!",
    "Where we are now is fine",
])
def test_english_statements_and_exclamations_rejected(text):
    assert questions.classify(line(text), WAKE) is None


@pytest.mark.parametrize("text", [
    "Is John joining the call today",
    "What time is the review tomorrow",
    "How many people signed up so far",
    "Which one do you prefer for the launch",
    "Who owns the migration plan",
    "What's the plan for the rollout",
    "Does it work on the old phones",
    "Can't you ship it by Friday?",
])
def test_english_questions_without_mark_still_found(text):
    assert questions.classify(line(text), WAKE) == "question"


@pytest.mark.parametrize("text", [
    "Tumhara naam kya hai",
    "Aap kal kab aaoge",
    "ye kitne ka hai",
    "Budget kitna hai is project ka",
    "आपका नाम क्या है",
    "is feature ko kisko assign karna hai",
    "Kal meeting hai na",
    "Deadline kya hai",
    "Server kahan deploy hai",
    "Isme kitna time lagega",
])
def test_hindi_questions_with_the_word_anywhere(text):
    assert questions.classify(line(text, lang="hi"), WAKE) == "question"


@pytest.mark.parametrize("text", [
    "jo kya karna hai woh karo",
    "Kya baat hai!",
    "kya baat hai yaar, bahut accha kaam",
    "wah kya baat hai",
    "Main batata hoon ki budget kitna hai.",
    "humne decide kiya tha ki kal launch karenge",
])
def test_hindi_statements_and_exclamations_rejected(text):
    assert questions.classify(line(text, lang="hi"), WAKE) is None


@pytest.mark.parametrize("text,lang", [
    ("hi John, how are you doing today?", "en"),
    ("Hello everyone, can you hear me?", "en"),
    ("Any questions?", "en"),
    ("Questions?", "en"),
    ("Any other questions?", "en"),
    ("koi sawal?", "hi"),
    ("なるほど、そうですか", "ja"),
    ("何か質問はありますか", "ja"),
])
def test_more_small_talk_and_facilitator_lines_rejected(text, lang):
    assert questions.classify(line(text, lang=lang), WAKE) is None


def test_question_about_questions_is_kept():
    assert questions.classify(line("Questions about the budget for next quarter?"), WAKE) == "question"


@pytest.mark.parametrize("text", [
    "Theek hai, kal milte hain",
    "Accha theek hai",
    "Haan bilkul, main bhej dunga",
    "Yeh kaam kal tak ho jayega na",
])
def test_short_roman_hindi_tagged_en_becomes_hi(text):
    assert questions.fix_lang(text, "en", ALLOWED) == "hi"


def test_names_mid_sentence_do_not_count_as_hindi():
    assert questions.fix_lang("Ki and Jo are coming to the meeting", "en", ALLOWED) == "en"


# --- fix round 2 (re-review R-I1, m1) ------------------------------------------------------


@pytest.mark.parametrize("text", [
    "Could you share the link? Thanks!",
    "What is the budget? Let me know!",
    "Kya tum aa sakte ho? Bata dena!",
])
def test_question_followed_by_an_exclamation_is_still_a_question(text):
    assert questions.classify(line(text), WAKE) == "question"


@pytest.mark.parametrize("text", [
    "Mujhe nahi pata kya hua",
    "Pata nahi kab aayega",
    "Dekhte hain kya hota hai",
    "Maloom nahi kaun aayega",
    "Usne bataya kitna kharcha hua",
    "Main soch raha tha ki kya karein",
    "Kuch bhi kab bhi chalega",
    "मुझे नहीं पता क्या हुआ",
    "Theek hai, kal milte hain na",
    "Haan bilkul, kar dunga na",
])
def test_hindi_indirect_questions_and_na_statements_rejected(text):
    assert questions.classify(line(text, lang="hi"), WAKE) is None
