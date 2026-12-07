"""Serialize immutable artifact bytes in the existing execution state store."""

from base64 import b64decode, b64encode


def artifact_file(path, sha256, data):
    file = {"path": path, "sha256": sha256}
    try:
        return {**file, "text": data.decode("utf-8")}
    except UnicodeDecodeError:
        return {**file, "base64": b64encode(data).decode("ascii"), "bytes": len(data)}


def artifact_bytes(file):
    if "base64" in file:
        return b64decode(file["base64"], validate=True)
    return file["text"].encode("utf-8")
