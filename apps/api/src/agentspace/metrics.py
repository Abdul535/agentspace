"""Metrics as CloudWatch Embedded Metric Format records: JSON lines on stdout that CloudWatch reads as metrics."""

import json
import sys
import time
from collections.abc import Callable

# Where metrics go: one JSON object per report; stdout in production, a list in tests.
type MetricSink = Callable[[dict[str, object]], None]


def cloudwatch(record: dict[str, object]) -> None:
    """Write one metric record to stdout, where the container's log driver sends it to CloudWatch Logs."""
    sys.stdout.write(json.dumps(record) + "\n")
    sys.stdout.flush()


def open_streams_record(count: int, namespace: str) -> dict[str, object]:
    """How many streams one API server holds open (ADR-082): the average over its tasks is one signal the API scales
    on, since a load balancer counts a stream as one request however long it lasts."""
    return {
        "_aws": {
            "Timestamp": int(time.time() * 1000),
            "CloudWatchMetrics": [
                {
                    "Namespace": namespace,
                    "Dimensions": [["Service"]],
                    "Metrics": [{"Name": "OpenStreams", "Unit": "Count"}],
                }
            ],
        },
        "Service": "api",
        "OpenStreams": count,
    }


def file_store_failure_record(operation: str, namespace: str) -> dict[str, object]:
    """One call to the file store that failed (ADR-086), for the alarm on a failing bucket; `operation` (put, get,
    stream, list, delete) is logged with it, not a dimension, so the alarm needs no list of them."""
    return {
        "_aws": {
            "Timestamp": int(time.time() * 1000),
            "CloudWatchMetrics": [
                {
                    "Namespace": namespace,
                    "Dimensions": [[]],
                    "Metrics": [{"Name": "FileStoreFailures", "Unit": "Count"}],
                }
            ],
        },
        "Operation": operation,
        "FileStoreFailures": 1,
    }


def swept_record(count: int, namespace: str) -> dict[str, object]:
    """How many runs a sweep ended because their server went silent (ADR-079), for the alarm on swept runs."""
    return {
        "_aws": {
            "Timestamp": int(time.time() * 1000),
            "CloudWatchMetrics": [
                # No dimensions: any server may sweep any other's runs, so every sweep adds to the one metric.
                {"Namespace": namespace, "Dimensions": [[]], "Metrics": [{"Name": "RunsSwept", "Unit": "Count"}]}
            ],
        },
        "RunsSwept": count,
    }
