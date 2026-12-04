"""Versioned temporal calibration; unvalidated models never authorize live sizing."""
import json
import math
import time
from pathlib import Path
from config import CALIBRATION_PATH

MODEL = 'twap60_arithmetic_diffusion'


def bucket(remaining):
    return 'early' if remaining > 60 else 'middle' if remaining >= 30 else 'late'


def probability(raw, remaining, now=None):
    if not CALIBRATION_PATH:
        return None
    try:
        artifact = json.loads(Path(CALIBRATION_PATH).read_text())
        now = time.time() if now is None else now
        if (artifact['model'] != MODEL or artifact['version'] != 1
                or not artifact['test_end'] < now <= artifact['expires_at']):
            return None
        group = artifact['groups'][bucket(remaining)]
        if group['qualified'] is not True:
            return None
        a, b, margin = (float(group[key]) for key in ('a', 'b', 'margin'))
        if not all(math.isfinite(x) for x in (a, b, margin)) or b < 0 or not 0 <= margin < 0.5:
            return None
        p = min(1-1e-8, max(1e-8, raw))
        z = max(-40, min(40, a + b * math.log(p/(1-p))))
        return {'p_up': 1/(1+math.exp(-z)), 'margin': margin,
                'version': artifact['trained_at'], 'bucket': bucket(remaining)}
    except (OSError, ValueError, KeyError, TypeError):
        return None
