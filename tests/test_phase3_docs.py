"""The user docs for messaging from the watch page and for answering an agent's
question with --answer-question: each page says what the shipped code does, the
messaging page stays inside its line budget, and no page narrates the build."""
import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parents[1]
REF = ROOT / "skill" / "local-auditor" / "reference"
CONFIG = REF / "configuration.md"
ASK_MAIN = REF / "ask-main.md"
MESSAGING = REF / "messaging.md"
AGENT = REF / "qwen-agent.md"

# the wording the build left out of the user's pages
BUILD_WORDS = re.compile(r"(?i)\bphase 3\b|\btask \d+\b|per the design")


def _read(path):
    return path.read_text(encoding="utf-8")


def test_config_doc_page_messaging():
    t = _read(CONFIG)
    for needle in ("url --send", "key --rotate", "send-key", "page-actions.jsonl",
                   "X-Qwen-Watch-Key", "read-only", "Send note", "Ask", "(page)",
                   "already answered by main at"):
        assert needle in t, needle


def test_ask_main_doc_answer_question():
    t = _read(ASK_MAIN)
    for needle in ("--answer-question", "| 13 |", "page: note to", "answered from page"):
        assert needle in t, needle
    assert "`qwen-agent --send <address> -f - <<'EOF'`" not in t, \
        "the question's command is still the old --send form"


def test_messaging_doc_page_and_budget():
    t = _read(MESSAGING)
    assert "url --send" in t
    assert "--answer-question" in t
    assert len(t.splitlines()) < 120, "messaging.md is over its line budget"


def test_qwen_agent_doc_answer_question():
    t = _read(AGENT)
    assert "--answer-question ADDRESS qN" in t
    assert "13" in t


def test_no_build_words_in_phase3_additions():
    for path in (CONFIG, ASK_MAIN, MESSAGING, AGENT):
        assert not BUILD_WORDS.search(_read(path)), path
