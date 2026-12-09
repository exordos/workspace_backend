# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License").

"""One asyncio sender process; SQL intents are the durable source of work."""

import asyncio
import contextlib
import functools
import json
import logging
import math
import re
import signal
import socket
import typing

import aiohttp
import psycopg
import yarl
from psycopg import abc as pg_abc
from psycopg import conninfo, rows
from psycopg.types import json as pg_json

from workspace.bridges.zulip import outgoing_operations
from workspace.bridges.zulip import signed_uploads
from workspace.common import database


LOG = logging.getLogger(__name__)
TCP_KEEPALIVE_IDLE = 10
TCP_KEEPALIVE_INTERVAL = 5
TCP_KEEPALIVE_COUNT = 3

SELECT_READY_INTENTS_SQL = """
    SELECT intent.*
    FROM zulip_outgoing_intents intent
    WHERE status IN ('new', 'checking')
      AND next_attempt_at <= now()
      AND NOT (id = ANY(%s::bigint[]))
      AND NOT EXISTS (
          SELECT 1
          FROM zulip_outgoing_intents earlier
          WHERE (
              earlier.ordering_key = intent.ordering_key
              OR (
                  earlier.entity_type = intent.entity_type
                  AND earlier.entity_uuid = intent.entity_uuid
              )
          )
            AND earlier.id < intent.id
            AND earlier.status IN ('new', 'checking')
      )
    ORDER BY next_attempt_at, id
    LIMIT %s
"""

SELECT_ACCOUNT_SQL = """
    SELECT account.*, provider.hostname
    FROM m_external_accounts_v2 account
    JOIN messenger_providers provider ON provider.uuid = account.provider_uuid
    WHERE account.uuid = %s
      AND account.project_id = %s
      AND account.provider = 'zulip'
      AND NOT account.disabled
      AND account.status <> 'new'
"""

INCREMENT_ATTEMPTS_SQL = """
    UPDATE zulip_outgoing_intents
    SET attempts = attempts + 1
    WHERE id = %s
"""

SAVE_REQUEST_SQL = """
    UPDATE zulip_outgoing_intents
    SET request = %s, status = 'checking'
    WHERE id = %s
"""

CLEAR_REQUEST_SQL = """
    UPDATE zulip_outgoing_intents
    SET request = NULL
    WHERE id = %s
"""

RETRY_INTENT_SQL = """
    UPDATE zulip_outgoing_intents
    SET status = CASE WHEN request IS NULL THEN 'new' ELSE 'checking' END,
        error = %s,
        next_attempt_at = now() + %s * interval '1 second'
    WHERE id = %s
"""

RETRY_SEND_SQL = """
    WITH released AS (
        UPDATE bridge_zulip_v5_deliveries SET sending = false
        WHERE uuid = %s AND zulip_message_id IS NULL
    )
    UPDATE zulip_outgoing_intents
    SET request = NULL, status = 'new', error = %s,
        next_attempt_at = now() + %s * interval '1 second'
    WHERE id = %s
"""

FAIL_INTENT_SQL = """
    UPDATE zulip_outgoing_intents
    SET status = 'error', error = %s
    WHERE id = %s
"""

FAIL_DELIVERY_SQL = """
    UPDATE bridge_zulip_v5_deliveries delivery
    SET sending = false
    FROM zulip_outgoing_intents intent
    WHERE intent.id = %s
      AND intent.request->>'kind' = 'send'
      AND delivery.uuid = (intent.request->>'delivery_uuid')::uuid
      AND delivery.zulip_message_id IS NULL
"""


_Result = typing.TypeVar("_Result")


class Connection(psycopg.AsyncConnection[dict[str, typing.Any]]):
    """Bound client I/O even when a dead server cannot send a timeout reply."""

    io_timeout: float = 300

    async def wait(self, gen: pg_abc.PQGen[_Result], interval: float = 0.1) -> _Result:
        pending = asyncio.create_task(super().wait(gen, interval=interval))
        try:
            done, _ = await asyncio.wait((pending,), timeout=self.io_timeout)
            if done:
                return pending.result()
            # Close before cancellation: psycopg otherwise sends a cancel and
            # waits for a reply on the same broken transport.
            await self.close()
            raise psycopg.OperationalError("Database client I/O deadline exceeded")
        finally:
            if not pending.done():
                await self.close()
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)


class Database:
    def __init__(
        self,
        url: str,
        size: int = 4,
        *,
        application_name: str = "workspace-zulip-outgoing",
        statement_timeout: float | None = None,
        io_timeout: float = 300,
    ) -> None:
        if not math.isfinite(io_timeout) or io_timeout <= 0:
            raise ValueError("Database I/O timeout must be positive and finite")
        self.url = database.connection_url_for_process(url, application_name)
        self.application_name = application_name
        self.statement_timeout = statement_timeout
        self.io_timeout = io_timeout
        self.size = size
        self.connections: asyncio.Queue = asyncio.Queue()

    async def open(self) -> None:
        try:
            for _ in range(self.size):
                await self.connections.put(await self.connect())
        except BaseException:
            await self.close()
            raise

    async def connect(self) -> psycopg.AsyncConnection[dict[str, typing.Any]]:
        parameters = conninfo.conninfo_to_dict(self.url)
        for name, value in {
            "connect_timeout": 10,
            "keepalives": 1,
            "keepalives_idle": TCP_KEEPALIVE_IDLE,
            "keepalives_interval": TCP_KEEPALIVE_INTERVAL,
            "keepalives_count": TCP_KEEPALIVE_COUNT,
            "tcp_user_timeout": 30000,
        }.items():
            parameters.setdefault(name, value)
        connection = await Connection.connect(
            conninfo.make_conninfo("", **parameters),
            autocommit=True,
            row_factory=rows.dict_row,
        )
        connection.io_timeout = self.io_timeout
        if self.statement_timeout is not None:
            try:
                await connection.execute(
                    "SELECT set_config('statement_timeout',"
                    "LEAST(NULLIF(setting::bigint,0),%s)::text,false) "
                    "FROM pg_settings WHERE name='statement_timeout'",
                    (max(1, int(self.statement_timeout * 1000)),),
                )
            except BaseException:
                await connection.close()
                raise
        return connection

    async def close(self) -> None:
        while not self.connections.empty():
            await (await self.connections.get()).close()

    async def sql(self, query: str, parameters: tuple = ()) -> list[dict]:
        connection = await self.connections.get()
        try:
            if connection.closed:
                connection = await self.connect()
            cursor = await connection.execute(query, parameters)
            return await cursor.fetchall() if cursor.description else []
        finally:
            self.connections.put_nowait(connection)

    @contextlib.asynccontextmanager
    async def transaction(self) -> typing.AsyncIterator[typing.Any]:
        connection = await self.connections.get()
        try:
            if connection.closed:
                connection = await self.connect()
            async with connection.transaction():
                yield connection
        finally:
            self.connections.put_nowait(connection)


class Http:
    """A shared connector grows on demand and closes idle connections."""

    def __init__(
        self,
        connections: int = 128,
        keepalive: float = 15,
        signed_upload_origins: signed_uploads.Origins | None = None,
    ) -> None:
        self.connector = aiohttp.TCPConnector(
            limit=connections,
            limit_per_host=connections,
            keepalive_timeout=keepalive,
            socket_factory=self.create_socket,
        )
        self.signed_connectors: dict[signed_uploads.Origin, aiohttp.TCPConnector] = {}
        for origin, networks in (signed_upload_origins or {}).items():
            resolver = signed_uploads.StorageResolver(origin[2], networks)
            self.signed_connectors[origin] = aiohttp.TCPConnector(
                limit=connections,
                limit_per_host=connections,
                keepalive_timeout=keepalive,
                resolver=resolver,
                socket_factory=functools.partial(self.create_signed_socket, resolver),
            )
        self.sessions: dict[str, tuple[dict, aiohttp.ClientSession]] = {}

    @staticmethod
    def create_socket(address: tuple) -> socket.socket:
        connection = socket.socket(*address[:3])
        connection.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        connection.setsockopt(
            socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, TCP_KEEPALIVE_IDLE
        )
        connection.setsockopt(
            socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, TCP_KEEPALIVE_INTERVAL
        )
        connection.setsockopt(
            socket.IPPROTO_TCP, socket.TCP_KEEPCNT, TCP_KEEPALIVE_COUNT
        )
        return connection

    def create_signed_socket(
        self, resolver: signed_uploads.StorageResolver, address: tuple
    ) -> socket.socket:
        # aiohttp skips DNS resolution for numeric hosts.
        host, port = address[4][:2]
        if not resolver.allows(host, port):
            raise signed_uploads.AddressDenied()
        return self.create_socket(address)

    async def close(self) -> None:
        for _, session in self.sessions.values():
            await session.close()
        await self.connector.close()
        for connector in self.signed_connectors.values():
            await connector.close()

    async def session(self, account: dict) -> aiohttp.ClientSession:
        key = str(account["uuid"])
        settings = account["settings"]
        cached = self.sessions.get(key)
        if cached is None or cached[0] != settings:
            if cached is not None:
                await cached[1].close()
            session = aiohttp.ClientSession(
                connector=self.connector,
                connector_owner=False,
                auth=aiohttp.BasicAuth(settings["email"], settings["api_key"]),
                timeout=aiohttp.ClientTimeout(total=30, connect=5),
                cookie_jar=aiohttp.DummyCookieJar(),
            )
            self.sessions[key] = (settings, session)
        return self.sessions[key][1]

    async def request(
        self,
        account: dict,
        method: str,
        path: str,
        data: dict | None = None,
        *,
        file: tuple | None = None,
        timeout: float = 30,
    ) -> dict:
        session = await self.session(account)
        settings = account["settings"]
        values = {
            key: json.dumps(value) if not isinstance(value, str) else value
            for key, value in (data or {}).items()
        }
        if method == "GET" and re.fullmatch(r"/messages(?:/[0-9]+)?", path):
            # Match the subject returned by the event queue.
            values["allow_empty_topic_name"] = "true"
        kwargs: dict[str, typing.Any] = {
            "params" if method == "GET" else "data": values
        }
        if file is not None:
            form = aiohttp.FormData()
            form.add_field("file", file[1], filename=file[0], content_type=file[2])
            kwargs = {"data": form}
        async with session.request(
            method,
            settings["server_url"].rstrip("/") + "/api/v1" + path,
            allow_redirects=False,
            timeout=aiohttp.ClientTimeout(total=timeout, connect=5),
            **kwargs,
        ) as response:
            try:
                body = await response.json(content_type=None)
            except (ValueError, UnicodeError):
                if response.status >= 300:
                    raise outgoing_operations.ApiError(
                        response.status, {"msg": response.reason}, method
                    )
                raise aiohttp.ClientPayloadError("Invalid Zulip response")
            if response.status >= 300 or body.get("result") == "error":
                raise outgoing_operations.ApiError(response.status, body, method)
            return body

    async def download(self, account: dict, path: str) -> tuple[bytes, str]:
        url = account["settings"]["server_url"].rstrip("/") + path
        session = await self.session(account)
        async with session.get(url, allow_redirects=False) as response:
            if response.status < 300:
                return await response.read(), response.content_type
            if response.status != 302 or not path.startswith("/user_uploads/"):
                raise outgoing_operations.ApiError(
                    response.status, {"msg": response.reason}, "GET"
                )

        return await self._download_signed_upload(account, path, session.timeout)

    async def _download_signed_upload(
        self, account: dict, path: str, timeout: aiohttp.ClientTimeout
    ) -> tuple[bytes, str]:
        attachment = await self.request(account, "GET", path)
        try:
            signed_url = yarl.URL(attachment["url"], encoded=True)
            origin = signed_uploads.origin(signed_url)
        except (KeyError, TypeError, ValueError):
            raise aiohttp.ClientPayloadError(
                "Invalid Zulip signed upload URL"
            ) from None

        connector = self.signed_connectors.get(origin)
        if connector is None:
            raise outgoing_operations.ApiError(
                403, {"msg": "Signed upload origin is not allowed"}, "GET"
            )

        # Keep the signed URL encoding. The separate pool validates connection
        # addresses and has no Zulip credentials.
        try:
            async with aiohttp.ClientSession(
                connector=connector,
                connector_owner=False,
                timeout=timeout,
                cookie_jar=aiohttp.DummyCookieJar(),
            ) as storage:
                async with storage.get(signed_url, allow_redirects=False) as response:
                    if response.status >= 300:
                        raise outgoing_operations.ApiError(
                            response.status,
                            {"msg": "Signed upload download failed"},
                            "GET",
                        )
                    return await response.read(), response.content_type
        except aiohttp.ClientConnectorError as error:
            if not isinstance(error.os_error, signed_uploads.AddressDenied):
                raise
            raise outgoing_operations.ApiError(
                403, {"msg": str(error.os_error)}, "GET"
            ) from None


class ZulipOutgoingService:
    def __init__(
        self,
        db_url: str,
        *,
        database_io_timeout: float = 300,
        concurrency: int = 128,
        connections: int = 128,
        dependency_delay: float = 1,
        poll_interval: float = 1,
        signed_upload_origins: signed_uploads.Origins | None = None,
    ) -> None:
        self.db = Database(db_url, io_timeout=database_io_timeout)
        self.concurrency = concurrency
        self.connections = connections
        self.signed_upload_origins = signed_upload_origins
        self.dependency_delay = max(1, dependency_delay)
        self.poll_interval = poll_interval
        self.ready = asyncio.Event()
        self.stopping = asyncio.Event()
        self.tasks: dict[int, asyncio.Task] = {}

    async def run(self) -> None:
        await self.db.open()
        self.http = Http(
            self.connections, signed_upload_origins=self.signed_upload_origins
        )
        self.operations = outgoing_operations.Operations(self.db, self.http)
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, self.stopping.set)
        # Run one sender process per database; independent work uses coroutines.
        listener = asyncio.create_task(self.listen())
        try:
            while not self.stopping.is_set():
                self.ready.clear()
                try:
                    await self.dispatch()
                except psycopg.Error:
                    LOG.exception("Cannot read Zulip outgoing intents")
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(self.ready.wait(), self.poll_interval)
        finally:
            listener.cancel()
            tasks = [listener, *self.tasks.values()]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await self.http.close()
            await self.db.close()
            for sig in (signal.SIGINT, signal.SIGTERM):
                loop.remove_signal_handler(sig)

    async def listen(self) -> None:
        while True:
            try:
                async with await self.db.connect() as connection:
                    await connection.execute("LISTEN workspace_zulip_outgoing")
                    async for _ in connection.notifies():
                        self.ready.set()
            except psycopg.Error:
                LOG.exception("Outgoing notifications unavailable; polling continues")
                await asyncio.sleep(self.poll_interval)

    async def dispatch(self) -> None:
        room = self.concurrency - len(self.tasks)
        if room <= 0:
            return
        intents = await self.db.sql(
            SELECT_READY_INTENTS_SQL,
            (list(self.tasks), room),
        )
        for intent in intents:
            task = asyncio.create_task(
                self.process(intent), name=f"zulip-outgoing:{intent['id']}"
            )
            self.tasks[intent["id"]] = task
            task.add_done_callback(self.task_completed)

    def task_completed(self, task: asyncio.Task) -> None:
        key = next(key for key, active in self.tasks.items() if active is task)
        self.completed(key)

    def completed(self, key: int) -> None:
        task = self.tasks.pop(key)
        if not task.cancelled() and task.exception():
            LOG.error("Outgoing intent %s failed", key, exc_info=task.exception())
        self.ready.set()

    async def process(self, intent: dict) -> None:
        try:
            await self._process(intent)
        except psycopg.Error:
            # A failed retry write cannot carry its durable deadline. Keep
            # this dispatcher slot briefly instead of hammering a recovering DB.
            await asyncio.sleep(max(self.poll_interval, 1))
            raise

    async def _process(self, intent: dict) -> None:
        checking = intent["request"] is not None
        try:
            accounts = await self.db.sql(
                SELECT_ACCOUNT_SQL,
                (intent["external_account_uuid"], intent["project_id"]),
            )
            if not accounts:
                raise outgoing_operations.Pending("Waiting for the linked account")
            account = accounts[0]
            data = intent["data"]
            if data.get("account_identity", account["external_account_id"]) != account[
                "external_account_id"
            ] or data.get(
                "account_provider_uuid", str(account["provider_uuid"])
            ) != str(account["provider_uuid"]):
                raise ValueError("The external account identity changed")
            request = intent["request"]
            if request is None:
                await self.db.sql(
                    INCREMENT_ATTEMPTS_SQL,
                    (intent["id"],),
                )
                try:
                    request = await self.operations.prepare(intent, account)
                except outgoing_operations.Pending as error:
                    # Release the task slot too: a newly queued parent can run.
                    await self.retry(intent, str(error), self.dependency_delay)
                    return
                await self.db.sql(
                    SAVE_REQUEST_SQL,
                    (pg_json.Jsonb(request), intent["id"]),
                )
                checking = False
            else:
                checking = True
            result = await self.operations.execute(intent, account, request, checking)
            await self.operations.finish(intent, account, request, result)
        except asyncio.CancelledError:
            raise
        except outgoing_operations.RetrySend as error:
            await self.db.sql(
                RETRY_SEND_SQL,
                (
                    request["delivery_uuid"],
                    str(error),
                    self.dependency_delay,
                    intent["id"],
                ),
            )
        except outgoing_operations.Pending as error:
            await self.retry(intent, str(error), self.dependency_delay)
        except aiohttp.ClientConnectorError as error:
            if not checking:
                await self.db.sql(
                    CLEAR_REQUEST_SQL,
                    (intent["id"],),
                )
            await self.retry(intent, type(error).__name__, 1)
        except (
            aiohttp.ClientError,
            asyncio.TimeoutError,
            psycopg.OperationalError,
            psycopg.errors.ReadOnlySqlTransaction,
        ) as error:
            await self.retry(intent, type(error).__name__, 1)
        except outgoing_operations.ApiError as error:
            if (
                request is not None
                and request["kind"] == "send"
                and outgoing_operations.lost_queue(error)
            ):
                await self.db.sql(
                    RETRY_SEND_SQL,
                    (
                        request["delivery_uuid"],
                        str(error),
                        self.dependency_delay,
                        intent["id"],
                    ),
                )
                return
            if error.status == 429 and error.method != "GET":
                await self.db.sql(
                    CLEAR_REQUEST_SQL,
                    (intent["id"],),
                )
            if error.status in (408, 429) or error.status >= 500:
                await self.retry(
                    intent, str(error), max(1, float(error.data.get("retry-after", 1)))
                )
            else:
                await self.fail(intent, str(error))
        except Exception as error:
            LOG.exception("Cannot execute outgoing intent %s", intent["id"])
            await self.fail(intent, str(error))

    async def retry(self, intent: dict, error: str, delay: float) -> None:
        await self.db.sql(
            RETRY_INTENT_SQL,
            (error, delay, intent["id"]),
        )

    async def fail(self, intent: dict, error: str) -> None:
        await self.db.sql(
            FAIL_INTENT_SQL,
            (error, intent["id"]),
        )
        await self.db.sql(
            FAIL_DELIVERY_SQL,
            (intent["id"],),
        )
        await self.operations.status(intent, "error")
