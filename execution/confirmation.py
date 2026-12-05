"""Require a continuous sequence of distinct executable books."""
from dataclasses import dataclass


@dataclass
class Confirmation:
    first: float = 0.0
    previous: float = 0.0
    book_time: float = -1.0
    count: int = 0

    def observe(self, now, fetched_at, books=3, seconds=4, max_gap=5):
        if self.count and (now < self.previous or now-self.previous > max_gap
                           or fetched_at < self.book_time):
            self.count = 0
        if not self.count:
            self.first = now
            self.book_time = -1.0
        if fetched_at == self.book_time:
            return False
        self.count += 1
        self.previous = now
        self.book_time = fetched_at
        return self.count >= books and now-self.first >= seconds
