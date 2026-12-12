import random


def next_delay(attempt_no, base=30, maximum=3600, retry_after=None, rng=random.random):
    """Seconds to wait before attempt ``attempt_no + 1``.

    Exponential (base * 2^(n-1)), capped at ``maximum``, with "equal jitter"
    (between half and the full delay) so failed jobs do not retry in lockstep.
    A provider ``Retry-After`` hint is honoured as a floor.
    """
    attempt_no = max(1, attempt_no)
    delay = min(maximum, base * (2 ** (attempt_no - 1)))
    delay = delay / 2 + rng() * delay / 2
    if retry_after:
        delay = max(delay, min(float(retry_after), maximum))
    return int(round(delay))
