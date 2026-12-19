# Project Documentation

## User Guides

- **[Getting Started](user/getting-started.md)** — Setup, configuration, and first ingest
- **[CLI Reference](user/cli-reference.md)** — Commands, options, and example workflows
- **[Server Deployment](user/server-deployment.md)** — The production Compose stack: provisioning, upgrades, recovery, statement intake
- **[Production Setup](user/production-setup.md)** — Native PostgreSQL 18 instead of Docker
- **[Troubleshooting](user/troubleshooting.md)** — Common issues and solutions

## Product

- **[Receipt Search Index — Product Spec](product/features/receipt-search-index-spec.md)** — Requirements, scope, and success criteria
- **[Roadmap](product/roadmap.md)** — Lanes of longer-term work (working draft)

## Engineering

### Technical Designs

- **[Receipt Search Index — Technical Design](engineering/designs/receipt-search-index.md)** — Components, data models, implementation plan
- **[Statement Extraction — Technical Design](engineering/designs/statement-extraction.md)** — Reading, extracting, masking and gating PDF statements
- **[Statement Read Contract](engineering/designs/statement-read-contract.md)** — What a client reads from the statement tools, version 1

### Architecture Decision Records

- [ADR-0001: PostgreSQL for Search Index](engineering/adr/0001-postgresql-for-search-index.md)
- [ADR-0002: LLM Extraction via Pydantic-AI](engineering/adr/0002-llm-extraction-via-pydantic-ai.md)
- [ADR-0003: Local File Store with Abstraction](engineering/adr/0003-local-file-store-with-abstraction.md)
