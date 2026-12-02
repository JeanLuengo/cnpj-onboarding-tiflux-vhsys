# Spec — Vínculo de ticket TiFlux em orçamentos

> Status: aprovada para implementação (fast-follow) · 2026-09-18  
> Relacionado: `MODULO_ORCAMENTO_CONTRATO.md`  
> Declaração: `Guia+Plano lidos | spec: docs/hub/SPEC_QUOTE_TIFLUX_TICKET_LINK.md | escopo: fast-follow`

## 0) Contrato TiFlux (OpenAPI v2 — confirmado)

Fontes:

- https://api.tiflux.com/api/v2/ (OpenAPI)
- https://guia-de-uso.tiflux.com/integracoes/api-tiflux/api-v2/consulta-de-dados-requisicoes-do-tipo-get.md
- https://guia-de-uso.tiflux.com/integracoes/api-tiflux/api-v2/autenticacao.md
- https://guia-de-uso.tiflux.com/integracoes/api-tiflux/api-v2/insercao-de-dados-requisicoes-do-tipo-post.md

| Ponto | Valor confirmado |
|-------|------------------|
| Ticket unitário | `GET /tickets/{ticket_number}` — **não** existe `?ticket_number=` |
| 200 | objeto do ticket (não envelopado nos exemplos oficiais; tolerar `{"ticket": {...}}`) |
| 404 | ticket inexistente |
| 403 | autenticado sem permissão/licença Tickets — **não** tratar como 404 |
| Auth | `Authorization: Bearer {token}` (mesmo token `Settings.tiflux_api_token`) |
| Fechado | `is_closed: boolean`. `status` é `{id, name, default_close, …}`. `sla_info.solved_in_time` = SLA, **não** fechamento |
| Catálogo | `services_catalog` → `{id, item_name, area_name, catalog_name}`. Comparar **`item_name`** com `"3 - Aprovado"` ou `"Aprovado"` (não `Reprovado`) |
| Listagem | `GET /tickets` com `offset` (página, default 1), `limit` 20–200. Filtros: `client_ids`, `desk_ids` (CSV, máx. 15). Sem filtro por número. Retry 429 + `Retry-After` |

Inventário SQL n8n **não** é fonte de verdade para status/catálogo.

## 1) Objetivo

Na lista de orçamentos, vincular um ticket TiFlux por número, persistir o vínculo, classificar `novo|aprovado|rejeitado` em tempo real e **excluir terminais da contagem de lead**.

`ticket_link_status` ≠ `quote.status`.

## 2) Persistência (`quotes`)

Reutilizar `tiflux_ticket_number`. Colunas novas:

| Coluna | Semântica |
|--------|-----------|
| `ticket_link_status` | `novo` \| `aprovado` \| `rejeitado` \| `NULL` (sem vínculo) |
| `ticket_link_checked_at` | ISO8601 da última verificação |
| `ticket_link_catalog` | último `item_name` lido |
| `ticket_link_snapshot_json` | preview (número, título, cliente, status, catálogo, closed, suggested) para reabrir o dialog sem consultar tickets terminais |

Backfill: quotes com `tiflux_ticket_number` e status NULL → `novo`.  
Callback n8n que grava número: `ticket_link_status = COALESCE(ticket_link_status, 'novo')`.

Constante: `APPROVED_CATALOG_LABEL = "3 - Aprovado"`.

Regras: não fechado → `novo`; fechado + catálogo `3 - Aprovado` **ou** `item_name` `Aprovado` (não `Reprovado`) → `aprovado`; fechado caso contrário → `rejeitado`.

## 3) API hub (`PERMISSION_ORCAMENTOS`)

| Método | Rota | Comportamento |
|--------|------|----------------|
| GET | `/orcamentos/tiflux/tickets` | Lista mesa Comercial + cliente (`client_id`). 422 sem cliente; 503 sem token |
| GET | `/orcamentos/tiflux/tickets/{ticket_number}` | Preview. 404 inexistente; 503 sem token; 403 TiFlux |
| GET | `/orcamentos/{id}/ticket-defaults` | Prefill criar ticket: mesa Comercial, catálogo/prioridade da mesa, solicitantes do cliente, título/descrição do orçamento. 422 sem `tiflux_client_id`; 503 sem token/mesa |
| POST | `/orcamentos/{id}/ticket` | Body `{ticket_number}`. GET + classifica + persiste + snapshot |
| POST | `/orcamentos/{id}/ticket/create` | `POST /tickets` TiFlux (mesa Comercial) + vínculo imediato. 409 se já houver ticket; 422 sem cliente. Token só no backend |
| DELETE | `/orcamentos/{id}/ticket` | Zera número + 4 colunas de vínculo |
| POST | `/orcamentos/refresh-ticket-links` | Body `{quote_ids}`. Servidor **só** consulta os que estão `novo`. Paralelo, 1 client HTTP, throttle. Falha parcial → `failures[]` |

## 4) UI

- Lista única, do mais recente ao mais antigo (`created_at` desc, depois `id` desc). Sem faixas e sem abas de vínculo.
- Legenda fixa acima da lista: Sem ticket, Com ticket, Aprovados, Rejeitados. A cor da legenda é a borda esquerda do card. Lista vazia continua o empty state único.
- Chip do vínculo na primeira linha do card, antes do status do orçamento e do lead. Sem ticket: "Sem ticket". Vinculado: `#{número} · {Novo|Aprovado|Rejeitado}`.
- Botão **Associar ticket** só sem vínculo, depois do PDF. Vinculado: **Abrir ticket** (mesmo dialog). `quote.status` permanece badge secundário.
- Dialog **Associar**: ao abrir, lista automática `GET /tickets?client_ids={quote.tiflux_client_id}&desk_ids={TIFLUX_DESK_COMERCIAL_ID}`. Clique seleciona; 1 resultado pré-seleciona. Fallback: buscar por número. Sem `tiflux_client_id`: pedir cliente no wizard.
- Vinculado: snapshot + Trocar / Desvincular.
- Filtro `linkFilter`: todos / sem / com (`novo`) / aprovados / rejeitados.
- Ao abrir a tela: refresh 1× por assinatura `quote_id:ticket_number` só nos `novo`.
- Pipeline (`quoteLead.ts` + filtro lead backend) **exclui** `aprovado`/`rejeitado`.
- Wizard **passo 2 (Revisão)**, ao final: **Associar Ticket** (mesmo dialog da lista) e **Criar ticket**. Vinculado: `#número` + flag no lugar de Associar; Criar some. **Criar ticket** grava o rascunho antes de abrir o diálogo. Sem Referência (`quote.title` vazio), o botão fica desabilitado (`Preencha a Referência no passo 1`).

## 5) Criar ticket (wizard passo 2)

`POST /tickets` não envia catálogo; catálogo só classifica ticket fechado. Campos: title, description, `client_id`, `desk_id`, opcionais `priority_id`, `requestor_id`. **Multipart/form-data** — JSON dispara Rails wrap `:ticket` (40001). Solicitante: dropdown com busca, abre no clique da barra.

Prefill (editável no dialog):

| Campo | Fonte |
|-------|--------|
| Mesa | `TIFLUX_DESK_COMERCIAL_ID` (somente leitura) |
| Prioridade | `GET /desks/{id}/priorities` — default Baixa/Low senão a de menor `order` |
| Cliente | `quote.tiflux_client_id` |
| Solicitante | primeiro `GET /clients/{id}/requestors` |
| Título | Referência (`quote.title` strip, máx. 200). Vazio: `Orçamento M{id}` |
| Descrição | `{Referência} - M{id}`. Referência vazia: `M{id}` |

Após 201/200 TiFlux: aplica estágio `2 - Orçamento Enviado`, status `Comercial - Aguardando Cliente` e responsável `Responsável Comercial` pela mesma resolução do envio (`apply_stage_status_responsible`), sem mensagem e sem PDF. Falha nessa aplicação não desfaz o ticket: classificar + `link_ticket` seguem, e o erro volta em `warnings`. `quote.status` não muda.

Enviar (`POST /submit`) publica a resposta pública no ticket. Não grava `webhook_outbox`. Se o PDF não existe ou o carimbo não bate com itens/valores, gera na hora com `generate_pdf` (`from_live`), o mesmo caminho do botão de PDF. Sem ticket, o body traz `ticket_number` (mesmo `client_id`) ou `create_ticket: true`. Ticket já salvo é reusado; falha na answer não abre outro chamado. Ticket `is_closed` bloqueia. O solicitante do chamado passa a ser o contato cujo e-mail é o `to` (`PUT requestor_id` só se diferir). Estágio, status e responsável seguem `apply_stage_status_responsible` e o PUT só sai se o valor atual diferir. `POST /tickets/{n}/answers` é multipart, igual ao MCP `createTicketAnswer`: campo `name` (HTML) e anexo em `files[]` (`Orcamento-M{id}.pdf`). Não usa JSON `answer`/`files_base64` nem `/client-answers`. A primeira resposta grava `sent_at` e `status=sent`. Cada clique novo gera outra answer. Falha na answer não preenche `sent_at`.

`POST /mark-sent` só aplica essas associações e `sent_at`. Não posta answer.

## 6) Fora de escopo

- Mudar `quote.status` automaticamente.
- Consultar TiFlux para vínculos já terminais.
- Usar inventário n8n.
- Fechar ticket por esta tela.
- Criar contrato TiFlux (O3 No-Go).
