# Arquitetura — CNPJ Onboarding

## Objetivo

Automatizar o cadastro de clientes PJ: entrada de CNPJ → consulta BrasilAPI → revisão editável → seleção de mesas/grupos TiFlux → cadastro paralelo em TiFlux e VHSYS.

## Fluxo UI (2 etapas)

1. **CNPJ** → `POST /preview` (BrasilAPI + mesas/grupos TiFlux)
2. **Revisão** → usuário edita dados e marca mesas (`desk_ids`) e grupos (`technical_group_ids`)
3. **Confirmar** → `POST /integrar` (JSON) → cadastro TiFlux + VHSYS

O wizard de orçamento usa o mesmo núcleo (`preview_cnpj` / `integrate_company`) em `POST /orcamentos/clientes/preview` e `POST /orcamentos/clientes`. PF não consulta BrasilAPI: CPF vai em `social_revenue` (TiFlux) e `cnpj_cliente` + `tipo_pessoa: "PF"` (VHSYS). `desk_ids` + `technical_group_ids` continuam obrigatórios.

## Fluxo

```mermaid
flowchart LR
  subgraph input [Entrada]
    UI[WebLocal_CNPJ_2_etapas]
  end
  subgraph core [NucleoPython]
    Val[ValidarCNPJ]
    Fetch[BrasilAPI_GET]
    Map[Mapper_Canonical]
    Dedup[Dedup_VHSYS_TiFlux]
    Par[Parallel_POST]
    Log[Resultado_JSON]
  end
  subgraph targets [Destinos]
    TF[TiFlux_clients]
    VH[VHSYS_clientes]
  end
  UI --> Val --> Fetch --> Map --> Dedup
  Dedup --> Par
  Par --> TF
  Par --> VH
  Par --> Log
```

## Estrutura de pastas

```
src/
  main.py                 # FastAPI: GET /, POST /integrar
  config.py               # Variáveis de ambiente
  orchestrator.py         # Orquestração e dedup
  cnpj/
    validator.py          # Validação e formatação CNPJ
    brasilapi_client.py   # GET CNPJ na BrasilAPI
  mapping/
    canonical.py          # CompanyPayload + parse BrasilAPI
    tiflux_mapper.py
    vhsys_mapper.py
  integrations/
    tiflux_client.py
    vhsys_client.py
```

## APIs externas

| Sistema | Base | Auth |
|---------|------|------|
| BrasilAPI | `https://brasilapi.com.br/api/cnpj/v1/{cnpj}` | Nenhuma |
| TiFlux v2 | `https://api.tiflux.com/api/v2` | `Authorization: Bearer {token}` |
| VHSYS v2 | `https://api.vhsys.com/v2` | `access-token`, `secret-access-token`, `User-Agent` |

### TiFlux — criar cliente

- `POST /clients`
- Body mínimo: `name`, `social`, `social_revenue`, `status`
- **Obrigatório para visibilidade no painel:** `desk_ids` + `technical_group_ids` (copiados de `TIFLUX_REFERENCE_CLIENT_ID` ou `.env`)
- Sem mesas/grupos, a API retorna `id` mas o cliente fica invisível (falso positivo)
- Dedup: `GET /clients?social_revenue=` + paginação `offset/limit`
- Pós-criação: validar com `GET /clients/{id}` ou busca por CNPJ

### VHSYS — criar cliente

- `POST /clientes`
- Obrigatório na spec: `razao_cliente`
- Dedup: `GET /clientes?cnpj_cliente={formatado}`

## Fluxo exclusão de clientes

```mermaid
flowchart LR
  UI[UI Excluir] --> P[POST /excluir/preview]
  P --> TF[GET TiFlux clients]
  P --> VH[GET VHSYS clientes]
  UI --> D[POST /excluir]
  D --> TF2[PUT TiFlux /clients/id status false]
  D --> VH2[DELETE VHSYS /clientes/id_cliente]
```

- Busca: CNPJ → `social_revenue` (TiFlux) + `cnpj_cliente` (VHSYS); nome → `name` / `razao_cliente` + `fantasia_cliente`
- Exclusão usa **ID interno**, nunca CNPJ no path DELETE
- TiFlux: **inativação** (`PUT` `status: false`); exclusão definitiva só no painel (2FA). VHSYS: lixeira (`lixeira=Sim` na listagem)

## Fluxo consulta status do cliente

```mermaid
flowchart LR
  UI[UI Consulta] --> P[POST /consulta/preview]
  P --> TF[GET TiFlux clients]
  P --> VH[GET VHSYS clientes ativos + lixeira]
  UI --> D[POST /consulta/detalhe]
  D --> TF2[GET TiFlux client + desks + groups]
  D --> VH2[GET VHSYS /clientes/id]
```

- Preview: mesma resolução CNPJ/nome do fluxo de exclusão; VHSYS busca `lixeira=Nao` e `lixeira=Sim` em paralelo
- Detalhe TiFlux: `GET /clients/{id}?show_entities=true`, `/clients/{id}/desks`, `/clients/{id}/technical-groups`
- Detalhe VHSYS: `GET /clientes/{id_cliente}` (todos os campos do cadastro)
- Exportação: impressão via CSS `@media print` e download JSON no browser (sem PDF server-side)

## Modelo canônico (`CompanyPayload`)

| Campo | Origem BrasilAPI |
|-------|------------------|
| `cnpj_digits` | `cnpj` |
| `legal_name` | `razao_social` |
| `trade_name` | `nome_fantasia` ou fallback `razao_social` |
| `address.*` | `logradouro`, `numero`, etc. |
| `phone` | `ddd_telefone_1` |
| `email` | `email` |
| `status_active` | `descricao_situacao_cadastral == "ATIVA"` |

## Mapeamento → TiFlux

| Canônico | TiFlux |
|----------|--------|
| `trade_name` | `name` |
| `legal_name` | `social` |
| `cnpj_digits` | `social_revenue` |
| `status_active` | `status` (boolean) |

## Mapeamento → VHSYS

| Canônico | VHSYS |
|----------|-------|
| `legal_name` | `razao_cliente` |
| `trade_name` | `fantasia_cliente` |
| `cnpj_formatted` | `cnpj_cliente` |
| — | `tipo_pessoa: "PJ"`, `tipo_cadastro: "Cliente"` |
| endereço | `endereco_cliente`, `numero_cliente`, … |
| `phone` (máscara) | `fone_cliente` |
| `email` | `email_cliente` |
| `status_active` | `situacao_cliente`: Ativo/Inativo |

## Política de erros (v1)

1. CNPJ inválido → 400, sem chamadas externas.
2. Empresa não ATIVA → 422 com mensagem clara.
3. Cliente já existe em qualquer destino → 409 com detalhe de qual sistema.
4. Falha parcial (um POST ok, outro falha) → 207 com JSON `partial: true` e erros por sistema.
5. Sem rollback automático na v1.

## Variáveis de ambiente

Ver `.env.example`. Nunca versionar `.env`.

## Critérios de aceite

- [ ] `GET /` exibe formulário com campo CNPJ.
- [ ] `POST /integrar` com CNPJ válido consulta BrasilAPI e tenta cadastro nos dois sistemas.
- [ ] Dedup impede duplicata por CNPJ quando já cadastrado.
- [ ] Resposta JSON legível para sucesso, parcial e erro.

## Fluxo vínculo de ticket em orçamento

Lista `/orcamentos` e wizard passo Revisão: associação a ticket TiFlux da mesa Comercial do cliente (listagem live) ou criação `POST /tickets`. Classificação independente de `quote.status`.

```mermaid
flowchart TD
  UI[QuotesPage / Wizard Revisão] -->|GET tickets client+desk| API[FastAPI]
  UI -->|GET ticket-defaults| API
  UI -->|POST ticket/create| API
  UI -->|POST refresh-ticket-links so novo| API
  UI -->|GET tickets n| API
  UI -->|POST DELETE ticket| API
  API -->|GET /tickets client_ids desk_ids| TF[TiFlux_v2]
  API -->|GET /desks/id catalogs priorities| TF
  API -->|GET /tickets/n| TF
  API -->|POST /tickets| TF
  API --> DB[(hub.db quotes)]
  TF --> Class[is_closed + services_catalog.item_name]
  Class -->|aberto| Novo[ticket_link_status novo]
  Class -->|fechado e 3 - Aprovado| Apr[aprovado fora do lead]
  Class -->|fechado outro catalogo| Rej[rejeitado fora do lead]
```

Contrato oficial: `GET/POST https://api.tiflux.com/api/v2/tickets` · `GET /desks/{id}/services-catalogs-items` · `GET /desks/{id}/priorities` · Bearer · `is_closed` · `services_catalog.item_name`.

## Execução local

```bash
pip install -r requirements.txt
cp .env.example .env
# Preencher tokens
uvicorn src.main:app --reload --host 127.0.0.1 --port 8000
```

Abrir http://127.0.0.1:8000
