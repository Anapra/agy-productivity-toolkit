"""Deterministic, fail-closed quota circuit breaker for AGY-owned model calls."""
from __future__ import annotations

import json
import math
import os
import subprocess
import time
from typing import Any

DEFAULT_5H_THRESHOLD = 0.10
DEFAULT_WEEKLY_THRESHOLD = 0.50
DEFAULT_MAX_AGE_SECONDS = 300.0

BUCKET_THRESHOLDS: dict[str, float] = {
    "gemini-5h": DEFAULT_5H_THRESHOLD,
    "claude-5h": DEFAULT_5H_THRESHOLD,
    "gemini-weekly": DEFAULT_WEEKLY_THRESHOLD,
    "claude-weekly": DEFAULT_WEEKLY_THRESHOLD,
}

_SAFE_ENV_KEYS = ("PATH", "HOME", "USER", "LANG", "LC_ALL", "TERM", "AGY_CLI_HOME")


def extract_quota_buckets(snapshot: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    """Extract normalized quota buckets from an `agy usage --json` snapshot."""
    if not isinstance(snapshot, dict):
        return {}
    cmd_obj = snapshot.get("command")
    if not isinstance(cmd_obj, dict):
        return {}
    data_obj = cmd_obj.get("data")
    if not isinstance(data_obj, dict):
        return {}
    groups = data_obj.get("groups")
    if not isinstance(groups, list):
        return {}

    buckets_out: dict[str, dict[str, Any]] = {}
    for grp in groups:
        if not isinstance(grp, dict):
            continue
        raw_buckets = grp.get("buckets")
        if not isinstance(raw_buckets, list):
            continue
        for b in raw_buckets:
            if not isinstance(b, dict):
                continue
            bid = str(b.get("id") or "").strip()
            rem = b.get("remaining_fraction")
            if (bid in buckets_out or b.get("reporting_disabled") is True or b.get("disabled") is True or b.get("enabled") is False or b.get("reporting_enabled") is False
                    or str(b.get("status", "")).lower() in {"disabled","unavailable","unknown"}
                    or str(b.get("reset_time","")).startswith("1970-01-01")):
                buckets_out[bid] = {"disabled": True}
                continue
            if not bid or isinstance(rem, bool) or not isinstance(rem, (int, float)):
                continue
            rem_f = float(rem)
            if not math.isfinite(rem_f) or rem_f < 0.0 or rem_f > 1.0:
                continue
            buckets_out[bid] = {
                "remaining_fraction": rem_f,
                "reset_time": str(b.get("reset_time") or ""),
                "window": str(b.get("window") or ""),
            }
    return buckets_out


def infer_bucket_id(model: str = "", bucket_id: str | None = None) -> str:
    """Resolve the quota bucket ID for a requested model or explicit bucket."""
    if bucket_id and str(bucket_id).strip():
        return str(bucket_id).strip()
    m = (model or "").lower()
    if "claude" in m:
        return "claude-5h"
    return "gemini-5h"


def get_bucket_threshold(bucket_id: str, thresholds: dict[str, float] | None = None) -> float:
    """Return the minimum required remaining fraction for `bucket_id`."""
    if thresholds and bucket_id in thresholds:
        return float(thresholds[bucket_id])
    if bucket_id in BUCKET_THRESHOLDS:
        return BUCKET_THRESHOLDS[bucket_id]
    if bucket_id.endswith("-weekly"):
        return DEFAULT_WEEKLY_THRESHOLD
    return DEFAULT_5H_THRESHOLD


def _parse_fallback_usage_output(raw: str) -> dict[str, Any] | None:
    """Parse `agy -p /usage --output-format json` only when strict anti-billing `num_turns == 0` holds."""
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, dict):
        return None
    if parsed.get("num_turns") != 0:
        return {"error": "quota_fallback_nonzero_turns"}
    return parsed


def capture_quota_snapshot(timeout: float = 15.0) -> dict[str, Any] | None:
    """Capture account quota usage via `agy usage --json` with anti-billing `/usage` fallback."""
    env = {k: os.environ[k] for k in _SAFE_ENV_KEYS if k in os.environ}
    env["AGY_DISABLE_HOOKS"] = "1"
    try:
        proc = subprocess.run(
            ["agy", "usage", "--json"],
            shell=False,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if proc.returncode == 0 and (proc.stdout or "").strip():
            parsed = json.loads((proc.stdout or "").strip())
            if isinstance(parsed, dict) and extract_quota_buckets(parsed):
                parsed.setdefault("captured_at", time.time())
                return parsed
    except subprocess.TimeoutExpired:
        return {"error": "quota_command_timeout"}
    except Exception:
        pass

    # Fallback for CLI < 1.5.22: zero-turn `-p /usage --output-format json --print-timeout 20s`
    try:
        fb = subprocess.run(
            ["agy", "-p", "/usage", "--output-format", "json", "--print-timeout", "20s"],
            shell=False,
            env=env,
            capture_output=True,
            text=True,
            timeout=22.0,
        )
        if fb.returncode != 0:
            return {"error": f"agy_usage_exit_{fb.returncode}"}
        raw = (fb.stdout or "").strip()
        if not raw:
            return {"error": "empty_quota_output"}
        parsed_fb = _parse_fallback_usage_output(raw)
        if parsed_fb is None:
            return {"error": "malformed_quota_json"}
        if parsed_fb.get("error"):
            return parsed_fb
        parsed_fb.setdefault("captured_at", time.time())
        return parsed_fb
    except subprocess.TimeoutExpired:
        return {"error": "quota_command_timeout"}
    except Exception:
        return {"error": "quota_command_unavailable"}


def evaluate_quota_snapshot(
    snapshot: dict[str, Any] | None,
    *,
    model: str = "",
    bucket_id: str | None = None,
    thresholds: dict[str, float] | None = None,
    max_age_seconds: float | None = DEFAULT_MAX_AGE_SECONDS,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Deterministically evaluate a quota snapshot; fail closed on any missing/stale/low bucket."""
    target_bucket = infer_bucket_id(model, bucket_id)
    req_threshold = get_bucket_threshold(target_bucket, thresholds)

    if not isinstance(snapshot, dict) or not snapshot:
        return {"allowed": False, "reason": "quota_unavailable", "bucket_id": target_bucket, "threshold": req_threshold}
    if snapshot.get("error"):
        return {"allowed": False, "reason": f"quota_error:{snapshot.get('error')}", "bucket_id": target_bucket, "threshold": req_threshold}

    captured_at = snapshot.get("captured_at")
    if captured_at is not None and max_age_seconds is not None:
        try:
            age = (now_ts if now_ts is not None else time.time()) - float(captured_at)
            if not math.isfinite(age) or age > float(max_age_seconds) or age < -60.0:
                return {"allowed": False, "reason": "stale_quota_snapshot", "bucket_id": target_bucket, "threshold": req_threshold}
        except (TypeError, ValueError):
            return {"allowed": False, "reason": "invalid_quota_timestamp", "bucket_id": target_bucket, "threshold": req_threshold}

    buckets = extract_quota_buckets(snapshot)
    family = target_bucket.rsplit("-",1)[0]
    if target_bucket not in BUCKET_THRESHOLDS or (model and infer_bucket_id(model).split("-")[0] != family):
        return dict(allowed=False, reason="provider_mismatch",bucket_id=target_bucket)
    check_buckets = [f"{family}-weekly", f"{family}-5h"]
    for b_id in check_buckets:
        b_thresh = get_bucket_threshold(b_id, thresholds)
        if b_id not in buckets:
            return {"allowed": False, "reason": f"missing_quota_bucket:{b_id}", "bucket_id": b_id, "threshold": b_thresh}
        if buckets[b_id].get("disabled"):
            return dict(allowed=False,reason=f"disabled_quota_bucket:{b_id}",bucket_id=b_id,threshold=b_thresh)
        rem = buckets[b_id]["remaining_fraction"]
        if rem < b_thresh:
            return {
                "allowed": False,
                "reason": f"quota_below_threshold:{b_id} ({rem:.4f} < {b_thresh:.2f})",
                "bucket_id": b_id,
                "remaining_fraction": rem,
                "threshold": b_thresh,
            }

    rem_primary = buckets[target_bucket]["remaining_fraction"]
    return {
        "allowed": True,
        "reason": "quota_ok",
        "bucket_id": target_bucket,
        "remaining_fraction": rem_primary,
        "threshold": req_threshold,
        "buckets": {b: buckets[b]["remaining_fraction"] for b in check_buckets},
    }


def check_quota_preflight(
    *,
    model: str = "",
    bucket_id: str | None = None,
    thresholds: dict[str, float] | None = None,
    max_age_seconds: float | None = DEFAULT_MAX_AGE_SECONDS,
) -> dict[str, Any]:
    """Capture live quota and evaluate circuit-breaker policy."""
    snap = capture_quota_snapshot()
    return evaluate_quota_snapshot(
        snap,
        model=model,
        bucket_id=bucket_id,
        thresholds=thresholds,
        max_age_seconds=max_age_seconds,
    )
