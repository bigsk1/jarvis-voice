"""Match standalone wake and follow-up dismissals across voice entry points."""

import re
import sys
from string import punctuation

_EDGE_PUNCTUATION = punctuation + "…“”‘’—– "
_WAKE_PREFIX = re.compile(r"^(?:(?:hey[ ,]+)?jarvis|hey)[\s,.:;!?…—–-]+")
_DISMISSALS = {
    "i didn't call you",
    "i didnt call you",
    "i did not call you",
    "i wasn't talking to you",
    "i wasnt talking to you",
    "i was not talking to you",
    "never mind",
    "nevermind",
}


def is_voice_dismissal(transcript: str) -> bool:
    """Match a complete dismissal, optionally addressed to Jarvis."""
    phrase = " ".join(transcript.casefold().replace("’", "'").split())
    phrase = phrase.strip(_EDGE_PUNCTUATION)
    return _WAKE_PREFIX.sub("", phrase, count=1) in _DISMISSALS


if __name__ == "__main__":
    raise SystemExit(0 if is_voice_dismissal(sys.stdin.read()) else 1)
