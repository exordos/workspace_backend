# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License").

"""Preview or apply the repair for split Zulip empty topics."""

import argparse
import asyncio
import configparser
import json
import uuid

from workspace.bridges.zulip import empty_topics
from workspace.services import zulip_outgoing


async def run(
    db_url: str, project_uuid: uuid.UUID, stream_uuid: uuid.UUID | None, apply: bool
) -> list[dict]:
    database = zulip_outgoing.Database(
        db_url,
        size=1,
        application_name="workspace-zulip-reconcile-empty-topics",
        statement_timeout=20,
    )
    await database.open()
    try:
        http = zulip_outgoing.Http()
        try:
            return await empty_topics.reconcile(
                database, http, project_uuid, stream_uuid, apply=apply
            )
        finally:
            await http.close()
    finally:
        await database.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config-file", action="append", required=True)
    parser.add_argument("--project-uuid", type=uuid.UUID, required=True)
    parser.add_argument("--stream-uuid", type=uuid.UUID)
    parser.add_argument("--apply", action="store_true", help="Write verified repairs")
    args = parser.parse_args()
    config = configparser.ConfigParser(interpolation=None)
    config.read(args.config_file)
    results = asyncio.run(
        run(
            config["db"]["connection_url"],
            args.project_uuid,
            args.stream_uuid,
            args.apply,
        )
    )
    print(json.dumps(results, indent=2))
    if args.apply and any(not result["removed"] for result in results):
        raise SystemExit(2)


if __name__ == "__main__":
    main()
