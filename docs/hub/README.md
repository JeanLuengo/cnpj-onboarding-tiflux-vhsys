# Documentação do hub comercial e de faturamento

Índice das especificações do módulo de orçamentos, documentos e faturamento (FastAPI + SQLite + n8n via outbox HMAC).

| Documento | Conteúdo |
|-----------|----------|
| [ADR-0002](./ADR-0002-hub-db-model.md) | Modelo de dados do hub (SQLite) |
| [ADR-0003](./ADR-0003-hmac-outbox-dry-run.md) | Webhooks n8n assinados com HMAC, outbox e modo dry-run |
| [MODULO_ORCAMENTO_CONTRATO.md](./MODULO_ORCAMENTO_CONTRATO.md) | Módulo de orçamento e contrato |
| [SPEC_PDF_ORCAMENTO.md](./SPEC_PDF_ORCAMENTO.md) | PDF do orçamento |
| [SPEC_QUOTE_MARGEM.md](./SPEC_QUOTE_MARGEM.md) | Margem do orçamento |
| [SPEC_MENSALIDADES_VERSOES_PDF.md](./SPEC_MENSALIDADES_VERSOES_PDF.md) | Mensalidades e versões do PDF |
| [SPEC_QUOTE_TIFLUX_TICKET_LINK.md](./SPEC_QUOTE_TIFLUX_TICKET_LINK.md) | Vínculo orçamento ↔ ticket TiFlux |
| [SPEC_QUOTE_TIFLUX_CLIENT_VHSYS_CATEGORIES.md](./SPEC_QUOTE_TIFLUX_CLIENT_VHSYS_CATEGORIES.md) | Cliente TiFlux e categorias VHSYS |
| [SPEC_ORCAMENTO_BUSCA_TITULO_MENSALIDADES_VHSYS.md](./SPEC_ORCAMENTO_BUSCA_TITULO_MENSALIDADES_VHSYS.md) | Busca por título e mensalidades VHSYS |
| [SPEC_QUOTE_FOLLOWUP_STALE.md](./SPEC_QUOTE_FOLLOWUP_STALE.md) | Destaque de orçamento sem retorno |
| [SPEC_CONSULTA_DOCUMENTOS.md](./SPEC_CONSULTA_DOCUMENTOS.md) | Consulta de documentos |
| [SPEC_DEBUG_REPORT.md](./SPEC_DEBUG_REPORT.md) | Relatório de problema com captura de tela |
| [n8n/](./n8n/) | Workflows de exemplo (comercial e faturamento) |
| [schema/hub_v1.sql](./schema/hub_v1.sql) | Esquema SQLite |

Os scripts `test-tiflux-capabilities.sh` e `test-vhsys-capabilities.sh` verificam, com credenciais próprias, o que cada API aceita.
