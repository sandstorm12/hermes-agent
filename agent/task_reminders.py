"""Task-time preference reminder (S1-7 candidate 1): a standing rule kept in saved memory
rides the user message when its words match the task text.

M-MS6 evidence (26 Dec 2026): a formatting rule stated in session 1 is in the session-2
system prompt (USER.md block) and is still not applied when the summary is written 3 days
later. Retrieval is fine; application is not. The reminder puts the 1-3 matching rule lines
next to the ask itself, through the same one-shot turn-note channel the memory delta and the
skills delta use, so the cached system prompt stays byte-stable.

Off unless ``agent.task_reminders: true``.
"""
from __future__ import annotations

import logging
import re
from typing import Any

logger = logging.getLogger(__name__)

_NOTE_HEAD = "[System note: your saved memory holds a standing rule for this task — apply it:]"

# An entry is a rule (not a plain fact) when it carries a directive word. Weak words ("only",
# "every time") are left out: they make store-hygiene lines like "Memory: only what's useful
# every time; project detail -> vault/fact_store." fire on any task that says "memory" (M-F8).
_RULE_CUE = re.compile(
    r"(?i)\b(?:always|never|must|should|shall|don'?t|do not|avoid|prefer|start|starts|begin|begins|"
    r"end|ends|keep|keeps|under|at most|at least|no more than|max(?:imum)?|format|prefix|suffix|"
    r"include|omit|capitali[sz]e|lowercase|spell|reply|answer|make sure|whenever)\b"
)
# The directive words are the syntax of a rule, not its subject; they never count as a hit.
_CUE_WORDS = frozenset("""
always never must should shall don't do not avoid prefer start starts begin begins end ends keep keeps
under at most least no more than max maximum format prefix suffix include omit capitalize lowercase spell
reply answer sure whenever
""".split())

_STOP = frozenset("""
a about above after again against all also am an and any are as at be because been before being below
between both but by can cannot could did do does doing down during each few for from further had has have
having he her here hers herself him himself his how i if in into is it its itself just me more most my
myself no nor not now of off on once or other our ours ourselves out over own same she should so some such
than that the their theirs them themselves then there these they this those through to too until up very
was we were what when where which while who whom why will with would you your yours yourself yourselves
today tomorrow yesterday time
""".split())

_TOKEN_RE = re.compile(r"[a-z0-9]+")


def _words(text: str) -> list[str]:
    return _TOKEN_RE.findall(text.lower())


def _content_words(text: str) -> set[str]:
    return {w for w in _words(text) if len(w) >= 4 and w not in _STOP and w not in _CUE_WORDS}


def _label_of(clause: str) -> str:
    """The trigger words of a rule clause: its colon label when it has one, else the words
    before the first directive cue (a subject-first sentence like "Summaries start with …")."""
    if ":" in clause:
        return clause.split(":", 1)[0]
    m = _RULE_CUE.search(clause)
    return clause[: m.start()] if m else ""


def _rule_lines(entry: str) -> list[str]:
    """Candidate rule lines in *entry*: one sentence at a time.

    A line written as ``Summaries: start 'TL;DR:' …`` — alone, or after other sentences in the
    same entry (M-MS6 probe: the session-1 write merged it into the colour-blind entry) — is
    triggered by the word *summary*. Requiring a ``Label:`` head keeps an unlabelled sentence
    ("Never tell him to sleep.") from firing on a stray shared word, and matching the label
    instead of the whole line keeps common nouns (time, list, note) from firing on any task.

    A colon-less sentence counts too when it is subject-first: a directive cue follows a
    leading subject that holds a content word (M-CH10: "Summaries start with 'FINAL - '.").
    A cue-leading sentence ("Never tell him to sleep.") has no subject and stays out.
    """
    lines: list[str] = []
    for sentence in re.split(r"(?<=[.!?])\s+", entry):
        for clause in re.split(r";\s+", sentence):
            clause = clause.strip()
            if not _RULE_CUE.search(clause):
                continue
            if ":" in clause or _content_words(_label_of(clause)):
                lines.append(clause)
    return lines


def _related(a: str, b: str) -> bool:
    """Same word, or a shared prefix long enough that summary/summaries and note/notes match."""
    if a == b:
        return True
    n = 0
    for x, y in zip(a, b):
        if x != y:
            break
        n += 1
    return n >= 5 or (n >= 4 and abs(len(a) - len(b)) <= 2)


def _is_always(line: str) -> bool:
    """A rule labelled ``Always`` is pinned: it rides every task, not only a label match."""
    return _label_of(line).strip().lower() == "always"


def match_task_rules(prompt: Any, task_text: Any, limit: int = 3) -> list[str]:
    """Rule lines in *prompt*'s saved-memory blocks: ``Always:`` rules on every task, the rest
    when their label matches *task_text*."""
    if not isinstance(prompt, str) or not isinstance(task_text, str):
        return []
    task = _content_words(task_text)
    from tools.memory_tool_store import entries_in_prompt

    lines: list[str] = []
    for target in ("user", "memory"):
        for entry in entries_in_prompt(prompt, target) or ():
            entry = entry.strip()
            if not entry:
                continue
            for line in _rule_lines(entry):
                if line not in lines:
                    lines.append(line)

    hits = [line for line in lines if _is_always(line)][:limit]
    for line in lines:
        if len(hits) >= limit:
            break
        if line in hits or _is_always(line):
            continue
        if task and any(_related(t, w) for t in task for w in _content_words(_label_of(line))):
            hits.append(line)
    return hits


def build_task_reminder(entries: list[str]) -> str:
    if not entries:
        return ""
    return _NOTE_HEAD + "\n" + "\n".join(f"- {entry}" for entry in entries)


def stage_task_reminder_note(agent: Any, prompt: Any, user_text: Any) -> bool:
    """Stage this turn's one-shot reminder on the agent; the turn-note channel delivers it."""
    agent._task_reminder_note = ""
    if not getattr(agent, "_task_reminders", False):
        return False
    from session_rules.turns import flatten_message_text

    text = flatten_message_text(user_text) if isinstance(user_text, (str, list)) else ""
    if not text.strip():
        return False
    try:
        note = build_task_reminder(match_task_rules(prompt, text))
    except Exception:
        logger.debug("task reminder: match failed", exc_info=True)
        return False
    if note:
        agent._task_reminder_note = note
        logger.info("Task reminder staged: %d rule line(s) matched", note.count("\n"))
    return bool(note)
