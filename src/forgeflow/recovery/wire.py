"""Wire contract shared by the executor, its socket client and investigation pagination."""

import json

MAX_FRAME_BYTES = 65536


def encode_frame(payload: dict) -> bytes:
    """Compact, ASCII-escaped JSON followed by one newline, including it in the size."""
    text = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return text.encode("utf-8") + b"\n"
