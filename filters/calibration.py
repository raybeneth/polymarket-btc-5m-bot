"""Versioned temporal calibration; unvalidated models never authorize live sizing."""
import json
import hashlib
import math
import time
from pathlib import Path
from config import CALIBRATION_PATH, CALIBRATION_REVIEW_PATH

MODEL = 'twap60_arithmetic_diffusion'


def bucket(remaining):
    return 'early' if remaining > 60 else 'middle' if remaining >= 30 else 'late'


def probability(raw, remaining, now=None):
    if not all(isinstance(value, (int,float)) and math.isfinite(value) for value in (raw,remaining)):
        return None
    if not 0 <= raw <= 1 or not 0 < remaining <= 300:
        return None
    if not CALIBRATION_PATH or not CALIBRATION_REVIEW_PATH:
        return None
    try:
        artifact_bytes = Path(CALIBRATION_PATH).read_bytes()
        artifact = json.loads(artifact_bytes)
        review_path = Path(CALIBRATION_REVIEW_PATH)
        review = json.loads(review_path.read_text())
        if (review.get('approved') is not True or not review.get('reviewer')
                or review.get('artifact_sha256') != hashlib.sha256(artifact_bytes).hexdigest()):
            return None
        report_bytes = (review_path.parent / review['execution_report']).read_bytes()
        if review.get('execution_report_sha256') != hashlib.sha256(report_bytes).hexdigest():
            return None
        report = json.loads(report_bytes)
        if report.get('approved_for_trading') is not True:
            return None
        now = time.time() if now is None else now
        if not all(isinstance(artifact.get(key),(int,float)) and math.isfinite(artifact[key])
                   for key in ('trained_at','test_end','expires_at')):
            return None
        if (artifact['model'] != MODEL or artifact['version'] != 2
                or not artifact['test_end'] < now <= artifact['expires_at']):
            return None
        group = artifact['groups'][bucket(remaining)]
        if group['qualified'] is not True or group.get('minimum_sample_gate') is not True:
            return None
        approved_group = review['groups'][bucket(remaining)]
        lower, upper = approved_group['remaining_range']
        if not lower <= remaining <= upper or not approved_group.get('margin_evidence'):
            return None
        a, b = (float(group[key]) for key in ('a', 'b'))
        margin = float(approved_group['margin'])
        if not all(math.isfinite(x) for x in (a, b, margin)) or b < 0 or not 0 <= margin < 0.5:
            return None
        p = min(1-1e-8, max(1e-8, raw))
        z = max(-40, min(40, a + b * math.log(p/(1-p))))
        return {'p_up': 1/(1+math.exp(-z)), 'margin': margin,
                'version': artifact['trained_at'], 'bucket': bucket(remaining)}
    except (OSError, ValueError, KeyError, TypeError):
        return None
