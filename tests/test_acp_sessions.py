"""Tests for per-session JSON storage, async persistence, migration, and TTL eviction."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import stat
import time
from pathlib import Path

import pytest

from agentRelay.acp.sessions import ACPSession, ACPSessionStore


async def test_dirty_only_save_at_500_sessions_and_nonblocking_event_loop(tmp_path: Path) -> None:
    path = tmp_path / "acp_sessions.json"
    store = ACPSessionStore(path, retention_days=90)

    sessions = []
    for i in range(500):
        s = store.create("dots", cwd="/workspace")
        s.append_turn(f"prompt-{i}", f"reply-{i}")
        sessions.append(s)
    store.save()

    assert store.sessions_dir is not None
    files = list(store.sessions_dir.glob("*.json"))
    assert len(files) == 500

    # Record initial mtimes of all 500 files
    before_mtimes = {p.name: p.stat().st_mtime_ns for p in files}
    time.sleep(0.01)

    # Modify exactly one session
    target = sessions[250]
    target.active_task_id = "task-only-one"

    # Measure event-loop tick lag while save_async runs
    max_lag_ms = 0.0
    done = asyncio.Event()

    async def ticker() -> None:
        nonlocal max_lag_ms
        while not done.is_set():
            t0 = time.perf_counter()
            await asyncio.sleep(0.001)
            lag_ms = (time.perf_counter() - t0 - 0.001) * 1000.0
            if lag_ms > max_lag_ms:
                max_lag_ms = lag_ms

    tick_task = asyncio.create_task(ticker())
    await store.save_async()
    done.set()
    await tick_task

    changed = [p.name for p in files if p.stat().st_mtime_ns != before_mtimes[p.name]]
    assert changed == [f"{target.session_id}.json"]
    # Event loop remained responsive during background thread I/O
    assert max_lag_ms < 20.0

    # Verify reloaded value matches
    reloaded = ACPSessionStore(path, retention_days=90)
    assert reloaded.get(target.session_id).active_task_id == "task-only-one"


async def test_concurrent_saves_for_same_session_are_serialized(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "concurrent.json"
    store = ACPSessionStore(path)
    session = await store.create_async("dots")

    original_write = store._write_session_file
    calls: list[str | None] = []

    def slow_write(sid: str, payload: dict) -> None:
        calls.append(payload["active_task_id"])
        # First write sleeps longer; without serialization it would overwrite the second write
        if payload["active_task_id"] == "first":
            time.sleep(0.05)
        original_write(sid, payload)

    monkeypatch.setattr(store, "_write_session_file", slow_write)

    session.active_task_id = "first"
    t1 = asyncio.create_task(store.save_async(session.session_id))
    await asyncio.sleep(0.005)
    session.active_task_id = "second"
    t2 = asyncio.create_task(store.save_async(session.session_id))
    await asyncio.gather(t1, t2)

    assert calls == ["first", "second"]
    reloaded = ACPSessionStore(path)
    assert reloaded.get(session.session_id).active_task_id == "second"


async def test_multiprocess_cache_miss_loads_from_disk(tmp_path: Path) -> None:
    path = tmp_path / "shared.json"
    store_a = ACPSessionStore(path)
    store_b = ACPSessionStore(path)

    created = await store_a.create_async("gemini", cwd="/repo")
    created.append_turn("hello", "world")
    await store_a.save_async(created.session_id)

    # store_b did not have this session cached at startup, but loads it on cache miss
    loaded_sync = store_b.get(created.session_id)
    assert loaded_sync is not None
    assert loaded_sync.target_agent == "gemini"
    assert loaded_sync.cwd == "/repo"
    assert loaded_sync.history == [
        {"role": "user", "text": "hello"},
        {"role": "assistant", "text": "world"},
    ]

    # Test async cache miss on a third store instance
    store_c = ACPSessionStore(path)
    store_c.sessions.clear()
    loaded_async = await store_c.get_async(created.session_id)
    assert loaded_async is not None
    assert loaded_async.session_id == created.session_id


def test_legacy_single_file_migration_preserves_all_fields(tmp_path: Path) -> None:
    legacy_path = tmp_path / "sessions.json"
    now = time.time()
    legacy_payload = {
        "sessions": [
            {
                "session_id": "acp_legacy1",
                "target_agent": "muse",
                "cwd": "/work/app",
                "closed": False,
                "history": [
                    {"role": "user", "text": "hi", "group": "grp1"},
                    {"role": "assistant", "text": "hello", "group": "grp1"},
                ],
                "processed_request_keys": ["k1", "k2"],
                "active_task_id": "task_42",
                "updated_at": now - 100,
                "group_key": "grp1",
                "group_name": "Design",
            },
            {
                "session_id": "acp_legacy2",
                "target_agent": "dots",
                "cwd": "",
                "closed": True,
                "history": [],
                "processed_request_keys": [],
                "active_task_id": None,
                "updated_at": now - 50,
                "group_key": "",
                "group_name": "",
            },
        ]
    }
    legacy_path.write_text(json.dumps(legacy_payload), encoding="utf-8")

    store = ACPSessionStore(legacy_path, retention_days=90)
    # Legacy single file is removed after successful one-time migration
    assert not legacy_path.exists()
    assert store.sessions_dir is not None
    assert (store.sessions_dir / "acp_legacy1.json").is_file()
    assert (store.sessions_dir / "acp_legacy2.json").is_file()

    s1 = store.get("acp_legacy1")
    assert s1 is not None
    assert s1.target_agent == "muse"
    assert s1.cwd == "/work/app"
    assert s1.closed is False
    assert s1.history == legacy_payload["sessions"][0]["history"]
    assert s1.processed_request_keys == ["k1", "k2"]
    assert s1.active_task_id == "task_42"
    assert s1.updated_at == pytest.approx(now - 100)
    assert s1.group_key == "grp1"
    assert s1.group_name == "Design"

    # Second startup loads from per-session files cleanly
    store2 = ACPSessionStore(legacy_path, retention_days=90)
    assert store2.get("acp_legacy1") == s1
    assert store2.get("acp_legacy2").closed is True


async def test_daily_cleanup_evicts_expired_closed_and_clears_expired_open(tmp_path: Path) -> None:
    path = tmp_path / "ttl.json"
    day = 86400
    store = ACPSessionStore(path, retention_days=30)

    open_expired = await store.create_async("dots")
    open_expired.append_turn("old q", "old a")
    open_expired.updated_at = time.time() - 31 * day

    closed_expired = await store.create_async("dots")
    closed_expired.append_turn("closed q", "closed a")
    closed_expired.closed = True
    closed_expired.updated_at = time.time() - 31 * day

    closed_recent = await store.create_async("dots")
    closed_recent.closed = True
    closed_recent.updated_at = time.time() - 10 * day

    # Write an unloaded expired closed session directly as if from another process
    other = ACPSessionStore(path, retention_days=0)
    unloaded = other.create("dots")
    unloaded.closed = True
    unloaded.updated_at = time.time() - 40 * day
    other.save(unloaded.session_id)

    await store.clean_expired_async()

    assert store.sessions_dir is not None
    assert store.get(open_expired.session_id) is not None
    assert store.get(open_expired.session_id).history == []
    assert (store.sessions_dir / f"{open_expired.session_id}.json").is_file()

    assert store.get(closed_expired.session_id) is None
    assert not (store.sessions_dir / f"{closed_expired.session_id}.json").exists()

    assert store.get(closed_recent.session_id) is not None
    assert (store.sessions_dir / f"{closed_recent.session_id}.json").is_file()

    assert not (store.sessions_dir / f"{unloaded.session_id}.json").exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions check")
def test_posix_permissions_and_dataclass_fields(tmp_path: Path) -> None:
    path = tmp_path / "perms.json"
    store = ACPSessionStore(path)
    s = store.create("dots")

    assert store.sessions_dir is not None
    dir_mode = stat.S_IMODE(store.sessions_dir.stat().st_mode)
    file_mode = stat.S_IMODE((store.sessions_dir / f"{s.session_id}.json").stat().st_mode)
    assert dir_mode == 0o700
    assert file_mode == 0o600

    # Ensure internal dirty tracking does not pollute ACPSession dataclass fields
    field_names = [f.name for f in dataclasses.fields(ACPSession)]
    assert "_on_dirty" not in field_names
    assert set(dataclasses.asdict(s).keys()) == set(field_names)


def test_path_traversal_session_id_is_contained(tmp_path: Path) -> None:
    outside = tmp_path / "escape.json"
    outside.write_text(json.dumps({"session_id": "../escape", "target_agent": "dots"}))
    store = ACPSessionStore(tmp_path / "sub" / "acp.json")
    assert store.get("../escape") is None


def test_legacy_writer_returns_after_migration(tmp_path):
    path = tmp_path / "sessions.json"
    row = {"session_id": "acp_chat", "updated_at": 1, "target_agent": "dots",
           "history": [{"role": "user", "text": "first"}]}

    def write_old():
        path.write_text(json.dumps({"sessions": [row]}), encoding="utf-8")

    write_old()
    assert len(ACPSessionStore(path).get("acp_chat").history) == 1
    row["history"].append({"role": "assistant", "text": "second"})
    row["updated_at"] = 2
    write_old()
    store = ACPSessionStore(path)
    assert store.get("acp_chat").history == row["history"]
    current = store.get("acp_chat")
    current.append_turn("new", "answer")
    store.save()
    row["history"][-1]["text"] = "divergent"
    write_old()
    restored = ACPSessionStore(path)
    assert restored.get("acp_chat").history == current.history
    backup, = restored.sessions_dir.glob("migration-*.bak")
    assert "divergent" in backup.read_text()
    os.utime(backup, (1, 1))
    ACPSessionStore(path, retention_days=90)
    assert not backup.exists()
    assert not path.exists()
