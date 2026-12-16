"""Shared CLI validation and backend errors."""

import argparse


class RemoteFileNotFound(RuntimeError):
    """The source host returned a 404 for a requested file."""


def positive_limit(value: str) -> int:
    limit = int(value)
    if limit < 1:
        raise argparse.ArgumentTypeError("expected a positive integer")
    return limit
