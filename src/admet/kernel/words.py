"""Word ids: a run is named by one unused word of the EFF short word list 1 (1296 words of 3 to 5
letters, made to be typed, heard and told apart: ``acorn``, ``cider``, ``otter``), a session by one
of the EFF short word list 2.0 (1296 longer words with unique three-letter prefixes), so the two
never look alike. Both lists ship with the package (CC BY 3.0, the Electronic Frontier Foundation),
their dice numbers stripped. Ids are lowercase and compared without case; once a list is used up a
digit follows the word (``otter2``). A word that is a command's name is never an id, so a typed
line is never read as one.
"""

from __future__ import annotations

import random
import re
from functools import lru_cache
from importlib import resources
from typing import Iterable

RUN_LIST = "eff_short_wordlist_1.txt"
SESSION_LIST = "eff_short_wordlist_2_0.txt"
WORD = re.compile(r"[a-z]+")
CLIENT_COMMANDS = ("help", "fetch", "session")      # typed like commands, registered nowhere


@lru_cache(maxsize=None)
def words(name: str) -> tuple[str, ...]:
    """The words of the list NAME shipped with the package: letters only, the dice numbers left out."""
    text = resources.files("admet.kernel").joinpath(name).read_text(encoding="utf-8")
    found = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) == 2 and WORD.fullmatch(parts[1]):
            found.append(parts[1])
    return tuple(found)


def run_words() -> tuple[str, ...]:
    return words(RUN_LIST)


def session_words() -> tuple[str, ...]:
    return words(SESSION_LIST)


def reserved() -> set[str]:
    """The words no id may be: the commands' names, which the console and the client read first."""
    from admet.kernel import commands

    return set(commands.COMMANDS) | set(CLIENT_COMMANDS)


def new_id(candidates: Iterable[str], taken: Iterable[str], rng: random.Random | None = None) -> str:
    """A random word of CANDIDATES not among TAKEN (compared without case) nor reserved; once every
    word is taken, a word with the lowest free digit after it."""
    choose = (rng or random).choice
    used = {str(word).lower() for word in taken}
    allowed = [word for word in candidates if word not in reserved()]
    free = [word for word in allowed if word not in used]
    if free:
        return choose(free)
    word, n = choose(allowed), 2
    while f"{word}{n}" in used:
        n += 1
    return f"{word}{n}"


def new_run_id(taken: Iterable[str], rng: random.Random | None = None) -> str:
    """An unused run id: a word of the EFF short word list 1."""
    return new_id(run_words(), taken, rng)


def new_session_id(taken: Iterable[str], rng: random.Random | None = None) -> str:
    """An unused session id: a word of the EFF short word list 2.0."""
    return new_id(session_words(), taken, rng)
