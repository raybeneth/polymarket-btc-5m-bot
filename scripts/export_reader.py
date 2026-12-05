"""Read SQLite and gzip exports without modifying the source."""
import gzip
import hashlib
import shutil
import sqlite3
import tempfile
from contextlib import contextmanager
from pathlib import Path


def sha256(path):
    digest = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


@contextmanager
def open_export(path):
    source = Path(path).resolve()
    with tempfile.TemporaryDirectory(prefix='trade-analysis-') as directory:
        if source.suffix == '.gz':
            extracted = Path(directory) / 'export.db'
            with gzip.open(source, 'rb') as compressed, extracted.open('wb') as target:
                shutil.copyfileobj(compressed, target)
            source = extracted
        connection = sqlite3.connect(source.as_uri() + '?mode=ro', uri=True)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute('PRAGMA query_only=ON')
            yield connection
        finally:
            connection.close()
