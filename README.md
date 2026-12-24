# relance

A self-hosted follow-up CRM and knowledge tool. It reads the Signal conversations and WhatsApp exports you choose, and is meant to work out who asked you for what and what you have not done. It sends summaries only to yourself.

**Status: not ready for daily use.** Storage, search, notes, commands, highlights, purge and backups work on fictional data. It finds open loops only in the simulator, with a rule-based stand-in for a model, and it has never run against a real account. See [what is done and untested](docs/STATUS.md).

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
