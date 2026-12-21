"""Deterministic SHA-256 independent field RNG per §8.2."""
from __future__ import annotations

import hashlib
import json


def det_randint(seed: int, actor_id: str, day_index: int, job_index: int, field: str, lo: int, hi: int) -> int:
    """Exact §8.2 formula: SHA-256 of compact JSON [seed,actor_id,day_index,job_index,field], first 8 bytes big-endian."""
    assert hi >= lo
    payload = json.dumps([int(seed), str(actor_id), int(day_index), int(job_index), str(field)],
                         separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    digest = hashlib.sha256(payload).digest()
    raw = int.from_bytes(digest[:8], "big", signed=False)
    return (raw % (hi - lo + 1)) + lo


def det_reaction_delay_ms(seed: int, actor_id: str, wakeup_count: int) -> int:
    """Synthetic strategy reaction latency in [1, 50] virtual ms per §8.2."""
    return det_randint(seed, actor_id, 0, wakeup_count, "reaction_ms", 1, 50)
