"""Runs inside gifgloo-backend. Only the versioned diagnostics prefix is accessible here."""
import datetime as dt
import hashlib
import json
import os
import re
import sys
from urllib.parse import urlsplit

PREFIX = "ops/host-diagnostics/gifgloo-backend/v1/"
OWNER = "gifgloo-backend-host-diagnostics-v1"
INCIDENT_DAY = dt.date(2026, 10, 31)
INCIDENT_KEY = PREFIX + "incident-2026-10-31.json"
INCIDENT_OWNER = "gifgloo-backend-incident-20261031-v1"
INCIDENT_DIGEST = "f1f848715f77dc0376f5668b367eedfe6007a2b75232fbb3e2b1dd9e5ec60138"
SIZE = 8192
NAMES = {"disk_full", "out_of_memory", "filesystem_io_error", "docker_service_error",
         "nginx_service_error", "journald_service_error", "backend_error", "backend_http_5xx"}
STATUS = {"ok", "unavailable", "limited", "no_matches_reported"}


def require(value):
    if not value:
        raise ValueError("invalid diagnostics data")


def day_string(value):
    require(isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value))
    return dt.date.fromisoformat(value)


def integer(value):
    return type(value) is int and 0 <= value < 2**63


def payload(record):
    base = {"schema", "day_utc", "sampled_utc_epoch", "events", "root_bytes", "root_inodes"}
    require(isinstance(record, dict) and (set(record) == base or
            set(record) == base | {"host_cpu_busy_percent_1s"}))
    cpu = record.get("host_cpu_busy_percent_1s")
    require(cpu is None or (type(cpu) in (int, float) and 0 <= cpu <= 100))
    require(type(record["schema"]) is int and record["schema"] == 1)
    day = day_string(record["day_utc"])
    begin = int(dt.datetime.combine(day, dt.time.min, dt.timezone.utc).timestamp())
    require(integer(record["sampled_utc_epoch"]))
    for resource in ("root_bytes", "root_inodes"):
        counts = record[resource]
        require(set(counts) == {"total", "available"} and all(integer(x) for x in counts.values()))
    require(set(record["events"]) in (NAMES, NAMES | {"app_file_error"}))
    for name, event in record["events"].items():
        require(set(event) == {"count", "first_utc_epoch", "last_utc_epoch", "sample"})
        require(event["sample"] in STATUS and integer(event["count"]) and event["count"] <=
                (1500 if name.startswith("backend_") or name == "app_file_error" else 128))
        start, end = event["first_utc_epoch"], event["last_utc_epoch"]
        if event["count"]:
            require(integer(start) and integer(end) and begin <= start <= end < begin + 86400)
        else:
            require(start is None and end is None)
    body = json.dumps(record, sort_keys=True, separators=(",", ":")).encode()
    require(len(body) <= SIZE)
    return body


def connection():
    import boto3
    from botocore.config import Config

    bucket = os.environ["R2_PRIVATE_BUCKET_NAME"].strip()
    blocked = {os.environ["R2_BUCKET_NAME"].strip(), os.environ["R2_UPLOAD_BUCKET_NAME"].strip()}
    require(bucket and "" not in blocked and bucket not in blocked)
    endpoint = os.environ["R2_ENDPOINT_URL"]
    parsed = urlsplit(endpoint)
    require(parsed.scheme == "https" and parsed.hostname and
            parsed.hostname.endswith(".r2.cloudflarestorage.com") and
            not parsed.username and not parsed.password and parsed.port in (None, 443)
            and parsed.path in ("", "/") and not parsed.query and not parsed.fragment)
    client = boto3.client("s3", endpoint_url=endpoint, region_name="auto",
                          aws_access_key_id=os.environ["R2_ACCESS_KEY_ID"],
                          aws_secret_access_key=os.environ["R2_SECRET_ACCESS_KEY"],
                          config=Config(connect_timeout=4, read_timeout=8,
                                        retries={"total_max_attempts": 2}))
    return client, bucket


def get_own(client, bucket, day):
    key = PREFIX + day.isoformat() + ".json"
    obj = client.get_object(Bucket=bucket, Key=key)
    stream = obj["Body"]
    try:
        require(obj["Metadata"].get("archive-owner") == OWNER and obj["ContentLength"] <= SIZE)
        raw = stream.read(SIZE + 1)
    finally:
        stream.close()
    require(len(raw) == obj["ContentLength"] and
            hashlib.sha256(raw).hexdigest() == obj["Metadata"].get("sha256"))
    record = json.loads(raw)
    require(payload(record) == raw and record["day_utc"] == day.isoformat())
    return record, obj["ETag"]


def put(client, bucket, record):
    from botocore.exceptions import ClientError

    raw = payload(record)
    day = day_string(record["day_utc"])
    today = dt.datetime.now(dt.timezone.utc).date()
    require(today - dt.timedelta(days=7) <= day < today)
    digest = hashlib.sha256(raw).hexdigest()
    try:
        client.put_object(Bucket=bucket, Key=PREFIX + day.isoformat() + ".json", Body=raw,
                          ContentType="application/json", IfNoneMatch="*",
                          Metadata={"archive-owner": OWNER, "sha256": digest})
    except ClientError as err:
        if err.response.get("ResponseMetadata", {}).get("HTTPStatusCode") != 412:
            raise
    # A valid previous capture for this day is authoritative if the host outbox was lost.
    saved, _ = get_own(client, bucket, day)
    return {"verified": True, "same_capture": payload(saved) == raw}


def legacy_incident(client, bucket):
    # Existing hosts use a one-time incident helper with this pinned record.
    obj = client.get_object(Bucket=bucket, Key=INCIDENT_KEY)
    with obj["Body"] as stream:
        require(obj["Metadata"].get("archive-owner") == INCIDENT_OWNER and
                obj["Metadata"].get("sha256") == INCIDENT_DIGEST and obj["ContentLength"] <= SIZE)
        data = stream.read(SIZE + 1)
    require(len(data) == obj["ContentLength"] and hashlib.sha256(data).hexdigest() == INCIDENT_DIGEST)
    return data, obj["ETag"]


def put_legacy_incident(client, bucket, record):
    from botocore.exceptions import ClientError

    today = dt.datetime.now(dt.timezone.utc).date()
    require(INCIDENT_DAY <= today <= INCIDENT_DAY + dt.timedelta(days=45))
    data = json.dumps(record, sort_keys=True, separators=(",", ":")).encode()
    require(hashlib.sha256(data).hexdigest() == INCIDENT_DIGEST)
    try:
        client.put_object(Bucket=bucket, Key=INCIDENT_KEY, Body=data, ContentType="application/json",
                          IfNoneMatch="*", Metadata={"archive-owner": INCIDENT_OWNER, "sha256": INCIDENT_DIGEST})
    except ClientError as err:
        if err.response.get("ResponseMetadata", {}).get("HTTPStatusCode") != 412:
            raise
    legacy_incident(client, bucket)
    return {"verified": True}


def prune(client, bucket, day):
    # A run can only retire prior records after today's scheduled archive is verified.
    today = dt.datetime.now(dt.timezone.utc).date()
    require(day == today - dt.timedelta(days=1))
    get_own(client, bucket, day)
    cutoff = today - dt.timedelta(days=45)
    expired = 0
    paginator = client.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=bucket, Prefix=PREFIX):
        for obj in page.get("Contents", []):
            if not obj["Key"].startswith(PREFIX):
                continue
            if obj["Key"] == INCIDENT_KEY:
                if INCIDENT_DAY < cutoff:
                    try:
                        _, etag = legacy_incident(client, bucket)
                    except (ValueError, KeyError, TypeError):
                        continue
                    if obj["ETag"] == etag:
                        client.delete_object(Bucket=bucket, Key=INCIDENT_KEY)
                        expired += 1
                continue
            leaf = obj["Key"][len(PREFIX):]
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}\.json", leaf):
                continue
            try:
                old = day_string(leaf[:-5])
            except ValueError:
                continue
            if old >= cutoff:
                continue
            # Check ownership, integrity and full generated schema before each deletion.
            try:
                _, etag = get_own(client, bucket, old)
            except (ValueError, TypeError, KeyError):
                continue
            if obj["ETag"] == etag:
                client.delete_object(Bucket=bucket, Key=PREFIX + old.isoformat() + ".json")
                expired += 1
    return {"expired": expired}


def main():
    req = json.loads(sys.stdin.buffer.read(2 * SIZE))
    client, bucket = connection()
    if req["action"] == "incident-read":
        data, _ = legacy_incident(client, bucket)
        return json.loads(data)
    if req["action"] == "incident-put":
        return put_legacy_incident(client, bucket, req["record"])
    if req["action"] == "put":
        return put(client, bucket, req["record"])
    day = day_string(req["day"])
    if req["action"] == "readback":
        return get_own(client, bucket, day)[0]
    if req["action"] == "prune":
        return prune(client, bucket, day)
    require(req["action"] == "probe")
    client.list_objects_v2(Bucket=bucket, Prefix=PREFIX, MaxKeys=1)
    return {"private_destination_distinct": True, "prefix_listable": True}


if __name__ == "__main__":
    try:
        print(json.dumps(main()))
    except Exception:
        sys.exit(1)
