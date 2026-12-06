#!/usr/bin/env python3
"""Upload one encrypted FlightDeck full backup and confirm its exact S3 version."""
import argparse
import http.client
import json
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from plausible.s3_archive import ArchiveClient, ArchiveError, Config, RequestError  # noqa: E402


class FullBackupUpload(ArchiveClient):
    """Retry readback after the inherited conditional, single PUT."""

    def __init__(self, config):
        if config.scope != "flightdeck":
            raise ArchiveError("Full backup uploader is scoped to FlightDeck")
        super().__init__(config)
        # Shared by HEAD and GET, so at most two delayed attempts are added.
        self.readback_delays = iter((15, 45))

    def _retry_readback(self, read):
        while True:
            try:
                return read()
            except RequestError as exc:
                transient = exc.status in (None, 408, 429, 500, 502, 503, 504)
                not_visible = exc.status == 404 and exc.code in ("", "NoSuchKey", "NoSuchVersion")
                delay = next(self.readback_delays, None) if transient or not_visible else None
                if delay is None:
                    raise
            except (OSError, http.client.HTTPException):
                # Readback has no local output stream. Only remote I/O runs here.
                delay = next(self.readback_delays, None)
                if delay is None:
                    raise ArchiveError("S3 readback transport failed") from None
            time.sleep(delay)

    def head(self, key, version_id=None, *, include_integrity_metadata=False):
        head = super().head
        return self._retry_readback(lambda: head(key, version_id, include_integrity_metadata=include_integrity_metadata))

    def _download_verified(self, key, version_id, expected_sha256, expected_size, stream):
        download = super()._download_verified
        if stream is not None:
            return download(key, version_id, expected_sha256, expected_size, stream)
        # Each attempt uses the same pinned version and hashes from byte zero.
        return self._retry_readback(lambda: download(key, version_id, expected_sha256, expected_size, None))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--max-bytes", type=int, required=True)
    parser.add_argument("command", choices=("upload",))
    parser.add_argument("file", type=Path)
    args = parser.parse_args()
    try:
        client = FullBackupUpload(Config.from_env(max_bytes=args.max_bytes, scope="flightdeck"))
        print(json.dumps(client.upload(args.file), sort_keys=True))
        return 0
    except ArchiveError as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
    except (OSError, ValueError, http.client.HTTPException):
        print(json.dumps({"error": "FlightDeck archive operation failed"}), file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
