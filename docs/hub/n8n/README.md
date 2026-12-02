# n8n — Hub CNPJ Onboarding

Workflows documentados para O2/F1. Segredos só em env/Credentials — **nunca** neste diretório.

| Workflow | Spec | JSON import | Status |
|----------|------|-------------|--------|
| `hub-commercial` | [hub-commercial.md](./hub-commercial.md) | [hub-commercial.workflow.json](./hub-commercial.workflow.json) | O2.3 — esqueleto HMAC + dry-run + callback; live TiFlux/VHSYS = wiring ops |
| `hub-billing` | [hub-billing.md](./hub-billing.md) | [hub-billing.workflow.json](./hub-billing.workflow.json) | F1.3 — spec pronta / import manual; live NF/CR/ticket = wiring ops |

Contrato de payloads / HMAC: [ADR-0003](../ADR-0003-hmac-outbox-dry-run.md).  
