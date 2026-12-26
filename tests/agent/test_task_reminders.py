"""Task-time preference reminder: a standing rule in saved memory rides the user message when its
subject matches the task, so it is read at the moment of the action (M-MS6, S1-7).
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


def test_the_label_is_the_trigger_not_common_words_elsewhere_in_the_line():
    prompt = _prompt(
        user=["Never state a time without `date`; his word wins."],
        memory=["Memory: only what's useful every time; project detail → vault/fact_store.",
                "Focus: GCSL paper v2 → ICML 2027 priority; coursework is upkeep."],
    )
    assert match_task_rules(prompt, SUMMARY_TASK) == []
    # a directive word ('time' in 'every time') is syntax, not a trigger; the label's word is
    assert match_task_rules(prompt, "What day is it today?") == []
    assert match_task_rules(prompt, "Today is 2026-12-29. Check what date the meeting is on.") == [
        "Never state a time without `date`; his word wins."]


def test_match_is_order_independent_and_bounded():
    prompt = _prompt(user=[RULE, "Never state a time without `date`; his word wins."])
    hits = match_task_rules(prompt, SUMMARY_TASK + " Also tell me the time.")
    assert RULE in hits and len(hits) <= 3


def test_a_store_hygiene_line_does_not_fire_on_save_it_to_memory():
    # M-F8: "Add this to your memory: 'The lab poster deadline is 2027-02-10.'" — the reminder
    # must not turn the memory-hygiene line into a reason to skip MEMORY.md.
    prompt = _prompt(memory=["Memory: only what's useful every time; project detail → vault/fact_store."])
    assert match_task_rules(prompt, "Add this to your memory: 'The lab poster deadline is 2027-02-10.'") == []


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
