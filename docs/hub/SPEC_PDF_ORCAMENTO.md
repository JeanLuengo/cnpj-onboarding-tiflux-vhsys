# Spec — PDF de Orçamento (MVP)

> Status: aprovada para implementação · 2026-09-04  
> SoT relacionado: `MODULO_ORCAMENTO_CONTRATO.md`  
> Layout: proposta comercial convencional (mockup `artifacts/orcamento-M25-v4.pdf`).

## Título e identificação

- Título impresso: `Orçamento : M{id}` (ex.: `Orçamento : M2353`).
- `{id}` = `quotes.id` (inteiro). Prefixo **sempre** `M`.
- Versão ativa: `vX` ao lado do título, **fonte menor** (~75–80%).
- Data do orçamento no cabeçalho.
- `quotes.title` **nunca** é impresso.
- Não usar “Ordem de serviço” / “OS” no título.

## Nome do arquivo (download)

O PDF no disco continua UUID em `HUB_PDF_DIR`. Só o `Content-Disposition` é amigável:

`Orçamento M{id} - {client_name} - {title}.pdf`

- Versão só se `version_number >= 2`: sufixo ` - v{n}`.
- v1 ou sem versão: sem sufixo.
- Segmentos vazios omitidos (sem `--`). Placeholder de modelo = sem cliente.
- Sanitizar `/ \ : * ? " < > |`; teto ~180 chars no stem.
- `filename` ASCII `Orcamento-M{id}.pdf` + `filename*=UTF-8''...`.

## Layout

1. **Cabeçalho (emitente fixo Empresa)** — logo à esquerda (aspect 1965×746 ≈ 2.63:1, ~44.7×17 mm); título 16 pt **centralizado verticalmente com a logo**; mesma linha: `Orçamento : M{id}` à esquerda da área de texto e **data do orçamento na extrema direita**. Abaixo, só identificação fiscal:

```
EMPRESA EXEMPLO LTDA - CNPJ: 11.444.777/0001-61 | Insc Estadual: 111.111.111.111
```

   Abaixo do CNPJ/IE, no mesmo banner: endereço + WhatsApp/e-mail/site (ícones). Cabeçalho **não** segue o tenant/parte de Faturado por.

```
Rua Exemplo, 100 - Bairro - Cidade - UF CEP: 00000-000
(ícone WhatsApp) (11) 3000-0000 | (ícone e-mail) comercial@example.com | (ícone site) https://www.example.com/
```

   Separador `|` **somente entre** itens de contato (nunca depois do último). Site **sem** `/` final. Número impresso = `QUOTE_ISSUER_PHONE` (fixo). Celular (`QUOTE_ISSUER_MOBILE`) **não** entra.
   Links no PDF: WhatsApp → `https://wa.me/55{digits}` (ícone + texto); e-mail → `mailto:`; site → `https://` apenas (rejeita `javascript:`/`http:`/`file:`).

   **Rodapé (todas as páginas):** paginação `Pagina X/{nb}` + logo Gestão (`pdf_icons/logo.png`) no canto inferior direito.

2. **Primeiro bloco: DADOS DO CLIENTE** — Nome (`legal_name` / `client_name`), CNPJ, Vendedor (`quotes.created_by` → nome do usuário; fallback usuário logado). Nome com **quebra de linha** (não truncar). Coluna esquerda (~118 mm) para esses três campos. Contato do cliente (nome/e-mail/telefone) **opcional à direita**, quando disponível.

3. **Módulos (N seções)** — ordem `sort_order` de `quotes.modules_json`:
   - Título = `module.title` (negrito na cor `_BLUE` + barra vertical azul 1.2 mm à esquerda + regra cinza). **Sem** diferenciação de cor por módulo.
   - Tabela **sempre** com cabeçalho `ITEM` / `QTDE` / `V. UNIT.` / `V. TOTAL`. Coluna `ITEM` mais larga, com quebra de linha (não truncar). Números alinhados ao header.
   - Se `module.simplified`: uma linha de dados com `display_name` (fallback `title`); qtde `1`; v. unit. = v. total = soma das linhas. **Não** imprimir nomes das linhas originais.
   - Senão: uma linha por item (`quote_items.section = module.id`).
   - Mão de obra só se `module.show_labor` e horas×taxa > 0.
   - Por módulo: desconto **somente se o aplicado for > 0**; forma de pagamento; uma linha **TOTAL** (sem `Subtotal (itens)`; sem `LÍQUIDO`).
   - Parcelado: **não** imprimir cronograma (Parcela N + data + valor). `Pagamento:` = `Parcelado em {N}x de R$ {líquido/N}` (`round` 2 casas). À vista / Recorrente: rótulo sem valor por parcela. `installments_json` legado é ignorado.
   - Opcionais: `module.notes`; `module.billed_by_name` + `module.billed_by_cnpj` (**Faturado por** abaixo da forma de pagamento, **não** na banda do título). **Não** imprimir Faturado por global.
   - Create inicia canvas **vazio**; PDF só lista módulos presentes.

4. Divisórias cinza entre módulos quando houver mais de um.

5. **Resumo (sem banda `DADOS DE PAGAMENTO`)**:
   - Sem linhas `TOTAL {título}` por módulo. Sem rótulos OS VHSYS (`VALOR TOTAL DOS SERVICOS` / `VALOR TOTAL DOS PRODUTOS`). Sem linha `Mensalidade: … (Fornecedor | Empresa)`.
   - `VALOR TOTAL DO ORCAMENTO (SEM MENSALIDADE)` = soma dos líquidos dos módulos com `is_mensalidade` efetivo **false**. Box navy, texto branco, **altura `_ROW_H`** (igual ao header `ITEM` / `QTDE` / `V. UNIT.` / `V. TOTAL`).
   - `is_mensalidade` efetivo: valor explícito no módulo; se o campo ausente e `legacy_kind == mensalidade` → `true`; senão `false`. Fallback só para versões velhas: se **nenhum** módulo traz o campo e existe `monthly_draft_json`, usar as linhas do draft (comportamento anterior).
   - Seção **`MENSALIDADES`** **depois** do valor total = itens (ou linha simplificada) dos módulos flagados, agrupados por `billed_by_name`. **Sem** linha `Total` por grupo. Box `TOTAL MENSALIDADES` **igual** (navy, branco, altura `_ROW_H`).

6. **OBSERVACOES** — imprime **somente** `quotes.notes`. Sem disclaimer/ticket hardcoded. Bloco mesmo se vazio (`-`). Pré-fill do wizard (aviso + `Ticket no.:`) entra só se o usuário salvou isso em `notes`. **`quotes.internal_notes` nunca é impresso** (campo 100% interno).

7. **Assinaturas** — **não** imprimir (removidas).

## Fundo

- Página A4 branca. **Sem** barras de marca no topo/lateral. Hierarquia de seção: barra vertical `_BLUE` 1.2 mm (todas as seções).
- Tabelas: header cinza claro, bordas cinza. Sem padrão PCB.

## Formatação / paginação

- Meta: **1 página A4** para orçamento típico.
- Respiro entre linhas: `_ROW_H` ≥ 5.8, `_GAP` ≥ 1.4, `line_h` ≥ 4.2 (não grudar rótulo/valor).
- Quebras **somente entre blocos lógicos** (`_ensure_space` keep-together por módulo/resumo).

## Dados da empresa (emitente)

Cabeçalho comercial usa **defaults Settings/env** (Empresa). TiFlux issuer continua disponível como enriquecimento de endereço se o lookup funcionar, mas CNPJ/IE/e-mail/site/telefone impressos seguem a tabela abaixo quando o campo TiFlux divergir ou faltar.

| Campo | Env | Default |
|-------|-----|---------|
| Nome | `QUOTE_ISSUER_NAME` | `EMPRESA EXEMPLO LTDA` |
| CNPJ | `QUOTE_ISSUER_CNPJ` | `11444777000161` |
| Insc. Estadual | `QUOTE_ISSUER_IE` | `111.111.111.111` |
| Endereço | `QUOTE_ISSUER_ADDRESS` | Rua Exemplo, 100 - Bairro - Cidade - UF CEP: 00000-000 |
| Telefone | `QUOTE_ISSUER_PHONE` | `(11) 3000-0000` |
| E-mail | `QUOTE_ISSUER_EMAIL` | `comercial@example.com` |
| Site | `QUOTE_ISSUER_SITE` | `https://www.example.com/` (imprimir **sem** `/` final) |

Celular (`QUOTE_ISSUER_MOBILE`) **não** entra no cabeçalho.

Ícones de WhatsApp/e-mail/site: PNGs pequenos (fpdf2 + Helvetica não renderiza emoji).

## Mão de obra

Inalterada: Implantação seed sem MO; Mensalidade se `show_labor`; custom sem MO no MVP.

## Fora de escopo (fast-follow)

- Copiar NCM / unidade VHSYS no PDF.
- Upload logo via TiFlux URL.
- Bloco “técnico / atendimento” editável.
- Mão de obra em módulos custom.

## Adendo — Mensalidades, versões e PDF (fast-follow)

- Cabeçalho:
  - Manter `Orçamento : M{id}` e exibir `vX` ao lado com **fonte menor**.
- Observações (bloco `OBSERVACOES`):
  - PDF imprime somente `quotes.notes` (pré-fill do wizard continua no formulário).
  - Sem bloco fixo de “Aviso + Ticket” no PDF.
- Desconto:
  - Exibir o trecho de desconto **somente** quando o usuário preencher `discount_pct` e/ou `discount_value` (e o desconto aplicado for > 0).
- Mensalidades:
  - SoT = check `is_mensalidade` no bloco (passo 1). Sem dialog de linhas na Revisão.
  - Seção exclusiva `MENSALIDADES` no PDF, **fora do** `VALOR TOTAL DO ORCAMENTO (SEM MENSALIDADE)`.
- Tabela:
  - Aumentar espaço do texto em `ITEM`, melhorar alinhamento e quebrar em linhas quando o texto exceder a caixa.
