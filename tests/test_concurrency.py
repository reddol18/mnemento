"""ADR-0032: many calls at once in one process, several processes on one database, and a process that dies half way.
Fictional data; nothing here calls a model."""

import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from mnemento import Ledger
from mnemento.errors import SchemaDefinitionError
from mnemento.keeper import Keeper, ScriptedLLM
from mnemento.keeper import llm as llm_mod
from mnemento.keeper.ingest import IngestError, Ingestor, Preview
from mnemento.keeper.trace import Trace
from mnemento.mcp_server import LazyKeeper, build_keeper
from mnemento.series import SeriesError, ingest, revert_batch

ME = Path(__file__).resolve()
TASK = {"name": "task", "version": 1, "description": "A to-do item (fictional).",
        "fields": {"title": {"type": "string", "description": "What to do.", "required": True, "indexed": True},
                   "status": {"type": "string", "description": "Progress.", "enum": ["open", "waiting", "done"],
                              "labels": {"open": ["진행 중"], "waiting": ["대기"], "done": ["완료"]}}}}
WEIGHT = {"name": "weight", "version": 1, "kind": "series", "description": "Daily weight (fictional).",
          "series_key": ["person"], "time_field": "measured_on", "granularity": "day", "measures": ["kg"],
          "fields": {"person": {"type": "string", "description": "Who.", "required": True},
                     "measured_on": {"type": "string", "format": "date", "description": "Day.", "required": True},
                     "kg": {"type": "number", "description": "Weight."}}}
NOTE_DRAFT = {"name": "book_note", "version": 1, "description": "Notes on books (fictional).",
              "fields": {"title": {"type": "string", "description": "Title."}}}
RECORDS = 6
POINTS = 4


@pytest.fixture(params=["file", "memory"])
def led(request, tmp_path):
    ledger = Ledger.open(tmp_path / "t.db" if request.param == "file" else ":memory:")
    ledger.schemas.register(TASK)
    yield ledger
    ledger.close()


@pytest.fixture
def db(tmp_path):
    """A database file with the task type and one preview: new record type, new series type, records and points."""
    path = tmp_path / "t.db"
    ledger = Ledger.open(path)
    ledger.schemas.register(TASK)
    add_preview(ledger)
    ledger.close()
    return path


def add_preview(ledger, pid="preview_a"):
    recs = [{"type": "book_note", "doc": {"title": f"가상의 책 {i}"}, "quotes": {"title": f"가상의 책 {i}"},
             "spans": [f"s{i // 2}"], "source": ["a.md", i, i]} for i in range(RECORDS)]
    recs += [{"type": "weight", "doc": {"person": "가상인", "measured_on": f"2026-07-0{d}", "kg": 70 + d / 10},
              "quotes": {}, "spans": [f"w{d}"], "source": ["b.md", d, d]} for d in range(1, POINTS + 1)]
    content = {"id": pid, "new_types": {"book_note": NOTE_DRAFT, "weight": WEIGHT}, "records": recs, "notes": []}
    ledger.storage.execute("INSERT INTO ingest_previews (id, created_at, content) VALUES (?, ?, ?)",
                           (pid, "2026-10-01T10:00:00+09:00", json.dumps(content)))


def one(ledger, sql):
    return ledger.storage.fetch_all(sql)[0]["n"]


def state(ledger):
    """What one applied preview leaves behind."""
    return {"notes": one(ledger, "SELECT COUNT(*) AS n FROM entities WHERE type = 'book_note' AND retracted = 0"),
            "events": one(ledger, "SELECT COUNT(*) AS n FROM events"),
            "points": one(ledger, "SELECT COUNT(*) AS n FROM series_points"),
            "series_batches": one(ledger, "SELECT COUNT(*) AS n FROM ingest_batches"),
            "types": [n for n in ledger.schemas.names() if n != "task"],
            "ingests": one(ledger, "SELECT COUNT(*) AS n FROM text_ingests"),
            "marked": one(ledger, "SELECT COUNT(*) AS n FROM ingest_previews WHERE applied_as IS NOT NULL")}


NOTHING = {"notes": 0, "events": 0, "points": 0, "series_batches": 0, "types": [], "ingests": 0, "marked": 0}
ALL = {"notes": RECORDS, "events": RECORDS, "points": POINTS, "series_batches": 1, "types": ["book_note", "weight"],
       "ingests": 1, "marked": 1}


def together(n, fn):
    """fn(i) in n threads that start at the same moment; results or exceptions."""
    gate = threading.Barrier(n)

    def run(i):
        gate.wait()
        try:
            return fn(i)
        except Exception as exc:  # noqa: BLE001
            return exc
    with ThreadPoolExecutor(n) as pool:
        return list(pool.map(run, range(n)))


# ---- one database connection is not shared by calls -------------------------------------------------------------------

def test_a_write_survives_the_rollback_of_another_call(led):
    inside, wrote = threading.Event(), threading.Event()

    def other():
        inside.wait(5)
        pv = Preview("preview_x", "2026-10-01T10:00:00+09:00")
        Ingestor(led, None)._store(pv, Trace())
        wrote.set()
    t = threading.Thread(target=other)
    t.start()
    with pytest.raises(RuntimeError):
        with led.storage.transaction():
            led.record_event("task_1", "created", {"title": "a"}, "2026-10-01T10:00:00+09:00", "x", entity_type="task")
            inside.set()
            wrote.wait(0.5)
            raise RuntimeError("this call fails")
    t.join()
    assert led.get_entity("task_1") is None
    assert one(led, "SELECT COUNT(*) AS n FROM ingest_previews") == 1


def test_unfinished_work_of_another_call_is_not_visible(led):
    inside, seen = threading.Event(), []

    def reader():
        inside.wait(5)
        seen.append(led.get_entity("task_1"))
        seen.append(one(led, "SELECT COUNT(*) AS n FROM events"))
    t = threading.Thread(target=reader)
    t.start()
    with pytest.raises(RuntimeError):
        with led.storage.transaction():
            led.record_event("task_1", "created", {"title": "a"}, "2026-10-01T10:00:00+09:00", "x", entity_type="task")
            inside.set()
            t.join(0.5)
            raise RuntimeError
    t.join()
    assert seen == [None, 0]


def test_reading_does_not_wait_for_a_writer(tmp_path):
    ledger = Ledger.open(tmp_path / "t.db")
    with ledger.storage.transaction():
        ledger.schemas.register(TASK)
        with ThreadPoolExecutor(1) as pool:
            assert pool.submit(ledger.schemas.names).result(timeout=3) == []
    ledger.close()


def test_a_failed_commit_does_not_leave_the_transaction_open(led):
    st = led.storage
    st.execute("PRAGMA foreign_keys = ON")
    st.execute("CREATE TABLE p (id INTEGER PRIMARY KEY)")
    st.execute("CREATE TABLE c (p INTEGER REFERENCES p (id) DEFERRABLE INITIALLY DEFERRED)")
    with pytest.raises(sqlite3.IntegrityError):
        with st.transaction():
            st.execute("INSERT INTO c VALUES (1)")  # noticed by COMMIT only
    with st.transaction():
        st.execute("INSERT INTO p VALUES (7)")
    assert one(led, "SELECT COUNT(*) AS n FROM c") == 0 and one(led, "SELECT COUNT(*) AS n FROM p") == 1


def test_an_inner_failure_that_is_handled_leaves_nothing_of_the_inner_part(led):
    with led.storage.transaction():
        led.record_event("task_1", "created", {"title": "a"}, "2026-10-01T10:00:00+09:00", "x", entity_type="task")
        try:
            with led.storage.transaction():
                led.record_event("task_2", "created", {"title": "b"}, "2026-10-01T10:00:00+09:00", "x",
                                 entity_type="task")
                raise RuntimeError
        except RuntimeError:
            pass
    assert led.get_entity("task_1") and led.get_entity("task_2") is None


def test_many_calls_at_once_lose_and_mix_up_nothing(led):
    k = Keeper(led, None)
    n, each = 9, 12

    def session(i):
        for j in range(each):
            r = k.record({"entity_type": "task", "kind": "created", "entity_id": f"task_{i}_{j}",
                          "payload": {"title": f"t{i}-{j}", "status": "open"}}, by=f"s{i}")
            assert r.status == "recorded", r
            k.record({"entity_type": "task", "kind": "status_changed", "entity_id": f"task_{i}_{j}",
                      "payload": {"to": "done"}}, by=f"s{i}")
            Ingestor(led, None)._store(Preview(f"preview_{i}_{j}", "2026-10-01T10:00:00+09:00"), Trace())
            a = k.ask("q", spec={"entity_type": "task", "mode": "count",
                                 "filters": [{"field": "status", "op": "eq", "value": "done"}]}, caller=f"s{i}")
            assert a.status == "answered"
    assert [r for r in together(n, session) if r is not None] == []
    assert one(led, "SELECT COUNT(*) AS n FROM events") == 2 * n * each
    assert one(led, "SELECT COUNT(*) AS n FROM ingest_previews") == n * each
    assert one(led, "SELECT COUNT(*) AS n FROM query_log") == n * each
    assert one(led, "SELECT COUNT(*) AS n FROM entities e WHERE last_event_seq != "
                    "(SELECT MAX(seq) FROM events WHERE entity_id = e.id)") == 0


def test_connections_of_finished_threads_are_closed(tmp_path):
    ledger = Ledger.open(tmp_path / "t.db")
    for _ in range(5):
        together(4, lambda i: ledger.schemas.names())
    assert len(ledger.storage._open) <= 2
    ledger.close()
    os.remove(tmp_path / "t.db")  # Windows refuses while any connection is open


def test_a_schema_that_was_rolled_back_or_replaced_elsewhere_is_not_remembered(tmp_path):
    a, b = Ledger.open(tmp_path / "t.db"), Ledger.open(tmp_path / "t.db")
    with pytest.raises(RuntimeError):
        with a.storage.transaction():
            a.schemas.register(TASK)
            assert a.schemas.get("task").description == TASK["description"]
            raise RuntimeError
    b.schemas.register(TASK | {"description": "Another one."})
    assert a.schemas.get("task").description == a.schemas.get("task", 1).description == "Another one."
    a.close()
    b.close()


# ---- one approval is one write ------------------------------------------------------------------------------------------

def test_a_preview_is_applied_once_by_threads(db):
    ledger = Ledger.open(db)
    k = Keeper(ledger, None)
    got = together(8, lambda i: k.ingest_apply("preview_a", approved_by="user", user_answer="응"))
    assert len([g for g in got if isinstance(g, dict)]) == 1, got
    assert all("already applied" in str(g) for g in got if not isinstance(g, dict)), got
    assert state(ledger) == ALL
    batch = next(g for g in got if isinstance(g, dict))["batch_id"]
    got = together(8, lambda i: k.ingest_revert(batch))
    assert len([g for g in got if isinstance(g, dict)]) == 1, got
    assert all(isinstance(g, (dict, IngestError)) for g in got), got
    s = state(ledger)
    assert (s["notes"], s["points"], s["events"]) == (0, 0, 2 * RECORDS)
    ledger.close()


CHILD = f"""
import os, sys, time
sys.path.insert(0, {str(ME.parent)!r})
from mnemento import Ledger
from mnemento.keeper import Keeper
db, what, arg, die, nth, gate = sys.argv[1:7]
led = Ledger.open(db)
if die != "-":
    st, left = led.storage, [int(nth)]
    real = getattr(st, die)
    def hook(*a, **kw):
        out = real(*a, **kw)
        left[0] -= 1
        if not left[0]:
            os._exit(9)     # as if the process was killed: no rollback, no clean up
        return out
    setattr(st, die, hook)
k = Keeper(led, None)
print("ready", flush=True)
while gate != "-" and not os.path.exists(gate):
    time.sleep(0.001)
try:
    out = k.ingest_apply(arg, approved_by="user", user_answer="ok") if what == "apply" else k.ingest_revert(arg)
    print("DONE", out["batch_id"])
except Exception as exc:
    print("REFUSED", exc)
"""


def child(db, what, arg, die="-", nth=0, gate="-"):
    return subprocess.Popen([sys.executable, "-c", CHILD, str(db), what, arg, die, str(nth), str(gate)],
                            stdout=subprocess.PIPE, text=True, encoding="utf-8",
                            env={**os.environ, "PYTHONIOENCODING": "utf-8"})


def test_a_preview_is_applied_once_by_processes(db, tmp_path):
    gate = tmp_path / "go"
    ps = [child(db, "apply", "preview_a", gate=gate) for _ in range(4)]
    for p in ps:
        assert p.stdout.readline().strip() == "ready"
    gate.touch()
    outs = [p.communicate(timeout=30)[0] for p in ps]
    assert sorted("DONE" in o for o in outs) == [False, False, False, True], outs
    assert all("already applied" in o for o in outs if "DONE" not in o), outs
    ledger = Ledger.open(db)
    assert state(ledger) == ALL
    ledger.close()


@pytest.mark.parametrize("die, nth", [("insert_schema", 1), ("append_event", 3), ("insert_batch", 1)])
def test_a_process_that_dies_while_applying_leaves_nothing(db, die, nth):
    p = child(db, "apply", "preview_a", die, nth)
    p.communicate(timeout=30)
    assert p.returncode == 9
    ledger = Ledger.open(db)
    assert state(ledger) == NOTHING
    out = Keeper(ledger, None).ingest_apply("preview_a", approved_by="user", user_answer="응")  # still possible
    assert out["records"] == RECORDS and state(ledger) == ALL
    ledger.close()


@pytest.mark.parametrize("die, nth", [("append_event", 3), ("mark_batch_reverted", 1)])
def test_a_process_that_dies_while_reverting_leaves_the_batch_whole(db, die, nth):
    ledger = Ledger.open(db)
    k = Keeper(ledger, None)
    batch = k.ingest_apply("preview_a", approved_by="user", user_answer="응")["batch_id"]
    p = child(db, "revert", batch, die, nth)
    p.communicate(timeout=30)
    assert p.returncode == 9
    assert state(ledger) == ALL
    assert k.ingest_revert(batch)["retracted_records"] == RECORDS
    ledger.close()


def test_an_apply_that_fails_half_way_leaves_nothing(led, monkeypatch):
    add_preview(led)
    monkeypatch.setattr(led.storage, "insert_batch", lambda b: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        Keeper(led, None).ingest_apply("preview_a", approved_by="user", user_answer="응")
    assert state(led) == NOTHING
    monkeypatch.undo()
    Keeper(led, None).ingest_apply("preview_a", approved_by="user", user_answer="응")
    assert state(led) == ALL


def test_a_series_batch_is_reverted_once(led):
    led.schemas.register(WEIGHT)
    rows = [{"person": "가상인", "measured_on": f"2026-07-{d:02}", "kg": 70} for d in range(1, 29)]
    batch = ingest(led, "weight", rows, by="a", source="scale").batch_id
    got = together(8, lambda i: revert_batch(led, batch))
    assert len([g for g in got if isinstance(g, dict)]) == 1, got
    assert all("already reverted" in str(g) for g in got if isinstance(g, SeriesError))


def test_the_same_new_record_from_two_sessions_is_stored_once(led):
    led.schemas.register({"name": "company", "version": 1, "description": "A company (fictional).",
                          "fields": {"name": {"type": "string", "description": "Name.", "required": True},
                                     "normalized_name": {"type": "string", "description": "For comparing."}}})
    k = Keeper(led, None)
    got = together(8, lambda i: k.record({"entity_type": "company", "kind": "created",
                                          "payload": {"name": "가상테크"}}, by=f"s{i}").status)
    assert sorted(got) == ["clarify"] * 7 + ["recorded"], got


# ---- a schema change and its approval belong together ---------------------------------------------------------------

def organize(k):
    p = next(p for p in k.propose_schema("task") if p["kind"] == "organize_schema")
    return k.apply_schema_proposal(p["id"], approved_by="user", user_answer="응", descriptions={"tag": "A tag."},
                                   merges={"titel": "title"})


def group(k):
    return k.add_value_group("task", "status", "안 끝난 것", ["open", "waiting"], approved_by="user", user_answer="응")


def new_type(k):
    return k.apply_schema_proposal("type_book_note_v1", approved_by="user", user_answer="응")


def dictionary(k):
    p = next(p for p in k.propose_schema("task") if p["kind"] == "update_dictionary")
    return k.apply_schema_proposal(p["id"], approved_by="user", user_answer="응")


@pytest.mark.parametrize("change", [organize, group, new_type, dictionary])
def test_no_schema_change_without_its_approval_record(led, tmp_path, monkeypatch, change):
    k = Keeper(led, None)
    k.record({"entity_type": "task", "kind": "created", "entity_id": "task_1",
              "payload": {"title": "a", "titel": "a", "tag": "x"}}, by="a")
    k.record({"entity_type": "book_note", "kind": "created", "payload": {"title": "b"},
              "schema_draft": {k_: v for k_, v in NOTE_DRAFT.items() if k_ not in ("name", "version")}}, by="a")
    if change is dictionary:
        group(k)  # organized by the user: from now on the file is only offered
        d = json.loads(json.dumps(TASK))
        d["keywords"] = ["할 일"]
        (tmp_path / "schemas").mkdir()
        (tmp_path / "schemas" / "task.json").write_text(json.dumps(d), encoding="utf-8")
        led.schemas.load_dir(tmp_path / "schemas")

    def look():
        return ({n: led.schemas.get(n).version for n in led.schemas.names()}, len(led.storage.schema_changes()),
                one(led, "SELECT COUNT(*) AS n FROM events"), led.get_entity("task_1").doc)
    before = look()
    monkeypatch.setattr(led.storage, "record_schema_change", lambda c: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        change(k)
    assert look() == before
    monkeypatch.undo()
    change(k)
    assert look()[1] == before[1] + 1


def test_values_that_do_not_fit_leave_the_merges_undone(led):
    k = Keeper(led, None)
    for i, kids in enumerate([1, "two"]):
        k.record({"entity_type": "task", "kind": "created", "entity_id": f"task_{i}",
                  "payload": {"title": "a", "titel": "a", "kids": kids}}, by="a")
    p = next(p for p in k.propose_schema("task") if p["kind"] == "organize_schema")
    p["register_fields"]["kids"]["type"] = "integer"
    import mnemento.keeper.proposals as mod
    real = mod.organize_proposals
    mod.organize_proposals = lambda ledger, *a: [p]
    try:
        with pytest.raises(SchemaDefinitionError, match="do not fit"):
            k.apply_schema_proposal(p["id"], approved_by="user", user_answer="응", descriptions={"kids": "Count."},
                                    merges={"titel": "title"})
    finally:
        mod.organize_proposals = real
    assert one(led, "SELECT COUNT(*) AS n FROM events WHERE kind = 'migrated'") == 0


@pytest.mark.parametrize("change", [organize, group])
def test_one_approval_is_one_schema_change(led, change):
    k = Keeper(led, None)
    k.record({"entity_type": "task", "kind": "created", "payload": {"title": "a", "titel": "a", "tag": "x"}}, by="a")
    got = together(6, lambda i: change(k))
    versions = [g["version"] for g in got if isinstance(g, dict)]
    assert len(led.storage.schema_changes("task")) == len(versions) >= 1
    if change is organize:  # the proposal is gone after the first one
        assert versions == [2] and all("outdated" in str(g) or "StopIteration" in repr(g) for g in got
                                       if not isinstance(g, dict)), got


# ---- a server that runs for weeks -----------------------------------------------------------------------------------------

def test_new_and_changed_schema_files_are_seen_without_a_restart(tmp_path, monkeypatch, capsys):
    d = tmp_path / "schemas"
    d.mkdir()
    (d / "task.json").write_text(json.dumps(TASK), encoding="utf-8")
    monkeypatch.setenv("MNEMENTO_DB", str(tmp_path / "t.db"))
    monkeypatch.setenv("MNEMENTO_SCHEMAS", str(d))
    monkeypatch.setenv("MNEMENTO_LLM", "none")
    k = LazyKeeper(build_keeper)

    def versions():
        return {s["name"]: s["version"] for s in k.list_schemas()}
    assert versions() == {"task": 1}
    (d / "weight.json").write_text(json.dumps(WEIGHT)[:-9], encoding="utf-8")  # still being written
    assert versions() == {"task": 1} and "not read again" in capsys.readouterr().err
    (d / "weight.json").write_text(json.dumps(WEIGHT), encoding="utf-8")
    assert versions() == {"task": 1, "weight": 1}
    v2 = json.loads(json.dumps(TASK)) | {"version": 2, "keywords": ["할 일"]}
    (d / "task.json").write_text(json.dumps(v2), encoding="utf-8")
    assert versions() == {"task": 2, "weight": 1}
    calls = []
    monkeypatch.setattr(type(k.ledger.schemas), "load_dir", lambda *a: calls.append(a))
    versions()
    assert calls == []  # unchanged files are not read again
    k.ledger.close()


# ---- the model ------------------------------------------------------------------------------------------------------------

def test_the_database_is_free_while_the_model_thinks(tmp_path):
    ledger = Ledger.open(tmp_path / "t.db")
    ledger.schemas.register(TASK)
    asked = []

    def answer(data):
        def call(system, prompt):
            other = sqlite3.connect(tmp_path / "t.db", timeout=0)
            other.execute("BEGIN IMMEDIATE")  # fails when the call holds the database
            other.close()
            asked.append(1)
            return data
        return call
    k = Keeper(ledger, ScriptedLLM([answer({"kind": "clarify", "clarify_question": "?"}), answer({"chunks": []}),
                                    answer({"kind": "clarify", "clarify_question": "?"})]))
    k.record_text("가상의 일 하나", by="a")
    k.ingest_preview(text="가상의 일을 했다.")
    try:
        k.ask("가장 오래 걸린 일의 평균은 왜 그래?")
    except Exception:  # noqa: BLE001 — only the moment of the call matters
        pass
    assert len(asked) == 3
    ledger.close()


def test_model_calls_open_no_window_and_are_limited(monkeypatch):
    now, most, flags, lock = [0], [0], set(), threading.Lock()
    ok = json.dumps({"subtype": "success", "structured_output": {"a": 1}})

    def run(cmd, **kw):
        with lock:
            now[0] += 1
            most[0] = max(most[0], now[0])
            flags.add(kw.get("creationflags", 0))
        time.sleep(0.05)
        with lock:
            now[0] -= 1
        return subprocess.CompletedProcess(cmd, 0, ok, "")
    monkeypatch.setattr(llm_mod.subprocess, "run", run)
    adapters = [llm_mod.ClaudeCLIAdapter(executable="claude") for _ in range(3)]
    got = together(18, lambda i: adapters[i % 3].complete_json(system="s", prompt="p", schema={}, stage="x").data)
    assert got == [{"a": 1}] * 18
    assert most[0] == llm_mod.MAX_PARALLEL
    assert flags == {subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0}
