# Workspace Backend documentation

Workspace Backend documentation is available in four languages. The Markdown
and diagram source trees have the same structure in every language.

- [English](en/index.md)
- [Русский](ru/index.md)
- [Deutsch](de/index.md)
- [中文](zh/index.md)

## Canonical machine-readable contracts

OpenAPI documents are not translated: identifiers, schemas, enum values, paths,
and protocol descriptions remain one canonical source of truth.

- [Workspace public API](public_workspace_api.yaml)

All conversations use one Messenger contract. Streams, topics and messages
have no provider discriminator. The generated public API supersedes older
architecture proposals. See the [migration guide](workspace_v5_upgrade.md)
before upgrading a synchronized installation.

## Query plan validation

- [Message pages, sparse flags and reference lookups](message_page_queries.md)
- [Topic summary refresh and stale statistics](topic_summary_refresh.md)
- [Physical deletion and prepared unread facts](messenger_physical_deletion.md)
- [Unread and deletion validation](messenger_physical_deletion_testing.md)

## Deployment

- [Core API proxy transport and regression checks](core_api_proxy.md)

## Translation contract

All four language trees contain the same Markdown and PlantUML paths. Code
blocks, routes, JSON fields, model names, task kinds, UUID formulas, and other
machine identifiers are intentionally identical across translations. Every
PlantUML source has a rendered SVG beside it in the same language tree.
