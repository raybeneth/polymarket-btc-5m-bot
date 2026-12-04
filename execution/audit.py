"""Append-only decision input/output records; trading fails closed if writes fail."""
import uuid
from dataclasses import asdict
from storage import db


def new_id():
    return uuid.uuid4().hex


def book_data(book):
    return asdict(book) if book is not None else None


def record(decision_id, market_id, stage, **payload):
    from dataclasses import is_dataclass
    payload = {key: asdict(value) if is_dataclass(value) else value for key, value in payload.items()}
    db.audit(decision_id, market_id, stage, payload)
