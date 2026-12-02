# Spec — Busca, título interno e mensalidades VHSYS

> Status: aprovada para implementação · 2026-09-03  
> SoT: `MODULO_ORCAMENTO_CONTRATO.md`, `SPEC_PDF_ORCAMENTO.md`, `SPEC_MENSALIDADES_VERSOES_PDF.md`

## 1) Lista `/orcamentos` — pesquisa e filtros

Além de status/lead:

| Param | Efeito |
|-------|--------|
| `client` | `client_name` LIKE ou `cnpj` LIKE (só dígitos) |
| `number` | `M123` ou `123` → `quotes.id` |
| `date_from` / `date_to` | ISO `YYYY-MM-DD` em `created_at` (prefixo data) |
| `q` | texto livre: nome, CNPJ, `title`, `internal_notes`, `M{id}`, nome de item, **valor** (parse `1.866,60` / `1866.60` → total da linha ou soma do orçamento) |

UI: seção Pesquisa na home (cliente, número, datas, caixa livre). Debounce ~300ms.
Ao abrir **Novo** (rascunho), Pesquisa + filtros lead/status compactam numa barra; o usuário pode expandir de novo sem fechar o formulário.

## 2) Título interno (`quotes.title`)

- Campo opcional (máx. 120), rótulo **Referência**.
- No wizard, passo Cliente: caixa **acima** do bloco Cliente, fora do card. Campo maior e destacado para ser preenchido.
- No cabeçalho, `Orçamento M{id}` permanece; o texto da referência aparece como subtítulo quando preenchido.
- **Não** entra no PDF.

## 3) Mensalidades via VHSYS

- Linha inteira (não quantidade parcial).
- Ao selecionar no dialog: `POST /orcamentos/{id}/mensalidades/sugerir` `{item_ids}`.
- Lookup: `quote_items.vhsys_product_id` → `GET /produtos/{id}`; fallback busca exata por nome.
- `fornecedor_amount` = `round(valor_custo_produto * qty, 2)`; nome = `fornecedor_produto` ou `Fornecedor`.
- `intermediador_amount` = `max(0, total_linha − fornecedor)`; nome = emitente Empresa.
- Custo ausente / custo×qty > total → warning; fallback 0 + total (ou cap no total).
- Dialog: campos readonly + badge VHSYS; “Editar manualmente” libera override. Validação soma = total da linha permanece.
- Persistência: `PUT …/mensalidades` (allocations com `source`, `vhsys_product_id` opcionais).

## 4) `quote_items.vhsys_product_id`

Preenchido ao selecionar item no `VhsysItemSearch`. Edição manual do nome zera o id.

## 4.1) Novo item VHSYS (passo 2)

Modal **Novo item** no cabeçalho do bloco, ao lado de **Item**. Seletor **Produto | Serviço** no topo; o formulário mostra só os campos daquele tipo. Não troca o passo nem descarta o rascunho.

`POST /orcamentos/vhsys/catalog`. Obrigatórios nos dois: `name`, `unit_value`, `cost_value`, `unidade_produto`, `id_categoria`, `id_subcategoria`. Serviço: `observacao` opcional. Produto: `marca` → `marca_produto`, `descricao` → `obs_produto`. `status_produto` opcional. String vazia não entra no POST `/produtos`. Sucesso inclui a linha no bloco.

## 5) Contato (solicitante TiFlux)

- Sem grade de chips. Campo **Nome** = busca. Resultados em **lista vertical** (dropdown), nunca wrap de botões.
- Lista: primeiro matches **deste cliente**; abaixo, matches globais (`GET /requestors`) mesmo cadastrados em outra empresa (ex.: atende duas empresas).
- Dedup por e-mail (senão nome+telefone). Item **Novo +** no rodapé da lista abre o diálogo **Cadastrar contato**. Não zera o nome já digitado.
- Diálogo: nome, e-mail e telefone. Confirma com `POST /orcamentos/tiflux/clients/{id}/requestors` → TiFlux `POST /clients/{id}/requestors`. Corpo JSON só `name`, `email` e `telephone` (dígitos). `client_id` fica na URL — no corpo a API responde 40001 (`unpermitted parameter: :client_id`). Permissão `cadastrar` + `log_action`. Sucesso preenche o contato do orçamento.
- Botão pequeno **Excluir** no bloco Contato, com confirmação. Limpa nome, e-mail e telefone do orçamento. Não apaga o solicitante no TiFlux.
- E-mail e telefone continuam editáveis abaixo.
