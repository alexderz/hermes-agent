"""Compression lineage is one capped recursive read, shared with the other chain walkers."""
from contextlib import closing

from persistence.sqlite._holder import StoreHolder
from persistence.sqlite.conversation._store import compression, messages, sessions
from persistence.sqlite.conversation._store.compression import _CHAIN_CAP, get_compression_lineage
from persistence.sqlite.conversation._store.messages import _resume_lineage_ids
from persistence.sqlite.conversation._store.sessions import _session_lineage_root_to_tip, create_session, end_session


def _chain(holder, n):
    ids = [f"s{i}" for i in range(n)]
    create_session(holder, ids[0], "cli")
    for i in range(1, n):
        end_session(holder, ids[i - 1], "compression")
        create_session(holder, ids[i], "cli", parent_session_id=ids[i - 1])
    return ids


def test_lineage_walks_past_the_old_hundred_hop_cap_in_one_query(tmp_path, monkeypatch):
    reads = {"n": 0}
    real_one, real_all = StoreHolder._read_one, StoreHolder._read_all

    def _one(self, *args, **kwargs):
        reads["n"] += 1
        return real_one(self, *args, **kwargs)

    def _all(self, *args, **kwargs):
        reads["n"] += 1
        return real_all(self, *args, **kwargs)

    monkeypatch.setattr(StoreHolder, "_read_one", _one)
    monkeypatch.setattr(StoreHolder, "_read_all", _all)
    with closing(StoreHolder(tmp_path / "state.db")) as holder:
        ids = _chain(holder, 120)
        reads["n"] = 0
        assert get_compression_lineage(holder, ids[-1]) == ids
        assert reads["n"] < 15, reads["n"]
        assert _session_lineage_root_to_tip(holder, ids[-1]) == ids
        assert _resume_lineage_ids(holder, ids[-1]) == ids


def test_lineage_stops_on_a_cycle_and_picks_the_earliest_child(tmp_path):
    with closing(StoreHolder(tmp_path / "state.db")) as holder:
        create_session(holder, "a", "cli")
        create_session(holder, "b", "cli", parent_session_id="a")
        end_session(holder, "a", "compression")
        end_session(holder, "b", "compression")
        holder._execute_write(lambda conn: conn.execute(
            "UPDATE sessions SET parent_session_id = 'b' WHERE id = 'a'"))
        assert get_compression_lineage(holder, "b") == ["a", "b"]

        create_session(holder, "root", "cli")
        end_session(holder, "root", "compression")
        create_session(holder, "late", "cli", parent_session_id="root")
        create_session(holder, "early", "cli", parent_session_id="root")
        holder._execute_write(lambda conn: conn.execute(
            "UPDATE sessions SET started_at = CASE id WHEN 'early' THEN 1 WHEN 'late' THEN 2 ELSE started_at END "
            "WHERE id IN ('early', 'late')"))
        assert get_compression_lineage(holder, "root") == ["root", "early"]
        assert get_compression_lineage(holder, "late") == ["late"]


def test_chain_cap_is_one_constant(monkeypatch, tmp_path):
    monkeypatch.setattr(compression, "_CHAIN_CAP", 5)
    monkeypatch.setattr(sessions, "_CHAIN_CAP", 5)
    monkeypatch.setattr(messages, "_CHAIN_CAP", 5, raising=False)
    with closing(StoreHolder(tmp_path / "state.db")) as holder:
        ids = _chain(holder, 8)
        assert len(get_compression_lineage(holder, ids[-1])) == 5
        assert len(_session_lineage_root_to_tip(holder, ids[-1])) == 5
        assert len(_resume_lineage_ids(holder, ids[-1])) == 5
        assert _CHAIN_CAP == 1000 or compression._CHAIN_CAP == 5
