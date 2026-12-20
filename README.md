# relance

A self-hosted follow-up CRM and knowledge tool. It reads the Signal conversations you choose (later, WhatsApp exports), works out who asked you for what and what you have not done, and sends the summary only to yourself.

**Status: scaffolding.** Nothing reads any messages yet.

- [Design](docs/DESIGN.md), [threat model](docs/THREAT_MODEL.md), [phase plans](docs/prp/)
- [Status](docs/STATUS.md), [decisions](docs/DECISIONS.md), [steps only you can do](docs/HUMAN_STEPS.md)

## Develop

Needs [uv](https://docs.astral.sh/uv/) and Podman or Docker.

```
make sync
make check   # lint, types, unit, integration, invariants, data check, SAST
make build smoke
```

To initialize an empty local PostgreSQL database, set `DATABASE_URL` to its
connection URL and run `uv run python -m relance.db.migrate`. Re-running the
command applies only pending migrations. The initial revision uses
[the runtime SQL file](relance/db/migrations/versions/0001_initial.sql).

Never commit real messages, names or numbers. Fixtures are synthetic.

Licensed [AGPL-3.0-only](LICENSE).
