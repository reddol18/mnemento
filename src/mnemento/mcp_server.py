"""MCP server exposing the Keeper (MCP Python SDK v2, `MCPServer`).

Configuration (environment variables):
  MNEMENTO_DB       SQLite file (default: ~/.mnemento/mnemento.db)
  MNEMENTO_SCHEMAS  directory of schema definitions to register at start (default: ./schemas of
                    this repository, if present)
  MNEMENTO_LLM      "claude-cli" (default) or "none" (fast path + structured queries only)
  MNEMENTO_MODEL    model alias for the LLM adapter (default: sonnet — ADR-0029 measurements)
  MNEMENTO_EFFORT   CLI effort level (low|medium|high...; default: CLI default)
  MNEMENTO_THINKING_TOKENS  thinking budget for the LLM (0 disables thinking)
  MNEMENTO_TZ       user time zone (default: Asia/Seoul)
  MNEMENTO_QUERY_LOG  off | on (default) | <max rows> — local log of every question (ADR-0015)
  MNEMENTO_CLAUDE   the `claude` program to call (default: the one on PATH)

This module serves one session over stdio; shared.py serves all sessions of a user over HTTP (ADR-0032).
"""

from __future__ import annotations

import os
import sqlite3
import sys
from functools import wraps
from pathlib import Path
from typing import Any

from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError

from .errors import MnementoError
from .keeper import ClaudeCLIAdapter, Keeper
from .ledger import Ledger
from .timeutil import DEFAULT_TZ

_REPO_SCHEMAS = Path(__file__).resolve().parents[2] / "schemas"

INSTRUCTIONS = """Mnemento is a shared, structured record book. Use it instead of memory files for facts.
- query: ask in natural language (or pass a QuerySpec). Answers carry evidence (record ids) and warnings,
  including how many records lack a field the question uses.
- record: write a fact, either structured (record type + fields) or as a short text. Fields and values the
  dictionary does not know yet are stored as given and can be queried right away (unregistered "drafts").
  If the Keeper is unsure which record is meant (several matches, an unknown or similar company name, a
  contradiction with the current state), it stores nothing and returns "clarify" with options: ask the user,
  then call record again. A reply may also carry `questions` ("is applicant_count the same as applicants?").
- A new kind of record: record it as usual with a new entity_type plus schema_draft (your suggested schema); it
  is stored at once and the user approves the type later (apply_schema_proposal).
- list_schemas shows the registered fields and the drafts. Organizing drafts (descriptions, labels, indexes,
  merging look-alike names) is done with propose_schema and then apply_schema_proposal — the latter only after
  the user explicitly agrees.
- ingest_preview -> (user agrees) -> ingest_apply: turn mixed notes into records with evidence, as one batch that
  ingest_revert undoes.
- record_series: measurements over time (types of kind "series", e.g. a daily weight) go in batches; a batch
  can be undone with revert_series_batch. Ask about them with query like any other record.
- query_log looks back at earlier questions: the SQL that answered them, warnings, errors, and questions whose
  interpretation changed between askings (diverging). It is kept in the local database only."""


RUNNING: set[object] = set()  # tool calls in progress (the shared server lets them finish before it stops)


def _int_env(name: str) -> int | None:
    v = os.environ.get(name)
    return int(v) if v not in (None, "") else None


def _client_name(ctx: Context | None) -> str | None:
    try:
        info = ctx.request_context.session.client_params.client_info  # type: ignore[union-attr]
        return f"{info.name}/{info.version}" if getattr(info, "version", None) else info.name
    except Exception:  # noqa: BLE001 — no request context, or the client did not say
        request = _http_request(ctx)  # the shared server keeps no sessions: only the request itself says who asks
        return (request.headers.get("user-agent") or "").split(" ")[0][:80] or None if request is not None else None


def _http_request(ctx: Context | None) -> Any:
    """None on stdio."""
    try:
        return ctx.request_context.request  # type: ignore[union-attr]
    except Exception:  # noqa: BLE001 — called without a request
        return None


def _schema_dir() -> str:
    return os.environ.get("MNEMENTO_SCHEMAS") or (str(_REPO_SCHEMAS) if _REPO_SCHEMAS.is_dir() else "")


def _schema_files() -> list[tuple[str, int, int]]:
    """Changes when a schema file is added, removed or written."""
    try:
        with os.scandir(_schema_dir() or os.devnull) as files:
            return sorted((f.name, f.stat().st_mtime_ns, f.stat().st_size) for f in files if f.name.endswith(".json"))
    except OSError:
        return []


def build_keeper() -> Keeper:
    db = os.environ.get("MNEMENTO_DB") or str(Path.home() / ".mnemento" / "mnemento.db")
    tz = os.environ.get("MNEMENTO_TZ", DEFAULT_TZ)
    ledger = Ledger.open(db, tz=tz)
    if schema_dir := _schema_dir():
        ledger.schemas.load_dir(schema_dir)
        for note in ledger.schemas.load_notes:  # stdout carries the MCP protocol
            print(f"mnemento: {note}", file=sys.stderr)
    llm = None
    if os.environ.get("MNEMENTO_LLM", "claude-cli") == "claude-cli":
        llm = ClaudeCLIAdapter(model=os.environ.get("MNEMENTO_MODEL", "sonnet"),
                               effort=os.environ.get("MNEMENTO_EFFORT") or None,
                               max_thinking_tokens=_int_env("MNEMENTO_THINKING_TOKENS"),
                               executable=os.environ.get("MNEMENTO_CLAUDE") or None)
    return Keeper(ledger, llm)


def create_server(keeper: Keeper) -> MCPServer:
    # subscriptions: nothing here ever changes the tool list, and an open stream would make a restart visible
    mcp = MCPServer("mnemento", instructions=INSTRUCTIONS, version="0.1.0", subscriptions=False)

    def tool(fn):
        @wraps(fn)
        def call(*args, **kwargs):
            me = object()
            RUNNING.add(me)
            try:
                return fn(*args, **kwargs)
            finally:
                RUNNING.discard(me)
        return mcp.tool()(call)

    @tool
    def query(question: str, spec: dict[str, Any] | None = None, narrate: bool = False,
              by: str | None = None, ctx: Context | None = None) -> dict[str, Any]:
        """Answer a question from the record book with evidence.

        question: natural-language question (e.g. "10/2 사람인 지원 몇 곳?").
        spec: optional structured QuerySpec; when given, no LLM is used.
        narrate: also write a prose answer with the LLM (it only sees aggregates).
        by: your agent name (optional; kept in the local query log).
        """
        return keeper.ask(question, spec=spec, narrate=narrate, caller=by or _client_name(ctx)).to_dict()

    @tool
    def query_log(view: str = "recent", n: int = 20, since: str | None = None,
                  path: str | None = None) -> dict[str, Any]:
        """Look back at earlier questions: interpretation, QuerySpec, SQL and parameters, result count,
        evidence ids, warnings, stage times, tokens and cost.

        view: recent (last n) | warnings (answers that carried warnings) | errors |
              diverging (the same question pattern answered with different SQL — the interpretation moved) |
              path (only questions answered by `path`: fast | cache | llm | structured | entity | none) |
              empty (answers that found nothing — check whether the reading was wrong; with `path`, e.g.
              cache, only those).
        since: only entries asked at or after this time (ISO 8601).
        """
        try:
            return keeper.query_log(view, n=n, since=since, path=path)
        except ValueError as exc:
            raise ToolError(str(exc)) from exc

    @tool
    def purge_query_log(before: str | None = None) -> dict[str, Any]:
        """Delete query log entries asked before `before` (ISO 8601), or all of them when omitted.
        Only when the user asks for it. Recorded facts are not touched."""
        return {"deleted": keeper.purge_query_log(before)}

    @tool
    def record(
        by: str,
        entity_type: str | None = None,
        kind: str | None = None,
        payload: dict[str, Any] | None = None,
        entity_id: str | None = None,
        match: dict[str, Any] | None = None,
        at: str | None = None,
        at_precision: str = "time",
        text: str | None = None,
        evidence: str | None = None,
        schema_draft: dict[str, Any] | None = None,
        new_type: bool = False,
    ) -> dict[str, Any]:
        """Record a fact. Either structured or free text.

        Structured: entity_type + kind (created | updated | status_changed | corrected | retracted)
        + payload, and the target by entity_id or match (field values, e.g. {"platform": "saramin",
        "posting_id": "10000001"}). Reference fields may hold a name (e.g. a company name).
        Free text: text="사람인 10000001 가상테크 열람" — the Keeper structures it.
        at: when it happened (ISO 8601 with offset); defaults to now. at_precision: time | date (only the
        day is known) | unknown. by: your agent name.
        evidence: why you believe it (quote, mail subject...).
        Fields or values the dictionary does not know are stored as given (drafts, queryable at once); the
        reply lists them under `drafts` and may ask under `questions` whether a new name means an existing one.
        New kind of record (entity_type not in list_schemas, kind created): it is stored at once under a new draft
        type. Send schema_draft with it — the schema you suggest: {"description", "keywords", "fields": {name:
        {"type", "description", "enum", "labels", "required", "indexed", "format"}}}; you know best what each field
        means now. The reply carries a proposal under `proposals`: ask the user, and on their yes call
        apply_schema_proposal. If the name looks like an existing type you are asked first (new_type=true confirms).
        Returns status:
          recorded — stored (check `drafts` and `questions`);
          clarify  — nothing stored: the target is ambiguous (several matches), a referenced name (e.g. a
                     company) is unknown or only similar, the record looks like a duplicate, or it contradicts
                     the current state; ask the user and call again;
          rejected — nothing stored: a registered field is violated (required field missing, wrong type, bad
                     date) or the target was looked up by an unregistered field;
          error    — free text could not be structured (no LLM configured or the call failed).
        """
        if text:
            return keeper.record_text(text, by=by, evidence=evidence).to_dict()
        if not entity_type or not kind:
            raise ToolError("give either text, or entity_type and kind")
        req = {"entity_type": entity_type, "kind": kind, "payload": payload or {},
               "entity_id": entity_id, "match": match or {}, "at": at, "at_precision": at_precision,
               "schema_draft": schema_draft, "new_type": new_type or None}
        return keeper.record({k: v for k, v in req.items() if v is not None}, by=by, evidence=evidence).to_dict()

    @tool
    def record_series(by: str, entity_type: str, points: list[dict[str, Any]], source: str) -> dict[str, Any]:
        """Record measurements over time for a series type (list_schemas shows kind "series", its key fields,
        time field and measures), e.g. [{"person": "A", "measured_on": "2026-07-01", "kg": 70.2}].

        One call = one batch, all or nothing: if any point is invalid nothing is stored and `rejected` says why.
        A point whose key and time are already stored is updated (the batch keeps the previous values).
        source: where the values come from (file, app, "user said"). by: your agent name.
        Returns batch_id and counts (inserted / updated / unchanged); revert_series_batch(batch_id) undoes it.
        """
        try:
            return keeper.record_series(entity_type, points, by=by, source=source)
        except Exception as exc:  # SeriesError, unknown type
            raise ToolError(str(exc)) from exc

    @tool
    def revert_series_batch(batch_id: str) -> dict[str, Any]:
        """Undo a whole series batch: its new points are removed, updated points get their previous values.
        Refused when a later batch changed the same points (revert that one first). Only when the user asks."""
        try:
            return keeper.revert_series_batch(batch_id)
        except Exception as exc:
            raise ToolError(str(exc)) from exc

    @tool
    def ingest_preview(text: str | None = None, path: str | None = None, source: str = "text",
                       exclude: list[str] | None = None, ctx: Context | None = None) -> dict[str, Any]:
        """Turn notes that mix facts with rules and prose (e.g. a memory folder) into records — PREVIEW ONLY,
        nothing is written. Give `text`, or the full `path` (a file, or a folder of .md/.txt files; `exclude` skips
        file names). The preview lists, per chunk, whether it holds data; the records found (each value checked
        against a quote from the text — values without evidence are dropped and listed); facts repeated in
        several places merged; conflicting repeats; facts already recorded; new record types with a suggested
        schema; and the chunks kept only as notes. Show the user `summary`, the ambiguous list and the conflicts,
        then ingest_apply with their answer. Costs LLM calls (about one per 15 chunks per stage)."""
        if path and not Path(path).is_absolute() and _http_request(ctx) is not None:
            raise ToolError("give the full path: this server is shared and does not know the folder you are in")
        try:
            return keeper.ingest_preview(text=text, path=path, source=source, exclude=exclude)
        except Exception as exc:  # IngestError, ValueError, OSError
            raise ToolError(str(exc)) from exc

    @tool
    def ingest_apply(preview_id: str, approved_by: str, user_answer: str) -> dict[str, Any]:
        """Write exactly one preview as one ingest batch — ONLY after the user agreed to that preview. New entity
        types become draft types (approve them later with apply_schema_proposal). Returns batch_id."""
        try:
            return keeper.ingest_apply(preview_id, approved_by=approved_by, user_answer=user_answer)
        except Exception as exc:
            raise ToolError(str(exc)) from exc

    @tool
    def ingest_revert(batch_id: str) -> dict[str, Any]:
        """Undo one ingest batch: its records are retracted (history kept) and its series points reverted.
        Only when the user asks."""
        try:
            return keeper.ingest_revert(batch_id)
        except Exception as exc:
            raise ToolError(str(exc)) from exc

    @tool
    def get_entity(entity_id: str) -> dict[str, Any]:
        """Current state of one record (after corrections/retractions)."""
        e = keeper.get_entity(entity_id)
        if e is None:
            raise ToolError(f"no such record: {entity_id}")
        return e

    @tool
    def history(entity_id: str) -> dict[str, Any]:
        """Every event of one record, including corrections and retractions, in recording order."""
        events = keeper.history(entity_id)
        if not events:
            raise ToolError(f"no such record: {entity_id}")
        return {"entity_id": entity_id, "events": events}

    @tool
    def list_schemas(name: str | None = None) -> dict[str, Any]:
        """Record types with their fields, descriptions and allowed values, plus drafts (unregistered fields
        and values already in use) and the history of organize approvals."""
        return {"schemas": keeper.list_schemas(name)}

    @tool
    def apply_schema_proposal(
        proposal_id: str,
        approved_by: str,
        user_answer: str,
        descriptions: dict[str, str] | None = None,
        labels: dict[str, dict[str, list[str]]] | None = None,
        merges: dict[str, str] | None = None,
        index: list[str] | None = None,
        type_description: str | None = None,
        items: list[str] | None = None,
    ) -> dict[str, Any]:
        """Organize unregistered (draft) fields and values, register a new record type (proposal id type_...), or take
        the repository's dictionary improvements into an organized type (dict_...) — ONLY with the user's explicit
        consent.

        Never call this on your own initiative. First show the user the proposal from propose_schema (its
        `question`), ask whether to apply it, and call this only after they answer yes. Pass who approved
        (approved_by) and the user's own words (user_answer); both are kept in the schema history.
        descriptions: {field: description} for every field being registered (required).
        labels: {field: {value: [natural-language names]}} for every new enum value (required, e.g.
        {"platform": {"remember": ["리멤버"]}}).
        merges: {draft_field: target_field} to fold look-alike names together (values move with history kept).
        index: fields to index. type_description: a new type's description, if its proposal has none.
        items (dict_... only): the item keys the user picked; default: the proposal's additive items. Items left out
        are not offered again for the same file.
        The data itself was already stored when it was written; this only organizes it.
        """
        try:
            return keeper.apply_schema_proposal(proposal_id, approved_by=approved_by, user_answer=user_answer,
                                                descriptions=descriptions, labels=labels, merges=merges, index=index,
                                                type_description=type_description, items=items)
        except Exception as exc:  # SchemaDefinitionError, BreakingSchemaChangeError
            raise ToolError(str(exc)) from exc

    @tool
    def add_value_group(entity_type: str, field: str, phrase: str, values: list[str], approved_by: str,
                        user_answer: str) -> dict[str, Any]:
        """Teach the dictionary that one phrase means several allowed values of an enum field, e.g. "주시 중" =
        watching + observe_only, so questions using the phrase count all of them. ONLY with the user's explicit
        consent: suggest it, ask, and call this after they agree (approved_by and their words are recorded)."""
        try:
            return keeper.add_value_group(entity_type, field, phrase, values, approved_by=approved_by,
                                          user_answer=user_answer)
        except Exception as exc:
            raise ToolError(str(exc)) from exc

    @tool
    def propose_schema(entity_type: str | None = None, samples: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        """Schema proposals (never applied automatically).

        Without samples: how to organize drafts — fields and enum values that records already use but the
        dictionary has not registered (they are stored and queryable; organizing adds descriptions, labels,
        indexes, and merges look-alike names). Ask the user before apply_schema_proposal.
        With samples and a new entity_type: a first schema draft for a new kind of record.
        """
        try:
            return {"proposals": keeper.propose_schema(entity_type, samples)}
        except ValueError as exc:
            raise ToolError(str(exc)) from exc

    return mcp


class LazyKeeper:
    """Builds the Keeper on the first tool call, not before the MCP handshake: opening the database and loading the
    schema files can wait on another writer, and a client gives up on a server that does not answer in time
    (CONNECT_TIMEOUT seen 2026-10-12). The build time goes to stderr.

    Before every later call it looks whether the schema files changed, so a server that runs for weeks sees new ones."""

    def __init__(self, factory=build_keeper):
        import threading

        self._factory = factory
        self._keeper: Keeper | None = None
        self._files: list[tuple[str, int, int]] = []
        self._lock = threading.Lock()

    def _get(self) -> Keeper:
        with self._lock:
            files = _schema_files()
            if self._keeper is None:
                import time

                t0 = time.perf_counter()
                self._keeper = self._factory()
                print(f"mnemento: ready in {time.perf_counter() - t0:.2f}s", file=sys.stderr)
            elif files != self._files:
                try:
                    self._keeper.ledger.schemas.load_dir(_schema_dir())
                except (ValueError, MnementoError) as exc:  # e.g. still being written: seen again when it changes
                    print(f"mnemento: schema files not read again: {type(exc).__name__}", file=sys.stderr)
                except sqlite3.OperationalError:  # another process is writing: at the next call
                    return self._keeper
            self._files = files
            return self._keeper

    def __getattr__(self, name: str):
        return getattr(self._get(), name)


def main() -> None:
    create_server(LazyKeeper()).run("stdio")  # type: ignore[arg-type]


if __name__ == "__main__":
    main()
