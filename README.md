# cnpj-onboarding-tiflux-vhsys

Painel web que automatiza o **onboarding de clientes PJ** de uma empresa de serviços de TI (MSP): a partir de um CNPJ, consulta a Receita (BrasilAPI), cadastra o cliente em paralelo no **TiFlux** (helpdesk/ITSM) e no **VHSYS** (ERP/financeiro), gera **orçamentos em PDF** e acompanha faturamento e documentos em um hub comercial.

> **Versão de portfólio.** Este repositório não contém dados reais: clientes, CNPJs, e-mails, tokens, bancos de dados e logos foram removidos ou trocados por exemplos (`example.com`, CNPJs sintéticos válidos, logo genérica). Configure suas próprias credenciais em `.env` (veja `.env.example`) para rodar contra as APIs.

## O que faz

- **Cadastro por CNPJ em 2 etapas:** consulta BrasilAPI → revisão editável → cadastro simultâneo no TiFlux e no VHSYS, com deduplicação nos dois sistemas.
- **Consulta, inativação e relatório de empresas sem atividade** (TiFlux inativa; VHSYS manda para a lixeira).
- **Hub comercial:** wizard de orçamentos, margem, mensalidades e versões, PDF do orçamento, vínculo com chamados do TiFlux, acompanhamento de orçamentos parados.
- **Faturamento e documentos** com *outbox* assinado por HMAC para automações externas (n8n).
- **Autenticação local** (e-mail + senha com Argon2, CSRF, bloqueio por tentativas, recuperação por SMTP) ou Microsoft Entra ID, com permissões por perfil (RBAC).

## Arquitetura

```mermaid
flowchart LR
  subgraph web [Frontend - React + Vite]
    SPA[SPA TypeScript<br/>TanStack Query + shadcn/ui]
  end
  subgraph api [Backend - FastAPI]
    AUTH[auth: sessão, CSRF, RBAC]
    ORQ[orchestrator<br/>validação, dedup, POST paralelo]
    QUOTES[quotes: wizard, margem, PDF]
    HUB[hub: outbox HMAC]
    DB[(SQLite<br/>auth.db / hub.db)]
  end
  SPA -->|HTTPS + cookie de sessão| AUTH
  SPA --> ORQ
  SPA --> QUOTES
  ORQ --> BR[BrasilAPI]
  ORQ --> TF[TiFlux API v2]
  ORQ --> VH[VHSYS API v2]
  QUOTES --> TF
  QUOTES --> VH
  AUTH --> DB
  QUOTES --> DB
  HUB --> DB
  HUB -->|webhook assinado| N8N[n8n]
```

Pontos de projeto:

- O TiFlux só mostra o cliente no painel se ele for criado com mesas (`desk_ids`) e grupos técnicos; o orquestrador copia esses IDs de um cliente de referência ou do `.env`. Sem isso a API devolve `id`, mas o cliente fica invisível.
- Falhas transitórias das APIs externas são repetidas com orçamento de tempo (`src/integrations/retry_budget.py`) e uma requisição em andamento não é cancelada, para evitar cliente duplicado quando o erro chega depois da gravação.
- O hub entrega eventos por *outbox* com assinatura HMAC (ADR em `docs/hub/`).

Detalhes em [ARQUITETURA.md](ARQUITETURA.md), [MANUAL.md](MANUAL.md) e nas ADRs/specs de `docs/hub/`.

## Stack

Python 3.11+, FastAPI, Pydantic v2, SQLite, Argon2, fpdf2 (PDF) · React 19, TypeScript, Vite, TanStack Query/Table, Radix UI/shadcn, Tailwind, Recharts · pytest, Vitest · integrações: TiFlux v2, VHSYS v2, BrasilAPI, n8n.

## Estrutura

```
src/
  main.py            # FastAPI: rotas e SPA
  config.py          # variáveis de ambiente
  orchestrator.py    # orquestração e dedup
  cnpj/              # validação e BrasilAPI
  mapping/           # payload canônico -> TiFlux / VHSYS
  integrations/      # clientes HTTP (TiFlux, VHSYS) e retry
  auth/              # login local/M365, sessões, RBAC, CLI de usuários
  quotes/            # orçamentos, margem, PDF
  billing/           # faturamento
  documents/         # consulta de documentos
  hub/               # modelos, outbox e webhooks HMAC
frontend/            # SPA React (src/pages, src/components, src/features)
static/              # logo genérica e favicon
docs/hub/            # ADRs e specs do hub
scripts/             # utilitários de desenvolvimento
tests/               # pytest (unidade e integração opt-in)
```

## Como rodar localmente

Pré-requisitos: Python 3.11+, Node 20+.

```bash
python3 -m venv .venv && source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env                                     # preencha os tokens e gere o SESSION_SECRET
cd frontend && npm install && cd ..
```

No código, `AUTH_ENABLED` vem desligado por padrão (usuário de desenvolvimento com todas as permissões) para facilitar o uso local; o `.env.example` já liga a autenticação. **Nunca exponha a API em rede sem `AUTH_ENABLED=true`.**

Gere o segredo de sessão com `openssl rand -hex 32` e, para testar sem login, use `AUTH_ENABLED=false` (apenas em desenvolvimento).

Usuários iniciais (com `AUTH_ENABLED=true`, `AUTH_PROVIDER=local` e SMTP configurado):

```bash
python -m src.auth.cli seed          # cria os usuários de ALLOWED_USER_EMAILS com senha temporária aleatória
python -m src.auth.cli list-users
python -m src.auth.cli reset-password usuario@example.com
```

As senhas temporárias são geradas com `secrets.token_urlsafe` (~96 bits) e exibidas uma única vez no terminal.

Desenvolvimento (API + frontend com *hot reload*):

```bash
npm run dev:local        # abre http://127.0.0.1:5173 (Vite faz proxy para a API na porta 8000)
```

Só a API (serve o SPA se `frontend/dist` existir; rode `cd frontend && npm run build` antes):

```bash
uvicorn src.main:app --reload --host 127.0.0.1 --port 8000
```

## Testes

```bash
pip install pytest pytest-asyncio
pytest tests/ -v                 # unidade; 3 testes de SPA exigem `npm run build` no frontend
pytest tests/ -v -m integration  # integração real: exige .env preenchido (opt-in)
cd frontend && npm test          # Vitest
```

A política de senha herdada exige só 5 caracteres (`MIN_PASSWORD_LENGTH` em `src/auth/passwords.py`); em produção, aumente esse valor.

Os testes usam apenas CNPJs sintéticos com dígitos verificadores válidos. O `package-lock.json` do frontend não foi incluído nesta versão; `npm install` gera um novo.

## Nota

Versão de portfólio, sem dados reais, sem logos nem identidade visual de clientes ou da empresa de origem. A logo em `static/` é um espaço reservado.
