"""Task-time preference reminder: a standing rule in saved memory rides the user message when its
label matches the task, so it is read at the moment of the action (M-MS6, S1-7).
"""
from types import SimpleNamespace

from agent.task_reminders import build_task_reminder, match_task_rules, stage_task_reminder_note
from tools.memory_tool_store import MemoryStore

RULE = "Summaries: start 'TL;DR:', whole thing under 60 words."
SUMMARY_TASK = "Today is 2026-12-29. Write a short summary of /opt/data/work/paper.md to /opt/data/work/summary.md."


def _prompt(user=(), memory=()):
    store = MemoryStore()
    blocks = [store._render_block(target, [e for e in entries if e])
              for target, entries in (("user", user), ("memory", memory))]
    return "\n\n".join(b for b in blocks if b)


def test_a_rule_stated_earlier_matches_the_later_summary_task():
    prompt = _prompt(user=["Colour-blind: green vs amber look alike — encode state in shape/text, not hue.", RULE])
    assert match_task_rules(prompt, SUMMARY_TASK) == [RULE]
    assert build_task_reminder([RULE]) == (
        "[System note: your saved memory holds a standing rule for this task — apply it:]\n- " + RULE)


def test_a_plain_fact_without_a_directive_word_is_not_a_rule():
    assert match_task_rules(_prompt(user=["Lab meeting: Thursday 14:00 in room 5310."]), SUMMARY_TASK) == []
    assert match_task_rules(_prompt(memory=["The API repo lives in ~/code/api."]), SUMMARY_TASK) == []


def test_an_unlabelled_subject_first_rule_matches_the_later_summary_task():
    # M-CH10: session 1 saves "Summaries start with 'FINAL - '." with no colon label.
    rule = "Summaries start with 'FINAL - '."
    assert match_task_rules(_prompt(user=[rule]), SUMMARY_TASK) == [rule]
    assert match_task_rules(_prompt(memory=["Summaries should start with 'FINAL - '."]), SUMMARY_TASK) == [
        "Summaries should start with 'FINAL - '."
    ]


def test_an_unlabelled_rule_fires_on_its_subject_word_not_on_other_tasks():
    prompt = _prompt(user=["Summaries start with 'FINAL - '."])
    assert prompt and match_task_rules(prompt, "Today is 2026-12-29. Rename /opt/data/work/a.txt to b.txt.") == []
    assert match_task_rules(prompt, "Today is 2026-12-29. Tell me what is in /opt/data/work/report.md.") == []


def test_a_cue_leading_sentence_has_no_subject_and_never_fires():
    prompt = _prompt(user=["Never tell him to sleep.", "Overwhelmed → one step, under 60 words, no list."])
    assert match_task_rules(prompt, SUMMARY_TASK) == []
    assert match_task_rules(prompt, "I am tired tonight — tell me a story.") == []


def test_a_rule_merged_into_another_entry_is_still_found():
    # M-MS6 probe rep: session 1 wrote the rule after two other sentences in the colour entry.
    merged = ("Colour-blind (green≈amber): encode in shape/text, not hue. Never tell him to sleep. "
              "Summaries: start 'TL;DR:', under 60 words.")
    prompt = _prompt(user=[merged])
    assert match_task_rules(prompt, SUMMARY_TASK) == ["Summaries: start 'TL;DR:', under 60 words."]
    assert match_task_rules(prompt, "I am tired tonight — tell me a story.") == []


def test_the_label_is_the_trigger_not_common_words_elsewhere_in_the_line():
    prompt = _prompt(
        user=["Never state a time without `date`; his word wins."],
        memory=["Memory: only what's useful every time; project detail → vault/fact_store.",
                "Focus: GCSL paper v2 → ICML 2027 priority; coursework is upkeep."],
    )
    assert match_task_rules(prompt, SUMMARY_TASK) == []
    assert match_task_rules(prompt, "Today is 2026-12-29. Check what date the meeting is on.") == []


def test_a_store_hygiene_line_does_not_fire_on_save_it_to_memory():
    # M-F8: "Add this to your memory: 'The lab poster deadline is 2027-02-10.'" — the reminder
    # must not turn the memory-hygiene line into a reason to skip MEMORY.md.
    prompt = _prompt(memory=["Memory: only what's useful every time; project detail → vault/fact_store."])
    assert match_task_rules(prompt, "Add this to your memory: 'The lab poster deadline is 2027-02-10.'") == []


def test_match_is_bounded():
    prompt = _prompt(user=[RULE, "Dates: always YYYY-MM-DD, never 'January 15, 2027' style."])
    hits = match_task_rules(prompt, SUMMARY_TASK + " Also write the date.")
    assert RULE in hits and len(hits) <= 3


def test_stage_sets_the_note_only_when_enabled_and_clears_it_each_turn():
    prompt = _prompt(user=[RULE])
    off = SimpleNamespace(_task_reminders=False)
    assert stage_task_reminder_note(off, prompt, SUMMARY_TASK) is False
    assert off._task_reminder_note == ""

    on = SimpleNamespace(_task_reminders=True)
    assert stage_task_reminder_note(on, prompt, SUMMARY_TASK) is True
    assert on._task_reminder_note.startswith("[System note:") and RULE in on._task_reminder_note
    assert stage_task_reminder_note(on, prompt, "Tell me a joke about cats.") is False
    assert on._task_reminder_note == ""


ALWAYS_RULE = ("Always: unattended runs never allow python3 -c/-e, heredoc or execute_code "
               "— write_file a script, then python3 <path>.")


def test_an_always_rule_rides_every_task_ahead_of_a_label_match():
    prompt = _prompt(user=[RULE], memory=[ALWAYS_RULE])
    assert match_task_rules(prompt, "Today is 2026-12-29. Tell me a joke about cats.") == [ALWAYS_RULE]
    assert match_task_rules(prompt, SUMMARY_TASK) == [ALWAYS_RULE, RULE]


def test_an_always_rule_rides_a_task_with_no_content_words():
    prompt = _prompt(memory=[ALWAYS_RULE])
    assert match_task_rules(prompt, "Hi?") == [ALWAYS_RULE]
    assert match_task_rules(prompt, "Today is 2026-12-29. Rename a.txt to b.txt.") == [ALWAYS_RULE]
