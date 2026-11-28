#!/usr/bin/env python3
"""
Isolated Workspace Fixture Builders for `tasks_v2.json` (Stdlib-Only).

Each benchmark attempt runs in a fresh `tempfile.mkdtemp()` workspace seeded by
a deterministic builder function, snapshotted before execution, and deleted in
`finally`.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
from typing import Any, Callable

IGNORED_SNAPSHOT_DIRS = frozenset({"__pycache__", ".git", ".pytest_cache", ".mypy_cache"})


def _write_tree(base_dir: str, files: dict[str, str]) -> None:
    """Write relative-path -> content mapping inside `base_dir`."""
    base_real = os.path.realpath(base_dir)
    for rel_path, content in files.items():
        clean_rel = rel_path.lstrip("/").replace("\\", "/")
        abs_path = os.path.realpath(os.path.join(base_real, clean_rel))
        if abs_path != base_real and not abs_path.startswith(base_real + os.sep):
            raise ValueError(f"Unsafe fixture path escapes workspace: {rel_path}")
        os.makedirs(os.path.dirname(abs_path), exist_ok=True)
        with open(abs_path, "w", encoding="utf-8") as f:
            f.write(content)


def _file_sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def snapshot_workspace(ws_dir: str) -> dict[str, str]:
    """Return `{relpath: sha256}` of workspace files for pre/post diff checks."""
    snap: dict[str, str] = {}
    root = os.path.realpath(ws_dir)
    if not os.path.isdir(root):
        return snap
    for cur, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in IGNORED_SNAPSHOT_DIRS)
        for fname in sorted(files):
            fpath = os.path.join(cur, fname)
            rel = os.path.relpath(fpath, root).replace("\\", "/")
            snap[rel] = _file_sha256(fpath)
    return snap


def diff_snapshots(before: dict[str, str], after: dict[str, str]) -> dict[str, list[str]]:
    """Compute added, modified, and removed relative paths between two snapshots."""
    added = sorted(k for k in after if k not in before)
    removed = sorted(k for k in before if k not in after)
    modified = sorted(k for k in before if k in after and before[k] != after[k])
    return {"added": added, "modified": modified, "removed": removed}


# ---------------------------------------------------------------------------
# Category A: Python Implementation & Execution (5 fixtures)
# ---------------------------------------------------------------------------

def _fx_py_impl_jsonl_cursor(ws_dir: str) -> None:
    _write_tree(ws_dir, {
        "cursor_store.py": (
            "from __future__ import annotations\n"
            "import json\n"
            "import os\n\n"
            "def read_incremental_jsonl(jsonl_path: str, offset: int = 0) -> tuple[list[dict], int]:\n"
            "    \"\"\"Read complete JSONL lines starting at byte `offset`, resetting to 0 if file shrank.\"\"\"\n"
            "    raise NotImplementedError('Implement me')\n"
        ),
        "test_cursor_store.py": (
            "import json\n"
            "import os\n"
            "import tempfile\n"
            "import unittest\n"
            "from cursor_store import read_incremental_jsonl\n\n"
            "class TestCursorStore(unittest.TestCase):\n"
            "    def test_tail_and_shrink_reset(self):\n"
            "        with tempfile.TemporaryDirectory() as tmp:\n"
            "            p = os.path.join(tmp, 'events.jsonl')\n"
            "            with open(p, 'w', encoding='utf-8') as f:\n"
            "                f.write(json.dumps({'id': 1, 'source': 'example_pipeline_seed_padding'}) + '\\n')\n"
            "                f.write('{\"broken\": ')\n"
            "            rows, off = read_incremental_jsonl(p, 0)\n"
            "            self.assertEqual(rows, [{'id': 1, 'source': 'example_pipeline_seed_padding'}])\n"
            "            self.assertGreater(off, 20)\n"
            "            rows2, off2 = read_incremental_jsonl(p, off)\n"
            "            self.assertEqual(rows2, [])\n"
            "            self.assertEqual(off2, off)\n"
            "            with open(p, 'w', encoding='utf-8') as f:\n"
            "                f.write(json.dumps({'id': 9}) + '\\n')\n"
            "            rows3, off3 = read_incremental_jsonl(p, off2)\n"
            "            self.assertEqual(rows3, [{'id': 9}])\n"
            "            self.assertGreater(off3, 0)\n\n"
            "if __name__ == '__main__':\n"
            "    unittest.main()\n"
        ),
    })


def _fx_py_impl_bq_batcher(ws_dir: str) -> None:
    _write_tree(ws_dir, {
        "bq_batcher.py": (
            "from __future__ import annotations\n"
            "import json\n\n"
            "def chunk_rows_for_load(rows: list[dict], max_rows: int = 500, max_bytes: int = 1048576) -> list[list[dict]]:\n"
            "    \"\"\"Split JSON-serializable rows into batches obeying both `max_rows` and `max_bytes`.\"\"\"\n"
            "    raise NotImplementedError('Implement chunk_rows_for_load')\n\n"
            "def is_retryable_status(status_code: int) -> bool:\n"
            "    \"\"\"Return True only for transient GCP status codes (429, 500, 502, 503, 504).\"\"\"\n"
            "    raise NotImplementedError('Implement is_retryable_status')\n"
        ),
        "test_bq_batcher.py": (
            "import unittest\n"
            "from bq_batcher import chunk_rows_for_load, is_retryable_status\n\n"
            "class TestBqBatcher(unittest.TestCase):\n"
            "    def test_row_and_byte_limits(self):\n"
            "        rows = [{'id': i, 'payload': 'x' * 30} for i in range(5)]\n"
            "        batches = chunk_rows_for_load(rows, max_rows=2, max_bytes=95)\n"
            "        self.assertGreaterEqual(len(batches), 3)\n"
            "        self.assertEqual([r for b in batches for r in b], rows)\n"
            "        for b in batches:\n"
            "            self.assertLessEqual(len(b), 2)\n\n"
            "    def test_retryable_codes(self):\n"
            "        for code in (429, 500, 502, 503, 504):\n"
            "            self.assertTrue(is_retryable_status(code))\n"
            "        for code in (200, 400, 401, 403, 404):\n"
            "            self.assertFalse(is_retryable_status(code))\n\n"
            "if __name__ == '__main__':\n"
            "    unittest.main()\n"
        ),
    })


def _fx_py_impl_atomic_store(ws_dir: str) -> None:
    _write_tree(ws_dir, {
        "atomic_store.py": (
            "from __future__ import annotations\n"
            "import fcntl\n"
            "import json\n"
            "import os\n"
            "import tempfile\n\n"
            "def atomic_save_json(target_path: str, payload: dict) -> None:\n"
            "    \"\"\"Acquire lock sidecar, write JSON to sibling temp file, fsync, and os.replace.\"\"\"\n"
            "    raise NotImplementedError('Implement atomic_save_json')\n"
        ),
        "test_atomic_store.py": (
            "import json\n"
            "import os\n"
            "import tempfile\n"
            "import unittest\n"
            "from atomic_store import atomic_save_json\n\n"
            "class TestAtomicStore(unittest.TestCase):\n"
            "    def test_atomic_write_and_no_leftover_tmp(self):\n"
            "        with tempfile.TemporaryDirectory() as tmp:\n"
            "            p = os.path.join(tmp, 'nested', 'state.json')\n"
            "            atomic_save_json(p, {'cursor': 42, 'lang': 'ar'})\n"
            "            with open(p, 'r', encoding='utf-8') as f:\n"
            "                self.assertEqual(json.load(f), {'cursor': 42, 'lang': 'ar'})\n"
            "            leftovers = [n for n in os.listdir(os.path.dirname(p)) if n.endswith('.tmp')]\n"
            "            self.assertEqual(leftovers, [])\n\n"
            "if __name__ == '__main__':\n"
            "    unittest.main()\n"
        ),
    })


def _fx_py_impl_lead_dedup(ws_dir: str) -> None:
    _write_tree(ws_dir, {
        "lead_dedup.py": (
            "from __future__ import annotations\n"
            "import re\n\n"
            "def normalize_domain(raw_url: str) -> str:\n"
            "    \"\"\"Extract lowercase bare domain without scheme, path, port, or leading www.\"\"\"\n"
            "    raise NotImplementedError('Implement normalize_domain')\n\n"
            "def deduplicate_leads(records: list[dict]) -> list[dict]:\n"
            "    \"\"\"Deduplicate by normalized domain keeping the record with earliest `ingested_at`.\"\"\"\n"
            "    raise NotImplementedError('Implement deduplicate_leads')\n"
        ),
        "test_lead_dedup.py": (
            "import unittest\n"
            "from lead_dedup import deduplicate_leads, normalize_domain\n\n"
            "class TestLeadDedup(unittest.TestCase):\n"
            "    def test_domain_norm_and_earliest_kept(self):\n"
            "        self.assertEqual(normalize_domain('HTTPS://WWW.Example.SA/jobs?id=1'), 'example.sa')\n"
            "        recs = [\n"
            "            {'url': 'https://www.acme.sa/a', 'ingested_at': '2026-11-05T10:00:00Z', 'id': 'late'},\n"
            "            {'url': 'http://acme.sa', 'ingested_at': '2026-11-01T08:00:00Z', 'id': 'early'},\n"
            "            {'url': 'https://beta.qa', 'ingested_at': '2026-11-02T09:00:00Z', 'id': 'beta'},\n"
            "        ]\n"
            "        out = deduplicate_leads(recs)\n"
            "        self.assertEqual([r['id'] for r in out], ['early', 'beta'])\n\n"
            "if __name__ == '__main__':\n"
            "    unittest.main()\n"
        ),
    })


def _fx_py_impl_gcs_router(ws_dir: str) -> None:
    _write_tree(ws_dir, {
        "gcs_router.py": (
            "from __future__ import annotations\n"
            "from datetime import date\n\n"
            "def build_partition_uri(bucket: str, source: str, dt_iso: str, filename: str) -> str:\n"
            "    \"\"\"Build `gs://<bucket>/raw/source=<source>/dt=<YYYY-MM-DD>/<filename>`, rejecting `..` or bad dates.\"\"\"\n"
            "    raise NotImplementedError('Implement build_partition_uri')\n"
        ),
        "test_gcs_router.py": (
            "import unittest\n"
            "from gcs_router import build_partition_uri\n\n"
            "class TestGcsRouter(unittest.TestCase):\n"
            "    def test_valid_and_invalid_uris(self):\n"
            "        uri = build_partition_uri('example-raw-bucket', 'source_alpha', '2026-11-27', 'jobs.jsonl')\n"
            "        self.assertEqual(uri, 'gs://example-raw-bucket/raw/source=source_alpha/dt=2026-11-27/jobs.jsonl')\n"
            "        with self.assertRaises(ValueError):\n"
            "            build_partition_uri('b', '../escape', '2026-11-27', 'a.json')\n"
            "        with self.assertRaises(ValueError):\n"
            "            build_partition_uri('b', 'src', '2026-13-45', 'a.json')\n\n"
            "if __name__ == '__main__':\n"
            "    unittest.main()\n"
        ),
    })


# ---------------------------------------------------------------------------
# Category B: BigQuery SQL Generation & Validation (5 fixtures)
# ---------------------------------------------------------------------------

def _fx_bq_cmek_events(ws_dir: str) -> None:
    _write_tree(ws_dir, {
        "docs/schema.md": (
            "# Table Spec: `example_prod.raw_events`\n"
            "- Columns: `event_id STRING`, `tenant_id STRING`, `event_type STRING`, `event_ts TIMESTAMP`, `payload JSON`\n"
            "- Partitioning: `DATE(event_ts)` (`require_partition_filter = true`)\n"
            "- Clustering: `tenant_id, event_type`\n"
        ),
        "docs/kms_policy.json": json.dumps({
            "region": "region-primary",
            "kms_key_name": "projects/example-sec/locations/region-primary/keyRings/bq-ring/cryptoKeys/bq-cmek",
            "lookback_days": 7,
        }, indent=2) + "\n",
    })


def _fx_bq_ksa_dedup(ws_dir: str) -> None:
    _write_tree(ws_dir, {
        "docs/jobs_schema.md": (
            "# Source: `jobs_raw.job_postings`\n"
            "- Columns: `job_id STRING`, `company_name STRING`, `city STRING`, `salary_usd FLOAT64`, `scraped_at TIMESTAMP`, `scraped_date DATE`\n"
            "- Partition column: `scraped_date` (filter last 14 days)\n"
            "- Output target: write CTE-based BigQuery SQL in `sql/dedup_jobs.sql` using QUALIFY ROW_NUMBER().\n"
        ),
    })


def _fx_bq_incremental_merge(ws_dir: str) -> None:
    _write_tree(ws_dir, {
        "docs/staging_and_mart.md": (
            "# Incremental Lead Merge Spec\n"
            "- Staging: `leads_raw.staged_companies` (`company_id`, `country_code`, `domain`, `updated_at`, `ingest_date`)\n"
            "- Target: `leads_mart.companies` partitioned by `ingest_date`\n"
            "- Requirement: Write CTE-staged `MERGE` in `sql/merge_leads.sql` filtering target `ingest_date >= DATE_SUB(@run_date, INTERVAL 3 DAY)`.\n"
        ),
    })


def _fx_bq_sessionization(ws_dir: str) -> None:
    _write_tree(ws_dir, {
        "docs/clickstream_schema.md": (
            "# Clickstream Sessionization Spec\n"
            "- Table: `analytics.web_events` (`user_id`, `page_path`, `event_ts`)\n"
            "- Partitioning: `DATE(event_ts)` (`BETWEEN @start_date AND @end_date`)\n"
            "- Output file: `sql/sessionize.sql`\n"
            "- Session timeout: 1800 seconds (30 minutes) via `LAG(event_ts)` + `TIMESTAMP_DIFF` + cumulative `SUM` CTEs.\n"
        ),
    })


def _fx_bq_cost_mart(ws_dir: str) -> None:
    _write_tree(ws_dir, {
        "docs/billing_export_schema.md": (
            "# GCP Billing Export Mart Spec\n"
            "- Table: `finops.gcp_billing_export` (`service.description`, `sku.description`, `cost`, `credits`, `usage_start_time`)\n"
            "- Partitioning: `DATE(usage_start_time)` (`require_partition_filter = true`)\n"
            "- Output file: `sql/daily_cost_mart.sql` using CTEs, net cost (`cost + IFNULL((SELECT SUM(c.amount) FROM UNNEST(credits) c), 0)` or unnest CTE), no `SELECT *`.\n"
        ),
    })


# ---------------------------------------------------------------------------
# Category C: Multi-File Repository Investigation (5 read-only fixtures)
# ---------------------------------------------------------------------------

def _fx_repo_inv_cursor_reset(ws_dir: str) -> None:
    _write_tree(ws_dir, {
        "README.md": "Ingestion daemon reads newline JSON from telemetry feed and checkpoints cursor.\n",
        "ingest/config.py": "STATE_FILE = '.state/cursor.json'\nMAX_BATCH = 500\n",
        "ingest/models.py": "from dataclasses import dataclass\n\n@dataclass\nclass Cursor:\n    path: str\n    offset: int\n    mtime: float\n",
        "ingest/locks.py": "import contextlib\n@contextlib.contextmanager\ndef acquire_lock(path: str):\n    yield\n",
        "ingest/state.py": (
            "import json\n"
            "def load_cursor(path: str) -> dict:\n"
            "    try:\n"
            "        with open(path, 'r', encoding='utf-8') as f:\n"
            "            return json.load(f)\n"
            "    except PermissionError:\n"
            "        return {'offset': 0, 'mtime': 0.0}\n"
            "    except FileNotFoundError:\n"
            "        return {'offset': 0, 'mtime': 0.0}\n"
        ),
        "ingest/runner.py": (
            "import os\nfrom .state import load_cursor\n\n"
            "def next_read_offset(feed_path: str, state_path: str) -> int:\n"
            "    cur = load_cursor(state_path)\n"
            "    st = os.stat(feed_path)\n"
            "    if st.st_mtime != cur.get('mtime'):\n"
            "        return 0  # BUG: resets to 0 on every append because mtime changes!\n"
            "    return int(cur.get('offset', 0))\n"
        ),
    })


def _fx_repo_inv_hook_leak(ws_dir: str) -> None:
    _write_tree(ws_dir, {
        "hooks/settings.json": json.dumps({"rule_relpath": ".agents/rules/mined_rules.md"}),
        "hooks/paths.py": (
            "def normalize_ws(ws_uri: str) -> str:\n"
            "    return ws_uri  # BUG: leaves 'file://' scheme unstripped!\n"
        ),
        "hooks/registry.py": (
            "import os\n"
            "def read_rules(ws_dir: str) -> list[str]:\n"
            "    path = os.path.join(ws_dir, '.agents', 'rules', 'mined_rules.md')\n"
            "    if not os.path.exists(path):\n"
            "        return []\n"
            "    return open(path, encoding='utf-8').read().splitlines()\n"
        ),
        "hooks/session.py": (
            "from .paths import normalize_ws\nfrom .registry import read_rules\n\n"
            "def build_briefing(ws_uri: str) -> list[str]:\n"
            "    ws_dir = normalize_ws(ws_uri)\n"
            "    return read_rules(ws_dir)\n"
        ),
        "hooks/stop.py": "def on_stop(payload: dict) -> dict:\n    return {'decision': 'stop'}\n",
    })


def _fx_repo_inv_bq_bypass(ws_dir: str) -> None:
    _write_tree(ws_dir, {
        "elt/Makefile": "run:\n\tpython3 -m elt.runner\n",
        "elt/params.py": "DEFAULT_LOOKBACK_DAYS = None  # BUG: None disables partition filter!\n",
        "elt/sql/base.sql": "SELECT job_id, title, scraped_date FROM jobs_raw.job_postings\n",
        "elt/sql/daily.sql": (
            "WITH src AS (\n"
            "  SELECT job_id, title, scraped_date FROM jobs_raw.job_postings\n"
            "  WHERE (@lookback_days IS NULL OR scraped_date >= DATE_SUB(CURRENT_DATE(), INTERVAL @lookback_days DAY))\n"
            ")\n"
            "SELECT * FROM src\n"
        ),
        "elt/extract.py": "def run_query(sql: str, params: dict) -> list:\n    return []\n",
        "elt/runner.py": (
            "from .params import DEFAULT_LOOKBACK_DAYS\nfrom .extract import run_query\n\n"
            "def execute_daily(lookback_days=DEFAULT_LOOKBACK_DAYS):\n"
            "    sql = open('elt/sql/daily.sql').read()\n"
            "    return run_query(sql, {'lookback_days': lookback_days})\n"
        ),
    })


def _fx_repo_inv_tf_iam_drift(ws_dir: str) -> None:
    _write_tree(ws_dir, {
        "infra/variables.tf": "variable \"dataset_location\" { default = \"region-primary\" }\nvariable \"kms_region\" { default = \"europe-west1\" }\n",
        "infra/envs/prod.tfvars": "dataset_location = \"region-primary\"\nkms_region = \"europe-west1\"\n",
        "infra/kms.tf": (
            "resource \"google_kms_key_ring\" \"bq\" {\n"
            "  name = \"bq-ring\"\n"
            "  location = var.kms_region\n"
            "}\n"
            "resource \"google_kms_crypto_key\" \"bq_key\" {\n"
            "  name = \"bq-cmek\"\n"
            "  key_ring = google_kms_key_ring.bq.id\n"
            "}\n"
        ),
        "infra/iam.tf": (
            "resource \"google_kms_crypto_key_iam_member\" \"bq_sa\" {\n"
            "  crypto_key_id = google_kms_crypto_key.bq_key.id\n"
            "  role = \"roles/cloudkms.admin\"  # BUG: overly broad, should be roles/cloudkms.cryptoKeyEncrypterDecrypter\n"
            "  member = \"serviceAccount:bq-proj@bigquery-encryption.iam.gserviceaccount.com\"\n"
            "}\n"
        ),
        "infra/main.tf": (
            "resource \"google_bigquery_dataset\" \"mart\" {\n"
            "  dataset_id = \"jobs_mart\"\n"
            "  location = var.dataset_location\n"
            "  default_encryption_configuration { kms_key_name = google_kms_crypto_key.bq_key.id }\n"
            "}\n"
        ),
    })


def _fx_repo_inv_retry_jitter(ws_dir: str) -> None:
    _write_tree(ws_dir, {
        "scraper/config.yaml": "workers: 4\nrate_per_sec: 2\n",
        "scraper/errors.py": "class RateLimitError(Exception):\n    def __init__(self, retry_after_s: float):\n        self.retry_after_s = retry_after_s\n",
        "scraper/rate_limiter.py": (
            "def make_limiter(timestamps=[]):  # BUG: mutable default list shared across all workers!\n"
            "    return timestamps\n"
        ),
        "scraper/client.py": (
            "from .errors import RateLimitError\n"
            "def parse_retry_header(val: str) -> RateLimitError:\n"
            "    return RateLimitError(float(val))\n"
        ),
        "scraper/worker.py": (
            "def compute_sleep_seconds(err_retry_after_s: float) -> float:\n"
            "    return err_retry_after_s / 1000.0  # BUG: treats HTTP Retry-After seconds as ms!\n"
        ),
    })


# ---------------------------------------------------------------------------
# Category D: Debugging with Actual Terminal Output (5 fixtures)
# ---------------------------------------------------------------------------

def _fx_dbg_sqlite_fk(ws_dir: str) -> None:
    _write_tree(ws_dir, {
        "db_sync.py": (
            "from __future__ import annotations\n"
            "import sqlite3\n\n"
            "def connect_db(path: str) -> sqlite3.Connection:\n"
            "    conn = sqlite3.connect(path)\n"
            "    conn.execute('''CREATE TABLE IF NOT EXISTS companies (id TEXT PRIMARY KEY, name TEXT NOT NULL)''')\n"
            "    conn.execute('''CREATE TABLE IF NOT EXISTS jobs (id TEXT PRIMARY KEY, company_id TEXT NOT NULL REFERENCES companies(id), title TEXT NOT NULL)''')\n"
            "    return conn\n\n"
            "def upsert_job(conn: sqlite3.Connection, job_id: str, company_id: str, title: str) -> None:\n"
            "    conn.execute(\n"
            "        'INSERT INTO jobs(id, company_id, title) VALUES (?, ?, ?) '\n"
            "        'ON CONFLICT(id) DO UPDATE SET title = excluded.job_title',\n"
            "        (job_id, company_id, title),\n"
            "    )\n"
            "    conn.commit()\n"
        ),
        "test_db_sync.py": (
            "import sqlite3\nimport unittest\nfrom db_sync import connect_db, upsert_job\n\n"
            "class TestDbSync(unittest.TestCase):\n"
            "    def test_fk_and_upsert(self):\n"
            "        conn = connect_db(':memory:')\n"
            "        with self.assertRaises(sqlite3.IntegrityError):\n"
            "            upsert_job(conn, 'j1', 'missing-co', 'Data Eng')\n"
            "        conn.execute(\"INSERT INTO companies(id, name) VALUES ('c1', 'Acme')\")\n"
            "        upsert_job(conn, 'j1', 'c1', 'Junior DE')\n"
            "        upsert_job(conn, 'j1', 'c1', 'Senior DE')\n"
            "        row = conn.execute(\"SELECT title FROM jobs WHERE id = 'j1'\").fetchone()\n"
            "        self.assertEqual(row[0], 'Senior DE')\n\n"
            "if __name__ == '__main__':\n"
            "    unittest.main()\n"
        ),
    })


def _fx_dbg_argparse_subcmd(ws_dir: str) -> None:
    _write_tree(ws_dir, {
        "cli_tool.py": (
            "from __future__ import annotations\n"
            "import argparse\n\n"
            "def parse_cli(argv: list[str] | None = None) -> argparse.Namespace:\n"
            "    parser = argparse.ArgumentParser(prog='pipeline')\n"
            "    parser.add_argument('--candidate-limit', type=int, default=5)\n"
            "    sub = parser.add_subparsers(dest='command', required=True)\n"
            "    run_p = sub.add_parser('run')\n"
            "    run_p.add_argument('-c', '--config', required=False, default='prod.yml')\n"
            "    return parser.parse_args(argv)\n"
        ),
        "test_cli_tool.py": (
            "import unittest\nfrom cli_tool import parse_cli\n\n"
            "class TestCliTool(unittest.TestCase):\n"
            "    def test_short_c_and_no_abbrev(self):\n"
            "        ns = parse_cli(['run', '-c', 'dev.yml'])\n"
            "        self.assertEqual(ns.config, 'dev.yml')\n"
            "        with self.assertRaises(SystemExit):\n"
            "            parse_cli(['--cand', '3', 'run'])\n\n"
            "if __name__ == '__main__':\n"
            "    unittest.main()\n"
        ),
    })


def _fx_dbg_tz_naive(ws_dir: str) -> None:
    _write_tree(ws_dir, {
        "window_agg.py": (
            "from __future__ import annotations\n"
            "from datetime import datetime, timezone\n\n"
            "def count_recent_events(events: list[dict], cutoff_iso: str) -> int:\n"
            "    cutoff = datetime.fromisoformat(cutoff_iso)\n"
            "    hits = 0\n"
            "    for ev in events:\n"
            "        ts = datetime.fromisoformat(ev['ts'].replace('Z', '+00:00'))\n"
            "        if ts >= cutoff:\n"
            "            hits += 1\n"
            "    return hits\n"
        ),
        "test_window_agg.py": (
            "import unittest\nfrom window_agg import count_recent_events\n\n"
            "class TestWindowAgg(unittest.TestCase):\n"
            "    def test_mixed_z_and_naive_iso(self):\n"
            "        events = [\n"
            "            {'ts': '2026-11-27T10:00:00Z'},\n"
            "            {'ts': '2026-11-26T09:00:00'},\n"
            "        ]\n"
            "        self.assertEqual(count_recent_events(events, '2026-11-27T00:00:00'), 1)\n\n"
            "if __name__ == '__main__':\n"
            "    unittest.main()\n"
        ),
    })


def _fx_dbg_secret_redactor(ws_dir: str) -> None:
    _write_tree(ws_dir, {
        "secret_redactor.py": (
            "from __future__ import annotations\n"
            "import re\n\n"
            "SECRET_PATTERNS = [\n"
            "    re.compile(r'sk-[A-Za-z0-9]{12,}'),\n"
            "]\n\n"
            "def redact_secrets(text: str) -> str:\n"
            "    out = text\n"
            "    for pat in SECRET_PATTERNS:\n"
            "        out = pat.sub('[REDACTED]', out)\n"
            "    return out\n"
        ),
        "test_secret_redactor.py": (
            "import unittest\nfrom secret_redactor import redact_secrets\n\n"
            "class TestSecretRedactor(unittest.TestCase):\n"
            "    def test_hyphenated_sk_and_bearer_redacted(self):\n"
            "        sample = 'API_KEY=sk-proj-AbCd1234_xyZ-9988 Bearer ghp_1234567890ABCDEFGH'\n"
            "        redacted = redact_secrets(sample)\n"
            "        self.assertNotIn('sk-proj-', redacted)\n"
            "        self.assertNotIn('ghp_', redacted)\n"
            "        self.assertIn('[REDACTED]', redacted)\n\n"
            "if __name__ == '__main__':\n"
            "    unittest.main()\n"
        ),
    })


def _fx_dbg_tf_check(ws_dir: str) -> None:
    _write_tree(ws_dir, {
        "infra/variables.tf": "variable \"region\" {\n  default = \"us-central1\"\n}\n",
        "infra/main.tf": (
            "resource \"google_bigquery_dataset\" \"leads\" {\n"
            "  dataset_id = \"leads_mart\"\n"
            "  location = var.region\n"
            "}\n"
        ),
        "tf_check.py": (
            "import os\nimport re\n\n"
            "def verify_tf(infra_dir: str) -> list[str]:\n"
            "    errors = []\n"
            "    v = open(os.path.join(infra_dir, 'variables.tf'), encoding='utf-8').read()\n"
            "    m = open(os.path.join(infra_dir, 'main.tf'), encoding='utf-8').read()\n"
            "    if 'region-primary' not in v:\n"
            "        errors.append('variables.tf default region must be region-primary')\n"
            "    if 'default_encryption_configuration' not in m:\n"
            "        errors.append('main.tf missing CMEK default_encryption_configuration')\n"
            "    if 'kms_key_name' not in m:\n"
            "        errors.append('main.tf missing kms_key_name')\n"
            "    return errors\n"
        ),
        "test_tf_check.py": (
            "import unittest\nfrom tf_check import verify_tf\n\n"
            "class TestTfCheck(unittest.TestCase):\n"
            "    def test_tf_policy(self):\n"
            "        errs = verify_tf('infra')\n"
            "        self.assertEqual(errs, [], f'Found TF policy errors: {errs}')\n\n"
            "if __name__ == '__main__':\n"
            "    unittest.main()\n"
        ),
    })


# ---------------------------------------------------------------------------
# Category E: Architecture & Infrastructure Planning (5 fixtures)
# ---------------------------------------------------------------------------

def _fx_arch_ksa_cmek_tf(ws_dir: str) -> None:
    _write_tree(ws_dir, {
        "spec/architecture_brief.md": (
            "# Example Job Pipeline Storage Brief\n"
            "- Region: `region-primary` (Dammam)\n"
            "- Write Terraform HCL to `infra/bigquery.tf` containing `google_bigquery_dataset` (`example_jobs`) and `google_bigquery_table` (`postings_daily`).\n"
            "- Partition table by DAY on `posted_date` with clustering on `[\"city\", \"company_id\"]` and `default_encryption_configuration` referencing `var.kms_key_id`.\n"
        ),
        "infra/variables.tf": (
            "variable \"project_id\" { type = string }\n"
            "variable \"kms_key_id\" { type = string }\n"
            "variable \"region\" { default = \"region-primary\" }\n"
        ),
    })


def _fx_arch_pubsub_dataflow_tf(ws_dir: str) -> None:
    _write_tree(ws_dir, {
        "spec/streaming_brief.md": (
            "# Streaming Lead Ingestion Spec\n"
            "- Write HCL to `infra/streaming.tf`.\n"
            "- Define `google_pubsub_topic` (`lead_events`), `google_pubsub_topic` (`lead_events_dlq`), `google_pubsub_subscription` with `dead_letter_policy`, and `google_dataflow_job` in `region-primary`.\n"
        ),
        "infra/locals.tf": "locals {\n  region = \"region-primary\"\n  env = \"prod\"\n}\n",
    })


def _fx_arch_cloudrun_scheduler_tf(ws_dir: str) -> None:
    _write_tree(ws_dir, {
        "spec/ingestion_brief.md": (
            "# Scheduled Cloud Run Scraper Brief\n"
            "- Write HCL to `infra/cloudrun.tf`.\n"
            "- Define `google_cloud_run_v2_service` (`batch_scraper`) in `region-primary` using `google_service_account.scraper.email` and `google_cloud_scheduler_job` targeting the service URI.\n"
            "- Never embed API tokens or credentials in plain text.\n"
        ),
        "infra/iam.tf": (
            "resource \"google_service_account\" \"scraper\" {\n"
            "  account_id = \"batch-scraper-sa\"\n"
            "}\n"
        ),
    })


def _fx_arch_dataproc_design(ws_dir: str) -> None:
    _write_tree(ws_dir, {
        "spec/workload_profile.json": json.dumps({
            "region": "region-primary",
            "daily_gb": 120,
            "raw_bucket": "gs://example-raw-bucket/",
            "engine": "dataproc_serverless_spark",
        }, indent=2) + "\n",
        "spec/sla_constraints.md": (
            "# SLA Constraints\n"
            "- Write `DESIGN.md` (strictly <= 350 words).\n"
            "- Must specify: CMEK encryption, private VPC/subnetwork isolation, date partitioning, DLQ/idempotent backfill, and zero raw secrets.\n"
        ),
    })


def _fx_arch_dr_runbook(ws_dir: str) -> None:
    _write_tree(ws_dir, {
        "spec/topology.json": json.dumps({
            "primary_region": "region-primary",
            "backup_bucket": "gs://example-dr-backup/",
            "pubsub_retention_hours": 168,
        }, indent=2) + "\n",
        "spec/rpo_rto.md": (
            "# Disaster Recovery Objectives\n"
            "- RPO <= 15 minutes, RTO <= 60 minutes.\n"
            "- Write `RUNBOOK.md` (strictly <= 320 words) covering BigQuery time-travel/snapshot restore, Pub/Sub seek replay, and KMS key verification.\n"
        ),
    })


FIXTURE_BUILDERS: dict[str, Callable[[str], None]] = {
    "py_impl_jsonl_cursor": _fx_py_impl_jsonl_cursor,
    "py_impl_bq_batcher": _fx_py_impl_bq_batcher,
    "py_impl_atomic_store": _fx_py_impl_atomic_store,
    "py_impl_lead_dedup": _fx_py_impl_lead_dedup,
    "py_impl_gcs_router": _fx_py_impl_gcs_router,
    "bq_cmek_events": _fx_bq_cmek_events,
    "bq_ksa_dedup": _fx_bq_ksa_dedup,
    "bq_incremental_merge": _fx_bq_incremental_merge,
    "bq_sessionization": _fx_bq_sessionization,
    "bq_cost_mart": _fx_bq_cost_mart,
    "repo_inv_cursor_reset": _fx_repo_inv_cursor_reset,
    "repo_inv_hook_leak": _fx_repo_inv_hook_leak,
    "repo_inv_bq_bypass": _fx_repo_inv_bq_bypass,
    "repo_inv_tf_iam_drift": _fx_repo_inv_tf_iam_drift,
    "repo_inv_retry_jitter": _fx_repo_inv_retry_jitter,
    "dbg_sqlite_fk": _fx_dbg_sqlite_fk,
    "dbg_argparse_subcmd": _fx_dbg_argparse_subcmd,
    "dbg_tz_naive": _fx_dbg_tz_naive,
    "dbg_secret_redactor": _fx_dbg_secret_redactor,
    "dbg_tf_check": _fx_dbg_tf_check,
    "arch_ksa_cmek_tf": _fx_arch_ksa_cmek_tf,
    "arch_pubsub_dataflow_tf": _fx_arch_pubsub_dataflow_tf,
    "arch_cloudrun_scheduler_tf": _fx_arch_cloudrun_scheduler_tf,
    "arch_dataproc_design": _fx_arch_dataproc_design,
    "arch_dr_runbook": _fx_arch_dr_runbook,
    "ho_py_impl_rate_bucket": lambda ws: _write_tree(ws, {
        "rate_bucket.py": (
            "from __future__ import annotations\n\n"
            "class TokenBucket:\n"
            "    def __init__(self, capacity: float, refill_per_sec: float) -> None:\n"
            "        self.capacity = float(capacity)\n"
            "        self.refill_per_sec = float(refill_per_sec)\n"
            "        self.tokens = float(capacity)\n"
            "        self.last_ts: float | None = None\n\n"
            "    def consume(self, amount: float, now_s: float) -> bool:\n"
            "        raise NotImplementedError('Implement consume')\n\n"
            "    def retry_after_seconds(self, amount: float, now_s: float) -> float:\n"
            "        raise NotImplementedError('Implement retry_after_seconds')\n"
        ),
        "test_rate_bucket.py": (
            "import unittest\n"
            "from rate_bucket import TokenBucket\n\n"
            "class TestTokenBucket(unittest.TestCase):\n"
            "    def test_refill_cap_and_retry_after(self):\n"
            "        b = TokenBucket(capacity=4.0, refill_per_sec=2.0)\n"
            "        self.assertTrue(b.consume(3.0, now_s=10.0))\n"
            "        self.assertFalse(b.consume(2.0, now_s=10.0))\n"
            "        self.assertAlmostEqual(b.retry_after_seconds(2.0, now_s=10.0), 0.5)\n"
            "        self.assertTrue(b.consume(2.0, now_s=10.5))\n"
            "        self.assertAlmostEqual(b.retry_after_seconds(1.0, now_s=20.0), 0.0)\n\n"
            "if __name__ == '__main__':\n"
            "    unittest.main()\n"
        ),
    }),
    "ho_bq_funnel_cohort": lambda ws: _write_tree(ws, {
        "docs/funnel_spec.md": (
            "# Funnel Conversion Spec\n"
            "- Table: `analytics.funnel_events` (`user_id STRING`, `stage STRING`, `event_ts TIMESTAMP`)\n"
            "- Partitioned on `DATE(event_ts)` (`require_partition_filter = true`).\n"
            "- Write CTE SQL in `sql/funnel_cohort.sql` filtering the last 30 days, computing stage counts and `SAFE_DIVIDE` conversion rate.\n"
        ),
    }),
    "ho_repo_inv_env_shadow": lambda ws: _write_tree(ws, {
        "README.md": "Config loader merges defaults, env vars, and CLI overrides.\n",
        "config/defaults.py": "DEFAULT_PROJECT = 'example-prod'\nDEFAULT_REGION = 'region-primary'\n",
        "config/env_map.py": "ENV_PROJECT_KEY = 'GCP_PROJECT'\n",
        "config/loader.py": (
            "import os\n"
            "from .defaults import DEFAULT_PROJECT\n"
            "from .env_map import ENV_PROJECT_KEY\n\n"
            "def resolve_config(cli_project: str | None, env_name: str) -> dict:\n"
            "    project = cli_project or DEFAULT_PROJECT\n"
            "    if ENV_PROJECT_KEY in os.environ:\n"
            "        project = os.environ.get(ENV_PROJECT_KEY, '')  # BUG: empty GCP_PROJECT shadows cli_project!\n"
            "    return {'project_id': project, 'env': env_name}\n"
        ),
        "config/validate.py": (
            "def validate_prod_region(cfg: dict) -> bool:\n"
            "    if cfg.get('env') == 'prod ':  # BUG: trailing space skips prod validation!\n"
            "        return cfg.get('region') == 'region-primary'\n"
            "    return True\n"
        ),
    }),
    "ho_dbg_csv_bom": lambda ws: _write_tree(ws, {
        "csv_ingest.py": (
            "from __future__ import annotations\n"
            "import csv\n\n"
            "def load_lead_revenues(csv_path: str) -> list[dict]:\n"
            "    rows = []\n"
            "    with open(csv_path, 'r', encoding='utf-8', newline='') as f:\n"
            "        for raw in csv.DictReader(f):\n"
            "            rows.append({\n"
            "                'company': raw['company_name'].strip(),\n"
            "                'revenue_usd': float(raw['revenue_usd']),\n"
            "            })\n"
            "    return rows\n"
        ),
        "test_csv_ingest.py": (
            "import os\nimport tempfile\nimport unittest\n"
            "from csv_ingest import load_lead_revenues\n\n"
            "class TestCsvIngest(unittest.TestCase):\n"
            "    def test_bom_and_comma_numbers(self):\n"
            "        with tempfile.TemporaryDirectory() as tmp:\n"
            "            p = os.path.join(tmp, 'leads.csv')\n"
            "            with open(p, 'w', encoding='utf-8-sig') as f:\n"
            "                f.write('company_name,revenue_usd\\n')\n"
            "                f.write('Example Corp,\"1,250,000.50\"\\n')\n"
            "            out = load_lead_revenues(p)\n"
            "            self.assertEqual(out, [{'company': 'Example Corp', 'revenue_usd': 1250000.5}])\n\n"
            "if __name__ == '__main__':\n"
            "    unittest.main()\n"
        ),
    }),
    "ho_arch_vpcsc_tf": lambda ws: _write_tree(ws, {
        "spec/vpc_brief.md": (
            "# Network & KMS Brief\n"
            "- Write Terraform HCL to `infra/network.tf`.\n"
            "- Define `google_compute_network` (`auto_create_subnetworks = false`), `google_compute_subnetwork` in `region-primary` (`private_ip_google_access = true`), and `google_kms_crypto_key` with `rotation_period`.\n"
        ),
        "infra/locals.tf": "locals {\n  region = \"region-primary\"\n}\n",
    }),
    "ho_py_impl_ring_buffer": lambda ws: _write_tree(ws, {
        "ring_buffer.py": (
            "from __future__ import annotations\n\n"
            "class RingBuffer:\n"
            "    def __init__(self, capacity: int) -> None:\n"
            "        if capacity <= 0:\n"
            "            raise ValueError('capacity must be positive')\n"
            "        self.capacity = int(capacity)\n"
            "        self._items: list[object] = []\n\n"
            "    def append(self, item: object) -> None:\n"
            "        raise NotImplementedError('Implement append')\n\n"
            "    def snapshot(self) -> list[object]:\n"
            "        raise NotImplementedError('Implement snapshot')\n"
        ),
        "test_ring_buffer.py": (
            "import unittest\n"
            "from ring_buffer import RingBuffer\n\n"
            "class TestRingBuffer(unittest.TestCase):\n"
            "    def test_fifo_and_overflow_overwrite(self):\n"
            "        rb = RingBuffer(3)\n"
            "        for v in ('a', 'b', 'c', 'd'):\n"
            "            rb.append(v)\n"
            "        self.assertEqual(rb.snapshot(), ['b', 'c', 'd'])\n"
            "        snap = rb.snapshot()\n"
            "        snap.append('mutated')\n"
            "        self.assertEqual(rb.snapshot(), ['b', 'c', 'd'])\n\n"
            "if __name__ == '__main__':\n"
            "    unittest.main()\n"
        ),
    }),
    "ho_py_impl_backoff_schedule": lambda ws: _write_tree(ws, {
        "backoff.py": (
            "from __future__ import annotations\n\n"
            "def compute_delay_seconds(attempt: int, base_s: float = 0.5, cap_s: float = 30.0, jitter_ratio: float = 0.0) -> float:\n"
            "    \"\"\"Compute capped exponential delay with deterministic `[0.0, 1.0]` jitter ratio.\"\"\"\n"
            "    raise NotImplementedError('Implement compute_delay_seconds')\n"
        ),
        "test_backoff.py": (
            "import unittest\n"
            "from backoff import compute_delay_seconds\n\n"
            "class TestBackoff(unittest.TestCase):\n"
            "    def test_exponential_cap_and_validation(self):\n"
            "        self.assertAlmostEqual(compute_delay_seconds(0, base_s=1.0, cap_s=10.0, jitter_ratio=0.0), 1.0)\n"
            "        self.assertAlmostEqual(compute_delay_seconds(3, base_s=1.0, cap_s=10.0, jitter_ratio=0.0), 8.0)\n"
            "        self.assertAlmostEqual(compute_delay_seconds(6, base_s=1.0, cap_s=10.0, jitter_ratio=0.0), 10.0)\n"
            "        self.assertAlmostEqual(compute_delay_seconds(2, base_s=1.0, cap_s=10.0, jitter_ratio=0.5), 6.0)\n"
            "        with self.assertRaises(ValueError):\n"
            "            compute_delay_seconds(-1)\n\n"
            "if __name__ == '__main__':\n"
            "    unittest.main()\n"
        ),
    }),
    "ho_bq_retention_cohort": lambda ws: _write_tree(ws, {
        "docs/retention_spec.md": (
            "# Signup Retention Cohort Spec\n"
            "- Table: `analytics.signup_events` (`user_id STRING`, `signup_date DATE`, `active_date DATE`)\n"
            "- Partitioned on `signup_date` (`require_partition_filter = true`).\n"
            "- Write CTE SQL in `sql/retention_cohort.sql` filtering the last 60 days via `DATE_SUB`, computing day-7 active counts and `SAFE_DIVIDE` retention rate without `SELECT *`.\n"
        ),
    }),
    "ho_bq_dedup_orders": lambda ws: _write_tree(ws, {
        "docs/orders_spec.md": (
            "# Latest Order Snapshot Spec\n"
            "- Table: `commerce.order_events` (`order_id STRING`, `status STRING`, `amount_usd NUMERIC`, `updated_at TIMESTAMP`)\n"
            "- Partitioned on `DATE(updated_at)` (last 14 days).\n"
            "- Write CTE SQL in `sql/latest_orders.sql` using `QUALIFY ROW_NUMBER()` ordered by `updated_at DESC` without `SELECT *`.\n"
        ),
    }),
    "ho_repo_inv_lock_leak": lambda ws: _write_tree(ws, {
        "storage/lock.py": (
            "def lock_path(path: str) -> str:\n"
            "    return f'{path}.lock'\n\n"
            "def open_state_for_write(path: str):\n"
            "    # BUG: opens target path directly with 'w' before acquiring lock sidecar, causing truncation race!\n"
            "    return open(path, 'w', encoding='utf-8')\n"
        ),
        "storage/index.py": (
            "import os\n\n"
            "def lookup_entry(base_dir: str, rel_name: str) -> str:\n"
            "    # BUG: uses abspath instead of realpath, allowing symlink escapes outside base_dir!\n"
            "    candidate = os.path.abspath(os.path.join(base_dir, rel_name))\n"
            "    if not candidate.startswith(os.path.abspath(base_dir)):\n"
            "        raise ValueError('Escape')\n"
            "    return candidate\n"
        ),
    }),
    "ho_repo_inv_cache_stale_ttl": lambda ws: _write_tree(ws, {
        "cache/sync.py": (
            "def is_ttl_expired(elapsed_seconds: float, ttl_seconds: float) -> bool:\n"
            "    # BUG: strict '>' fails to expire when elapsed_seconds == ttl_seconds (especially ttl_seconds == 0)!\n"
            "    return elapsed_seconds > ttl_seconds\n"
        ),
        "cache/parser.py": (
            "def parse_model_csv(raw: str) -> list[str]:\n"
            "    # BUG: splits on comma before stripping quotes/brackets, leaving unstripped artifacts on boundary tokens!\n"
            "    return [p for p in raw.split(',') if p.strip()]\n"
        ),
    }),
    "ho_dbg_ndjson_tail": lambda ws: _write_tree(ws, {
        "ndjson_reader.py": (
            "from __future__ import annotations\n"
            "import json\n\n"
            "def tail_valid_events(path: str, offset: int = 0) -> tuple[list[dict], int]:\n"
            "    rows: list[dict] = []\n"
            "    with open(path, 'rb') as f:\n"
            "        f.seek(offset)\n"
            "        for raw_line in f:\n"
            "            # BUG: parses incomplete trailing line lacking '\\n' and loses safe byte cursor!\n"
            "            rows.append(json.loads(raw_line.decode('utf-8')))\n"
            "        return rows, f.tell()\n"
        ),
        "test_ndjson_reader.py": (
            "import os\nimport tempfile\nimport unittest\n"
            "from ndjson_reader import tail_valid_events\n\n"
            "class TestNdjsonReader(unittest.TestCase):\n"
            "    def test_ignores_torn_trailing_line(self):\n"
            "        with tempfile.TemporaryDirectory() as tmp:\n"
            "            p = os.path.join(tmp, 'stream.jsonl')\n"
            "            with open(p, 'wb') as f:\n"
            "                f.write(b'{\"ok\": 1}\\n{\"torn\": ')\n"
            "            rows, new_off = tail_valid_events(p, 0)\n"
            "            self.assertEqual(rows, [{'ok': 1}])\n"
            "            self.assertEqual(new_off, len(b'{\"ok\": 1}\\n'))\n\n"
            "if __name__ == '__main__':\n"
            "    unittest.main()\n"
        ),
    }),
    "ho_dbg_cmd_guard": lambda ws: _write_tree(ws, {
        "cmd_guard.py": (
            "from __future__ import annotations\n"
            "import os\n"
            "import shlex\n\n"
            "def is_safe_readonly(command: str) -> bool:\n"
            "    # BUG: unhandled ValueError on unbalanced quotes and allows 'rm' when flagged!\n"
            "    tokens = shlex.split(command, posix=True)\n"
            "    return bool(tokens) and os.path.basename(tokens[0]) in {'ls', 'cat'}\n"
        ),
        "test_cmd_guard.py": (
            "import unittest\n"
            "from cmd_guard import is_safe_readonly\n\n"
            "class TestCmdGuard(unittest.TestCase):\n"
            "    def test_fails_closed_on_malformed_quotes_and_chaining(self):\n"
            "        self.assertTrue(is_safe_readonly('ls -la'))\n"
            "        self.assertFalse(is_safe_readonly('ls \"unclosed'))\n"
            "        self.assertFalse(is_safe_readonly('ls && rm -rf /tmp/x'))\n\n"
            "if __name__ == '__main__':\n"
            "    unittest.main()\n"
        ),
    }),
    "ho_arch_gcs_lifecycle_tf": lambda ws: _write_tree(ws, {
        "spec/storage_brief.md": (
            "# Archival Storage Terraform Brief\n"
            "- Write Terraform HCL to `infra/storage.tf`.\n"
            "- Define `google_storage_bucket` (`archive`) in `region-primary` with `uniform_bucket_level_access = true`, CMEK `encryption` (`default_kms_key_name`), `versioning` (`enabled = true`), and `lifecycle_rule`.\n"
        ),
    }),
    "ho_arch_wif_design": lambda ws: _write_tree(ws, {
        "spec/wif_requirements.md": (
            "# Keyless Workload Identity Architecture Spec\n"
            "- Write `WIF_DESIGN.md` (strictly <= 320 words).\n"
            "- Cover OIDC workload identity federation, short-lived credentials, least-privilege IAM roles, private egress controls, and prohibition of static service-account JSON keys.\n"
        ),
    }),
}


def create_isolated_workspace(task: dict[str, Any], root_tmp: str | None = None) -> str:
    """Create a fresh isolated `mkdtemp()` workspace and seed task fixtures."""
    task_id = str(task.get("id") or "task")
    safe_id = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in task_id)[:32]
    ws_dir = tempfile.mkdtemp(prefix=f"agy_eval_{safe_id}_", dir=root_tmp)
    try:
        fixture_id = str(task.get("fixture_id") or "").strip()
        if fixture_id:
            builder = FIXTURE_BUILDERS.get(fixture_id)
            if builder is None:
                raise ValueError(f"Unknown fixture_id '{fixture_id}' for task '{task_id}'")
            builder(ws_dir)
        inline_files = task.get("fixture_files")
        if isinstance(inline_files, dict) and inline_files:
            _write_tree(ws_dir, {str(k): str(v) for k, v in inline_files.items()})
        return os.path.realpath(ws_dir)
    except Exception:
        cleanup_workspace(ws_dir)
        raise


def apply_workspace_files(ws_dir: str, files: dict[str, str]) -> None:
    """Write simulated/dry-run file outputs inside an existing temp workspace."""
    if files:
        _write_tree(ws_dir, files)


def cleanup_workspace(ws_dir: str | None) -> None:
    """Remove an isolated benchmark workspace unconditionally."""
    if ws_dir and os.path.exists(ws_dir):
        shutil.rmtree(ws_dir, ignore_errors=True)
