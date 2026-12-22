"""Files in an S3-compatible bucket."""

from lynxlib.storage.settings import StorageSettings
from lynxlib.storage.store import FileStore, StorageError

__all__ = ["FileStore", "StorageError", "StorageSettings"]
