"""PDF de orçamento — layout SPEC_PDF_ORCAMENTO + labor só em mensalidade."""

from __future__ import annotations

import json
import re
import zlib
from pathlib import Path
from unittest.mock import MagicMock

from src.quotes.pdf import (
    _BAND_H,
    _GAP,
    _ICON_WHATSAPP,
    _QUOTE_TOTAL_LABEL,
    _ROW_H,
    _ensure_space,
    _estimate_payment_summary_height,
    _estimate_section_height,
    quote_display_id,
    render_quote_pdf,
)
from src.quotes.pdf_parties import QuotePdfClient, QuotePdfIssuer
from src.quotes.schemas import QuoteItemRead, QuoteModule, QuoteRead
from src.quotes.totals import format_payment_plan_label


def _pdf_text(path: Path) -> str:
    data = path.read_bytes()
    chunks: list[str] = []
    for match in re.finditer(rb"stream\r?\n(.*?)\r?\nendstream", data, re.S):
        raw = match.group(1)
        try:
            decoded = zlib.decompress(raw)
        except zlib.error:
            continue
        for lit in re.findall(rb"\((?:\\.|[^\\)])*\)", decoded):
            s = lit[1:-1].decode("latin-1", errors="replace")
            s = (
                s.replace(r"\n", "\n")
                .replace(r"\(", "(")
                .replace(r"\)", ")")
                .replace(r"\\", "\\")
            )
            if s.strip():
                chunks.append(s)
    return "\n".join(chunks)


def _issuer() -> QuotePdfIssuer:
    return QuotePdfIssuer(
        name="EMPRESA EXEMPLO LTDA",
        cnpj="11.444.777/0001-61",
        address_line="Rua Teste, 70 Parque - Cidade-Sede - SP CEP: 13.087-240",
        phone="(11) 3000-0000",
        mobile="(11) 90000-0000",
        email="comercial@example.com",
        site="https://www.example.com/",
        ie="111.111.111.111",
    )


def _client() -> QuotePdfClient:
    return QuotePdfClient(
        legal_name="Cliente PDF LTDA",
        cnpj="11.222.333/0001-81",
        email="cliente@example.com",
        phone="(19) 99999-0000",
        street="Rua Cliente",
        number="10",
        complement="",
        district="Centro",
        zip_code="13000-000",
        city="Cidade-Sede",
        state="SP",
    )


def _sample_quote(*, quote_id: int = 2353) -> QuoteRead:
    return QuoteRead(
        id=quote_id,
        cnpj="11222333000181",
        client_name="Cliente PDF LTDA",
        tiflux_client_id=None,
        vhsys_client_id=None,
        status="draft",
        lead_temperature=None,
        billed_by_type="distribuidor",
        billed_by_name="Parceiro X",
        implant_payment_plan="a_vista",
        implant_discount_pct=None,
        implant_discount_value=None,
        implant_labor_hours=10.0,
        implant_labor_hourly_rate=100.0,
        monthly_payment_plan="parcelado_3x",
        monthly_discount_pct=None,
        monthly_discount_value=None,
        monthly_labor_hours=2.0,
        monthly_labor_hourly_rate=80.0,
        client_email="cliente@example.com",
        extra_recipients=[],
        notes="Forma de Pagamento Servicos: Boleto / Forma de Pagamento Produtos: Boleto Mensal",
        title="NOME INTERNO NAO IMPRIMIR",
        tiflux_ticket_number=None,
        vhsys_os_id=None,
        pdf_path=None,
        created_by=1,
        created_at="2026-07-20T12:00:00+00:00",
        updated_at="2026-07-20T12:00:00+00:00",
        submitted_at=None,
        sent_at=None,
        approved_at=None,
        modules=[
            QuoteModule(
                id="implantacao",
                title="Implantação",
                legacy_kind="implantacao",
                show_labor=False,
                payment_plan="a_vista",
                notes="Condicao implant",
                billed_by_name="Fornecedor Modulo",
                billed_by_cnpj="11444777000161",
                sort_order=0,
            ),
            QuoteModule(
                id="mensalidade",
                title="Mensalidade",
                legacy_kind="mensalidade",
                show_labor=True,
                payment_plan="recorrente_anual",
                labor_hours=2.0,
                labor_hourly_rate=80.0,
                sort_order=1,
            ),
        ],
        items=[
            QuoteItemRead(
                id=1,
                quote_id=quote_id,
                section="implantacao",
                name="Setup implant",
                qty=1,
                unit_value=1500.0,
                total_value=1500.0,
                sort_order=0,
            ),
            QuoteItemRead(
                id=2,
                quote_id=quote_id,
                section="mensalidade",
                name="Plano mensal",
                qty=1,
                unit_value=299.9,
                total_value=299.9,
                sort_order=0,
            ),
        ],
    )


def _multi_module_quote(*, extra_modules: int = 4, items_per: int = 5) -> QuoteRead:
    """Orçamento com vários módulos/itens — força 2ª página e stress no bloco pagamento."""
    base = _sample_quote()
    modules = list(base.modules)
    items = list(base.items)
    next_id = 3
    for i in range(extra_modules):
        mid = f"extra_{i}"
        modules.append(
            QuoteModule(
                id=mid,
                title=f"Extra Modulo {i + 1}",
                legacy_kind=None,
                show_labor=False,
                payment_plan="a_vista",
                sort_order=10 + i,
            )
        )
        for j in range(items_per):
            items.append(
                QuoteItemRead(
                    id=next_id,
                    quote_id=base.id,
                    section=mid,
                    name=f"Item extra {i + 1}-{j + 1}",
                    qty=1,
                    unit_value=50.0 + j,
                    total_value=50.0 + j,
                    sort_order=j,
                )
            )
            next_id += 1
    return base.model_copy(update={"modules": modules, "items": items, "notes": "Obs multi"})


def test_quote_display_id_prefix_m() -> None:
    assert quote_display_id(2353) == "M2353"
    assert quote_display_id(1) == "M1"


def test_format_payment_plan_label_recorrente_anual() -> None:
    assert format_payment_plan_label("recorrente_anual") == "Recorrente"
    assert format_payment_plan_label("recorrente_12x") == "Recorrente 12x"
    assert format_payment_plan_label("a_vista") == "À vista"
    assert format_payment_plan_label("12x") == "Parcelado 12x"
    assert format_payment_plan_label("5x", 1666.65) == "Parcelado em 5x de R$ 333,33"
    assert format_payment_plan_label(None) == ""
    assert format_payment_plan_label("") == ""


def test_estimate_section_height_scales_with_items() -> None:
    empty = _estimate_section_height(
        [],
        discount_pct=None,
        discount_value=None,
        labor_hours=None,
        labor_rate=None,
        include_labor=False,
    )
    one = _estimate_section_height(
        [
            QuoteItemRead(
                id=1,
                quote_id=1,
                section="x",
                name="A",
                qty=1,
                unit_value=10,
                total_value=10,
                sort_order=0,
            )
        ],
        discount_pct=None,
        discount_value=None,
        labor_hours=None,
        labor_rate=None,
        include_labor=False,
    )
    # empty usa 1 row placeholder; one item = mesma altura base
    assert empty == one
    many_items = [
        QuoteItemRead(
            id=i,
            quote_id=1,
            section="x",
            name=f"I{i}",
            qty=1,
            unit_value=10,
            total_value=10,
            sort_order=i,
        )
        for i in range(5)
    ]
    many = _estimate_section_height(
        many_items,
        discount_pct=None,
        discount_value=None,
        labor_hours=None,
        labor_rate=None,
        include_labor=False,
    )
    assert abs(many - (one + 4 * (_ROW_H + 2.0))) < 1e-9
    assert many > _BAND_H + 5 * _ROW_H
    with_meta = _estimate_section_height(
        [],
        discount_pct=None,
        discount_value=None,
        labor_hours=None,
        labor_rate=None,
        include_labor=False,
        notes="Obs bloco",
        billed_by_name="Parceiro",
    )
    assert with_meta > empty


def test_estimate_payment_summary_height_is_constant() -> None:
    implant = QuoteModule(
        id="implantacao",
        title="Implantação",
        legacy_kind="implantacao",
        show_labor=False,
        sort_order=0,
    )
    monthly = QuoteModule(
        id="mensalidade",
        title="Mensalidade",
        legacy_kind="mensalidade",
        show_labor=True,
        sort_order=1,
    )
    custom = QuoteModule(
        id="licencas",
        title="Licenças",
        legacy_kind=None,
        show_labor=False,
        sort_order=2,
    )
    two = _estimate_payment_summary_height([(implant, 1.0, 100.0), (monthly, 1.0, 200.0)])
    three = _estimate_payment_summary_height(
        [(implant, 1.0, 100.0), (monthly, 1.0, 200.0), (custom, 1.0, 50.0)]
    )
    assert three == two
    assert two == _GAP * 2 + _ROW_H + _GAP * 2


def test_ensure_space_adds_page_near_bottom() -> None:
    pdf = MagicMock()
    pdf.h = 297.0
    pdf.t_margin = 9.0
    pdf.b_margin = 16.0
    pdf.get_y.return_value = 270.0  # perto do limiar 281
    assert _ensure_space(pdf, 20.0) is True
    pdf.add_page.assert_called_once()


def test_ensure_space_noop_when_fits() -> None:
    pdf = MagicMock()
    pdf.h = 297.0
    pdf.t_margin = 9.0
    pdf.b_margin = 16.0
    pdf.get_y.return_value = 100.0
    assert _ensure_space(pdf, 50.0) is False
    pdf.add_page.assert_not_called()


def test_ensure_space_allows_oversized_block() -> None:
    """Bloco > página útil: não pré-quebra (último recurso = split interno)."""
    pdf = MagicMock()
    pdf.h = 297.0
    pdf.t_margin = 9.0
    pdf.b_margin = 16.0
    pdf.get_y.return_value = 50.0
    usable = 297.0 - 9.0 - 16.0
    assert _ensure_space(pdf, usable + 10.0) is False
    pdf.add_page.assert_not_called()


def test_render_quote_pdf_layout_and_labor_rules(tmp_path: Path) -> None:
    dest = tmp_path / "quote.pdf"
    render_quote_pdf(_sample_quote(), dest, issuer=_issuer(), client=_client(), technician_name="Tecnico Teste")
    assert dest.is_file()
    assert dest.read_bytes()[:4] == b"%PDF"

    text = _pdf_text(dest)
    assert "Orcamento : M2353" in text
    assert "Data:" in text
    assert "Ordem de servi" not in text.lower()
    assert "EMPRESA EXEMPLO LTDA" in text
    assert "11.444.777/0001-61" in text
    assert "DADOS DO CLIENTE" in text
    assert "Cliente PDF LTDA" in text
    assert "Tecnico Teste" in text
    assert "Vendedor:" in text
    assert "E-mail:" in text
    assert "Telefone:" in text
    assert "Tecnico responsavel" not in text
    assert "NOME INTERNO NAO IMPRIMIR" not in text
    assert "Os valores podem sofrer alteracao sem previo aviso" not in text
    assert "Ticket no." not in text
    assert "comercial@example.com" in text
    assert "Rua Teste, 70 Parque" in text
    assert " |?" not in text
    assert "?|" not in text
    assert "example.com" in text
    assert "111.111.111.111" in text
    assert "IMPLANTACAO" in text
    assert "MENSALIDADE" in text
    assert "Assinatura do Prestador" not in text
    assert "Assinatura do Sacado" not in text
    assert "Data do aceite" not in text
    # Mão de obra mensalidade (2h × 80 = 160)
    assert "Horas: 2" in text
    assert "160,00" in text or "R$ 160,00" in text
    # Implantação NÃO deve refletir 10h × 100 (mesmo com campos preenchidos no model)
    assert "Horas: 10" not in text
    assert "1.000,00" not in text and "1000,00" not in text
    # Dados de pagamento: só o grand total (sem linhas por módulo / split fornecedor)
    assert "TOTAL DE HORAS/QTDE DE SERVICOS" not in text
    assert "VALOR TOTAL DOS SERVICOS" not in text
    assert "TOTAL DE PRODUTOS" not in text
    assert "VALOR TOTAL DOS PRODUTOS" not in text
    assert _QUOTE_TOTAL_LABEL in text
    assert "Subtotal (itens)" not in text
    assert "TOTAL LIQUIDO" not in text
    assert "OBSERVACOES" in text
    assert "QTDE" in text
    assert "QTDADE" not in text
    assert "Desconto 0%" not in text
    assert "Forma de Pagamento Servicos" in text
    assert "Obs:" in text
    assert "Condicao implant" in text
    assert "Recorrente" in text
    assert text.count("Faturado por") == 1
    assert "Fornecedor Modulo" in text
    assert "Parceiro X" not in text
    assert "1.500,00" in text or "1500,00" in text
    assert "459,90" in text
    assert "1.959,90" in text or "1959,90" in text
    assert "https://www.example.com/" not in text
    assert "https://www.example.com" in text

    from pypdf import PdfReader

    assert len(PdfReader(str(dest)).pages) == 1


def test_pdf_omits_internal_notes(tmp_path: Path) -> None:
    dest = tmp_path / "internal-notes.pdf"
    secret = "SEGREDO_INTERNO_XYZ_NAO_PDF"
    quote = _sample_quote().model_copy(update={"internal_notes": secret})
    render_quote_pdf(quote, dest, issuer=_issuer(), client=_client())
    text = _pdf_text(dest)
    assert secret not in text
    assert "Observacoes internas" not in text
    assert "SEGREDO_INTERNO" not in text


def test_pdf_renders_installments(tmp_path: Path) -> None:
    dest = tmp_path / "parcelas.pdf"
    quote = _sample_quote()
    mods = list(quote.modules)
    mods[0] = mods[0].model_copy(
        update={
            "payment_plan": "2x",
            "installments_json": [
                {"due_date": "2026-09-11", "amount": 750.0},
                {"due_date": "2026-10-11", "amount": 750.0},
            ],
        }
    )
    quote = quote.model_copy(update={"modules": mods})
    render_quote_pdf(quote, dest, issuer=_issuer(), client=_client())
    text = _pdf_text(dest)
    assert "Parcelado em 2x de R$ 750,00" in text
    assert "Parcela 1" not in text
    assert "11/09/2026" not in text


def test_pdf_simplified_module_hides_line_names(tmp_path: Path) -> None:
    dest = tmp_path / "simple.pdf"
    quote = _sample_quote().model_copy(
        update={
            "modules": [
                QuoteModule(
                    id="licencas",
                    title="Licenças",
                    simplified=True,
                    display_name="Pacote Office",
                    sort_order=0,
                )
            ]
        }
    )
    quote = quote.model_copy(
        update={
            "items": [
                QuoteItemRead(
                    id=1,
                    quote_id=quote.id,
                    section="licencas",
                    name="Item Secreto XYZ",
                    qty=1,
                    unit_value=100,
                    total_value=100,
                    sort_order=0,
                )
            ]
        }
    )
    render_quote_pdf(quote, dest, issuer=_issuer(), client=_client())
    text = _pdf_text(dest)
    assert "Pacote Office" in text
    assert "Item Secreto XYZ" not in text
    assert "ITEM" in text
    assert "QTDE" in text
    assert "QTDADE" not in text
    assert "V. UNIT." in text
    assert "V. TOTAL" in text


def test_pdf_payment_block_not_split_across_pages(tmp_path: Path) -> None:
    """Com vários módulos, o box VALOR TOTAL começa e fecha na mesma página."""
    dest = tmp_path / "multi.pdf"
    quote = _multi_module_quote(extra_modules=4, items_per=6)
    render_quote_pdf(quote, dest, issuer=_issuer(), client=_client())

    from pypdf import PdfReader

    reader = PdfReader(str(dest))
    assert len(reader.pages) >= 2

    total_pages = [
        i
        for i, page in enumerate(reader.pages)
        if _QUOTE_TOTAL_LABEL in (page.extract_text() or "")
    ]
    assert total_pages, f"{_QUOTE_TOTAL_LABEL} ausente"
    assert len(total_pages) == 1


def test_pdf_omits_removed_implantacao_and_follows_order(tmp_path: Path) -> None:
    dest = tmp_path / "quote-reorder.pdf"
    quote = _sample_quote()
    quote = quote.model_copy(
        update={
            "modules": [
                QuoteModule(
                    id="mensalidade",
                    title="Mensalidade",
                    legacy_kind="mensalidade",
                    show_labor=True,
                    labor_hours=2.0,
                    labor_hourly_rate=80.0,
                    sort_order=0,
                ),
                QuoteModule(
                    id="licencas",
                    title="Licenças",
                    legacy_kind=None,
                    show_labor=False,
                    payment_plan="a_vista",
                    sort_order=1,
                ),
            ],
            "items": [
                QuoteItemRead(
                    id=2,
                    quote_id=2353,
                    section="mensalidade",
                    name="Plano mensal",
                    qty=1,
                    unit_value=299.9,
                    total_value=299.9,
                    sort_order=0,
                ),
                QuoteItemRead(
                    id=3,
                    quote_id=2353,
                    section="licencas",
                    name="Office",
                    qty=1,
                    unit_value=100.0,
                    total_value=100.0,
                    sort_order=0,
                ),
            ],
            "implant_payment_plan": None,
            "implant_discount_pct": None,
            "implant_discount_value": None,
        }
    )
    render_quote_pdf(quote, dest, issuer=_issuer(), client=_client())
    text = _pdf_text(dest)
    assert "IMPLANTACAO" not in text
    assert "MENSALIDADE" in text
    assert "LICENCAS" in text or "LICENÇAS" in text or "Licenc" in text
    assert "TOTAL DE HORAS/QTDE DE SERVICOS" not in text
    assert "TOTAL DE PRODUTOS" not in text
    assert "VALOR TOTAL DOS PRODUTOS" not in text
    assert _QUOTE_TOTAL_LABEL in text


def test_pdf_legacy_without_modules_synthesizes_seed(tmp_path: Path) -> None:
    dest = tmp_path / "legacy.pdf"
    quote = _sample_quote().model_copy(update={"modules": []})
    render_quote_pdf(
        quote,
        dest,
        issuer=QuotePdfIssuer(
            name="EMPRESA EXEMPLO LTDA",
            cnpj="11.444.777/0001-61",
            address_line="Rua",
            phone="",
            mobile="",
            email="",
            site="",
        ),
        client=QuotePdfClient(
            legal_name="C",
            cnpj="11.222.333/0001-81",
            email="",
            phone="",
            street="",
            number="",
            complement="",
            district="",
            zip_code="",
            city="",
            state="",
        ),
    )
    text = _pdf_text(dest)
    assert "IMPLANTACAO" not in text
    assert _QUOTE_TOTAL_LABEL in text
    assert "MENSALIDADE" not in text.replace(_QUOTE_TOTAL_LABEL, "")
    assert "OBSERVACOES" in text
    assert "Ticket no." not in text


def test_pdf_header_version_and_monthly_outside_total(tmp_path: Path) -> None:
    dest = tmp_path / "monthly.pdf"
    quote = _sample_quote()
    draft = {
        "allocations": [
            {
                "item_id": 2,
                "fornecedor_name": "Fornecedor",
                "fornecedor_amount": 200.0,
                "intermediador_name": "Intermediador",
                "intermediador_amount": 99.9,
            }
        ],
    }
    render_quote_pdf(
        quote,
        dest,
        issuer=_issuer(),
        client=_client(),
        version_number=3,
        monthly_draft_json=json.dumps(draft),
    )
    text = _pdf_text(dest)
    assert "v3" in text
    assert "MENSALIDADES" in text
    assert "TOTAL MENSALIDADES" in text
    assert "Total mensalidade" not in text
    assert not any(line.strip() == "Total" for line in text.splitlines())
    assert "Mensalidade EMPRESA EXEMPLO LTDA" not in text
    assert "Mensalidade Fornecedor" not in text
    assert "Plano mensal" in text
    assert "Mensalidade:" not in text
    assert "DADOS DE PAGAMENTO" not in text
    assert _QUOTE_TOTAL_LABEL in text
    assert "1.660,00" in text or "1660,00" in text
    assert "1.959,90" not in text and "1959,90" not in text


def test_pdf_payment_lists_monthly_modules_from_license_item_ids(tmp_path: Path) -> None:
    dest = tmp_path / "m365-pay.pdf"
    quote = _sample_quote()
    quote = quote.model_copy(
        update={
            "modules": [
                QuoteModule(
                    id="implantacao",
                    title="Implantação",
                    legacy_kind="implantacao",
                    show_labor=False,
                    sort_order=0,
                ),
                QuoteModule(
                    id="lic",
                    title="M365 - Licenças",
                    legacy_kind=None,
                    show_labor=False,
                    sort_order=1,
                ),
                QuoteModule(
                    id="bak",
                    title="M365 - Backup",
                    legacy_kind=None,
                    show_labor=False,
                    sort_order=2,
                ),
                QuoteModule(
                    id="ges",
                    title="M365 - Gestão e suporte",
                    legacy_kind=None,
                    show_labor=False,
                    sort_order=3,
                ),
            ],
            "items": [
                QuoteItemRead(
                    id=1,
                    quote_id=quote.id,
                    section="implantacao",
                    name="Setup",
                    qty=1,
                    unit_value=1000.0,
                    total_value=1000.0,
                    sort_order=0,
                ),
                QuoteItemRead(
                    id=2,
                    quote_id=quote.id,
                    section="lic",
                    name="Lic",
                    qty=1,
                    unit_value=100.0,
                    total_value=100.0,
                    sort_order=0,
                ),
                QuoteItemRead(
                    id=3,
                    quote_id=quote.id,
                    section="bak",
                    name="Bak",
                    qty=1,
                    unit_value=50.0,
                    total_value=50.0,
                    sort_order=0,
                ),
                QuoteItemRead(
                    id=4,
                    quote_id=quote.id,
                    section="ges",
                    name="Ges",
                    qty=1,
                    unit_value=80.0,
                    total_value=80.0,
                    sort_order=0,
                ),
            ],
        }
    )
    draft = {
        "license_item_ids": [2, 3, 4],
        "charges": [
            {"name": "Lic", "amount": 100.0},
            {"name": "Bak", "amount": 50.0},
            {"name": "Ges", "amount": 80.0},
        ],
    }
    render_quote_pdf(
        quote,
        dest,
        issuer=_issuer(),
        client=_client(),
        monthly_draft_json=json.dumps(draft),
    )
    text = _pdf_text(dest)
    assert "DADOS DE PAGAMENTO" not in text
    assert "TOTAL M365 - LICENCAS" not in text
    assert "TOTAL M365 - BACKUP" not in text
    assert "TOTAL M365 - GESTAO E SUPORTE" not in text
    assert "TOTAL IMPLANTACAO" not in text
    assert _QUOTE_TOTAL_LABEL in text
    assert "TOTAL MENSALIDADES" in text


def test_pdf_monthly_omits_zero_party_amount(tmp_path: Path) -> None:
    dest = tmp_path / "monthly-zero.pdf"
    quote = _sample_quote()
    draft = {
        "allocations": [
            {
                "item_id": 2,
                "fornecedor_name": "Fornecedor",
                "fornecedor_amount": 299.9,
                "intermediador_name": "Intermediador",
                "intermediador_amount": 0.0,
            }
        ],
    }
    render_quote_pdf(
        quote,
        dest,
        issuer=_issuer(),
        client=_client(),
        monthly_draft_json=json.dumps(draft),
    )
    text = _pdf_text(dest)
    assert "Plano mensal" in text
    assert "Mensalidade:" not in text
    assert "Intermediador" not in text


def test_pdf_monthly_product_name_wraps_not_truncated(tmp_path: Path) -> None:
    dest = tmp_path / "monthly-wrap.pdf"
    long_name = (
        "Microsoft 365 | Business Standard - Compromisso Anual (pagamento Mensal)"
    )
    quote = _sample_quote()
    items = list(quote.items)
    items[1] = items[1].model_copy(update={"name": long_name})
    quote = quote.model_copy(update={"items": items})
    draft = {
        "allocations": [
            {
                "item_id": 2,
                "fornecedor_name": "Empresa",
                "fornecedor_amount": 299.9,
                "intermediador_name": "Intermediador",
                "intermediador_amount": 0.0,
            }
        ],
    }
    render_quote_pdf(
        quote,
        dest,
        issuer=_issuer(),
        client=_client(),
        monthly_draft_json=json.dumps(draft),
    )
    text = _pdf_text(dest)
    assert "pagamento Mensal" in text
    assert "Compromisso Anual" in text


def test_pdf_shows_discount_only_when_applied(tmp_path: Path) -> None:
    dest = tmp_path / "discount.pdf"
    quote = _sample_quote()
    mods = list(quote.modules)
    mods[0] = mods[0].model_copy(update={"discount_pct": 10.0})
    quote = quote.model_copy(update={"modules": mods})
    render_quote_pdf(quote, dest, issuer=_issuer(), client=_client())
    text = _pdf_text(dest)
    assert "Desconto" in text


def test_pdf_notes_verbatim_no_hardcoded_disclaimer(tmp_path: Path) -> None:
    dest = tmp_path / "notes.pdf"
    quote = _sample_quote().model_copy(
        update={"notes": "Somente esta obs", "tiflux_ticket_number": "999"}
    )
    render_quote_pdf(quote, dest, issuer=_issuer(), client=_client())
    text = _pdf_text(dest)
    assert "Somente esta obs" in text
    assert "Ticket no." not in text
    assert "Os valores podem sofrer alteracao" not in text


def test_pdf_wraps_long_module_and_general_notes(tmp_path: Path) -> None:
    dest = tmp_path / "notes-wrap.pdf"
    long_general = (
        "Forma de Pagamento Servicos: Boleto bancario com vencimento em 30 dias apos emissao. "
        "Forma de Pagamento Produtos: Boleto mensal recorrente incluso suporte. "
        "Validade desta proposta permanece vigente por 15 dias uteis. "
        "Itens sujeitos a disponibilidade de estoque e agenda de implantacao."
    )
    long_mod = (
        "Condicao deste bloco: implantacao presencial em Cidade-Sede com janela de 5 dias uteis, "
        "incluindo migracao de dados historicos, treinamento da equipe operacional e homologacao "
        "junto ao cliente antes do go-live, sem custo extra de deslocamento no raio metropolitano."
    )
    quote = _sample_quote()
    mods = list(quote.modules)
    mods[0] = mods[0].model_copy(update={"notes": long_mod})
    quote = quote.model_copy(update={"modules": mods, "notes": long_general})
    render_quote_pdf(quote, dest, issuer=_issuer(), client=_client())
    text = _pdf_text(dest)
    assert "metropolitano" in text
    assert "deslocamento" in text
    assert "implantacao" in text
    assert "15 dias uteis" in text
    # corte antigo de 90 chars do bloco nao pode ser o unico trecho impresso
    assert "homologacao" in text


def test_pdf_single_module_fits_one_page(tmp_path: Path) -> None:
    dest = tmp_path / "one-mod.pdf"
    quote = _sample_quote()
    quote = quote.model_copy(
        update={
            "modules": [quote.modules[0]],
            "items": [i for i in quote.items if i.section == "implantacao"],
        }
    )
    render_quote_pdf(quote, dest, issuer=_issuer(), client=_client())
    from pypdf import PdfReader

    assert len(PdfReader(str(dest)).pages) == 1


def test_pdf_brand_logo_on_every_page(tmp_path: Path) -> None:
    from src.quotes.pdf import _BRAND_LOGO_PATH

    assert _BRAND_LOGO_PATH.is_file()
    dest = tmp_path / "brand.pdf"
    quote = _multi_module_quote(extra_modules=4, items_per=6)
    render_quote_pdf(quote, dest, issuer=_issuer(), client=_client())
    from pypdf import PdfReader

    reader = PdfReader(str(dest))
    assert len(reader.pages) >= 2
    for i, page in enumerate(reader.pages):
        assert len(page.images) >= 1, f"pagina {i + 1} sem imagem (logo Gestão)"


def test_pdf_whatsapp_icon_exists() -> None:
    assert _ICON_WHATSAPP.is_file()


def _pdf_uri_links(dest: Path) -> list[str]:
    from pypdf import PdfReader

    reader = PdfReader(str(dest))
    uris: list[str] = []
    for page in reader.pages:
        annots = page.get("/Annots") or []
        for ref in annots:
            obj = ref.get_object()
            action = obj.get("/A")
            if action and action.get("/URI"):
                uris.append(str(action["/URI"]))
    return uris


def test_pdf_issuer_contact_links(tmp_path: Path) -> None:
    dest = tmp_path / "issuer-links.pdf"
    render_quote_pdf(_sample_quote(), dest, issuer=_issuer(), client=_client())
    uris = _pdf_uri_links(dest)
    assert any("wa.me/551130000000" in u for u in uris)
    assert any(u.startswith("mailto:comercial@example.com") for u in uris)
    assert any("example.com" in u for u in uris)


def test_pdf_contact_href_rejects_unsafe_uris() -> None:
    from src.quotes.pdf import _mailto_href, _site_href, _whatsapp_href

    assert _whatsapp_href("(11) 3000-0000") == "https://wa.me/551130000000"
    assert _whatsapp_href("123") is None
    assert _mailto_href("javascript:alert(1)") is None
    assert _mailto_href("comercial@example.com") == "mailto:comercial@example.com"
    assert _site_href("javascript:alert(1)") is None
    assert _site_href("http://evil.example") is None
    assert _site_href("https://evil.example@example.com") is None
    assert _site_href("https://www.example.com") == "https://www.example.com"


def test_pdf_client_name_wraps_not_truncated(tmp_path: Path) -> None:
    dest = tmp_path / "long-name.pdf"
    long_name = (
        "SERVICOS EXEMPLO DE FACILITIES LTDA COMERCIAL INDUSTRIAL E PARTICIPACOES"
    )
    assert len(long_name) > 60
    client = _client()
    client = QuotePdfClient(
        legal_name=long_name,
        cnpj=client.cnpj,
        email=client.email,
        phone=client.phone,
        street=client.street,
        number=client.number,
        complement=client.complement,
        district=client.district,
        zip_code=client.zip_code,
        city=client.city,
        state=client.state,
    )
    render_quote_pdf(_sample_quote(), dest, issuer=_issuer(), client=client)
    text = _pdf_text(dest)
    assert "PARTICIPACOES" in text
    assert "SERVICOS EXEMPLO" in text
    assert long_name[:60] + "..." not in text


def test_pdf_payment_has_only_grand_total(tmp_path: Path) -> None:
    dest = tmp_path / "pay-only.pdf"
    render_quote_pdf(_sample_quote(), dest, issuer=_issuer(), client=_client())
    text = _pdf_text(dest)
    assert _QUOTE_TOTAL_LABEL in text
    assert "TOTAL IMPLANTACAO" not in text
    assert "VALOR TOTAL DOS SERVICOS" not in text
    assert "VALOR TOTAL DOS PRODUTOS" not in text
    assert "Subtotal (itens)" not in text
    assert "TOTAL LIQUIDO" not in text
    assert "Mensalidade:" not in text


def test_pdf_is_mensalidade_flag_excludes_module(tmp_path: Path) -> None:
    dest = tmp_path / "flag-monthly.pdf"
    quote = _sample_quote()
    quote = quote.model_copy(
        update={
            "modules": [
                QuoteModule(
                    id="implantacao",
                    title="Implantação",
                    legacy_kind="implantacao",
                    show_labor=False,
                    is_mensalidade=False,
                    sort_order=0,
                ),
                QuoteModule(
                    id="lic",
                    title="Licenças",
                    is_mensalidade=True,
                    sort_order=1,
                ),
            ],
            "items": [
                QuoteItemRead(
                    id=1,
                    quote_id=quote.id,
                    section="implantacao",
                    name="Setup implant",
                    qty=1,
                    unit_value=1500.0,
                    total_value=1500.0,
                    sort_order=0,
                ),
                QuoteItemRead(
                    id=3,
                    quote_id=quote.id,
                    section="lic",
                    name="M365 flag",
                    qty=1,
                    unit_value=500.0,
                    total_value=500.0,
                    sort_order=0,
                ),
            ],
        }
    )
    render_quote_pdf(quote, dest, issuer=_issuer(), client=_client())
    text = _pdf_text(dest)
    assert "MENSALIDADES" in text
    assert "M365 flag" in text
    assert "1.500,00" in text
    assert "2.000,00" not in text

