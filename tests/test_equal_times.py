"""Rows written within one tick of the clock keep the order they were written in. Ids are random, so they must never
decide which of two such rows is the later one (ADR-0032). The clock stands still here: every row has the same time."""

import sys
from datetime import datetime

import pytest

from mnemento import Ledger
from mnemento.keeper import Keeper, ScriptedLLM
from mnemento.series import ingest, revert_batch

from .conftest import SCHEMA_DIR

NOW = datetime.fromisoformat("2026-10-05T09:00:00+09:00")
N = 30  # random ids are in order by chance once in 30! runs

WEIGHT = {"name": "weight", "version": 1, "kind": "series", "description": "w", "series_key": ["person"],
          "time_field": "measured_on", "granularity": "day", "measures": ["kg"],
          "fields": {"person": {"type": "string", "description": "p"},
                     "measured_on": {"type": "string", "format": "date", "description": "d"},
                     "kg": {"type": "number", "description": "k"}}}


@pytest.fixture
def led(monkeypatch):
    import mnemento.keeper.dictsync  # noqa: F401 — loaded on first use otherwise, with the real clock
    import mnemento.keeper.ingest  # noqa: F401
    import mnemento.keeper.newtype  # noqa: F401
    import mnemento.keeper.proposals  # noqa: F401
    import mnemento.timeutil as timeutil

    real = timeutil.now
    for name, module in list(sys.modules.items()):
        if name.startswith("mnemento"):
            for attr in ("now", "tz_now"):
                if vars(module).get(attr) is real:
                    monkeypatch.setattr(module, attr, lambda tz=None: NOW)
    ledger = Ledger.open(":memory:")
    ledger.schemas.load_dir(SCHEMA_DIR)
    yield ledger
    ledger.close()


def test_batches_are_listed_in_the_order_they_were_written(led):
    led.schemas.register(WEIGHT)
    ids = [ingest(led, "weight", [{"person": "p", "measured_on": "2026-10-01", "kg": float(i)}], by="t",
                  source=str(i)).batch_id for i in range(N)]
    batches = led.storage.list_batches("weight")
    assert len({b["at"] for b in batches}) == 1
    assert [b["id"] for b in batches] == [b["id"] for b in led.storage.list_batches()] == ids
    for batch_id in reversed(ids):  # "changed later" goes by the batch of the point, not by the time
        revert_batch(led, batch_id)
    assert [b["id"] for b in led.storage.list_batches("weight")] == ids


def test_schema_changes_are_listed_in_the_order_they_were_applied(led):
    for i in reversed(range(N)):
        led.storage.record_schema_change({"entity_type": "company", "version": i, "proposal_id": f"p{i}",
                                          "approved_by": "user", "user_answer": "ok", "applied_at": NOW.isoformat()})
    assert [c["version"] for c in led.storage.schema_changes("company")] == list(reversed(range(N)))


def applications(led):
    """Created in id order, rejected in another order, without a given time: all at the same instant."""
    k = Keeper(led, ScriptedLLM())
    ids = [f"app_t{i:02d}" for i in range(N)]
    for i, eid in enumerate(ids):
        led.record_event(eid, "created", {"company_id": f"co_t{i:02d}", "platform": "saramin", "status": "applied",
                                          "applied_at": "2026-10-01"}, NOW, by="t", evidence="test",
                         entity_type="application")
    done = ids[N // 2:] + ids[:N // 2]  # neither the order of the ids nor its reverse
    for eid in done:
        res = k.record({"entity_type": "application", "kind": "status_changed", "entity_id": eid,
                        "payload": {"to": "rejected"}}, by="t")
        assert res.status == "recorded", res
    return k, done


@pytest.mark.parametrize("descending", [True, False])
def test_the_last_event_is_the_one_recorded_last(led, descending):
    k, done = applications(led)
    spec = {"source": "events", "entity_type": "application", "mode": "list", "order_by": "at",
            "descending": descending, "filters": [{"field": "kind", "op": "eq", "value": "status_changed"}]}
    want = done[::-1] if descending else done
    ans = k.ask("q", spec=spec, now=NOW)
    assert len({r["at"] for r in ans.result["rows"]}) == 1
    assert [r["entity_id"] for r in ans.result["rows"]] == want
    one = k.ask("q", spec={**spec, "limit": 1}, now=NOW)
    assert [r["entity_id"] for r in one.result["rows"]] == want[:1]


@pytest.mark.parametrize("descending", [True, False])
def test_the_record_changed_last_is_the_one_recorded_last(led, descending):
    k, done = applications(led)
    spec = {"entity_type": "application", "mode": "list", "descending": descending,
            "order_by_event": {"kind": "status_changed", "to": "rejected"}}
    ans = k.ask("q", spec=spec, now=NOW)
    assert [r["id"] for r in ans.result["rows"]] == (done[::-1] if descending else done)


def test_the_interpretation_asked_last_comes_first(led):
    k = Keeper(led, ScriptedLLM())
    a = {"entity_type": "application", "mode": "count", "filters": [{"field": "viewed_at", "op": "exists"}]}
    b = {"entity_type": "application", "mode": "count", "filters": [{"field": "status", "op": "eq", "value": "viewed"}]}
    last = {}
    for question, specs in (("first question", (a, b)), ("second question", (b, a))):
        for spec in specs:
            last[question] = k.ask(question, spec=spec, now=NOW).sql
    groups = k.query_log("diverging")["groups"]
    assert {g["question_norm"]: g["variants"][0]["sql"] for g in groups} == last


def test_the_state_follows_the_recording_order(led):
    k, done = applications(led)
    k.record({"entity_type": "application", "kind": "updated", "entity_id": done[0], "payload": {"note": "a"}}, by="t")
    k.record({"entity_type": "application", "kind": "updated", "entity_id": done[0], "payload": {"note": "b"}}, by="t")
    state = led.get_entity(done[0])
    assert (state.doc["status"], state.doc["note"], state.reached) == ("rejected", "b", ["applied", "rejected"])