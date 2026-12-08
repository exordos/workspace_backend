# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License").

import asyncio
import datetime
import json
import os
import pathlib
import subprocess
import sys
import urllib.parse
import uuid

import psycopg.rows
import psycopg.sql
import pytest
from restalchemy.common import contexts

from tools import benchmark_history_merge
from workspace.bridges.zulip import history
from workspace.services.messenger_workers import counters
from workspace.tests.integration import conftest, test_zulip_history

incoming = test_zulip_history.incoming


def test_migration_keeps_legacy_job_selection_compatible(db):
    db.execute("""
        SELECT job.*,false AS _recovery FROM zulip_history_accounts job
        UNION ALL
        SELECT job.*,true AS _recovery FROM zulip_history_recovery_accounts job
    """).fetchall()


def test_legacy_history_transaction_still_queues_recounts(incoming):
    _, db, account, *_ = incoming
    test_zulip_history.incoming_tests.apply(
        incoming, test_zulip_history.incoming_tests.event()
    )
    test_zulip_history.incoming_tests.drain()
    with db.transaction():
        db.execute(history.TRANSACTION_SQL)
        db.execute(
            "INSERT INTO messenger_counter_updates(project_id,user_uuid,stream_uuid,topic_uuid) "
            "SELECT project_id,%s,stream_uuid,uuid FROM messenger_topics "
            "WHERE project_id=%s AND provider_identity='42:General'",
            (account["owner_user_uuid"], account["project_id"]),
        )
    assert db.execute(
        "SELECT publish_updates FROM messenger_counter_updates WHERE project_id=%s",
        (account["project_id"],),
    ).fetchall() == [(False,)]


@pytest.mark.parametrize(
    "stop_history_sql",
    [
        "UPDATE m_external_accounts_v2 SET disabled=true WHERE uuid=%s",
        "UPDATE zulip_history_accounts SET finished=true WHERE external_account_uuid=%s",
    ],
    ids=["account-disabled", "completed-by-legacy-worker"],
)
def test_history_releases_pending_recounts_when_import_stops(
    incoming, stop_history_sql
):
    _, db, account, *_ = incoming
    messages = {
        identifier: test_zulip_history.message(identifier) for identifier in (101, 102)
    }
    test_zulip_history.request(db, account)

    async def import_first_page():
        async with test_zulip_history.worker(incoming, messages, batch_size=1) as (
            service,
            _,
        ):
            await service.step(await test_zulip_history.job(service, account))
            await service.step(await test_zulip_history.job(service, account))

    asyncio.run(import_first_page())
    assert db.execute(
        "SELECT count(*) FROM messenger_counter_updates WHERE project_id=%s",
        (account["project_id"],),
    ).fetchone() == (0,)
    db.execute(stop_history_sql, (account["uuid"],))

    async def resume():
        async with test_zulip_history.worker(incoming, messages, batch_size=1) as (
            service,
            calls,
        ):
            await test_zulip_history.drain(service, account)
            assert calls == []

    asyncio.run(resume())
    test_zulip_history.incoming_tests.drain()
    assert db.execute(
        "SELECT unread_count FROM messenger_stream_bindings WHERE project_id=%s AND user_uuid=%s",
        (account["project_id"], account["owner_user_uuid"]),
    ).fetchone() == (1,)


def test_history_move_recounts_other_members_of_the_old_topic(incoming):
    _, db, account, *_ = incoming
    live = test_zulip_history.incoming_tests
    linked, peer = live.peer_account(incoming)
    original = live.event(identifier=101)
    original["message"]["subject"] = "Source"
    try:
        live.apply(incoming, original)
        live.apply(peer, original)
        live.drain()
        peer_scope = (account["project_id"], peer[2]["owner_user_uuid"])
        count = (
            "SELECT b.unread_count FROM messenger_user_topic_bindings b "
            "JOIN messenger_topics t ON (t.project_id,t.uuid)=(b.project_id,b.topic_uuid) "
            "WHERE b.project_id=%s AND b.user_uuid=%s AND t.name='Source'"
        )
        assert db.execute(count, peer_scope).fetchone() == (1,)

        test_zulip_history.request(db, account)
        messages = {
            101: test_zulip_history.message(101, stream_id=43, subject="Destination")
        }

        async def import_move():
            async with test_zulip_history.worker(incoming, messages) as (service, _):
                await test_zulip_history.drain(service, account)

        asyncio.run(import_move())
        live.drain()
        assert db.execute(count, peer_scope).fetchone() == (0,)
    finally:
        linked.delete()


@pytest.mark.parametrize("later_live_update", [False, True])
def test_history_completion_keeps_live_queue_order_and_advances_revision(
    incoming, later_live_update
):
    _, db, account, *_ = incoming
    live = test_zulip_history.incoming_tests
    old_live = live.event(identifier=201)
    new_live = live.event(identifier=202)
    old_live["message"]["subject"] = "First"
    new_live["message"]["subject"] = "Second"
    live.apply(incoming, old_live, new_live)
    live.drain()
    scope = (account["project_id"], account["owner_user_uuid"])
    db.execute(
        "INSERT INTO messenger_counter_updates(project_id,user_uuid,stream_uuid,topic_uuid,publish_updates) "
        "SELECT t.project_id,%s,t.stream_uuid,t.uuid,true FROM messenger_topics t "
        "WHERE t.project_id=%s AND t.name IN ('First','Second') ORDER BY t.uuid DESC",
        (scope[1], scope[0]),
    )
    revisions = """
        SELECT t.name,q.revision FROM messenger_counter_updates q
        JOIN messenger_topics t ON (t.project_id,t.uuid)=(q.project_id,q.topic_uuid)
        WHERE q.project_id=%s AND q.user_uuid=%s AND t.name IN ('First','Second')
    """
    before = dict(db.execute(revisions, scope).fetchall())
    first, second = sorted(before, key=before.__getitem__)

    test_zulip_history.request(db, account)
    messages = {101: test_zulip_history.message(101, subject=first)}

    async def import_history():
        async with test_zulip_history.worker(incoming, messages) as (service, _):
            await test_zulip_history.drain(service, account)

    asyncio.run(import_history())
    after = dict(db.execute(revisions, scope).fetchall())
    assert after[first] > before[second]
    assert (
        db.execute(
            "DELETE FROM messenger_counter_updates WHERE project_id=%s AND revision=%s RETURNING revision",
            (scope[0], before[first]),
        ).fetchall()
        == []
    )
    remaining = [(second, before[second])]
    if later_live_update:
        message = live.event(identifier=203)
        message["message"]["subject"] = first
        live.apply(incoming, message)
        newest = dict(db.execute(revisions, scope).fetchall())[first]
        assert newest > after[first]
        remaining = [(first, newest)]
    with contexts.Context().session_manager() as session:
        assert counters.process_pending(session) == 1
    assert db.execute(revisions, scope).fetchall() == remaining


def test_history_page_does_not_replace_an_existing_live_recount(incoming):
    _, db, account, *_ = incoming
    live = test_zulip_history.incoming_tests.event(identifier=200)
    live["message"]["subject"] = "Shared"
    test_zulip_history.incoming_tests.apply(incoming, live)
    pending = """
        SELECT q.revision,q.next_retry_at FROM messenger_counter_updates q
        JOIN messenger_topics t ON (t.project_id,t.uuid)=(q.project_id,q.topic_uuid)
        WHERE q.project_id=%s AND q.user_uuid=%s AND q.publish_updates AND t.name='Shared'
    """
    scope = (account["project_id"], account["owner_user_uuid"])
    live_row = db.execute(pending, scope).fetchall()
    assert len(live_row) == 1

    messages = {
        101: test_zulip_history.message(101, subject="Shared", flags=[]),
        102: test_zulip_history.message(102, subject="Shared", flags=[]),
    }
    test_zulip_history.request(db, account)

    async def import_first_page():
        async with test_zulip_history.worker(incoming, messages, batch_size=1) as (
            service,
            _,
        ):
            await service.step(await test_zulip_history.job(service, account))
            await service.step(await test_zulip_history.job(service, account))
            assert not (await test_zulip_history.job(service, account))["finished"]

    asyncio.run(import_first_page())
    assert db.execute(pending, scope).fetchall() == live_row

    test_zulip_history.incoming_tests.drain()
    assert db.execute(
        "SELECT unread_count FROM messenger_stream_bindings WHERE project_id=%s AND user_uuid=%s",
        scope,
    ).fetchone() == (2,)


@pytest.mark.parametrize("recovery", [False, True])
def test_history_defers_recounts_across_pages_while_live_counters_update(
    incoming, recovery
):
    _, db, account, *_ = incoming
    messages = {
        101: test_zulip_history.message(101, subject="History", flags=[]),
        102: test_zulip_history.message(102, subject="History", flags=[]),
        103: test_zulip_history.message(103, subject="Mixed", flags=[]),
    }
    test_zulip_history.request(db, account)
    if recovery:
        db.execute(
            "UPDATE zulip_history_accounts SET finished=true,registration=NULL "
            "WHERE external_account_uuid=%s",
            (account["uuid"],),
        )
        db.execute(
            history.RENEW_SQL,
            (
                account["uuid"],
                account["project_id"],
                account["provider_uuid"],
                datetime.datetime.now(datetime.timezone.utc),
                1000000,
                1000001,
                "{}",
                None,
            ),
        )

    def counts():
        return dict(
            db.execute(
                "SELECT t.name,b.unread_count FROM messenger_user_topic_bindings b "
                "JOIN messenger_topics t ON (t.project_id,t.uuid)=(b.project_id,b.topic_uuid) "
                "WHERE b.project_id=%s AND b.user_uuid=%s AND t.name IN ('History','Live','Mixed')",
                (account["project_id"], account["owner_user_uuid"]),
            ).fetchall()
        )

    async def import_first_page():
        async with test_zulip_history.worker(incoming, messages, batch_size=2) as (
            service,
            _,
        ):
            await service.step(await test_zulip_history.job(service, account))
            await service.step(await test_zulip_history.job(service, account))
            assert not (await test_zulip_history.job(service, account))["finished"]

    asyncio.run(import_first_page())
    assert db.execute(
        "SELECT count(*) FROM messenger_counter_updates q "
        "JOIN messenger_topics t ON (t.project_id,t.uuid)=(q.project_id,q.topic_uuid) "
        "WHERE q.project_id=%s AND q.user_uuid=%s AND t.name IN ('History','Mixed')",
        (account["project_id"], account["owner_user_uuid"]),
    ).fetchone() == (0,)
    test_zulip_history.incoming_tests.drain()
    assert counts() == {"History": 0, "Mixed": 0}

    live = test_zulip_history.incoming_tests.event(identifier=104)
    live["message"]["subject"] = "Mixed"
    test_zulip_history.incoming_tests.apply(incoming, live)
    test_zulip_history.incoming_tests.drain()
    assert counts() == {"History": 0, "Mixed": 2}

    test_zulip_history.incoming_tests.apply(
        incoming,
        {
            "type": "update_message_flags",
            "op": "add",
            "flag": "read",
            "messages": [103],
        },
    )
    test_zulip_history.incoming_tests.drain()
    assert counts() == {"History": 0, "Mixed": 1}
    live_events = test_zulip_history.incoming_tests.client_events(incoming)

    async def finish_after_restart():
        async with test_zulip_history.worker(incoming, messages, batch_size=2) as (
            service,
            _,
        ):
            await test_zulip_history.drain(service, account)

    asyncio.run(finish_after_restart())
    test_zulip_history.incoming_tests.drain()
    assert counts() == {"History": 2, "Mixed": 1}
    assert test_zulip_history.incoming_tests.client_events(incoming) == live_events

    # A quiet, ready counter must still yield to a queued live scope.
    db.execute(
        "INSERT INTO messenger_counter_updates(project_id,user_uuid,stream_uuid,topic_uuid,publish_updates) "
        "SELECT t.project_id,%s,t.stream_uuid,t.uuid,false FROM messenger_topics t "
        "WHERE t.project_id=%s AND t.name='History'",
        (account["owner_user_uuid"], account["project_id"]),
    )
    another = test_zulip_history.incoming_tests.event(identifier=105)
    another["message"]["subject"] = "Live"
    test_zulip_history.incoming_tests.apply(incoming, another)
    with contexts.Context().session_manager() as session:
        assert counters.process_pending(session) == 1
    assert counts() == {"History": 2, "Live": 1, "Mixed": 1}


def test_history_imports_final_flags_without_enqueuing_provider_repairs(incoming):
    api, db, account, *_ = incoming
    messages = {
        101: test_zulip_history.message(101, flags=["read"]),
        102: test_zulip_history.message(102, flags=["starred"]),
        103: test_zulip_history.message(103, "@**Viewer|7**", flags=["read"]),
    }
    test_zulip_history.request(db, account)

    async def run():
        async with test_zulip_history.worker(incoming, messages) as (service, _):
            await test_zulip_history.drain(service, account)

    asyncio.run(run())
    rows = api.get("/v1/messenger/messages/").json()
    actual = {
        row["provider_identity"]: (row["read"], row["starred"], row["mentioned"])
        for row in rows
    }
    assert actual == {
        "101": (True, False, False),
        "102": (False, True, False),
        "103": (True, False, True),
    }
    assert db.execute(
        "SELECT count(*) FROM bridge_zulip_v5_flag_changes WHERE project_id=%s",
        (account["project_id"],),
    ).fetchone() == (0,)
    # The empty-subject container and an explicit General topic are distinct.
    # Both counter scopes must stay silent during historical initialization.
    assert db.execute(
        "SELECT topic.provider_identity,topic.name,pending.publish_updates "
        "FROM messenger_counter_updates pending JOIN messenger_topics topic "
        "ON topic.project_id=pending.project_id AND topic.uuid=pending.topic_uuid "
        "WHERE pending.project_id=%s ORDER BY topic.provider_identity",
        (account["project_id"],),
    ).fetchall() == [("42:", "General", False), ("42:General", "General", False)]

    # The transaction-local history path must not suppress realtime defaults.
    test_zulip_history.incoming_tests.apply(
        incoming, test_zulip_history.incoming_tests.event(identifier=104)
    )
    assert db.execute(
        "SELECT count(*) FROM bridge_zulip_v5_flag_changes WHERE project_id=%s",
        (account["project_id"],),
    ).fetchone() == (1,)


def test_history_keeps_existing_provider_repairs_and_personal_pins(incoming):
    api, db, account, *_ = incoming
    test_zulip_history.incoming_tests.apply(
        incoming, test_zulip_history.incoming_tests.event(identifier=101)
    )
    repair = db.execute(
        "SELECT state_uuid,revision FROM bridge_zulip_v5_flag_changes WHERE project_id=%s",
        (account["project_id"],),
    ).fetchall()
    assert len(repair) == 1
    db.execute(
        "INSERT INTO messenger_user_message_pins(project_id,user_uuid,placement_uuid,stream_uuid,topic_uuid) "
        "SELECT binding.project_id,binding.user_uuid,placement.uuid,placement.stream_uuid,placement.topic_uuid "
        "FROM messenger_user_message_bindings binding JOIN messenger_message_placements placement "
        "ON (placement.project_id,placement.uuid)=(binding.project_id,binding.placement_uuid) "
        "WHERE binding.project_id=%s",
        (account["project_id"],),
    )
    messages = {
        101: test_zulip_history.message(101, flags=["read", "starred"]),
        102: test_zulip_history.message(102, flags=[]),
    }
    test_zulip_history.request(db, account)

    async def run():
        async with test_zulip_history.worker(incoming, messages) as (service, _):
            await test_zulip_history.drain(service, account)

    asyncio.run(run())
    assert (
        db.execute(
            "SELECT state_uuid,revision FROM bridge_zulip_v5_flag_changes WHERE project_id=%s",
            (account["project_id"],),
        ).fetchall()
        == repair
    )
    rows = {
        row["provider_identity"]: row
        for row in api.get("/v1/messenger/messages/").json()
    }
    assert rows["101"]["read"] and rows["101"]["starred"] and rows["101"]["pinned"]
    assert not rows["102"]["read"] and not rows["102"]["pinned"]


def test_history_merge_matches_previous_initializer(incoming):
    options = json.loads(os.environ.get("WORKSPACE_HISTORY_MERGE_BENCHMARK", "{}"))
    result = asyncio.run(
        benchmark_history_merge.compare(
            incoming,
            rows=options.get("rows", [0]),
            messages=options.get("messages", 32),
            repeats=options.get("repeats", 1),
        )
    )
    for row in result["results"]:
        assert all(
            sample["queued_repairs"] == result["messages"]
            for sample in row["baseline"]["samples"]
        )
        assert all(
            sample["queued_repairs"] == 0 for sample in row["candidate"]["samples"]
        )
        assert all(
            sample["operations"]["delete.messenger_user_message_unreads"]["rows"] == 0
            for sample in row["candidate"]["samples"]
        )
    if "output" in options:
        pathlib.Path(options["output"]).write_text(json.dumps(result, indent=2) + "\n")


def test_history_initializer_migration_round_trip(db):
    module = benchmark_history_merge.migration()
    with db.cursor(row_factory=psycopg.rows.dict_row) as connection:
        candidate = connection.execute(module.FUNCTION_SQL).fetchone()["definition"]
        try:
            module.migration_step.downgrade(connection)
            previous = connection.execute(module.FUNCTION_SQL).fetchone()["definition"]
            assert module.HISTORY_GUARD not in previous
            module.migration_step.upgrade(connection)
            assert (
                connection.execute(module.FUNCTION_SQL).fetchone()["definition"]
                == candidate
            )
        finally:
            connection.execute(candidate)


@pytest.mark.parametrize("query_override", [False, True])
@pytest.mark.parametrize("configured_override", [False, True])
def test_benchmark_preserves_the_maintenance_database(
    _database, tmp_path, query_override, configured_override
):
    name = "cassi_benchmark_maintenance_" + uuid.uuid4().hex
    configured = urllib.parse.urlsplit(conftest.TEST_DB_URL)
    query = dict(urllib.parse.parse_qsl(configured.query, keep_blank_values=True))
    if configured_override:
        query.setdefault("dbname", configured.path.lstrip("/"))
    configured = configured._replace(
        query=urllib.parse.urlencode(query, quote_via=urllib.parse.quote)
    )
    with psycopg.connect(configured.geturl(), autocommit=True) as admin:
        admin.execute(
            psycopg.sql.SQL("CREATE DATABASE {} TEMPLATE template0").format(
                psycopg.sql.Identifier(name)
            )
        )
        try:
            query = dict(
                urllib.parse.parse_qsl(configured.query, keep_blank_values=True)
            )
            query.pop("dbname", None)
            parts = configured._replace(
                path="/" + name,
                query=urllib.parse.urlencode(query, quote_via=urllib.parse.quote),
            )
            if query_override:
                query = dict(urllib.parse.parse_qsl(parts.query))
                query["dbname"] = name
                parts = parts._replace(
                    query=urllib.parse.urlencode(query, quote_via=urllib.parse.quote)
                )
            url = parts.geturl()
            with psycopg.connect(url, autocommit=True) as connection:
                # Check the real endpoint before writing even a sentinel row.
                assert connection.info.dbname == name
                connection.execute("CREATE TABLE benchmark_sentinel(value int)")
                connection.execute("INSERT INTO benchmark_sentinel VALUES(42)")
                output = tmp_path / "benchmark.json"
                result = subprocess.run(
                    [
                        sys.executable,
                        "-m",
                        "tools.benchmark_history_merge",
                        "--rows",
                        "0",
                        "--messages",
                        "8",
                        "--repeats",
                        "1",
                        "--output",
                        str(output),
                    ],
                    cwd=conftest.REPO_ROOT,
                    env={**os.environ, "WORKSPACE_TEST_DB_URL": url},
                    capture_output=True,
                    text=True,
                    timeout=45,
                )
                assert result.returncode == 0, result.stdout + result.stderr
                assert connection.execute(
                    "SELECT value FROM benchmark_sentinel"
                ).fetchone() == (42,)
                assert json.loads(output.read_text())["messages"] == 8
        finally:
            admin.execute(
                psycopg.sql.SQL("DROP DATABASE {}").format(psycopg.sql.Identifier(name))
            )
