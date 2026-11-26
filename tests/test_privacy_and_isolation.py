"""Offline deterministic tests for Chapter 7 privacy and isolation invariants."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import hashlib
import sqlite3
import time
from pathlib import Path

import h3
import pandas as pd
import pytest

import etl.sync as sync_mod
import src.agent as agent_mod


def _write_fixture_excels(tmp_path: Path, client_addr: str = "100 Main St") -> tuple[Path, Path]:
    clients_path = tmp_path / "CustomerData.xlsx"
    staff_path = tmp_path / "CaregiverData.xlsx"

    clients_df = pd.DataFrame(
        [
            {
                "First Name": "Claire",
                "Last Name": "Ferguson",
                "Address 1": client_addr,
                "Address 2": "",
                "City": "Richmond",
                "State": "VA",
                "Zip": "23220",
                "Phone": "804-555-0100",
                "Class": "Medicaid",
                "Birth Date": "1945-01-01",
            }
        ]
    )
    staff_df = pd.DataFrame(
        [
            {
                "First Name": "Alice",
                "Last Name": "Morgan",
                "Address 1": "200 Broad St",
                "Address 2": "",
                "City": "Richmond",
                "State": "VA",
                "Zip": "23220",
                "Mobile": "804-555-0199",
                "Gender": "F",
                "Status": "Active",
                "Skills": "PCA",
                "Weekly Max Hours": 30,
                "Daily Max Hours": 8,
            },
            {
                "First Name": "Bob",
                "Last Name": "Vance",
                "Address 1": "999 Far Away Rd",
                "Address 2": "",
                "City": "Norfolk",
                "State": "VA",
                "Zip": "23510",
                "Mobile": "757-555-0144",
                "Gender": "M",
                "Status": "Active",
                "Skills": "RN",
                "Weekly Max Hours": 40,
                "Daily Max Hours": 10,
            },
        ]
    )
    clients_df.to_excel(clients_path, index=False)
    staff_df.to_excel(staff_path, index=False)
    return clients_path, staff_path


@pytest.fixture()
def synced_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    clients_xlsx, staff_xlsx = _write_fixture_excels(tmp_path)
    db_path = tmp_path / "staffing_engine_secure.db"
    cache_db_path = tmp_path / "etl_geocode_cache.db"

    # Pre-seed a legacy geocode_cache table to confirm sync drops it on run
    legacy_conn = sqlite3.connect(db_path)
    legacy_conn.execute(
        "CREATE TABLE geocode_cache (address TEXT PRIMARY KEY, latitude REAL, longitude REAL)"
    )
    legacy_conn.execute(
        "INSERT INTO geocode_cache VALUES ('100 Main St, Richmond, VA, 23220', 37.5407, -77.4360)"
    )
    legacy_conn.commit()
    legacy_conn.close()

    monkeypatch.setattr(sync_mod, "CLIENTS_EXCEL", str(clients_xlsx))
    monkeypatch.setattr(sync_mod, "STAFF_EXCEL", str(staff_xlsx))
    monkeypatch.setattr(sync_mod, "DB_PATH", str(db_path))
    monkeypatch.setattr(sync_mod, "ETL_CACHE_DB_PATH", str(cache_db_path))
    monkeypatch.setattr(agent_mod, "DB_PATH", str(db_path))
    monkeypatch.setenv("GEOCODIO_API_KEY", "test-geocodio-key")
    monkeypatch.setenv("SYNC_HMAC_KEY", "unit-test-hmac-secret-0123456789")

    geocode_calls: list[list[str]] = []

    def fake_batch_geocode(addresses: list[str], api_key: str) -> dict[str, tuple[float | None, float | None]]:
        geocode_calls.append(list(addresses))
        coords = {}
        for addr in addresses:
            if "100 Main St" in addr or "150 Oak Ave" in addr:
                coords[addr] = (37.5407, -77.4360)
            elif "200 Broad St" in addr:
                coords[addr] = (37.5415, -77.4375)
            elif "999 Far Away Rd" in addr:
                coords[addr] = (36.8508, -76.2859)
            else:
                coords[addr] = (None, None)
        return coords

    monkeypatch.setattr(sync_mod, "_batch_geocode", fake_batch_geocode)
    return {
        "tmp_path": tmp_path,
        "db_path": db_path,
        "cache_db_path": cache_db_path,
        "geocode_calls": geocode_calls,
    }


def test_fail_closed_without_hmac_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    clients_xlsx, staff_xlsx = _write_fixture_excels(tmp_path)
    monkeypatch.setattr(sync_mod, "CLIENTS_EXCEL", str(clients_xlsx))
    monkeypatch.setattr(sync_mod, "STAFF_EXCEL", str(staff_xlsx))
    monkeypatch.setattr(sync_mod, "DB_PATH", str(tmp_path / "secure.db"))
    monkeypatch.setattr(sync_mod, "ETL_CACHE_DB_PATH", str(tmp_path / "cache.db"))
    monkeypatch.delenv("SYNC_HMAC_KEY", raising=False)
    monkeypatch.setattr(sync_mod, "load_dotenv", lambda *_args, **_kwargs: False)

    res = sync_mod.sync_db_from_excels()
    assert res.ok is False
    assert "SYNC_HMAC_KEY" in res.error


def test_keyed_hmac_differs_from_unsalted_sha256():
    row = pd.Series(
        {
            "First Name": "Claire",
            "Last Name": "Ferguson",
            "Address 1": "100 Main St",
            "City": "Richmond",
            "State": "VA",
            "Zip": "23220",
        }
    )
    h1 = sync_mod._surrogate_key(row, b"secret-key-alpha")
    h2 = sync_mod._surrogate_key(row, b"secret-key-beta")
    unsalted = hashlib.sha256(b"claire|ferguson|100 main st, richmond, va, 23220").hexdigest()
    assert h1 != h2
    assert h1 != unsalted


def test_zero_raw_coordinates_and_isolated_h3_cache(synced_env):
    res = sync_mod.sync_db_from_excels()
    assert res.ok is True
    assert res.total_clients == 1
    assert res.total_staff == 2
    assert res.new_geocoded == 3
    assert len(synced_env["geocode_calls"]) == 1

    # Runtime DB must contain zero geocode_cache, zero lat/lng, zero street addresses
    conn = sqlite3.connect(synced_env["db_path"])
    tables = {
        r[0]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }
    assert "geocode_cache" not in tables
    for tbl in tables:
        cols = {c[1].lower() for c in conn.execute(f'PRAGMA table_info("{tbl}")').fetchall()}
        assert not (cols & {"latitude", "longitude", "address", "address 1", "zip"})
        rows = conn.execute(f'SELECT * FROM "{tbl}"').fetchall()
        flat = " ".join(str(v) for row in rows for v in row if v is not None)
        assert "100 Main St" not in flat
        assert "200 Broad St" not in flat
        assert "37.5407" not in flat
        assert "-77.436" not in flat
    conn.close()

    # Isolated ETL cache stores ONLY (address_hash, h3_index) with zero raw addresses/coords
    cache_conn = sqlite3.connect(synced_env["cache_db_path"])
    cache_cols = [c[1] for c in cache_conn.execute("PRAGMA table_info(geocode_h3_cache)").fetchall()]
    assert cache_cols == ["address_hash", "h3_index"]
    cache_rows = cache_conn.execute("SELECT address_hash, h3_index FROM geocode_h3_cache").fetchall()
    assert len(cache_rows) == 3
    for addr_hash, h3_idx in cache_rows:
        assert len(addr_hash) == 64
        assert h3.is_valid_cell(h3_idx)
        assert "Main St" not in addr_hash
    cache_conn.close()


def test_incremental_sync_detects_address_change(synced_env):
    first = sync_mod.sync_db_from_excels()
    assert first.ok is True
    assert len(synced_env["geocode_calls"]) == 1

    # Re-run unchanged -> zero geocoding calls
    second = sync_mod.sync_db_from_excels()
    assert second.ok is True
    assert second.new_geocoded == 0
    assert len(synced_env["geocode_calls"]) == 1

    # Change client address -> only changed address is geocoded
    _write_fixture_excels(synced_env["tmp_path"], client_addr="150 Oak Ave")
    third = sync_mod.sync_db_from_excels()
    assert third.ok is True
    assert third.addr_updated == 1
    assert len(synced_env["geocode_calls"]) == 2
    assert len(synced_env["geocode_calls"][1]) == 1
    assert "150 Oak Ave" in synced_env["geocode_calls"][1][0]


def test_tool_return_contracts_redact_pii(synced_env):
    assert sync_mod.sync_db_from_excels().ok is True

    client_res = agent_mod.lookup_client("Claire Ferguson")
    assert set(client_res.keys()) == {"status", "client_id", "h3_index"}
    assert client_res["status"] == "success"
    assert h3.is_valid_cell(client_res["h3_index"])

    nearby = agent_mod.find_nearby_staff("Claire Ferguson", radius_miles=10.0)
    assert nearby["status"] == "success"
    assert nearby["total_found"] == 1
    staff_entry = nearby["staff"][0]
    assert set(staff_entry.keys()) == {
        "staff_id",
        "role",
        "available_hours",
        "grid_steps",
        "approx_miles",
    }
    serialized = str(nearby)
    for pii in ("Alice", "Morgan", "804-555-0199", "200 Broad St", "37.54"):
        assert pii not in serialized

    no_match = agent_mod.find_nearby_staff("Claire Ferguson", radius_miles=10.0, role="RN")
    assert no_match["status"] == "success"
    assert no_match["staff"] == []

    missing = agent_mod.lookup_client("Nonexistent Person")
    assert missing == {"status": "error", "error_message": "No client found."}

    filtered = agent_mod.filter_staff_by_hours([staff_entry["staff_id"]], min_hours=10.0)
    assert filtered["status"] == "success"
    assert filtered["total_found"] == 1
    assert set(filtered["staff"][0].keys()) == {"staff_id", "role", "available_hours"}

    summary = agent_mod.query_staff_summary(group_by="Role")
    assert summary["status"] == "success"
    assert summary["total"] == 2


def test_contextvar_isolates_concurrent_async_and_thread_calls(synced_env):
    assert sync_mod.sync_db_from_excels().ok is True

    # Add a second client so overlapping requests target different clients and radii
    conn = sqlite3.connect(synced_env["db_path"])
    far_hex = h3.latlng_to_cell(36.8508, -76.2859, 8)
    conn.execute(
        'INSERT INTO clients (Client_ID, "First Name", "Last Name", Phone, Class, _match_hash, H3_Index) '
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("C002", "David", "Kim", "757-555-0188", "Medicaid", "hash-c002", far_hex),
    )
    conn.commit()
    conn.close()

    async def run_async_pair():
        async def worker(client_name: str, radius: float, delay: float) -> dict:
            ctx: dict = {}
            token = agent_mod.AGENT_CONTEXT.set(ctx)
            try:
                agent_mod.find_nearby_staff(client_name, radius_miles=radius)
                await asyncio.sleep(delay)
                return dict(agent_mod._get_agent_context()["map_update"])
            finally:
                agent_mod.AGENT_CONTEXT.reset(token)

        return await asyncio.gather(
            worker("Claire Ferguson", 10.0, 0.05),
            worker("David Kim", 5.0, 0.01),
        )

    res_a, res_b = asyncio.run(run_async_pair())
    assert res_a["client_name"] == "Claire Ferguson"
    assert res_a["radius"] == 10.0
    assert res_b["client_name"] == "David Kim"
    assert res_b["radius"] == 5.0

    def thread_worker(args: tuple[str, float, float]) -> dict:
        client_name, radius, delay = args
        ctx: dict = {}
        token = agent_mod.AGENT_CONTEXT.set(ctx)
        try:
            agent_mod.find_nearby_staff(client_name, radius_miles=radius)
            time.sleep(delay)
            return dict(agent_mod._get_agent_context()["map_update"])
        finally:
            agent_mod.AGENT_CONTEXT.reset(token)

    with ThreadPoolExecutor(max_workers=2) as pool:
        t_res = list(
            pool.map(
                thread_worker,
                [("Claire Ferguson", 12.0, 0.05), ("David Kim", 7.0, 0.01)],
            )
        )
    assert t_res[0]["client_name"] == "Claire Ferguson"
    assert t_res[0]["radius"] == 12.0
    assert t_res[1]["client_name"] == "David Kim"
    assert t_res[1]["radius"] == 7.0
