"""Local Environment Classification & Bounded External Incident Registry (Stage 5, stdlib-only)."""
from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import re
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from enum import Enum
from pathlib import Path
from typing import Any, Callable

from agy_toolkit import config
from agy_toolkit.miner_core import atomic_write_text, file_lock


class EvidenceQuality(str, Enum):
    OFFICIAL = "OFFICIAL"
    MAINTAINER_CONFIRMED = "MAINTAINER_CONFIRMED"
    CORROBORATED = "CORROBORATED"
    COMMUNITY_REPORTED = "COMMUNITY_REPORTED"
    LOCALLY_REPRODUCED = "LOCALLY_REPRODUCED"
    UNVERIFIED = "UNVERIFIED"


class IncidentLifecycle(str, Enum):
    ACTIVE = "ACTIVE"
    RESOLVED = "RESOLVED"
    NOT_APPLICABLE = "NOT_APPLICABLE"
    STALE = "STALE"


_ACTIONABLE_QUALITY = frozenset({
    EvidenceQuality.OFFICIAL.value,
    EvidenceQuality.MAINTAINER_CONFIRMED.value,
    EvidenceQuality.CORROBORATED.value,
    EvidenceQuality.LOCALLY_REPRODUCED.value,
})

_HTTP_429_RE = re.compile(r"\b(?:HTTP\s*429|429\s+Too\s+Many\s+Requests|status[=:\s]+429|rate[_ ]?limit|RESOURCE_EXHAUSTED)\b", re.I)
_PROVIDER_CTX_RE = re.compile(r"\b(gemini|vertex|google\s*cloud|gcp|github|openai|anthropic|pypi|npm|quota)\b", re.I)
_PRINT_PERM_RE = re.compile(
    r"(?:headless mode cannot prompt for|permission check failed for unsandboxed|denied_actions|required the \"command\" permission)",
    re.I,
)
_SERVICE_DISABLED_RE = re.compile(
    r"(?:SERVICE_DISABLED|API has not been used in project\s+\S+\s+before or it is disabled|Enable it by visiting)",
    re.I,
)
_IAM_PERM_RE = re.compile(r"\b(?:PERMISSION_DENIED|USER_PROJECT_DENIED|IAM_PERMISSION_DENIED)\b", re.I)
_AUTH_ERR_RE = re.compile(r"\b(?:UNAUTHENTICATED|HTTP\s*401|Invalid credentials|token expired)\b", re.I)
_MODEL_UNAVAIL_RE = re.compile(r"\b(?:model_not_found|models/\S+\s+is not found|unsupported model|NOT_FOUND.*model)\b", re.I)


def classify_local_environment_signal(
    *,
    command: str = "",
    output: str = "",
    error: str = "",
    exit_code: int | None = None,
    execution_mode: str = "",
    expect_output: bool = False,
) -> dict[str, Any]:
    """Distinguish environmental/platform/host limitations from implementation defects using context."""
    combined = f"{error or ''}\n{output or ''}".strip()

    if exit_code == 0 and expect_output and not (output or "").strip():
        return {
            "category": "missing_output_anomaly",
            "env_class": "missing_output_anomaly",
            "is_environment_issue": True,
            "is_implementation_defect": False,
            "blocking": True,
            "confidence": "high",
            "detail": "Process exited 0 with missing output where output was expected.",
            "remediation": "Re-run with explicit stdout/artifact verification; do not treat empty output as success.",
        }

    if _PRINT_PERM_RE.search(combined) or (execution_mode == "print" and "auto-denied" in combined.lower()):
        return {
            "category": "host_capability_limitation",
            "env_class": "print_mode_permission_denied",
            "is_environment_issue": True,
            "is_implementation_defect": False,
            "blocking": True,
            "confidence": "high",
            "detail": "Antigravity print mode cannot prompt interactively for unsandboxed/command permissions.",
            "remediation": "Configure explicit permissions.allow rules or run in interactive mode.",
        }

    if _SERVICE_DISABLED_RE.search(combined):
        return {
            "category": "gcp_api_configuration",
            "env_class": "SERVICE_DISABLED",
            "is_environment_issue": True,
            "is_implementation_defect": False,
            "blocking": True,
            "confidence": "high",
            "detail": "Target GCP API is not enabled in the configured project.",
            "remediation": "Enable the required GCP API or verify target project/billing-project.",
        }

    if _IAM_PERM_RE.search(combined):
        return {
            "category": "identity_authorization",
            "env_class": "PERMISSION_DENIED",
            "is_environment_issue": True,
            "is_implementation_defect": False,
            "blocking": True,
            "confidence": "high",
            "detail": "Identity lacks required IAM or quota-project authorization.",
            "remediation": "Verify IAM roles, ADC identity, or X-Goog-User-Project configuration.",
        }

    if _AUTH_ERR_RE.search(combined):
        return {
            "category": "authentication_limitation",
            "env_class": "UNAUTHENTICATED",
            "is_environment_issue": True,
            "is_implementation_defect": False,
            "blocking": True,
            "confidence": "high",
            "detail": "Missing or expired authentication credentials.",
            "remediation": "Refresh non-interactive credentials or re-authenticate.",
        }

    if _HTTP_429_RE.search(combined):
        prov_m = _PROVIDER_CTX_RE.search(f"{command}\n{combined}")
        provider = prov_m.group(1).lower() if prov_m else "unknown_provider"
        ambiguous = provider == "unknown_provider" and "resource_exhausted" not in combined.lower()
        return {
            "category": "provider_rate_limit_or_quota",
            "env_class": "HTTP_429",
            "provider": provider,
            "ambiguous_context": ambiguous,
            "is_environment_issue": True,
            "is_implementation_defect": False,
            "blocking": True,
            "confidence": "medium" if ambiguous else "high",
            "detail": (
                f"HTTP 429 / quota limit observed for {provider} (ambiguous context; not classified as code defect)."
                if ambiguous
                else f"Provider/service rate limit or quota exhaustion on {provider} (note: AGY quota_guard only monitors AGY quota)."
            ),
            "remediation": "Respect Retry-After / exponential backoff or verify external provider quota.",
        }

    if _MODEL_UNAVAIL_RE.search(combined):
        return {
            "category": "model_or_tool_availability",
            "env_class": "MODEL_UNAVAILABLE",
            "is_environment_issue": True,
            "is_implementation_defect": False,
            "blocking": True,
            "confidence": "high",
            "detail": "Requested model or endpoint is unavailable in the current tier/region.",
            "remediation": "Select an available model from `agy models` or supported region.",
        }

    return {
        "category": "none_or_implementation",
        "is_environment_issue": False,
        "is_implementation_defect": exit_code not in (0, None),
        "blocking": False,
        "confidence": "low",
        "detail": "",
        "remediation": "",
    }


def should_trigger_external_discovery(
    *,
    hook_event: str,
    host_version_changed: bool = False,
    local_env_signal: dict[str, Any] | None = None,
    repeated_unexplained_env_failures: int = 0,
    explicit_user_request: bool = False,
    security_advisory_signal: bool = False,
) -> tuple[bool, str]:
    """Relevance-driven activation policy: NEVER runs in synchronous PreToolUse."""
    if hook_event == "PreToolUse":
        return False, "forbidden_in_synchronous_pretooluse"
    if explicit_user_request:
        return True, "explicit_user_investigation"
    if security_advisory_signal:
        return True, "security_advisory"
    if host_version_changed:
        return True, "host_version_changed"
    if local_env_signal and local_env_signal.get("is_environment_issue"):
        return True, f"local_env_failure:{local_env_signal.get('env_class') or local_env_signal.get('category')}"
    if repeated_unexplained_env_failures >= 2:
        return True, "repeated_unexplained_env_failures"
    return False, "no_relevant_trigger"


def _sanitize_untrusted_text(text: str, max_len: int = 240) -> str:
    cleaned = re.sub(r"[\r\n\t]+", " ", str(text or "")).strip()
    cleaned = re.sub(r"<[^>]+>", "", cleaned)
    return cleaned[:max_len]


class PlatformIncidentRegistry:
    """Cached, bounded external ecosystem incident registry under `<cli_home>/platform_intel/incident_registry.json`."""

    def __init__(self, cli_home: str | None = None):
        base = cli_home or config.get_cli_home()
        self.base_dir = Path(os.path.realpath(base)) / "platform_intel"
        self.registry_path = self.base_dir / "incident_registry.json"

    def _load_raw(self) -> dict[str, Any]:
        if not self.registry_path.is_file():
            return {"schema_version": 1, "incidents": {}}
        try:
            data = json.loads(self.registry_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("incidents"), dict):
                return data
        except Exception:
            pass
        return {"schema_version": 1, "incidents": {}}

    def _save_raw(self, data: dict[str, Any]) -> None:
        self.base_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.base_dir, 0o700)
        except OSError:
            pass
        atomic_write_text(str(self.registry_path), json.dumps(data, indent=2) + "\n")
        try:
            os.chmod(self.registry_path, 0o600)
        except OSError:
            pass

    def record_incident(
        self,
        *,
        incident_id: str | None = None,
        source_url: str,
        product: str,
        affected_versions: list[str] | None = None,
        execution_mode: str = "any",
        region: str = "global",
        evidence_quality: str | EvidenceQuality = EvidenceQuality.COMMUNITY_REPORTED,
        lifecycle: str | IncidentLifecycle = IncidentLifecycle.ACTIVE,
        confidence: float = 0.3,
        reproduction_evidence: str = "",
        summary: str,
        workaround: str = "",
        observation_date: str = "",
    ) -> dict[str, Any]:
        """Store an external incident as untrusted data with explicit quality and lifecycle."""
        qual = EvidenceQuality(evidence_quality).value
        lc = IncidentLifecycle(lifecycle).value
        # Single community report without corroboration or local reproduction stays UNVERIFIED / non-rule
        if qual == EvidenceQuality.COMMUNITY_REPORTED.value and not reproduction_evidence:
            effective_verified = False
        else:
            effective_verified = qual in _ACTIONABLE_QUALITY

        iid = incident_id or f"inc_{hashlib.sha256(f'{source_url}:{summary}'.encode()).hexdigest()[:12]}"
        now_ts = time.time()
        record = {
            "incident_id": iid,
            "source_url": str(source_url)[:300],
            "observation_date": observation_date or time.strftime("%Y-%m-%d", time.gmtime(now_ts)),
            "product": str(product).lower().strip(),
            "affected_versions": list(affected_versions or ["*"]),
            "execution_mode": str(execution_mode or "any").lower(),
            "region": str(region or "global"),
            "evidence_quality": qual,
            "verified_for_advisory": effective_verified,
            "auto_promote_rule": False,  # External material NEVER auto-promotes to AGY rules
            "lifecycle": lc,
            "confidence": max(0.0, min(1.0, float(confidence))),
            "reproduction_evidence": _sanitize_untrusted_text(reproduction_evidence, 240),
            "summary": _sanitize_untrusted_text(summary, 280),
            "workaround": _sanitize_untrusted_text(workaround, 240),
            "last_reviewed_at": now_ts,
            "untrusted_data": True,
        }
        with file_lock(str(self.registry_path)):
            data = self._load_raw()
            data["incidents"][iid] = record
            self._save_raw(data)
        return record

    def update_lifecycle(self, incident_id: str, lifecycle: str | IncidentLifecycle) -> dict[str, Any] | None:
        lc = IncidentLifecycle(lifecycle).value
        with file_lock(str(self.registry_path)):
            data = self._load_raw()
            rec = data["incidents"].get(incident_id)
            if not rec:
                return None
            rec["lifecycle"] = lc
            rec["last_reviewed_at"] = time.time()
            self._save_raw(data)
            return rec

    def get_incident(self, incident_id: str) -> dict[str, Any] | None:
        return self._load_raw()["incidents"].get(incident_id)

    def get_applicable_incidents(
        self,
        *,
        product: str | None = None,
        version: str | None = None,
        execution_mode: str | None = None,
        include_unverified: bool = False,
    ) -> list[dict[str, Any]]:
        """Return ONLY ACTIVE, applicable incidents (never interrupts with RESOLVED/NOT_APPLICABLE/STALE)."""
        incidents = list(self._load_raw()["incidents"].values())
        out: list[dict[str, Any]] = []
        for rec in incidents:
            if rec.get("lifecycle") != IncidentLifecycle.ACTIVE.value:
                continue
            if not include_unverified and not rec.get("verified_for_advisory"):
                continue
            if product and rec.get("product") not in (product.lower(), "*"):
                continue
            aff_vers = rec.get("affected_versions") or ["*"]
            if version and "*" not in aff_vers and version not in aff_vers:
                continue
            rec_mode = rec.get("execution_mode", "any")
            if execution_mode and rec_mode not in ("any", execution_mode.lower()):
                continue
            out.append(rec)
        return out


# Verified official JSON source allowlist (no invented/unverified documentation APIs)
SOURCE_ALLOWLIST: dict[str, dict[str, Any]] = {
    "gcp_status_incidents": {
        "url": "https://status.cloud.google.com/incidents.json",
        "host": "status.cloud.google.com",
        "product": "gcp",
        "quality": EvidenceQuality.OFFICIAL.value,
        "confidence": 0.95,
    },
    "pypi_google_genai": {
        "url": "https://pypi.org/pypi/google-genai/json",
        "host": "pypi.org",
        "product": "gemini-sdk",
        "quality": EvidenceQuality.OFFICIAL.value,
        "confidence": 0.9,
    },
    "github_advisories": {
        "url": "https://api.github.com/advisories?ecosystem=pip&per_page=5",
        "host": "api.github.com",
        "product": "python-sdk",
        "quality": EvidenceQuality.MAINTAINER_CONFIRMED.value,
        "confidence": 0.85,
    },
}
_ALLOWED_HOSTS = frozenset(spec["host"] for spec in SOURCE_ALLOWLIST.values())


def unresolved_observations(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Walk backwards so a later verified retry resolves only the same operation."""
    resolved = set()
    remaining = []
    for event in reversed(events):
        if not isinstance(event, dict):
            continue
        command = str(event.get("command") or "").strip()
        key = (command, event.get("cwd"), event.get("provider"))
        verified = (event.get("source") == "post_tool_use" or
                    (event.get("source") == "host_transcript" and event.get("trusted_host_verified") is True))
        if command and verified and event.get("outcome") in ("succeeded","recovered") and type(event.get("exit_code")) is int and event["exit_code"] == 0:
            resolved.add(key)
        elif key in resolved and event.get("outcome") in ("failed","denied"):
            continue
        remaining.append(event)
    return remaining[::-1]


def classify_observations_for_env(
    observations: list[dict[str, Any]],
    trusted_evidence: list[dict[str, Any]] | None = None,
    *,
    execution_mode: str = "",
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """Classify recent environmental signals across observations & host transcript without masking code defects."""
    merged = list(observations or []) + list(trusted_evidence or [])
    merged.sort(key=lambda x: (float(x.get("ts") or 0.0), int(x.get("step_index") or 0)))

    findings: list[dict[str, Any]] = []
    for ev in reversed(unresolved_observations(merged)[-20:]):
        if not isinstance(ev, dict):
            continue
        out = str(ev.get("outcome") or "unknown")
        if out == "recovered":
            continue
        cmd = str(ev.get("command") or "")
        output = str(ev.get("output_excerpt") or ev.get("result_summary") or "")
        err = str(ev.get("error") or ev.get("reason") or "")
        exit_code = ev.get("exit_code")
        sig = classify_local_environment_signal(
            command=cmd,
            output=output,
            error=err,
            exit_code=exit_code,
            execution_mode=execution_mode,
            expect_output=bool(ev.get("expect_output")),
        )
        if sig.get("is_environment_issue"):
            findings.append(sig)
        elif out in ("failed", "denied"):
            # Concrete non-env code/test failure exists most recently
            continue

    top_signal = findings[0] if findings else None
    return findings, top_signal


class RedirectPolicyError(ValueError):
    """Privacy-safe error raised when an HTTP redirect violates URL/host/transport policy."""

    def __init__(self, error_code: str):
        super().__init__(error_code)
        self.error_code = error_code


_SENSITIVE_REDIRECT_HEADERS = frozenset({
    "authorization",
    "proxy-authorization",
    "cookie",
    "cookie2",
    "x-api-key",
    "x-auth-token",
    "x-goog-user-project",
})


def _is_ip_literal(host: str) -> bool:
    clean = (host or "").strip().strip("[]")
    if not clean:
        return False
    try:
        ipaddress.ip_address(clean)
        return True
    except ValueError:
        return False


def _validate_external_url(
    url: str,
    *,
    allowed_hosts: frozenset[str] = _ALLOWED_HOSTS,
    allowed_schemes: frozenset[str] = frozenset({"https"}),
    allowed_ports: frozenset[int | None] = frozenset({None, 443}),
    allow_ip_literals: bool = False,
    initial_host: str | None = None,
    allow_cross_host_redirects: bool = False,
) -> tuple[bool, str]:
    """Validate URL scheme, hostname, port, IP-literal ban, and host allowlist."""
    raw = str(url or "")
    if not raw or raw != raw.strip() or any(ord(ch) < 32 or ch.isspace() for ch in raw):
        return False, "redirect_malformed_location"
    try:
        parsed = urllib.parse.urlparse(raw)
        port = parsed.port
    except ValueError:
        return False, "redirect_malformed_location"

    if parsed.username or parsed.password or not parsed.netloc:
        return False, "redirect_malformed_location"

    scheme = (parsed.scheme or "").lower()
    if scheme not in allowed_schemes:
        return False, f"redirect_disallowed_scheme:{scheme or 'none'}"

    host = (parsed.hostname or "").lower()
    if not host:
        return False, "redirect_malformed_location"

    if not allow_ip_literals and _is_ip_literal(host):
        return False, "redirect_disallowed_ip"

    if port not in allowed_ports:
        return False, f"redirect_disallowed_port:{port}"

    allowed_l = {h.lower() for h in allowed_hosts}
    if host not in allowed_l:
        return False, f"disallowed_source_host:{host}"

    if initial_host and not allow_cross_host_redirects and host != initial_host.lower():
        return False, f"redirect_cross_host_denied:{host}"

    return True, ""


class _SafeAllowlistRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Redirect handler enforcing HTTPS-only allowlist validation and hop limits before every hop."""

    def __init__(
        self,
        *,
        initial_host: str,
        allowed_hosts: frozenset[str],
        allowed_schemes: frozenset[str],
        allowed_ports: frozenset[int | None],
        allow_ip_literals: bool,
        allow_cross_host_redirects: bool,
        max_redirects: int = 3,
    ):
        super().__init__()
        self.initial_host = initial_host
        self.allowed_hosts = allowed_hosts
        self.allowed_schemes = allowed_schemes
        self.allowed_ports = allowed_ports
        self.allow_ip_literals = allow_ip_literals
        self.allow_cross_host_redirects = allow_cross_host_redirects
        self.max_redirects = max(0, int(max_redirects))
        self.redirects_followed = 0

    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        self.redirects_followed += 1
        if self.redirects_followed > self.max_redirects:
            raise RedirectPolicyError("redirect_limit_exceeded")

        raw_loc = headers.get("Location") if headers else newurl
        if not isinstance(raw_loc, str) or not raw_loc.strip() or any(ord(c) < 32 for c in raw_loc):
            raise RedirectPolicyError("redirect_malformed_location")

        target_url = urllib.parse.urljoin(req.full_url, raw_loc.strip())
        ok, err_code = _validate_external_url(
            target_url,
            allowed_hosts=self.allowed_hosts,
            allowed_schemes=self.allowed_schemes,
            allowed_ports=self.allowed_ports,
            allow_ip_literals=self.allow_ip_literals,
            initial_host=self.initial_host,
            allow_cross_host_redirects=self.allow_cross_host_redirects,
        )
        if not ok:
            raise RedirectPolicyError(err_code)

        next_req = super().redirect_request(req, fp, code, msg, headers, target_url)
        if next_req is None:
            raise RedirectPolicyError("redirect_rejected")
        # Strip sensitive/auth headers across redirects unconditionally
        for hdr_dict in (next_req.headers, getattr(next_req, "unredirected_hdrs", {})):
            for k in list(hdr_dict.keys()):
                if str(k).lower() in _SENSITIVE_REDIRECT_HEADERS:
                    del hdr_dict[k]
        return next_req


def fetch_url_bounded(
    url: str,
    *,
    timeout_seconds: float = 4.0,
    max_bytes: int = 512 * 1024,
    max_redirects: int = 3,
    allow_cross_host_redirects: bool = False,
    allowed_hosts: frozenset[str] | None = None,
    allowed_schemes: frozenset[str] = frozenset({"https"}),
    allowed_ports: frozenset[int | None] = frozenset({None, 443}),
    allow_ip_literals: bool = False,
    headers: dict[str, str] | None = None,
    ssl_context: ssl.SSLContext | None = None,
    transport_handler: urllib.request.BaseHandler | None = None,
) -> tuple[Any | None, str | None]:
    """Bounded HTTPS JSON fetch enforcing host allowlist, hop-by-hop redirect validation, and byte/time limits."""
    eff_hosts = frozenset(allowed_hosts) if allowed_hosts is not None else _ALLOWED_HOSTS
    ok, err_code = _validate_external_url(
        url,
        allowed_hosts=eff_hosts,
        allowed_schemes=allowed_schemes,
        allowed_ports=allowed_ports,
        allow_ip_literals=allow_ip_literals,
    )
    if not ok:
        return None, err_code

    parsed_init = urllib.parse.urlparse(url)
    init_host = (parsed_init.hostname or "").lower()

    req_headers = {"User-Agent": "agy-toolkit-env-intel/1.0", "Accept": "application/json"}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, headers=req_headers, method="GET")

    redirect_handler = _SafeAllowlistRedirectHandler(
        initial_host=init_host,
        allowed_hosts=eff_hosts,
        allowed_schemes=allowed_schemes,
        allowed_ports=allowed_ports,
        allow_ip_literals=allow_ip_literals,
        allow_cross_host_redirects=allow_cross_host_redirects,
        max_redirects=max_redirects,
    )
    handlers: list[urllib.request.BaseHandler] = [redirect_handler]
    if transport_handler is not None:
        handlers.append(transport_handler)
    elif ssl_context is not None:
        handlers.append(urllib.request.HTTPSHandler(context=ssl_context))
    opener = urllib.request.build_opener(*handlers)

    try:
        with opener.open(req, timeout=max(0.5, float(timeout_seconds))) as resp:
            final_url = resp.geturl() if hasattr(resp, "geturl") else url
            if final_url:
                ok_final, err_final = _validate_external_url(
                    final_url,
                    allowed_hosts=eff_hosts,
                    allowed_schemes=allowed_schemes,
                    allowed_ports=allowed_ports,
                    allow_ip_literals=allow_ip_literals,
                    initial_host=init_host,
                    allow_cross_host_redirects=allow_cross_host_redirects,
                )
                if not ok_final:
                    return None, err_final
            status = getattr(resp, "status", 200)
            if int(status) >= 400:
                return None, f"http_{status}"
            raw = resp.read(max_bytes + 1)
            if len(raw) > max_bytes:
                return None, "response_too_large"
            return json.loads(raw.decode("utf-8", errors="replace")), None
    except RedirectPolicyError as exc:
        return None, exc.error_code
    except urllib.error.HTTPError as exc:
        return None, f"http_{exc.code}"
    except (urllib.error.URLError, TimeoutError, OSError, ValueError, UnicodeDecodeError) as exc:
        return None, f"{type(exc).__name__}"


def _parse_gcp_status_incidents(raw_data: Any, *, max_items: int = 8) -> list[dict[str, Any]]:
    if not isinstance(raw_data, list):
        return []
    out: list[dict[str, Any]] = []
    for item in raw_data[:max_items]:
        if not isinstance(item, dict) or not item.get("id"):
            continue
        inc_id = f"gcp_{str(item['id'])[:40]}"
        is_resolved = bool(item.get("end")) and not bool(item.get("currently_affected_locations"))
        locs = item.get("currently_affected_locations") or []
        region = str(locs[0].get("id") if isinstance(locs[0], dict) else locs[0]) if locs and isinstance(locs, list) else "global"
        desc = str(item.get("external_desc") or item.get("service_name") or "GCP service incident")
        updates = item.get("updates") if isinstance(item.get("updates"), list) else []
        latest_txt = str(updates[-1].get("text") or "")[:180] if updates and isinstance(updates[-1], dict) else ""
        uri = str(item.get("uri") or "")
        src_url = f"https://status.cloud.google.com/{uri.lstrip('/')}" if uri else SOURCE_ALLOWLIST["gcp_status_incidents"]["url"]
        obs_date = str(item.get("modified") or item.get("begin") or "")[:10]
        out.append({
            "incident_id": inc_id,
            "source_url": src_url,
            "product": "gcp",
            "affected_versions": ["*"],
            "execution_mode": "any",
            "region": region,
            "evidence_quality": EvidenceQuality.OFFICIAL.value,
            "lifecycle": IncidentLifecycle.RESOLVED.value if is_resolved else IncidentLifecycle.ACTIVE.value,
            "confidence": 0.95,
            "summary": desc,
            "workaround": latest_txt,
            "observation_date": obs_date,
        })
    return out


def _parse_pypi_google_genai(raw_data: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_data, dict):
        return []
    out: list[dict[str, Any]] = []
    vulns = raw_data.get("vulnerabilities")
    info = raw_data.get("info") if isinstance(raw_data.get("info"), dict) else {}
    latest_ver = str(info.get("version") or "*")
    if isinstance(vulns, list):
        for v in vulns[:5]:
            if not isinstance(v, dict):
                continue
            vid = str(v.get("id") or hashlib.sha256(json.dumps(v, sort_keys=True).encode()).hexdigest()[:12])
            fixed_in = v.get("fixed_in") or []
            out.append({
                "incident_id": f"pypi_genai_{vid[:32]}",
                "source_url": str(v.get("link") or SOURCE_ALLOWLIST["pypi_google_genai"]["url"]),
                "product": "gemini-sdk",
                "affected_versions": ["*"] if not fixed_in else [f"<{fixed_in[0]}"],
                "execution_mode": "any",
                "region": "global",
                "evidence_quality": EvidenceQuality.OFFICIAL.value,
                "lifecycle": IncidentLifecycle.ACTIVE.value if not v.get("withdrawn") else IncidentLifecycle.RESOLVED.value,
                "confidence": 0.9,
                "summary": str(v.get("summary") or v.get("details") or f"google-genai advisory {vid} (latest={latest_ver})"),
                "workaround": f"Upgrade google-genai (fixed_in={','.join(str(x) for x in fixed_in)})" if fixed_in else "",
            })
    return out


def _parse_github_advisories(raw_data: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_data, list):
        return []
    out: list[dict[str, Any]] = []
    for adv in raw_data[:5]:
        if not isinstance(adv, dict) or not adv.get("ghsa_id"):
            continue
        ghsa = str(adv["ghsa_id"])
        withdrawn = bool(adv.get("withdrawn_at"))
        out.append({
            "incident_id": f"ghsa_{ghsa[:24]}",
            "source_url": str(adv.get("html_url") or SOURCE_ALLOWLIST["github_advisories"]["url"]),
            "product": "python-sdk",
            "affected_versions": ["*"],
            "execution_mode": "any",
            "region": "global",
            "evidence_quality": EvidenceQuality.MAINTAINER_CONFIRMED.value,
            "lifecycle": IncidentLifecycle.RESOLVED.value if withdrawn else IncidentLifecycle.ACTIVE.value,
            "confidence": 0.85,
            "summary": str(adv.get("summary") or ghsa),
            "workaround": f"Severity={adv.get('severity', 'unknown')}",
            "observation_date": str(adv.get("published_at") or "")[:10],
        })
    return out


def discover_external_incidents(
    *,
    cli_home: str | None = None,
    trigger_reason: str = "",
    product_hint: str = "gcp",
    cooldown_seconds: float = 900.0,
    timeout_seconds: float = 4.0,
    max_bytes: int = 512 * 1024,
    fetcher: Callable[[str], tuple[Any | None, str | None]] | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Run bounded, rate-limited external incident discovery from verified allowlisted sources."""
    reg = PlatformIncidentRegistry(cli_home=cli_home)
    state_path = reg.base_dir / "fetch_state.json"
    now_ts = time.time()

    with file_lock(str(state_path)):
        state_data: dict[str, Any] = {"last_fetch": {}}
        if state_path.is_file():
            try:
                loaded = json.loads(state_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict) and isinstance(loaded.get("last_fetch"), dict):
                    state_data = loaded
            except Exception:
                state_data = {"last_fetch": {}}

        hint = (product_hint or "").lower().strip()
        if "gemini" in hint or "sdk" in hint or "model" in hint:
            target_sources = ["pypi_google_genai", "gcp_status_incidents"]
        elif "security" in trigger_reason.lower():
            target_sources = ["github_advisories", "pypi_google_genai"]
        else:
            target_sources = ["gcp_status_incidents", "pypi_google_genai"]

        sources_to_fetch: list[str] = []
        for sname in target_sources:
            last_t = float(state_data["last_fetch"].get(sname) or 0.0)
            if force or (now_ts - last_t) >= max(0.0, float(cooldown_seconds)):
                sources_to_fetch.append(sname)

        if not sources_to_fetch:
            return {
                "status": "rate_limited",
                "trigger_reason": trigger_reason,
                "fetched_sources": [],
                "recorded_count": 0,
                "errors": [],
            }

        for sname in sources_to_fetch:
            state_data["last_fetch"][sname] = now_ts
        reg.base_dir.mkdir(parents=True, exist_ok=True)
        atomic_write_text(str(state_path), json.dumps(state_data, indent=2) + "\n")

    fetch_fn = fetcher or (lambda u: fetch_url_bounded(u, timeout_seconds=timeout_seconds, max_bytes=max_bytes))
    recorded: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    fetched_sources: list[str] = []

    for sname in sources_to_fetch:
        spec = SOURCE_ALLOWLIST[sname]
        data, err = fetch_fn(spec["url"])
        if err:
            errors.append({"source": sname, "error": err})
            continue
        fetched_sources.append(sname)
        if sname == "gcp_status_incidents":
            parsed_items = _parse_gcp_status_incidents(data)
        elif sname == "pypi_google_genai":
            parsed_items = _parse_pypi_google_genai(data)
        else:
            parsed_items = _parse_github_advisories(data)

        for item in parsed_items:
            rec = reg.record_incident(**item)
            recorded.append(rec)

    return {
        "status": "ok" if not errors or fetched_sources else "error",
        "trigger_reason": trigger_reason,
        "fetched_sources": fetched_sources,
        "recorded_count": len(recorded),
        "errors": errors,
    }


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Bounded AGY external platform incident discovery.")
    parser.add_argument("--cli-home", default=None)
    parser.add_argument("--reason", default="triggered")
    parser.add_argument("--product", default="gcp")
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args(argv)
    res = discover_external_incidents(
        cli_home=args.cli_home,
        trigger_reason=args.reason,
        product_hint=args.product,
        force=bool(args.force),
    )
    print(json.dumps(res))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
