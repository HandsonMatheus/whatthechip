"""
vendas/services.py — a lógica do fluxo Cotação → OV (F11.2, §12.19).

Fonte única das três operações; as views/hooks só chamam daqui:

- ``create_draft_for_lot(lot, user)`` — no FECHAMENTO do lote: agrega as
  entradas por (marca, chave de preço) e cria a cotação draft para o
  comprador ativo ÚNICO (dono, 2026-07-16: sempre Wu Quan; 0 ou 2+ ativos →
  não cria, loga — decisão humana). Nenhum preço é gravado: draft é VIVO.
- ``live_quotes(so)`` — resolve as linhas do draft contra a tabela Price
  VIVA (BuyerPricingContext — zero classify, zero query por linha).
- ``confirm(so, user)`` / ``cancel(so, user)`` — confirmação congela ¥ +
  taxa contratual + US$ linha a linha (auditoria cambial); cancelamento é
  sempre auditado (quem/quando), nunca delete.
"""

import logging

from contextlib import contextmanager
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q, Sum
from django.utils import timezone

from .models import (DocSequence, SEQ_SO, STATUS_CANCELLED, STATUS_CONFIRMED,
                     STATUS_DRAFT, SalesOrder, SalesOrderLine)

logger = logging.getLogger(__name__)
_CENT = Decimal('0.01')


def create_draft_for_lot(lot, user=None):
    """Cotação draft do lote fechado. Devolve a SalesOrder ou None (sem
    comprador ativo único / lote sem linha com chave). NUNCA levanta — o
    fechamento do lote não pode travar por causa da venda (padrão F8)."""
    try:
        from pricing.models import Buyer
        buyers = list(Buyer.objects.filter(active=True))
        if len(buyers) != 1:
            logger.warning('vendas: lote %s fechado com %d comprador(es) '
                           'ativo(s) — cotação NÃO criada (esperado: 1).',
                           lot.pk, len(buyers))
            return None
        buyer = buyers[0]

        # Já existe cotação/OV não-cancelada? (re-fechar sem reabrir não duplica)
        if SalesOrder.all_companies.filter(lot=lot).exclude(
                status=STATUS_CANCELLED).exists():
            return None

        # Agregação por (marca, chave) — o resumo por categoria do dono; a
        # marca entra porque o comprador cota POR MARCA (grid da F6). O gen
        # DOBRA na base (fold_gen, dono 2026-07-21): LPDDR4 e LPDDR4X são a
        # MESMA categoria comercial — chaves gravadas pré-fold se fundem na
        # mesma linha aqui (em Python: o fold não é expressável no values()).
        from pricing.models import fold_gen
        raw = (lot.entries.filter(price_tier_value__isnull=False)
               .values('brand', 'price_kind', 'price_gen',
                       'price_tier_value', 'price_tier_unit')
               .annotate(qty=Sum('quantity')).order_by())
        merged = {}
        for row in raw:
            k = (row['brand'] or '', row['price_kind'],
                 fold_gen(row['price_kind'], row['price_gen']),
                 row['price_tier_value'], row['price_tier_unit'])
            merged[k] = merged.get(k, 0) + row['qty']
        unkeyed = (lot.entries.filter(price_tier_value__isnull=True)
                   .aggregate(t=Sum('quantity'))['t'] or 0)

        with transaction.atomic():
            # O número sai do contador do ANO DO LOTE, não do de hoje (§2.2 da
            # convenção): um lote de dezembro vendido em janeiro segue sendo
            # campanha do ano dele. `next_for_lot` é o único lugar que sabe disso.
            ano, numero = SalesOrder.next_for_lot(lot)
            so = SalesOrder(
                lot=lot, buyer=buyer, doc_year=ano, number=numero,
                unkeyed_units=unkeyed)
            so.save()
            for (brand, kind, gen, tv, tu), qty in merged.items():
                SalesOrderLine.all_companies.create(
                    order=so, brand=brand, kind=kind, gen=gen,
                    tier_value=tv, tier_unit=tu, quantity=qty)
        return so
    except Exception:
        logger.exception('vendas: falha ao criar cotação do lote %s', lot.pk)
        return None


def live_quotes(so, ctx=None):
    """[(linha, PriceQuote)] com valores VIVOS (draft) — resolve a chave da
    linha contra a tabela Price atual. Para OV confirmada, use os campos
    congelados da própria linha (unit_rmb/unit_usd).

    ``ctx`` reaproveita um ``BuyerPricingContext`` já montado. Ele custa 3
    queries e a tabela de preço é do COMPRADOR (linha de plataforma, a mesma
    para todas as empresas), então a lista de compras monta um só e passa
    para todas as ordens — senão seriam 3 queries por rascunho na tela."""
    from pricing.engine import BuyerPricingContext
    ctx = ctx or BuyerPricingContext(so.buyer)
    # Origem do LOTE da ordem (2026-08-01): decide a tabela do eMMC.
    _origin = so.lot.origin if so.lot_id else ''
    out = []
    for line in so.lines.all():
        q = ctx.price_from_key(line.kind, line.gen, line.tier_value,
                               line.tier_unit, brand_name=line.brand,
                               origin=_origin)
        out.append((line, q))
    return out


def draft_totals(pairs):
    """Totais vivos de um draft a partir de live_quotes(): (¥, US$, pendentes).
    Linha sem preço (não cotado/fora da grade/não compro) entra em pendentes."""
    total_rmb = Decimal('0.00')
    total_usd = Decimal('0.00')
    pending = []
    for line, q in pairs:
        if q.status == 'PRICED':
            # Faixa (eMCP/uMCP, repactuação 2026-07-27): draft/OV usam o
            # PONTO MÉDIO (value_rmb/value = mid; em preço fixo, é o próprio
            # valor — zero mudança para os demais). O acerto ajusta ao real.
            total_rmb += q.value_rmb() * line.quantity
            total_usd += q.value() * line.quantity
        else:
            pending.append((line, q))
    return total_rmb, total_usd, pending


def usd_da_linha(unit_rmb, quantidade, taxa):
    """¥ → US$ de UMA LINHA. O único lugar do sistema que faz esta conta.

    Dono, 2026-09-10, com a calculadora na mão: *"se 71323×0.1482 são 10.515
    USD, porque o resultado está dando US$ 10487.16? bug?"*. Não era bug, era
    a conta arredondando cedo demais — e a diferença naquela OV foi US$ 28,67.

    O DEFEITO era arredondar o UNITÁRIO e só então multiplicar::

        ¥3 × 0,1482 = 0,4446 → congela 0,44 → × 3.192 un = US$ 1.404,48

    Meio centavo jogado fora POR UNIDADE. Numa linha de 3.192 peças isso é
    US$ 14,68, e o lote inteiro perdia 0,27% — sempre contra a casa, porque o
    ¥3 (o DDR3 commodity) é o preço mais comum e cai para baixo.

    O CERTO é multiplicar primeiro e arredondar o valor da LINHA::

        ¥3 × 3.192 = ¥9.576 → × 0,1482 = US$ 1.419,16

    Aí o erro fica preso em meio centavo POR LINHA, não por unidade: na mesma
    OV, US$ 0,05 em 105 linhas contra os US$ 28,67 de antes.

    ⚠ CONTINUA POR LINHA, e isso não é detalhe: a regra de ouro do dinheiro
      aqui é que o total é a SOMA DO QUE ESTÁ VISÍVEL na tabela. Converter
      `total_rmb × taxa` de uma vez daria um número ainda mais próximo da
      calculadora e quebraria a tabela — foi o bug grave de 07/09, em que o
      dólar do herói SUBIA quando o comprador recusava chips.

    ⚠ E é a fonte ÚNICA de propósito. Até 10/09 esta conta existia em quatro
      lugares — `confirm`, `settlement_totals`, a tela/papel e o JavaScript do
      herói — e eles já divergiam de centavos, com um comentário no código
      admitindo a divergência. Quatro implementações da mesma conta é como o
      parcial de hoje e o final de amanhã dizem valores diferentes para as
      MESMAS recusas.

    Devolve ``None`` quando não há preço ou não há taxa: inventar zero ali
    diria que a linha não vale nada, que é diferente de "não sei quanto vale".
    """
    if unit_rmb is None or taxa is None:
        return None
    return (unit_rmb * quantidade * taxa).quantize(_CENT, ROUND_HALF_UP)


def confirm(so, user, unmasked=False):
    """Draft → CONFIRMADA: congela ¥ unitário + taxa + US$ linha a linha.
    Exige TODAS as linhas cotadas (pendência = erro listando o que falta —
    força o grid do comprador a ser completado antes de vender).

    ``unmasked`` (F12): a mensagem de pendência NOMEIA categorias. Só a
    plataforma vê o rótulo real; empresa-cliente (inclusive o gerente que
    passou a confirmar — dono 2026-08-14) recebe o código C-###."""
    if so.status != STATUS_DRAFT:
        raise ValidationError('Só cotação draft pode ser confirmada.')
    pairs = live_quotes(so)
    _t_rmb, _t_usd, pending = draft_totals(pairs)
    if pending:
        annotate_labels([l for l, _q in pending], unmasked)
        faltam = '; '.join(f'{l.display_label} ({q.status})'
                           for l, q in pending[:8])
        raise ValidationError(
            f'{len(pending)} linha(s) sem preço no grid do comprador — '
            f'complete a cotação antes de confirmar: {faltam}')

    # PLANO_FX Fase C (2026-08-01): a OV HERDA a taxa TRAVADA no fechamento
    # do lote (o acordo com o comprador: mercado do dia do fechar, honrada no
    # pagamento das DUAS pontas). Lote sem trava (legado/fechado sem FxRate)
    # cai na taxa de mercado vigente na confirmação.
    from pricing.engine import current_fx_rate
    rate = (so.lot.fx_rate if so.lot_id and so.lot.fx_rate is not None
            else current_fx_rate(so.buyer)[0])
    if rate is None:
        raise ValidationError(
            'Sem taxa de câmbio: o lote não tem trava e a FxRate está '
            'vazia — rode fetch_fx_rate antes de confirmar.')
    with transaction.atomic():
        total_rmb = Decimal('0.00')
        total_usd = Decimal('0.00')
        for line, q in pairs:
            # Faixa → congela o PONTO MÉDIO (repactuação 2026-07-27); fixo →
            # o próprio valor. O acerto (F11.4) ajusta ao pago real.
            line.unit_rmb = q.value_rmb()
            line.unit_usd = (line.unit_rmb * rate).quantize(_CENT, ROUND_HALF_UP)
            line.save()
            total_rmb += line.unit_rmb * line.quantity
            # Total US$ = SOMA do valor de cada LINHA (`usd_da_linha`), e não
            # do unitário congelado × quantidade. O `unit_usd` acima continua
            # existindo, mas virou EXIBIÇÃO: ele mostra "quanto custa um",
            # arredondado em centavos porque é assim que se escreve dinheiro.
            # Quem manda na conta é o ¥, que é a moeda em que a compra fecha.
            total_usd += usd_da_linha(line.unit_rmb, line.quantity, rate)
        so.fx_usd_rate = rate
        so.total_rmb = total_rmb.quantize(_CENT, ROUND_HALF_UP)
        so.total_usd = total_usd.quantize(_CENT, ROUND_HALF_UP)
        so.status = STATUS_CONFIRMED
        so.confirmed_at = timezone.now()
        so.confirmed_by = user
        so.save()
    return so


def freeze_pending_orders(buyer, user=None):
    """Congela as OVs que ficaram em RASCUNHO por falta de preço, agora que a
    tabela do comprador mudou. Devolve as que congelaram.

    POR QUE existe (dono, 2026-08-18): a OV congela no FECHAMENTO do lote
    (F11.6/F1) — o dono é categórico: "o valor já é congelado pelo próprio
    cliente no momento do fechamento". A exceção é o lote que fecha com uma
    categoria sem preço no grid do comprador: `confirm` é tudo-ou-nada, então
    a OV fica em rascunho esperando. Faltava fechar o laço — aprovar o preço
    não destravava nada, e a compra ficava presa (foi o `LOT/EMI/041`, que
    esperava LPDDR3 1.5GB).

    Chamado de onde um preço é DECIDIDO: `PriceChangeRequest.approve()` e o
    admin do `Price`. Não do `Price.save()` — importação e seed gravam
    centenas de linhas e varreriam as ordens a cada uma.

    ⚠ **Nunca levanta.** Mesmo princípio do F8: o efeito colateral não pode
    derrubar o ato principal. Aprovar preço tem que funcionar mesmo que uma
    ordem se recuse a congelar.
    """
    from tenancy.scope import company_scope
    congeladas = []
    for comp in _empresas_ativas():
        try:
            with company_scope(comp):
                # Só o que JÁ FOI DESPACHADO: aprovar preço não pode
                # atropelar o despacho e dar a venda por fechada antes de a
                # caixa sair (dono, 2026-08-18).
                pendentes = list(SalesOrder.objects.filter(
                    buyer=buyer, status=STATUS_DRAFT,
                    shipped_at__isnull=False,
                    lot__closed_at__isnull=False).select_related('lot'))
                for so in pendentes:
                    try:
                        confirm(so, user)
                        congeladas.append(so)
                    except ValidationError:
                        continue            # ainda falta preço: segue rascunho
                    except Exception:       # noqa: BLE001
                        logger.exception('freeze_pending_orders: OV %s', so.pk)
        except Exception:                   # noqa: BLE001
            logger.exception('freeze_pending_orders: empresa %s', getattr(comp, 'pk', comp))
    return congeladas


def cancel(so, user):
    """Cancela (draft OU confirmada — auditado; é o pré-requisito para
    reabrir um lote com OV confirmada). Nunca delete."""
    if so.status == STATUS_CANCELLED:
        return so
    so.status = STATUS_CANCELLED
    so.cancelled_at = timezone.now()
    so.cancelled_by = user
    so.save()
    return so


def annotate_labels(lines, unmasked: bool):
    """F12 (máscara, dono 2026-07-17): anexa ``display_label`` — plataforma
    vê o rótulo REAL ("Samsung · eMCP LPDDR4 64GB"); empresa-CLIENTE vê o
    código universal LETRA-## (convenção v3 — mesma tabela global da
    bancada/export). Leitura NUNCA cunha código (create=False): linha de
    categoria sem código (legado/kind extinto) mostra '—'."""
    if unmasked:
        for l in lines:
            l.display_label = l.label
        return lines
    from pricing.models import CategoryCode
    for l in lines:
        l.display_label = CategoryCode.label_for_key(
            l.kind, l.gen, l.tier_value, l.tier_unit, create=False) or '—'
    return lines


# ═══ Documento de DESPACHO (dono, 2026-08-18; reescrito em 2026-08-20) ══════
#
# O PDF que o gerente baixa deixou de ser "o PDF do admin com os números
# tampados de ***" e virou um documento PRÓPRIO. Em 2026-08-20 ele deu o passo
# seguinte e virou **documento de despacho**: o papel que viaja com a caixa e
# que a alfândega lê. O resumo por categoria e o cabeçalho são a fonte única
# dele — a view só transporta, o pdf.py só desenha.
#
# ⚠ HISTÓRICO, para quem procurar a decisão antiga: em 2026-08-18 o dono
# AFROUXOU a F12 aqui, deixando o rótulo real (eMMC 64GB) sair ao lado do
# código de caixa. **Isso foi REVERTIDO em 2026-08-20**, a pedido dele: *"o que
# tem que sair aí é a categoria WTC dele, ou seja, em quais caixas eles vão;
# não tem que dizer a capacidade nem marca de nada"*. Note o motivo — não é a
# máscara de permissão voltando, é o documento assumindo o que é: marca e
# capacidade são COMÉRCIO, e comércio viaja na fatura, não na caixa. Por isso
# some para todo mundo, admin inclusive, e não existe mais parâmetro que
# reative.


def _display_name(user) -> str:
    """Nome de quem assina — completo quando existe, senão o login."""
    if user is None:
        return ''
    return (user.get_full_name() or user.get_username()) if hasattr(
        user, 'get_username') else str(user)


def wtc_summary(lines, money=None):
    """[{label, qty, …}] por CATEGORIA WTC, marcas FUNDIDAS.

    As linhas da OV são por (marca, chave) porque o comprador cota por marca —
    então o MESMO código de caixa aparece repetido (Samsung e SanDisk eMMC
    64GB são duas linhas, ambas "B-07"). Para quem confere CAIXA isso é ruído.
    Aqui as repetições somam numa linha só. Exige ``display_label`` já anotado
    (annotate_labels).

    ``money`` = ``{line.pk: (unit_rmb, unit_usd)}`` (só na versão COM preço,
    do admin da empresa). Cada linha ganha ``unit_rmb``/``total_rmb``/
    ``total_usd``. ⚠ O **unitário só sai quando é o MESMO** em todas as
    marcas fundidas naquele código — o comprador cota por marca, então
    "B-07" pode ter dois preços; mostrar um deles seria mentira. Nesse caso o
    unitário vira ``None`` (o PDF desenha '—') e só o TOTAL, que continua
    exato, aparece. Linha sem preço também zera o unitário e conta em
    ``unpriced``.
    """
    merged = {}
    for line in lines:
        key = getattr(line, 'display_label', None) or line.label
        row = merged.setdefault(key, {'label': key, 'qty': 0, 'unit_rmb': None,
                                      'total_rmb': None, 'total_usd': None,
                                      'unpriced': 0, '_units': set()})
        row['qty'] += line.quantity
        if money is None:
            continue
        unit_rmb, unit_usd = money.get(line.pk, (None, None))
        if unit_rmb is None or unit_usd is None:
            row['unpriced'] += line.quantity
            continue
        row['_units'].add(unit_rmb)
        row['total_rmb'] = (row['total_rmb'] or Decimal('0')) + unit_rmb * line.quantity
        row['total_usd'] = (row['total_usd'] or Decimal('0')) + unit_usd * line.quantity
    for row in merged.values():
        unidades = row.pop('_units')
        if money is not None and len(unidades) == 1 and not row['unpriced']:
            row['unit_rmb'] = unidades.pop()
        for campo in ('total_rmb', 'total_usd'):
            if row[campo] is not None:
                row[campo] = row[campo].quantize(_CENT, ROUND_HALF_UP)
    # '—' (categoria sem código: kind extinto/legado) desce para o fim.
    return [v for _k, v in
            sorted(merged.items(), key=lambda kv: (kv[0] == '—', kv[0]))]


def line_money(so):
    """``{line.pk: (unit_rmb, unit_usd)}`` — VIVO no rascunho, CONGELADO na OV
    confirmada. É a mesma fonte que a tela e o PDF comercial usam; não
    reimplemente preço aqui."""
    if so.status != STATUS_DRAFT:
        return {l.pk: (l.unit_rmb, l.unit_usd) for l in so.lines.all()}
    out = {}
    for line, q in live_quotes(so):
        priced = q.status == 'PRICED'
        # Faixa (eMCP/uMCP) usa o PONTO MÉDIO, igual ao draft_totals.
        out[line.pk] = (q.value_rmb(), q.value()) if priced else (None, None)
    return out


def spec_summary(lines):
    """[{type, capacity, qty}] por TIPO × CAPACIDADE reais, marcas FUNDIDAS.

    "eMMC 64GB · 320 un." — a pergunta que o gerente faz ao conferir o lote.
    Ordem: a de ``KIND_CHOICES`` (canônica) e, dentro do tipo, capacidade
    crescente. Ver o aviso de F12 no topo desta seção.
    """
    from pricing.models import KIND_CHOICES
    ordem = {k: i for i, (k, _lbl) in enumerate(KIND_CHOICES)}
    merged = {}
    for line in lines:
        key = (line.kind, line.gen, line.tier_value, line.tier_unit)
        if key not in merged:
            merged[key] = {'type': line.type_label,
                           'capacity': line.capacity_label, 'qty': 0}
        merged[key]['qty'] += line.quantity
    return [v for _k, v in sorted(
        merged.items(),
        key=lambda kv: (ordem.get(kv[0][0], 99), kv[0][1], kv[0][2]))]


def ship_from(company) -> dict:
    """Remetente do embarque (SHIP FROM / 寄件人) — a empresa-cliente.

    O comprador recebe lote de VÁRIAS empresas (eMiner, eRecyclo…) e precisa
    saber de qual veio (dono, 2026-08-18) — por isso o nome sai SEMPRE, mesmo
    sem endereço cadastrado. O endereço vem do ``Company.address``, texto
    livre pelo mesmo motivo do SHIP TO.
    """
    if company is None:
        return {}
    return {
        'name': company.name,
        'lines': [l.strip() for l in (company.address or '').splitlines()
                  if l.strip()],
    }


def ship_to(buyer) -> dict:
    """Destinatário do embarque (SHIP TO / 收貨人) — vazio quando o comprador
    não tem endereço cadastrado.

    O PDF do lote virou também o documento que acompanha o pacote na DHL
    (dono, 2026-08-18). ``lines`` já vem quebrado por linha; o bloco NUNCA é
    inventado — comprador sem endereço simplesmente não desenha a caixa (é
    melhor a transportadora reclamar do que despachar para o lugar errado).

    ⚠ Aqui a contraparte tem NOME. Em toda superfície de empresa-cliente o
    comprador é segredo de plataforma (F11.3: o rótulo é "WhatTheChip") — a
    exceção é este bloco, e só ele: quem embarca precisa saber para onde. O
    nome do COMPRADOR continua fora; o que aparece é o DESTINATÁRIO.
    """
    if buyer is None or not (buyer.ship_to_name or buyer.ship_to_address):
        return {}
    return {
        'name': buyer.ship_to_name,
        'lines': [l.strip() for l in (buyer.ship_to_address or '').splitlines()
                  if l.strip()],
        'email': buyer.ship_to_email,
        'phone': buyer.ship_to_phone,
    }


def company_logo_bytes(company):
    """Bytes do logo da empresa-cliente (E4: blob em ``CompanyLogo``), ou
    None — para carimbar o documento de embarque com a marca de quem embarca.

    Query PRÓPRIA de propósito: a Company é lida em TODA request (middleware,
    header) e não pode arrastar um blob de até 1 MB junto. Nunca levanta —
    logo é enfeite, não pode derrubar o documento.
    """
    if company is None or not getattr(company, 'logo_mime', ''):
        return None
    try:
        from tenancy.models import CompanyLogo
        row = CompanyLogo.objects.filter(company=company).first()
        return bytes(row.data) if row and row.data else None
    except Exception:
        logger.exception('vendas: logo da empresa %s ilegível', company.pk)
        return None


#: CONTEÚDO DECLARADO do envio. A transportadora EXIGE descrição e valor; sem
#: eles o pacote trava, ou é reavaliado por quem não conhece a carga. Texto
#: FIXO e canônico — nunca traduz, é o que a transportadora lê.
#:
#: ⚠ Este texto mudou TRÊS vezes em 2026-08-20, e a terceira é a que vale.
#: Vale conhecer as duas anteriores, porque cada uma corrigiu um erro real:
#:
#: 1. ``PCB CHIPS FOR DISPOSAL`` — **errado, e era a causa do problema.** Em
#:    linguagem de transporte "for disposal" não descreve mercadoria, descreve
#:    RESÍDUO. Desde 1/1/2025 as emendas de e-waste da Convenção de Basileia
#:    criaram a entrada Y49 e passaram a exigir Consentimento Prévio Informado
#:    (procedimento ENTRE ESTADOS) até para e-waste NÃO perigoso. O papel
#:    declarava sozinho a categoria que exige autorização que ninguém tem.
#: 2. ``RECOVERED … TESTED AND GRADED, SOLD FOR REUSE. NOT WASTE.`` — correto
#:    no conteúdo, **exagerado na forma**. Argumentar num campo de descrição
#:    ("não é resíduo!") chama atenção para a pergunta que ninguém fez.
#: 3. O texto de hoje. **Neutro, e isso basta.** Não declara resíduo — logo não
#:    convoca Basileia — e não argumenta nada. É uma remessa simples de
#:    componentes eletrónicos, e o papel diz isso e para por aí.
#:
#: ⚠ Se um dia a transportadora ou a aduana PERGUNTAR, aí sim a fundamentação
#: legal completa (Basileia, Macau, ECCN) entra — está guardada nos três
#: idiomas em ``DESPACHO_MACAU_CONFORMIDADE.md §6``. Responder quando
#: perguntam é uma coisa; antecipar-se num papel que ninguém pediu é outra.
SHIPMENT_DESCRIPTION = 'ELECTRONIC INTEGRATED CIRCUITS (MEMORY ICs)'

#: Faixa do VALOR DECLARADO, em US$ inteiros. **NÃO é o valor da venda** — ver
#: ``declared_value_usd`` para o porquê e para o que isso custa.
SHIPMENT_VALUE_MIN, SHIPMENT_VALUE_MAX = 200, 290


def declared_value_usd(so) -> int:
    """Valor declarado do embarque, em US$ inteiros entre 200 e 290.

    ⚠ **NÃO é o valor comercial da carga, e é assumido como tal.** Decisão do
    dono, 2026-08-20, textual: *"REMOVA O VALOR REAL DA VENDA! Não quero que
    apareça no despacho! O administrativo de ambas as empresas não podem ter
    acesso ao valor real da venda"*. O documento de despacho circula pelo
    administrativo do cliente E do comprador, e o preço fechado entre eles é
    segredo comercial de quem intermedia — o mesmo princípio da F12 e da F11.3,
    aplicado ao papel que viaja com a caixa.

    Por isso a função **não toca em ``so.total_usd``**: não há teto, não há
    ``min()``, não há caminho por onde o valor real chegue aqui. Teto seria
    vazamento parcial — abaixo de 290 o campo entregaria a venda inteira.

    "Aleatório", mas **estável por documento**: sai de um hash do código da OV,
    não de ``random``. Se o gerente imprimir duas vezes e sair valor diferente,
    o papel que já foi para a transportadora deixa de bater com o segundo — e
    divergência de valor declarado é exatamente o que trava um pacote na
    alfândega. Mesmo documento, mesmo número, sempre. Por isso também sai
    SEMPRE, mesmo em ordem ainda sem valor congelado: campo em branco numa
    declaração aduaneira é o que faz o pacote parar.

    ⚠ **O que isto custa, registrado para quem herdar o código:** o valor
    declarado não bate com a fatura comercial, e valor declarado divergente da
    fatura é, por si só, motivo de retenção — em qualquer aduana. O que
    ATENUA aqui: Macau é porto franco (sem tarifa sobre mercadoria geral), então
    não há imposto sendo economizado; o efeito prático é sobre seguro e limite
    de responsabilidade da transportadora, que ficam presos ao valor declarado.
    Isto é decisão do dono sobre a declaração legal da empresa dele, tomada por
    escrito e com o custo dito. Se um dia mudar, muda AQUI, num lugar só.
    """
    import hashlib
    semente = hashlib.md5((so.code or str(so.pk)).encode()).hexdigest()
    faixa = SHIPMENT_VALUE_MAX - SHIPMENT_VALUE_MIN + 1
    return SHIPMENT_VALUE_MIN + int(semente[:8], 16) % faixa


def order_units(so) -> int:
    """Chips DA COMPRA — os precificados MAIS os sem chave de preço.

    Bug de 2026-09-01, achado pelo dono no LOT/002: a coluna "Chips" das duas
    listas (a do comprador e a do cliente) somava só as LINHAS, e linha só
    existe onde há chave de preço. Num registro legado — envio importado do
    controle antigo, sem detalhe por part number — NENHUMA unidade tem chave:
    o total inteiro mora em ``unkeyed_units``. Resultado: uma compra de 12.892
    chips aparecia como **0**.

    Nos lotes normais o erro era pequeno e por isso pior, porque ninguém
    desconfia: o 039 mostrava 10.556 de 10.645, o 041 mostrava 4.595 de 4.663.

    Linhas + sem-chave é a mesma conta que ``manager_document`` já faz para o
    packing list, e é a que bate com ``Lot.total_qty`` (conferido nas oito
    ordens de produção: sem_chave + em_linhas == no_lote em todas). A LISTA
    responde "quantos chips tem nesta compra"; o DETALHE continua separando
    quais viraram dinheiro — a nota "a caixa traz ainda N unidade(s) sem preço
    na tabela" segue lá, e agora ela explica uma diferença que o leitor
    consegue ver, em vez de esconder a diferença inteira.
    """
    return sum(l.quantity for l in so.lines.all()) + (so.unkeyed_units or 0)


def manager_document(so, with_prices=False):
    """Tudo que o documento de DESPACHO desenha, pronto — sem uma linha de
    dinheiro de mercadoria.

    ⚠ **O rótulo é SEMPRE o código de caixa WTC** (dono, 2026-08-20: *"o que tem
    que sair aí é a categoria WTC dele, ou seja, em quais caixas eles vão; não
    tem que dizer a capacidade nem marca de nada"*). Não há mais parâmetro
    ``unmasked``: a máscara aqui deixou de ser questão de PERMISSÃO e virou
    questão de NATUREZA DO DOCUMENTO. Marca e capacidade não são informação de
    despacho — são o comércio, e comércio viaja na fatura. Admin e gerente
    recebem o mesmo papel, e nada de tipo/capacidade sobra nele.

    ``unkeyed`` (chips do lote fora do grid de preço) entra como linha própria:
    sem ele o total não fecha com o lote físico. Mesma conta de
    ``order_units()`` — ver lá por que a lista também tem de fazê-la.
    """
    lines = annotate_labels(list(so.lines.all()), False)
    money = line_money(so) if with_prices else None
    wtc = wtc_summary(lines, money)
    unkeyed = so.unkeyed_units or 0
    total = sum(r['qty'] for r in wtc) + unkeyed
    lot = so.lot
    return {
        'ship_from': ship_from(so.company if so.company_id else None),
        'ship_to': ship_to(so.buyer),
        'company_logo': company_logo_bytes(so.company if so.company_id else None),
        # Conteúdo e valor — exigência da transportadora, SEMPRE preenchidos:
        # campo em branco é o que faz o pacote parar. O valor declarado NÃO é o
        # da venda, por decisão do dono — ver ``declared_value_usd``, onde o
        # porquê e o custo estão escritos.
        'shipment_desc': SHIPMENT_DESCRIPTION,
        'shipment_value': declared_value_usd(so),
        # Dados do envio (dono, 2026-08-20): transportadora, rastreio e data
        # são o que a transportadora procura primeiro. Estavam só na tela.
        'carrier': so.carrier or '',
        'tracking': so.tracking or '',
        'shipped_at': so.shipped_at,
        'so_code': so.code,
        'lot_code': lot.code,
        'status': so.status,
        'company': so.company.name if so.company_id else '',
        # "Emitida em" = a data da ORDEM (congelada no documento), não a do
        # download: dois PDFs do mesmo lote têm que bater (dono, 2026-08-18).
        'issued_at': so.confirmed_at or so.created_at,
        'closed_at': lot.closed_at,
        'closed_by': _display_name(lot.closed_by_user),
        # Câmbio DO FECHAMENTO (a trava do lote — PLANO_FX Fase C). Lote
        # legado sem trava cai na taxa congelada da OV. Não é o preço de
        # nada: é taxa de mercado, pública por decisão do PLANO_FX — por isso
        # sobrevive ao gate de valor.
        'fx_rate': lot.fx_rate if lot.fx_rate is not None else so.fx_usd_rate,
        'fx_from_lot': lot.fx_rate is not None,
        'wtc': wtc,
        'unkeyed': unkeyed,
        'total_units': total,
        # Dinheiro só existe na versão do ADMIN da empresa (dono 2026-08-18:
        # "a única diferença é que tem preços"). Sem with_prices as chaves
        # ficam None e o PDF nem desenha as colunas — a barreira continua
        # ESTRUTURAL para quem não vê valor.
        'with_prices': with_prices,
        'total_rmb': (sum((r['total_rmb'] for r in wtc
                           if r['total_rmb'] is not None), Decimal('0'))
                      if with_prices else None),
        'total_usd': (sum((r['total_usd'] for r in wtc
                           if r['total_usd'] is not None), Decimal('0'))
                      if with_prices else None),
        'unpriced_units': (sum(r['unpriced'] for r in wtc)
                           if with_prices else 0),
    }


def result_document(so, invoice):
    """Tudo que o PDF do RESULTADO desenha, pronto.

    O comprador baixa e manda pro cliente (dono, 2026-08-18) — então este
    documento é a PRESTAÇÃO DE CONTAS da compra: o que foi enviado, o que foi
    recusado, o que foi aceito e quanto disso virou dinheiro, categoria por
    categoria. É o único papel em que o cliente vê a recusa detalhada.

    Rótulo REAL, sem máscara: quem gera é o comprador, e é ele quem manda o
    documento — a máscara F12 protege o conhecimento de categoria nas telas da
    empresa-cliente, não no que o comprador escolhe compartilhar.
    """
    acerto = invoice.settlement
    return _monta_documento(
        so,
        # `{pk: (recusadas, novo_unitário)}` — a MESMA forma que o
        # `settle_and_invoice` recebe, para os dois caminhos (fatura emitida e
        # resultado PARCIAL) alimentarem o mesmo montador.
        recusas={sl.order_line_id: (sl.qty_rejected, sl.new_unit_rmb)
                 for sl in acerto.lines.all()},
        fx=invoice.fx_usd_rate,
        settled_at=acerto.created_at,
        total_rmb=invoice.total_rmb,
        total_usd=invoice.total_usd,
        notas=order_notes(so),
        parcial=False)


def result_preview(so, adjustments, nota=''):
    """O MESMO documento do resultado, a partir das recusas DIGITADAS.

    Dono, 2026-09-04: em Conferência o comprador digita as recusas e não tem
    como mandar isso ao cliente para começar a conversa sobre os chips com
    problema — diagnóstico, explicação, o que for. Este é o papel dessa
    conversa, e ele sai ANTES de a fatura existir.

    ⚠ NÃO PERSISTE NADA. Nem acerto, nem fatura, nem observação, nem
      `received_at` (o `settle_and_invoice` marca o recebimento; aqui não há
      fechamento nenhum para implicar isso). Gerar o parcial dez vezes deixa o
      banco exatamente como estava — é um rascunho impresso, não um estado.

    ⚠ Os totais saem do `settlement_totals`, a MESMA função que a fatura usa.
      É o que garante que o número do papel de hoje seja o número do papel de
      amanhã para as mesmas recusas.

    `nota` é o texto que o comprador digitou no diálogo de fechamento e ainda
    NÃO salvou. Entra no papel com a data de hoje porque é a data que ele terá
    quando for salvo, e porque a observação é justamente onde vive a
    explicação que o parcial existe para transmitir.
    """
    from django.utils import timezone as _tz
    lines = list(so.lines.all())
    total_rmb, total_usd = settlement_totals(lines, adjustments,
                                             so.fx_usd_rate)
    notas = list(order_notes(so))
    if (nota or '').strip():
        notas.append({'at': _tz.now(), 'text': nota.strip()})
    return _monta_documento(
        so, recusas=adjustments, fx=so.fx_usd_rate,
        # Sem data de fechamento: NÃO houve fechamento. O campo sai com
        # travessão, e é a segunda coisa (depois do título) que diz ao cliente
        # que este papel ainda não é o final.
        settled_at=None,
        total_rmb=total_rmb, total_usd=total_usd,
        notas=notas, parcial=True)


def _monta_documento(so, *, recusas, fx, settled_at, total_rmb, total_usd,
                     notas, parcial):
    """O miolo que os dois caminhos dividem — o que muda entre o resultado
    FECHADO e o PARCIAL é só de onde vêm as recusas, a taxa, a data e os
    totais. Um montador só é o que impede os dois papéis de divergirem no
    desenho."""
    from pricing.models import CategoryCode
    linhas, env, rej, ace = [], 0, 0, 0
    # ⚠ A MESMA ordem da tela (dono, 2026-09-10). O `order_by('brand')` sozinho
    #   descarta o `Meta.ordering` do modelo, então dentro da marca a ordem era
    #   a que o banco quisesse devolver — e o papel saía numa ordem, a tela
    #   noutra e a planilha numa terceira. Ordenar aqui em Python, com a mesma
    #   `_grandeza`, é o que mantém as três superfícies dizendo a mesma coisa.
    for line in sorted(so.lines.all(),
                       key=lambda l: (l.brand or '', l.type_label,
                                      _grandeza(l.tier_value, l.tier_unit))):
        n_rej, novo_unit = recusas.get(line.pk, (0, None))
        n_ace = line.quantity - n_rej
        unit = novo_unit if novo_unit is not None else line.unit_rmb
        # ── O US$ DA LINHA (dono, 2026-09-04) ─────────────────────────────
        # O PDF passou a mostrar o par US$/¥ como a tela do comprador, e o
        # dólar tem DUAS origens diferentes — o ramo separado é o que deixa
        # isso visível em vez de escondido num `or`:
        #
        #   · normal   → `line.unit_usd`, CONGELADO no fechamento da OV. É o
        #     mesmo número que a tela lê, então papel e tela não divergem.
        #   · repactuado → o acerto muda o ¥ (`new_unit_rmb`) e não tem par em
        #     US$ para mudar junto; aí, e só aí, o dólar é DERIVADO da taxa
        #     travada. É a única linha do documento em que ele não é congelado.
        # ⚠ Este ramo tinha um defeito: o `(novo_unit * fx)` saía SEM
        #   `.quantize`, então a linha repactuada no papel não batia com a
        #   mesma linha na fatura. Agora o unitário é só EXIBIÇÃO (2 casas) e
        #   quem faz a conta é o `usd_da_linha`, igual em todo lugar.
        if novo_unit is not None:
            unit_usd = ((novo_unit * fx).quantize(_CENT, ROUND_HALF_UP)
                        if fx else None)
        else:
            unit_usd = line.unit_usd
        linhas.append({
            'brand': line.brand or '—',
            'type': line.type_label,
            'capacity': line.capacity_label or '—',
            'wtc': CategoryCode.label_for_key(line.kind, line.gen,
                                              line.tier_value, line.tier_unit,
                                              create=False) or '—',
            'sent': line.quantity,
            'rejected': n_rej,
            'accepted': n_ace,
            'unit_rmb': unit,
            'total_rmb': (unit * n_ace) if unit is not None else None,
            'unit_usd': unit_usd,
            'total_usd': usd_da_linha(unit, n_ace, fx),
            # A REPACTUAÇÃO, para o PAPEL desenhar a seta e o preço antigo
            # (dono, 2026-09-09: "preciso que o sistema de setas seja aplicado
            # tambem no PDF"). O documento é a prestação de contas que o
            # cliente recebe — se a tela mostra que o preço mudou e o papel
            # não, o papel é o que fica na mão dele.
            # `novo_unit` é None quando não houve repactuação: é essa ausência
            # que apaga a seta, e não uma comparação refeita no desenho.
            'novo_rmb': novo_unit,
            'congelado_rmb': line.unit_rmb,
        })
        env += line.quantity
        rej += n_rej
        ace += n_ace
    lot = so.lot
    return {
        'ship_from': ship_from(so.company if so.company_id else None),
        'company_logo': company_logo_bytes(so.company if so.company_id else None),
        'lot_code': lot.code,
        'so_code': so.code,
        # A PROCEDÊNCIA do material (dono, 2026-09-04). Vem pronta do modelo
        # (`origin_doc_label`) e não do `get_origin_display()`, que traduziria
        # para o idioma de quem clicou — ver o comentário no `ORIGIN_DOC`.
        'lot_origin': lot.origin_doc_label,
        # ⚠ Sem o código da FATURA: é papel interno do WhatTheChip e não diz
        # nada a quem recebe este documento (dono, 2026-08-18).
        'company': so.company.name if so.company_id else '',
        # ⚠ O NOME DO COMPRADOR não entra (dono, 2026-08-18): este PDF vai
        # para o cliente, e de quem o WhatTheChip compra é sigilo de negócio.
        'closed_at': lot.closed_at,
        'received_at': so.received_at,
        'settled_at': settled_at,
        # ⚠ Só DATA e TEXTO: a autoria vira "Conferência" no papel (spec
        # §7.1). O cliente sabe que alguém conferiu; não pode saber quem
        # comprou. Cortado AQUI, na origem — não no template —, porque é
        # assim que ninguém reintroduz o nome desenhando a página.
        'notes': [{'at': n['at'], 'text': n['text']} for n in notas],
        # Câmbio do FECHAMENTO (PLANO_FX fase C) — a fatura usa a taxa da OV,
        # que herdou a trava do lote.
        'fx_rate': fx,
        'fx_locked_at': lot.fx_locked_at,
        'lines': linhas,
        'sent': env, 'rejected': rej, 'accepted': ace,
        'order_rmb': so.total_rmb, 'order_usd': so.total_usd,
        'total_rmb': total_rmb, 'total_usd': total_usd,
        # ESPERADO × FINAL, já subtraído (dono, 2026-08-18): a diferença é a
        # informação do documento — é ela que o cliente vai querer explicada.
        'delta_rmb': (total_rmb - so.total_rmb
                      if so.total_rmb is not None else None),
        'delta_usd': (total_usd - so.total_usd
                      if so.total_usd is not None else None),
        # O papel se anuncia: o `render_result_pdf` troca o TÍTULO por
        # "Partial result" quando isto é verdadeiro, e a view troca o nome do
        # arquivo. Uma chave só, lida em dois lugares — não dois caminhos de
        # renderização que podem divergir.
        'partial': parcial,
    }


# ═══ F11.4 — Acerto → Fatura → Pagamentos ═══════════════════════════════════

def settlement_totals(lines, adjustments, rate):
    """``(total_rmb, total_usd)`` de um acerto — A CONTA DA FATURA.

    Extraída do `settle_and_invoice` em 2026-09-04, quando o RESULTADO PARCIAL
    passou a precisar do mesmo número ANTES de existir fatura. Duas
    implementações da mesma conta é como o papel que o cliente recebe hoje
    (parcial) acaba dizendo um valor e o de amanhã (final) outro, para as
    MESMAS recusas — e aí a discussão que o parcial existe para começar vira
    uma discussão sobre o sistema.

    ⚠ O US$ sai do `usd_da_linha`, a fonte única (10/09). Antes esta função
      tinha a conta dela — `(unit × rate).quantize(_CENT)` × qtd — e a tela
      lia o `line.unit_usd` congelado, então as duas divergiam de centavos
      numa OV com muitas linhas. O comentário que estava aqui ADMITIA a
      divergência e dizia que não era correção daquele commit. É correção
      deste.

    `lines` vem pronto de propósito: o `settle_and_invoice` já tem a lista
    carregada e a percorre para gravar as `SettlementLine`, então passar a
    lista evita uma segunda consulta dentro da transação.
    """
    total_rmb = Decimal('0.00')
    total_usd = Decimal('0.00')
    for line in lines:
        rej, novo = adjustments.get(line.pk, (0, None))
        qty = line.quantity - rej
        unit = novo if novo is not None else line.unit_rmb
        total_rmb += unit * qty
        total_usd += usd_da_linha(unit, qty, rate) or Decimal('0.00')
    return (total_rmb.quantize(_CENT, ROUND_HALF_UP),
            total_usd.quantize(_CENT, ROUND_HALF_UP))


def settle_and_invoice(so, adjustments, user, notes=''):
    """RESULTADO do comprador → Acerto + Fatura, num ato atômico (padrão
    Odoo: a OV confirmada fica INTACTA; a fatura carrega o valor final).

    ``adjustments`` = {order_line_pk: (qty_rejected, new_unit_rmb|None)} —
    linhas fora do dict ficam sem ajuste (mantêm qty e ¥ da OV). Sem NENHUM
    ajuste = fatura do valor cheio da OV (acerto vazio, registrado mesmo
    assim — auditoria de que o resultado foi "sem diferenças").

    Regras: só OV CONFIRMADA; só UMA fatura ativa por OV (re-acerto exige
    cancelar a fatura anterior — sem pagamentos); rejeitados ≤ quantidade.
    """
    from .models import (Invoice, SEQ_INVOICE, STATUS_CONFIRMED, Settlement,
                         SettlementLine)
    if so.status != STATUS_CONFIRMED:
        raise ValidationError('Acerto/fatura é de OV CONFIRMADA.')
    if Invoice.all_companies.filter(order=so).exclude(
            status='cancelled').exists():
        raise ValidationError('Esta OV já tem fatura ativa — cancele-a '
                              '(sem pagamentos) para re-acertar.')

    lines = list(so.lines.all())
    by_pk = {l.pk: l for l in lines}
    for pk, (rej, _novo) in adjustments.items():
        line = by_pk.get(pk)
        if line is None:
            raise ValidationError(f'Linha {pk} não é desta OV.')
        if rej > line.quantity:
            raise ValidationError(
                f'{line.label}: rejeitadas ({rej}) > quantidade '
                f'({line.quantity}).')
        # ⚠ O PREÇO também se valida AQUI, e não só na tela (2026-09-09).
        #   A guarda da view protege o formulário do comprador; esta protege o
        #   CONTRATO. O `SettlementLine.new_unit_rmb` não tem validador de
        #   modelo e `.save()` não roda validação: um preço negativo chegando
        #   por qualquer outro caminho — importação de planilha, comando,
        #   admin, um teste — viraria fatura negativa sem uma linha sequer
        #   reclamando. `max_digits=8, decimal_places=2` é o teto real do
        #   campo; passar disso estoura no banco, com erro que não explica.
        if _novo is not None and not (
                Decimal('0') < _novo < Decimal('1000000')):
            raise ValidationError(
                f'{line.label}: preço repactuado fora de faixa ({_novo}).')

    with transaction.atomic():
        # Fechar o resultado IMPLICA que a caixa chegou: se ele não marcou o
        # recebimento antes, marca agora — senão o card de etapas mostraria
        # "Resultado" pronto com "Recebido" em aberto, que é incoerente.
        if so.received_at is None:
            so.received_at = timezone.now()
            so.save(update_fields=['received_at'])
        st = Settlement(order=so, created_by=user, notes=notes)
        st.save()
        # O rascunho cumpriu o papel: daqui em diante quem responde pelas
        # recusas é o ACERTO. Dentro da MESMA transação — fatura emitida com
        # rascunho sobrevivente é a tela lendo duas fontes para o mesmo
        # número, e a que ela escolheria é a errada.
        clear_draft(so)
        # A observação do diálogo de fechamento entra na MESMA lista da aba
        # (spec §6.9) — dois lugares para procurar o que o comprador escreveu
        # é um a mais. O `Settlement.notes` continua gravado acima como
        # registro INTERNO do acerto (quem fechou o quê, com qual observação);
        # a tela e o PDF passam a ler daqui.
        if (notes or '').strip():
            add_order_note(so, notes, user)
        rate = so.fx_usd_rate
        for line in lines:
            rej, novo = adjustments.get(line.pk, (0, None))
            if rej or novo is not None:
                SettlementLine.all_companies.create(
                    settlement=st, order_line=line,
                    qty_rejected=rej, new_unit_rmb=novo)
        # ⚠ A conta saiu deste laço para o `settlement_totals` (2026-09-04) e
        #   virou DOIS laços sobre a MESMA lista já carregada — equivalente,
        #   sem consulta nova, e agora é a única conta que existe: o resultado
        #   PARCIAL chama a mesma função antes de haver fatura.
        total_rmb, total_usd = settlement_totals(lines, adjustments, rate)
        # TAXA DE SERVIÇO congelada aqui (dono, 2026-08-19), como o câmbio: é
        # a do CADASTRO no momento em que a fatura nasce. Mudar
        # `Company.service_fee_pct` depois não reescreve esta venda.
        # ⚠ O total continua CHEIO — é o que o comprador deve. A taxa só
        # muda o que o cliente recebe.
        pct = (so.company.service_fee_pct or Decimal('0.00'))
        fee_rmb = (total_rmb * pct / Decimal('100')).quantize(_CENT, ROUND_HALF_UP)
        fee_usd = (total_usd * pct / Decimal('100')).quantize(_CENT, ROUND_HALF_UP)
        inv = Invoice(
            order=so, settlement=st,
            number=DocSequence.next_number(so.company, SEQ_INVOICE),
            fx_usd_rate=rate,
            total_rmb=total_rmb,
            total_usd=total_usd,
            fee_pct=pct, fee_rmb=fee_rmb, fee_usd=fee_usd,
            issued_by=user)
        inv.save()
    return st, inv


def register_payment(invoice, amount_usd, paid_at, user, reference='',
                     idempotency_key=''):
    """Pagamento em US$ contra a fatura; saldo zero (ou negativo? nunca —
    barra acima do saldo) marca PAGA.

    ``idempotency_key`` (spec v2 §5.4, 2026-08-26) é opcional e vem do
    formulário: com ela, o duplo-clique esbarra na UniqueConstraint
    ``payment_idempotency_per_invoice`` e levanta ``IntegrityError`` em vez
    de criar um segundo pagamento. Quem chama decide o que fazer com o
    conflito — a view do comprador o trata como "já registrado".

    ⚠ Não capture o IntegrityError aqui: ele invalida a transação corrente, e
    quem abriu o ``atomic()`` (a view, junto com o comprovante) é que sabe
    até onde desfazer.

    ⚠ Pode criar um ``Payout`` junto — ver ``_repassar_automatico``. Só para
    empresa com ``payout_on_payment`` ligado, e só na parcela que QUITA.
    """
    from .models import INV_OPEN, INV_PAID, Payment
    if invoice.status != INV_OPEN:
        raise ValidationError('Só fatura EM ABERTO recebe pagamento.')
    if amount_usd <= 0:
        raise ValidationError('Valor do pagamento deve ser positivo.')
    if amount_usd > invoice.balance_usd:
        raise ValidationError(
            f'Pagamento (US$ {amount_usd}) maior que o saldo '
            f'(US$ {invoice.balance_usd}).')
    with transaction.atomic():
        p = Payment(invoice=invoice, amount_usd=amount_usd,
                    paid_at=paid_at, reference=reference, created_by=user,
                    idempotency_key=idempotency_key)
        p.save()
        if invoice.balance_usd <= 0:
            invoice.status = INV_PAID
            invoice.save()
            _repassar_automatico(invoice, p)
    return p


#: Marca que distingue, no extrato do cliente, o repasse que NINGUÉM digitou.
MARCA_REPASSE_AUTOMATICO = 'repasse automático'
#: Teto de `Payout.reference`. A referência do pagamento vem na FRENTE porque é
#: ela que casa com o extrato bancário; o corte, se houver, come a marca.
_REF_MAX = 120


def _repassar_automatico(invoice, pagamento):
    """Registra o repasse sozinho quando o comprador paga DIRETO ao cliente.

    Existe por causa de ``Company.payout_on_payment`` (dono, 2026-09-01): há
    arranjo em que o comprador deposita nas contas do próprio cliente e o WTC
    nunca toca no dinheiro. Ali "comprador pagou" e "cliente recebeu" são o
    MESMO evento, e obrigar um segundo lançamento manual só abre a janela em
    que a tela do cliente diz "a receber" sobre dinheiro que já está na conta
    dele — foi o buraco que as seis vendas de 01/09 caíram, consertado depois
    por comando avulso.

    **Só na parcela que QUITA, e pelo LÍQUIDO inteiro.** Parcial não dispara
    nada: metade do bruto não é metade do líquido (a taxa não é proporcional a
    prestação nenhuma), e chutar um rateio seria inventar um número que
    ninguém combinou. As parcelas se acumulam e o repasse sai de uma vez, com
    a data da ÚLTIMA — a data em que a conta fechou.

    **É o SALDO a repassar, não o líquido cru.** Se alguém já lançou repasse à
    mão nesta fatura, aqui sai só o que falta; se já está tudo repassado, não
    sai nada. Sem isso, ligar a chave numa empresa com histórico dobraria o
    que o cliente vê como recebido.

    **Sem `created_by`.** O `Payout` é o WTC declarando o que pagou, e este
    aqui não foi declarado por pessoa alguma: ele DECORRE do pagamento. Pôr o
    usuário do comprador no campo faria o extrato dizer que a contraparte
    declarou o repasse do WhatTheChip. Quem pagou está no `Payment`, que é
    onde essa pergunta se responde.

    ⚠ **Mesma transação do pagamento, e sem `try/except`.** Nesse arranjo as
    duas pernas são o mesmo fato: registrar uma sem a outra é justamente a
    incoerência que isto veio matar. Engolir o erro devolveria o sistema ao
    estado que estamos consertando, só que em silêncio. Na prática nada aqui
    levanta ``ValidationError`` — a fatura acabou de ser aceita (não está
    cancelada) e o valor é o próprio saldo, sempre positivo por causa da
    guarda — então o que sobra é falha de banco, que já derrubaria a
    transação de qualquer jeito.

    ⚠ Herda o escopo de quem chamou: a escrita passa pelo RLS como qualquer
    outra em `vendas`. Comando que chame `register_payment` fora de
    `company_scope` já falhava antes de existir repasse; isto não muda.
    """
    if not invoice.company.payout_on_payment:
        return None
    resto = invoice.payout_balance_usd
    if resto <= 0:                      # já repassado à mão — nada a fazer
        return None
    ref = (pagamento.reference or '').strip()
    ref = f'{ref} · {MARCA_REPASSE_AUTOMATICO}' if ref \
        else MARCA_REPASSE_AUTOMATICO
    return register_payout(invoice, resto, pagamento.paid_at, user=None,
                           reference=ref[:_REF_MAX])


def register_payout(invoice, amount_usd, paid_at, user, reference=''):
    """REPASSE ao cliente (dono, 2026-08-19) — a perna WhatTheChip → CLIENTE.

    Espelho do ``register_payment``, do outro lado do balcão: lá é o comprador
    quitando o WTC, aqui é o WTC quitando o cliente pelo LÍQUIDO (bruto menos
    a taxa de serviço congelada na fatura).

    Trava no saldo LÍQUIDO, não no total: repassar o valor cheio seria pagar
    do próprio bolso a taxa que a plataforma acabou de cobrar.

    ⚠ Não mexe no `status` da fatura: "paga" ali quer dizer que o COMPRADOR
    quitou. As duas pernas correm em ritmos diferentes de propósito — o WTC
    pode repassar antes de receber, ou depois.
    """
    from .models import Payout
    if invoice.status == 'cancelled':
        raise ValidationError('Fatura cancelada não recebe repasse.')
    if amount_usd <= 0:
        raise ValidationError('Valor do repasse deve ser positivo.')
    if amount_usd > invoice.payout_balance_usd:
        raise ValidationError(
            f'Repasse (US$ {amount_usd}) maior que o líquido a repassar '
            f'(US$ {invoice.payout_balance_usd}).')
    return Payout.all_companies.create(
        invoice=invoice, amount_usd=amount_usd, paid_at=paid_at,
        reference=reference, created_by=user)


def payout_history(invoice):
    """Os repasses desta fatura, do mais novo ao mais velho.

    É o que a tela do CLIENTE mostra como "recebido" — dinheiro que já saiu da
    conta do WhatTheChip. O pagamento do COMPRADOR (``payment_history``) não
    entra aqui e não entra naquela tela: valor, data, referência e comprovante
    daquela perna são a conta do WTC com a contraparte, e quem é a contraparte
    é segredo de mercado (F11.3).
    """
    if invoice is None:
        return []
    return [{'pk': p.pk, 'paid_at': p.paid_at, 'amount_usd': p.amount_usd,
             'reference': p.reference}
            for p in invoice.payouts.all()]


#: Formatos aceitos no comprovante. Foto do app do banco, print da tela ou o
#: PDF do wire — é isso que existe no mundo real.
RECEIPT_MIME = {'PDF': 'application/pdf', 'PNG': 'image/png',
                'JPEG': 'image/jpeg', 'WEBP': 'image/webp'}
RECEIPT_MAX_BYTES = 5 * 1024 * 1024        # foto de celular passa de 1 MB fácil


def _sniff_receipt(blob: bytes):
    """O formato REAL dos bytes, não a extensão do arquivo. Devolve o MIME ou
    levanta ValidationError.

    Extensão é palpite do cliente: um ``.pdf`` pode ser qualquer coisa. PDF sai
    pelo magic; imagem, pelo Pillow — que de quebra recusa SVG (não abre), e
    SVG servido inline é vetor de XSS."""
    if blob[:5] == b'%PDF-':
        return RECEIPT_MIME['PDF']
    try:
        from io import BytesIO
        from PIL import Image
        with Image.open(BytesIO(blob)) as img:
            fmt = img.format
    except Exception:                       # noqa: BLE001
        fmt = None
    if fmt in RECEIPT_MIME:
        return RECEIPT_MIME[fmt]
    raise ValidationError(
        'Formato não suportado no comprovante — use PDF, PNG, JPEG ou WebP.')


def attach_receipt(payment, upload):
    """Guarda o comprovante DENTRO do banco (ver PaymentReceipt).

    Levanta ValidationError em arquivo grande demais ou formato errado — quem
    chama está dentro da transação do pagamento, então recusar aqui desfaz o
    pagamento junto. É o que se quer: pagamento registrado com comprovante
    corrompido é pior do que pagamento nenhum.
    """
    from .models import PaymentReceipt
    blob = upload.read()
    if len(blob) > RECEIPT_MAX_BYTES:
        raise ValidationError(
            f'Comprovante muito grande — máximo '
            f'{RECEIPT_MAX_BYTES // (1024 * 1024)} MB.')
    if not blob:
        raise ValidationError('Comprovante vazio.')
    mime = _sniff_receipt(blob)
    return PaymentReceipt.all_companies.create(
        payment=payment, data=blob, mime=mime, size=len(blob),
        filename=(getattr(upload, 'name', '') or '')[:160])


def order_notes(so):
    """As observações da compra, em ordem cronológica.

    Devolve DICTS e não models de propósito: a tela precisa saber se a nota é
    de quem está olhando (só o autor remove), e isso é pergunta sobre a
    request, não sobre o registro.
    """
    from .models import OrderNote
    return [{'pk': n.pk,
             'at': n.created_at,
             'text': n.text,
             'by': _display_name(n.created_by),
             'by_id': n.created_by_id}
            for n in (OrderNote.objects.filter(order=so)
                      .select_related('created_by'))]


def add_order_note(so, text, user):
    """Registra uma observação. Autor e data são do SERVIDOR (spec §3.10)."""
    from .models import OrderNote
    texto = (text or '').strip()
    if not texto:
        raise ValidationError('Escreva alguma coisa antes de registrar.')
    if len(texto) > 4000:
        raise ValidationError(
            'Observação longa demais (máximo 4.000 caracteres).')
    nota = OrderNote(order=so, text=texto, created_by=user)
    nota.save()
    return nota


def remove_order_note(so, note_pk, user):
    """Remove uma observação — **só o autor** (spec §3.10).

    Não é 404 por não existir e 403 por não ser dele: as duas respostas juntas
    contariam que a nota existe. Uma mensagem só, e o comprador que errou o
    link não descobre nada sobre a compra do vizinho.
    """
    from .models import OrderNote
    nota = OrderNote.objects.filter(order=so, pk=note_pk).first()
    if nota is None or nota.created_by_id != getattr(user, 'pk', None):
        raise ValidationError('Observação não encontrada.')
    nota.delete()


#: Tolerância de comparação de dinheiro (spec v2 §2.5). Sem ela um resíduo de
#: 3,6e-12 faz um lote quitado dizer "PARCIAL".
PAY_TOL = Decimal('0.004')


def payment_kinds(invoice) -> dict:
    """``{pagamento.pk: 'integral'|'parcial'|'quitacao'}`` — o REGISTRO de
    cada parcela (spec v2 §3.9).

    DERIVADO, nunca gravado: o que define o rótulo é o efeito do pagamento
    sobre o saldo NAQUELE instante, e isso já está na sequência. Gravar um
    campo criaria uma segunda verdade que envelhece no primeiro estorno.

    · **integral** — zerou o saldo E foi o primeiro. Pagou tudo de uma vez.
    · **quitacao** — zerou o saldo mas não foi o primeiro. Fechou a conta.
    · **parcial** — não zerou.

    As CHAVES são canônicas e não traduzem; o rótulo é prosa da tela.
    """
    if invoice is None:
        return {}
    saldo = invoice.total_usd or Decimal('0.00')
    saida = {}
    for i, p in enumerate(invoice.payments.all()
                          .order_by('paid_at', 'created_at', 'pk')):
        saldo -= p.amount_usd
        if saldo <= PAY_TOL:
            saida[p.pk] = 'integral' if i == 0 else 'quitacao'
        else:
            saida[p.pk] = 'parcial'
    return saida


def payment_history(invoice, com_autor=False):
    """O histórico de pagamentos da fatura, mais recente primeiro (dono,
    2026-08-18). Sempre em US$ — é a moeda em que ele paga.

    ⚠ ``com_autor`` é **False por padrão**, e o padrão é o seguro: quem
    registra o pagamento é o COMPRADOR, e o nome dele é **segredo de mercado**
    — não pode aparecer em superfície de empresa-cliente (F11.3; a contraparte
    do cliente se chama "WhatTheChip"). Vazou uma vez, em 2026-08-19, quando o
    painel de pagamento do cliente reusou este histórico com a coluna
    "Registrado por". O campo agora só existe quando quem pede é a tela DO
    COMPRADOR — omitir na origem, não esconder no template: template esconde,
    contexto vaza.
    """
    if invoice is None:
        return []
    linhas = []
    for p in invoice.payments.all().order_by('-paid_at', '-created_at'):
        recibo = getattr(p, 'receipt', None)
        linha = {
            'pk': p.pk,
            'paid_at': p.paid_at,
            'amount_usd': p.amount_usd,
            'reference': p.reference,
            'has_receipt': recibo is not None,
            'receipt_name': getattr(recibo, 'filename', '') or '',
        }
        if com_autor:
            linha['by'] = _display_name(p.created_by)
        linhas.append(linha)
    return linhas


def cancel_invoice(invoice, user):
    """Cancela fatura SEM pagamentos (pré-requisito do re-acerto)."""
    from .models import INV_CANCELLED
    if invoice.payments.exists():
        raise ValidationError('Fatura com pagamento não se cancela — '
                              'trate a diferença num novo acerto/registro.')
    invoice.status = INV_CANCELLED
    invoice.cancelled_at = timezone.now()
    invoice.save()
    return invoice


# ═══ F11.6 — a superfície do COMPRADOR (dono, 2026-08-18) ═══════════════════
#
# O comprador vê as OVs de VÁRIAS empresas. Isso é o oposto de tudo o mais no
# sistema, onde a request tem UMA empresa — e é o caso que o `partner_required`
# nunca cobriu: ele roda a view sob `company_scope(buyer.company)`, que para
# comprador de PLATAFORMA (company IS NULL, o caso do Wu Quan) é escopo NENHUM.
# Com RLS+FORCE ativos, consulta sem escopo devolve ZERO linhas em silêncio.
#
# ⚠ A saída escolhida (dono, 2026-08-18) é o LAÇO POR EMPRESA: uma consulta
# dentro do `company_scope` de cada uma. Mais lento — N consultas — mas **o
# Postgres continua sendo a barreira**: um `filter(buyer=...)` esquecido não
# vaza dado de outro cliente, porque a linha nem chega ao Python. A alternativa
# rápida (`platform_scope` + filtro no Python) desliga o filtro do banco e
# deixa a proteção inteira na mão de quem escreve a query — recusada de
# propósito. Quando N de empresas incomodar, o caminho é GUC `app.buyer_id`
# com política RLS própria, NUNCA o platform_scope.
#
# ⚠ MÁSCARA: aqui o rótulo é REAL. O comprador compra chip — o grid de preço
# dele já é por tipo e capacidade. Não use `annotate_labels(..., False)` nesta
# superfície (o `is_unmasked` é superuser-only e devolveria C-### pra ele).


def _empresas_ativas():
    from tenancy.models import Company
    return Company.objects.filter(active=True).order_by('slug')


def orders_for_buyer(buyer):
    """Todas as OVs do comprador, de TODAS as empresas, mais recentes antes.

    Cada item vem com ``stage`` (estágio comercial) já anexado. Canceladas
    ficam de fora: para o comprador elas não existem.
    """
    from tenancy.scope import company_scope
    out, ctx = [], None
    for comp in _empresas_ativas():
        with company_scope(comp):
            # ⚠ O comprador vê o que SAIU — ou o que já estava confirmado
            # (dono, 2026-08-18). A compra existe para ele quando a caixa é
            # despachada; antes disso é lote fechado na bancada do cliente, e
            # mostrar seria prometer caixa que ninguém postou.
            # ⚠⚠ O `Q(confirmada)` NÃO é enfeite: ordem anterior ao despacho
            # existir nasceu confirmada e nunca terá `shipped_at`. Sem ele, a
            # regra nova APAGA da tela toda compra antiga — foi o que
            # aconteceu em 2026-08-18 e o dono viu na hora ("todas as compras
            # do comprador sumiram"). Regra nova não pode reescrever o
            # passado.
            qs = (SalesOrder.objects
                  .filter(buyer=buyer)
                  .filter(Q(shipped_at__isnull=False)
                          | Q(status=STATUS_CONFIRMED))
                  .exclude(status=STATUS_CANCELLED)
                  .select_related('lot', 'company')
                  .prefetch_related('lines', 'invoices', 'invoices__payments'))
            for so in qs:
                # Rascunho não guarda valor nenhum: a lista mostrava "—" em
                # toda linha não congelada e o comprador não fazia ideia do
                # tamanho da compra (correção 2026-08-18, mesma do detalhe).
                # Aqui ele é re-resolvido AO VIVO contra o grid dele.
                if so.status == STATUS_DRAFT:
                    if ctx is None:
                        from pricing.engine import BuyerPricingContext
                        ctx = BuyerPricingContext(buyer)
                    rmb, usd, pendentes = draft_totals(live_quotes(so, ctx))
                    so.est_rmb, so.est_usd = rmb, usd
                    so.stage = order_stage(so, pendentes=len(pendentes))
                else:
                    so.est_rmb = so.est_usd = None
                    so.stage = order_stage(so)
                so.units = order_units(so)
                # A fatura ATIVA (cancelada não conta): é o RESULTADO da
                # conferência — o que ele vai pagar de verdade depois de
                # recusar o que não prestava, e o saldo que falta (dono,
                # 2026-08-19). Mesma coluna existe na lista do cliente.
                so.fatura = next((i for i in so.invoices.all()
                                  if i.status != 'cancelled'), None)
                # ⚠ PAGO e SALDO calculados AQUI DENTRO, e anexados na
                # instância (bug de produção, 2026-09-01). `Invoice.paid_usd`
                # é property: o `aggregate` dispara no momento em que ALGUÉM
                # LÊ, e quem lê é o template — já fora deste `with`. Sem
                # escopo não há GUC, o RLS devolve ZERO pagamento em silêncio,
                # e o saldo vira o total inteiro: a tela mostrava "PAGO" e
                # "falta US$ 6.251,00" na mesma linha, porque o status é
                # COLUNA já carregada e o saldo era CONSULTA preguiçosa.
                # Ficou dez meses invisível porque produção não tinha nenhum
                # pagamento — zero era a resposta certa pelo motivo errado.
                # Regra: dentro de `company_scope`, materialize tudo que a
                # tela vai ler. Property que consulta banco não atravessa
                # escopo.
                so.fatura_pago = so.fatura.paid_usd if so.fatura else None
                so.fatura_saldo = so.fatura.balance_usd if so.fatura else None
                out.append(so)
    # Mesma régua do `sort=n` da tela (2026-09-01): a lista do comprador nasce
    # na ordem do DESPACHO. Sem isto, quem consome `orders_for_buyer` direto
    # (export, testes) veria uma ordem e a tela outra.
    out.sort(key=_PURCHASE_KEY['n'], reverse=True)
    return out


def buys_badge(buyer) -> int:
    """Quantas compras esperam UMA AÇÃO DELE (spec v2 do comprador §5.3).

        badge = (caixas a conferir) + (dívidas em aberto)

    Não conta o que está a caminho (nada a fazer ainda) nem o que já foi
    quitado. **Zero é string vazia na tela, nunca `0`** — o pacote resolve
    isso com `.pnav__b:empty{display:none}`; a view só precisa mandar vazio.

    ⚠ Consulta PRÓPRIA, e não `orders_for_buyer`: o badge aparece em TODA tela
    do painel (preços, catálogo, como funciona), e a lista completa
    re-resolve cotação viva de cada rascunho contra o grid — caro demais para
    pagar em toda página só para desenhar um número. São duas contagens por
    empresa, sem materializar nada.

    ⚠ `sem_preco` NÃO entra. É pendência real e só ele resolve, mas se resolve
    na tela de PREÇOS — somá-la aqui mandaria o comprador para Compras, onde
    não há o que fazer a respeito. Ela aparece do lado certo do balcão pelo
    `BlockedQuote` (spec §3.5).
    """
    from tenancy.scope import company_scope
    from .models import INV_OPEN, INV_PAID, Invoice
    total = 0
    for comp in _empresas_ativas():
        with company_scope(comp):
            base = (SalesOrder.objects
                    .filter(buyer=buyer)
                    .exclude(status=STATUS_CANCELLED)
                    .filter(Q(shipped_at__isnull=False)
                            | Q(status=STATUS_CONFIRMED)))
            # A CONFERIR: confirmada e ainda SEM fatura ativa. O `exclude`
            # sobre a relação reversa tira a ordem que tem QUALQUER fatura
            # viva — que é exatamente a definição de "já conferida".
            total += (base.filter(status=STATUS_CONFIRMED)
                      .exclude(invoices__status__in=(INV_OPEN, INV_PAID))
                      .count())
            # COM SALDO: fatura EM ABERTO. `open` já significa saldo > 0 — o
            # `register_payment` vira para `paid` no instante em que zera, e
            # é invariante do modelo. Contar saldo aqui seria repetir a conta
            # em outro lugar, com uma chance a mais de divergir.
            total += Invoice.objects.filter(order__in=base,
                                            status=INV_OPEN).count()
    return total


# ── A FILA DE COTAÇÃO TRAVADA (spec v2 do comprador §3.5) ────────────────────
# É o `falta preço` do cliente visto do lado de quem pode resolver. A spec faz
# UMA distinção e ela é a coisa toda:
#
#   lacuna   célula vazia numa caixa que ninguém está vendendo ....  pode esperar
#   travado  lote JÁ FECHADO que a plataforma não consegue precificar  FILA DE
#                                                                      TRABALHO
#
# Derivado, nunca armazenado: é a agregação dos rascunhos sem preço por
# (tipo, linha). Não existe modelo `BlockedQuote` — teria que ser mantido em
# sincronia com o grid a cada preço aprovado, e um cache que erra aqui manda o
# comprador cotar o que já cotou.


def blocked_quotes(buyer):
    """A fila: o que a falta de preço DELE está segurando, por linha do grid.

    Devolve ``{linhas, ordens, units, tipos, por_tipo}``:

    · ``linhas`` — uma entrada por (tipo, linha do grid), a mais antiga
      primeiro. É fila: quem espera há mais tempo aparece em cima.
      ``{kind, gen, tier_value, tier_unit, box, row, orders, units, since}``
    · ``ordens`` — pedidos DISTINTOS travados. **Não é a soma dos `orders`**:
      um lote com duas categorias sem preço aparece nas duas linhas e seria
      contado duas vezes. É o número da faixa ("N pedidos travados").
    · ``units`` e ``tipos`` — unidades presas e quantas tabelas travam. É a
      segunda linha da faixa ("N un. em M tabelas").
    · ``por_tipo`` — pedidos distintos por tipo, para o selo VERMELHO da barra
      de tipos (o âmbar continua contando célula sem cotação: são duas contas
      diferentes e somá-las apaga justamente a diferença que importa).

    ⚠ **Conta TODO rascunho, despachado ou não** — e é uma escolha, não
    descuido. `orders_for_buyer` esconde rascunho antes do
    despacho ("mostrar seria prometer caixa que ninguém postou", dono
    2026-08-18), mas aquilo é a lista de COMPRAS: promessa de caixa. Isto aqui
    não mostra compra nenhuma — não nomeia lote, cliente nem vendedor, só diz
    que uma linha do grid está segurando N pedidos. E o lote fechado hoje e
    ainda não postado é o caso MAIS urgente da fila: sem o preço dele a ordem
    não congela, não fatura e não recebe. Fila que esconde metade dos itens
    não é fila. Para restringir ao que ele já vê em Compras, basta somar
    ``.filter(Q(shipped_at__isnull=False))`` ao queryset abaixo.

    ⚠ Só RASCUNHO. Ordem confirmada tem preço congelado linha a linha — o
    `confirm()` recusa qualquer pendência. Não existe ordem confirmada travada.
    """
    from tenancy.scope import company_scope
    from pricing.engine import BuyerPricingContext
    from pricing.models import CategoryCode, fold_gen
    ctx = None
    baldes, ordens = {}, set()
    for comp in _empresas_ativas():
        with company_scope(comp):
            qs = (SalesOrder.objects
                  .filter(buyer=buyer, status=STATUS_DRAFT)
                  .select_related('lot')
                  .prefetch_related('lines'))
            for so in qs:
                if ctx is None:
                    ctx = BuyerPricingContext(buyer)
                # `since` é a data do LOTE, não a da ordem: o que espera é a
                # caixa fechada. O rascunho nasce NO fechamento, então as duas
                # datas coincidem — mas quem manda no relógio é o lote, e
                # `created_at` é só o fallback de dado antigo sem `closed_at`.
                quando = (so.lot.closed_at if so.lot_id and so.lot.closed_at
                          else so.created_at)
                for line, q in live_quotes(so, ctx):
                    if q.status == 'PRICED':
                        continue
                    # A geração DOBRA (fold_gen), aqui como no motor: a chave
                    # gravada pode ser `LPDDR4X` e a linha do grid que ele
                    # edita é `LPDDR4`. Mandá-lo procurar `LPDDR4X` numa
                    # tabela que não tem essa linha seria pior que não avisar.
                    gen = fold_gen(line.kind, line.gen or '')
                    chave = (line.kind, gen, line.tier_value, line.tier_unit)
                    b = baldes.setdefault(chave, {
                        'kind': line.kind, 'gen': gen,
                        'tier_value': line.tier_value,
                        'tier_unit': line.tier_unit,
                        'box': CategoryCode.label_for_key(
                            line.kind, gen, line.tier_value,
                            line.tier_unit, create=False) or '—',
                        'row': f'{gen or line.type_label} '
                               f'{line.capacity_label}'.strip(),
                        'pedidos': set(), 'units': 0, 'since': quando})
                    b['pedidos'].add(so.pk)
                    b['units'] += line.quantity
                    if quando < b['since']:
                        b['since'] = quando
                    ordens.add(so.pk)
    por_tipo = {}
    for b in baldes.values():
        por_tipo.setdefault(b['kind'], set()).update(b['pedidos'])
    linhas = []
    for b in sorted(baldes.values(), key=lambda x: (x['since'], x['row'])):
        b = dict(b)
        b['orders'] = len(b.pop('pedidos'))
        linhas.append(b)
    # `units` soma sem risco de dobra: cada linha da ordem cai em UM balde só.
    return {'linhas': linhas, 'ordens': len(ordens),
            'units': sum(b['units'] for b in linhas),
            'tipos': len(por_tipo),
            'por_tipo': {k: len(v) for k, v in por_tipo.items()}}


# ── A lista de compras: busca, filtro, período e ordenação ───────────────────
# Spec v2 do comprador §5.3. Até 2026-08-26 a lista era "MVP de propósito: sem
# filtro nem paginação", com ordem fixa por data.
#
# ⚠ TUDO EM PYTHON, e não é preguiça: `orders_for_buyer` percorre UMA EMPRESA
# POR VEZ dentro do `company_scope` dela (é assim que o RLS deixa o comprador
# ler várias empresas). Não existe um queryset único onde caiba um `.filter()`
# que valha para todas — a lista já nasce materializada, e filtrar/ordenar aqui
# é o único lugar onde o conjunto INTEIRO existe ao mesmo tempo. É também o que
# faz a contagem de status sair de graça e correta (ver `purchase_counts`).

PURCHASE_SORTS = ('n', 'seller', 'so', 'units', 'val', 'usd', 'due')
PURCHASE_PERIODS = ('any', 'd30', 'd7', 'custom')


def purchase_haystack(so) -> str:
    """Tudo que a busca casa, num campo só e em minúsculas.

    Um `haystack` em vez de N comparações por coluna: a busca é uma caixa só,
    e o comprador não sabe — nem deveria — em qual coluna o termo dele mora.
    Ele digita "DHL", ou metade de um rastreio, ou o nome do cliente.

    ⚠ Cidade e país não são campos: a `Company` guarda endereço como TEXTO
    LIVRE (cada país tem uma estrutura). O endereço inteiro entra no haystack,
    então buscar por cidade FUNCIONA — só não vira coluna.
    """
    emp = so.company if so.company_id else None
    partes = (
        so.lot.code if so.lot_id else '',
        so.code or '',
        emp.name if emp else '',
        emp.code if emp else '',
        (emp.address or '') if emp else '',
        so.carrier or '',
        so.tracking or '',
    )
    return ' '.join(p for p in partes if p).lower()


def purchase_counts(ordens) -> dict:
    """``{stage: n}`` do CONJUNTO COMPLETO, nunca do filtrado.

    A contagem embutida na opção ("A conferir (2)") existe para poupar o
    clique: ela diz quantos EXISTEM. Calculada sobre o recorte já filtrado,
    toda opção não-selecionada mostraria (0) e o comprador concluiria que
    perdeu dado — o oposto do que o número serve para dizer.
    """
    contagem = {}
    for so in ordens:
        contagem[so.stage] = contagem.get(so.stage, 0) + 1
    return contagem


def _result_usd(so):
    """A coluna Resultado como número ordenável.

    Sem fatura ⇒ ``-1``, e é PROPOSITAL (spec §5.3): lote sem resultado não
    tem número para competir, e tratá-lo como zero o empataria com um lote
    quitado. O -1 afunda os dois grupos em ordem legível.
    """
    return so.fatura.total_usd if so.fatura else Decimal('-1')


def data_de_despacho(so):
    """A data que ordena a lista do comprador. NUNCA devolve None.

    Sem despacho registrado, cai na data da ORDEM. Não é chute de embarque —
    é o único instante conhecido que ancora a linha no tempo, e ancorar é
    tudo o que a ordenação precisa.

    ⚠ A primeira versão disto (2026-09-01, manhã) mandava toda ordem sem
    despacho para o TOPO, com o raciocínio "não é caixa velha, é caixa que
    ainda não saiu". Está errado, e o dono viu na hora: *"é impossível que o
    primeiro lote de todos tenha sido o antipenúltimo a despachar"*. O
    sistema não sabe distinguir "ainda não saiu" de "não se sabe quando
    saiu", e tratar os dois como o primeiro caso põe o envio mais antigo da
    operação — LOT/001, de abril — no alto de uma lista ordenada por
    embarque. A data da ordem separa os dois casos sozinha, sem regra
    especial: lote fechado hoje e não despachado fica no topo porque a ordem
    é de hoje; registro legado de abril fica no fim porque a ordem é de
    abril. Uma regra, os dois comportamentos certos.

    A CÉLULA continua mostrando travessão quando não há despacho — o
    fallback ordena, não vira data na tela.
    """
    if so.shipped_at:
        return so.shipped_at
    return timezone.localtime(so.created_at).date()


# `n` = "o mais novo primeiro", e desde 2026-09-01 isso quer dizer DESPACHO,
# não criação (dono: *"o adequado é a ordem que mostra lá seja a ordem de
# ENVIO"*). Para quem COMPRA, a linha do tempo é a da caixa: o que saiu por
# último está a caminho, o que saiu primeiro já chegou. A data de criação da
# ordem é o instante em que o LOTE FECHOU — um fato do vendedor, que pode
# estar meses longe do embarque.
#
# NÃO ordena por `lot.number`: a numeração é POR EMPRESA (unique together
# company+number), então dois clientes têm o lote 41 e o número não forma
# ordem global.
_PURCHASE_KEY = {
    'n':      lambda s: (data_de_despacho(s), s.created_at, s.pk),
    'seller': lambda s: ((s.company.name.lower() if s.company_id else ''), s.pk),
    # ⚠ (ano, número): com o reinício anual, ordenar só pelo número mistura os
    # anos — a OV 0001 de 2027 viria antes da 0041 de 2026.
    'so':     lambda s: (s.doc_year, s.number, s.pk),
    'units':  lambda s: (s.units, s.pk),
    'val':    lambda s: (s.total_rmb or s.est_rmb or Decimal('0'), s.pk),
    'usd':    lambda s: (s.total_usd or s.est_usd or Decimal('0'), s.pk),
    'due':    lambda s: (_result_usd(s), s.pk),
}


def filter_purchases(ordens, *, q='', status='', period='any',
                     dt_from=None, dt_to=None):
    """Recorte da lista. Devolve lista nova; não toca na original."""
    fora = list(ordens)
    termo = (q or '').strip().lower()
    if termo:
        fora = [so for so in fora if termo in purchase_haystack(so)]
    if status:
        fora = [so for so in fora if so.stage == status]
    # ⚠ PERÍODO filtra pela data de DESPACHO, não pela de criação — mesma
    # convenção do Estoque e do Vendas. "Últimos 7 dias" é sobre quando a
    # caixa SAIU, que é o que o comprador tem na cabeça quando pergunta.
    # Ordem sem `shipped_at` (a confirmada legada, anterior ao campo existir)
    # sai de qualquer recorte com período — ela não foi despachada em janela
    # nenhuma, e fingir uma data seria inventar dado.
    hoje = timezone.localdate()
    if period in ('d7', 'd30'):
        from datetime import timedelta
        corte = hoje - timedelta(days=7 if period == 'd7' else 30)
        fora = [so for so in fora
                if so.shipped_at and corte <= so.shipped_at <= hoje]
    elif period == 'custom' and (dt_from or dt_to):
        fora = [so for so in fora
                if so.shipped_at
                and (dt_from is None or so.shipped_at >= dt_from)
                and (dt_to is None or so.shipped_at <= dt_to)]
    return fora


def sort_purchases(ordens, sort='n', desc=True):
    """Ordena pelo campo da spec §5.3; chave desconhecida cai no default."""
    chave = _PURCHASE_KEY.get(sort) or _PURCHASE_KEY['n']
    return sorted(ordens, key=chave, reverse=bool(desc))


@contextmanager
def buyer_order(buyer, pk):
    """A OV ``pk`` do comprador, JÁ dentro do escopo da empresa dona dela.

    Context manager de propósito: ler as linhas, calcular e acertar têm que
    acontecer TODOS sob o mesmo `company_scope` — fora dele o RLS devolve
    zero linhas em silêncio, e o bug apareceria como "OV sem linhas" em vez
    de erro. Levanta ``Http404`` se a OV não é deste comprador.
    """
    from django.http import Http404
    from tenancy.scope import company_scope
    for comp in _empresas_ativas():
        with company_scope(comp):
            # Mesma regra da lista (incluindo o legado confirmado): sem
            # despacho a compra não existe para ele — e 404, não 403: não
            # confirmamos nem que a ordem existe.
            so = (SalesOrder.objects
                  .filter(pk=pk, buyer=buyer)
                  .filter(Q(shipped_at__isnull=False)
                          | Q(status=STATUS_CONFIRMED))
                  .select_related('lot', 'company').first())
            if so is not None:
                yield so
                return
    raise Http404('Ordem de venda não encontrada para este comprador.')


def annotate_sales(orders):
    """Anexa a cada OV da LISTA o que a tela de vendas mostra por linha.

    Uma volta só para as três perguntas que o dono quer responder de relance
    (2026-08-19): *quantos chips saíram*, *quanto se esperava* e *quanto ainda
    tem a receber* — antes a lista só tinha código, status e data, e ele
    precisava abrir ordem por ordem para saber o tamanho de cada uma.

    Campos anexados (nas INSTÂNCIAS, nunca no banco):

    · ``units``       — chips DA ORDEM (o que vira dinheiro; as sem chave de
      preço viajam na caixa e aparecem à parte no detalhe);
    · ``est_rmb``/``est_usd`` — rascunho não guarda valor: o esperado é
      re-resolvido AO VIVO contra o grid do comprador (mesma conta da lista
      dele). Confirmada já tem ``total_rmb``/``total_usd`` congelados;
    · ``fatura``      — a fatura ATIVA (cancelada não conta), ou ``None``;
    · ``receber_usd`` + ``receber_est`` — o que falta entrar. Com fatura é o
      SALDO (final − pago); sem fatura ainda é o esperado, e aí ``receber_est``
      marca que aquilo é estimativa, não promessa.

    ⚠ Cotação viva é cara: o ``BuyerPricingContext`` é reaproveitado por
    comprador (a lista costuma ter um só).
    """
    ctxs = {}
    for so in orders:
        so.units = order_units(so)
        so.est_rmb = so.est_usd = None
        if so.status == STATUS_DRAFT:
            ctx = ctxs.get(so.buyer_id)
            if ctx is None:
                from pricing.engine import BuyerPricingContext
                ctx = ctxs[so.buyer_id] = BuyerPricingContext(so.buyer)
            so.est_rmb, so.est_usd, _pend = draft_totals(live_quotes(so, ctx))
        so.fatura = next((i for i in so.invoices.all()
                          if i.status != 'cancelled'), None)
        if so.status == STATUS_CANCELLED:
            # Ordem cancelada não tem o que receber — e "US$ 0,00" numa linha
            # apagada se lê como dívida quitada, que é outra coisa.
            so.receber_usd, so.receber_est = None, False
        elif so.fatura is not None:
            so.receber_usd, so.receber_est = so.fatura.balance_usd, False
        else:
            so.receber_usd = (so.total_usd if so.total_usd is not None
                              else so.est_usd)
            so.receber_est = so.receber_usd is not None
    return orders


#: Estágios comerciais que o comprador vê. Canônicos (a chave nunca traduz);
#: o rótulo é montado na view/template.
STAGE_SEM_PRECO, STAGE_A_CONGELAR = 'sem_preco', 'a_congelar'
#: ⚠ A CHAVE É HISTÓRICA e o rótulo dela mudou duas vezes; leia antes de
#: "arrumar". Hoje `a_conferir` significa EM TRÂNSITO — a caixa saiu e ainda
#: não chegou. A chave não foi renomeada porque vive na query string
#: (`?status=a_conferir`) e em filtro que o comprador salva no telefone.
STAGE_A_CONFERIR = 'a_conferir'
#: A caixa CHEGOU e espera a conferência dele. Separado do de cima em
#: 2026-09-02, com o bug em produção na mão: o dono marcou o recebimento, a
#: ficha passou a dizer "Recebido ✓ · Conferência" e a LISTA continuou
#: dizendo "Em trânsito" para a mesma compra. Um estágio só não conseguia
#: contar as duas histórias — enquanto o rótulo era o vago "A conferir" isso
#: passava; "Em trânsito" sobre uma caixa entregue é mentira.
STAGE_CONFERENCIA = 'conferencia'
STAGE_FATURADO, STAGE_PARCIAL, STAGE_PAGO = 'faturado', 'parcial', 'pago'


def order_stage(so, pendentes=None) -> str:
    """Em que pé está a compra, do ponto de vista do COMPRADOR.

    Os dois estágios de RASCUNHO são coisas diferentes, e confundi-los foi um
    bug real (dono, 2026-08-18): ele aprovou o preço que faltava e a lista
    continuou dizendo "falta preço seu", travada.

    · ``sem_preco``  — alguma categoria não tem preço no grid DELE. É a única
      pendência que o comprador resolve sozinho: completando a tabela.
    · ``a_congelar`` — todas cotadas, falta só CONGELAR (quem congela é ele,
      decisão do dono 2026-08-18; até então a tela mandava "falar com o
      WhatTheChip" e não havia caminho nenhum).

    ``pendentes`` evita recalcular as cotações vivas quem já as tem em mão.
    """
    if so.status == STATUS_DRAFT:
        if pendentes is None:
            pendentes = len(draft_totals(live_quotes(so))[2])
        return STAGE_SEM_PRECO if pendentes else STAGE_A_CONGELAR
    inv = next((i for i in so.invoices.all() if i.status != 'cancelled'), None)
    if inv is None:
        # Quem separa os dois é o `received_at`, o MESMO campo que o trilho da
        # ficha usa para o passo `recebido`. Uma segunda regra aqui faria a
        # lista e a ficha discordarem de novo, que é o defeito que se está
        # consertando.
        return (STAGE_CONFERENCIA if so.received_at is not None
                else STAGE_A_CONFERIR)
    if inv.status == 'paid':
        return STAGE_PAGO
    return STAGE_PARCIAL if inv.paid_usd else STAGE_FATURADO


def can_settle(so) -> bool:
    """A conferência está ABERTA? — a caixa chegou e ainda não virou fatura.

    Existe como função porque DUAS superfícies precisam da mesma resposta e
    divergir seria um bug silencioso: a tela do comprador decide com ela se
    mostra os campos de recusa e os botões da etapa, e a view do RESULTADO
    PARCIAL decide com ela se aceita o POST. Botão visível e rota permitida
    passam a ser a mesma pergunta, feita uma vez só.

    Não é o mesmo que ``order_stage(so) == STAGE_CONFERENCIA``: aquele só
    exige "não é rascunho", e uma OV CANCELADA já recebida cairia nele. Aqui
    é CONFIRMADA — a mesma exigência do ``settle_and_invoice``.
    """
    from .models import STATUS_CONFIRMED
    return (so.status == STATUS_CONFIRMED
            and so.received_at is not None
            and not any(i.status != 'cancelled' for i in so.invoices.all()))


# ═══ RASCUNHO da conferência (dono, 2026-09-07) ═════════════════════════════

class _RascunhoDaLinha:
    """O mínimo que o laço do `result_rows` espera de uma recusa.

    Existe para o rascunho entrar no MESMO `recusas` que o acerto preenche, em
    vez de um segundo ramo dentro do laço: o desenho da linha continua com um
    caminho só, e a diferença entre rascunho e acerto morre na porta.
    """

    __slots__ = ('qty_rejected', 'new_unit_rmb')

    def __init__(self, qtd, novo=None):
        # `new_unit_rmb` sempre esteve no `__slots__` (o `SettlementLine` tem
        # o campo desde o começo); o que faltava era o rascunho preenchê-lo.
        self.qty_rejected, self.new_unit_rmb = qtd, novo


def draft_rejections(so) -> dict:
    """``{pk da linha: quantidade recusada}`` do rascunho — só o que é válido.

    Intersecta com as linhas da OV e descarta o que não presta: pk de outra
    ordem, valor não-inteiro, negativo ou acima do enviado. A escrita já
    filtra tudo isso; a leitura filtra DE NOVO porque o JSON é o único campo
    do sistema que o banco não valida, e uma tela que quebra por causa de um
    rascunho é pior do que um rascunho perdido.

    Devolve ``{}`` quando não há rascunho — e é isto que faz a tela do
    resultado fechado continuar lendo o ACERTO, e não este registro.
    """
    d = getattr(so, 'settlement_draft', None)
    if d is None or not d.rejections:
        return {}
    quantidades = {l.pk: l.quantity for l in so.lines.all()}
    fora = {}
    for chave, valor in d.rejections.items():
        try:
            pk, qtd = int(chave), int(valor)
        except (TypeError, ValueError):
            continue
        if qtd > 0 and pk in quantidades and qtd <= quantidades[pk]:
            fora[pk] = qtd
    return fora


def draft_prices(so) -> dict:
    """``{pk da linha: novo ¥ unitário}`` do rascunho — só o que é válido.

    Irmã da `draft_rejections`, e pela mesma razão: o JSON é o único campo do
    sistema que o banco não valida, então a leitura filtra DE NOVO. Um preço
    ilegível numa tela de dinheiro é pior que um rascunho perdido.

    ⚠ Preço IGUAL ao congelado não volta daqui. Repactuação é a DIFERENÇA —
      guardar "2.00" onde o congelado já é 2.00 acenderia a seta e escreveria
      um `SettlementLine` dizendo que houve repactuação quando não houve.
    """
    d = getattr(so, 'settlement_draft', None)
    if d is None or not getattr(d, 'prices', None):
        return {}
    congelado = {l.pk: l.unit_rmb for l in so.lines.all()}
    fora = {}
    for chave, valor in d.prices.items():
        try:
            pk = int(chave)
            novo = Decimal(str(valor)).quantize(_CENT, ROUND_HALF_UP)
        except (TypeError, ValueError, InvalidOperation):
            continue
        if pk not in congelado or novo <= 0 or novo >= Decimal('1000000'):
            continue
        if congelado[pk] is not None and novo == congelado[pk]:
            continue
        fora[pk] = novo
    return fora


def save_draft(so, rejections, user=None, notes=None, prices=None):
    """Grava o rascunho e devolve o registro. **Não valida para RECUSAR.**

    É autosave: ele dispara enquanto o comprador digita, e um erro por
    conteúdo viraria mensagem vermelha a cada tecla. Então o contrato é o de
    um bloco de rascunho — guarda o que faz sentido e ignora o resto:

      · pk que não é desta ordem, ou valor não-inteiro → fora;
      · negativo → zero (que é o mesmo que não estar no mapa);
      · maior que o enviado → LIMITADO ao enviado, e não descartado. Descartar
        deixaria na tela o valor anterior, que ele não digitou; limitar mostra
        o teto real da linha, que é o que o campo já impõe no navegador.

    ``notes=None`` NÃO mexe na observação — só um POST que traz o campo é que
    a reescreve. Sem isso, o autosave dos números apagaria o texto que ele
    escreveu no diálogo (o campo não vai junto em todo envio).
    """
    from .models import SettlementDraft
    quantidades = {l.pk: l.quantity for l in so.lines.all()}
    limpo = {}
    for chave, valor in (rejections or {}).items():
        try:
            pk, qtd = int(chave), int(valor)
        except (TypeError, ValueError):
            continue
        if pk not in quantidades:
            continue
        qtd = max(0, min(qtd, quantidades[pk]))
        if qtd:
            limpo[str(pk)] = qtd       # chave em TEXTO: é como o JSON volta
    # ── OS PREÇOS, mesma disciplina ───────────────────────────────────────
    # `prices=None` NÃO mexe no que está gravado, igual ao `notes`: o autosave
    # dos números não pode apagar uma repactuação que o comprador digitou num
    # envio anterior que não trouxe o campo.
    congelado = {l.pk: l.unit_rmb for l in so.lines.all()}
    precos = None
    if prices is not None:
        precos = {}
        for chave, valor in (prices or {}).items():
            try:
                pk = int(chave)
                novo = Decimal(str(valor).replace(',', '.')).quantize(
                    _CENT, ROUND_HALF_UP)
            except (TypeError, ValueError, InvalidOperation):
                continue
            if pk not in congelado or novo <= 0 or novo >= Decimal('1000000'):
                continue
            if congelado[pk] is not None and novo == congelado[pk]:
                continue           # igual ao congelado não é repactuação
            # TEXTO, e não float: `Decimal(float)` é como ¥2,70 vira
            # 2.7000000000000002 e o centavo passa a depender do caminho.
            precos[str(pk)] = f'{novo:.2f}'
    d = SettlementDraft.all_companies.filter(order=so).first()
    if d is None:
        d = SettlementDraft(order=so)
    d.rejections = limpo
    if precos is not None:
        d.prices = precos
    if notes is not None:
        d.notes = (notes or '').strip()
    d.updated_by = user if (user and user.is_authenticated) else None
    d.save()
    # ⚠ DEIXA O `so` APONTANDO PARA O RASCUNHO RECÉM-GRAVADO.
    #   O Django guarda a relação inversa em cache no momento em que alguém
    #   constrói um `SettlementDraft(order=so)` — e este método busca o
    #   registro por queryset, então grava numa instância e deixa OUTRA no
    #   cache. Sem esta linha, um `draft_prices(so)`/`draft_rejections(so)` no
    #   MESMO request lê o rascunho ANTERIOR: o banco já tem o valor novo e a
    #   tela mostra o velho, que é a divergência mais difícil de enxergar que
    #   existe. Pego por um teste que apagava o preço e o via voltar.
    so._state.fields_cache['settlement_draft'] = d
    return d


def clear_draft(so) -> None:
    """Apaga o rascunho. Chamado ao FECHAR o resultado — a partir daí quem
    responde pelas recusas é o acerto, e dois donos da mesma resposta é como
    a tela volta a discordar de si mesma."""
    from .models import SettlementDraft
    SettlementDraft.all_companies.filter(order=so).delete()
    # ⚠ E LIMPA O CACHE, pelo mesmo motivo do `save_draft`: o Django guarda a
    #   relação inversa no `so`, e apagar por queryset não o avisa. Sem esta
    #   linha o `settle_and_invoice` apaga o rascunho e um `draft_prices(so)`
    #   no MESMO request devolve o rascunho APAGADO — a fatura já emitida e a
    #   tela ainda lendo o que o comprador digitou antes de fechar, que é a
    #   "tela lendo duas fontes" contra a qual este método existe.
    so._state.fields_cache.pop('settlement_draft', None)


_BITS_POR_BYTE = Decimal('8')


def _grandeza(tier_value, tier_unit):
    """A capacidade em BYTES — serve para ORDENAR, nunca para mostrar.

    Dono, 2026-09-10: *"agora está o eMMC 128 na primeira linha e abaixo dele
    o de 16GB, está uma bagunça"*. A ordem saía de `sort(key=(type, capacity))`
    e `capacity` é o RÓTULO — texto. No alfabeto, '128GB' < '16GB' < '8GB', que
    é exatamente a bagunça que ele viu.

    ⚠ E NÃO BASTA ler o número do rótulo: o vocabulário tem DUAS unidades, e o
      `pricing/models.py:86` já carrega o aviso de que a diferença é
      case-sensitive — `GB` é gigaBYTE e `Gb` é gigaBIT. Em produção (dump de
      31/08) são 618 linhas em GB e 166 em Gb: um `2Gb` de DDR3 é 0,25GB, e
      ordenar os dois pelo número cru poria um die de 2Gb à frente de um
      pacote de 1GB. Normalizar em bytes é o que faz a comparação ser entre
      capacidades de verdade.

    Sem unidade é a chave PLANA (K9, `tier_value=1`/`tier_unit=''` de
    propósito): o tipo não TEM capacidade, então ele fica na frente em vez de
    fingir um tamanho.
    """
    if not tier_unit:
        return Decimal('-1')
    valor = tier_value if tier_value is not None else Decimal('0')
    if tier_unit == 'Gb':
        return valor / _BITS_POR_BYTE
    if tier_unit == 'Mb':
        # NOR (2026-12-19): megabit → GB. Um NOR de 128Mb é 0,015625 GB — sem
        # esta linha ele entraria como "128 GB" e iria para o FIM da marca, à
        # frente de um eMMC de 64GB.
        return valor / _BITS_POR_BYTE / Decimal('1024')
    return valor


def result_rows(so, com_rascunho=False):
    """``[{'brand': str, 'lines': [...], 'qty', 'rmb'}]`` — o que a tela do
    resultado desenha.

    **Agrupa por MARCA, e dentro dela por capacidade** (dono, 2026-08-18).
    Fundir por capacidade deixaria a tela mais bonita mas cria dedução
    AMBÍGUA em lote PCB, onde o preço é POR MARCA: "recusei 10 de eMMC 64GB"
    não diria de qual marca sai o desconto. Assim cada linha da tela é uma
    linha da OV — o abatimento é sempre exato.

    **Rascunho mostra valor AO VIVO** (correção 2026-08-18, achada em prod no
    lote 042): a OV congelada guarda o ¥ na linha, mas o rascunho não guarda
    NADA — a tela saía com uma parede de "—" e o comprador não tinha como
    saber o que faltava. Agora o rascunho re-resolve contra o grid dele na
    leitura (mesma fonte que a tela do admin usa) e marca linha a linha o que
    está **sem preço**. Valor de rascunho é ESTIMATIVA: quem manda é o
    congelado, e a tela precisa dizer isso.
    """
    from pricing.models import CategoryCode
    # Rascunho: ¥ E US$ vivos. O US$ importa porque a tela do CLIENTE é em
    # dólar — sem ele o admin via "—" na ordem ainda não despachada.
    vivo, vivo_usd = {}, {}
    if so.status == STATUS_DRAFT:
        for line, q in live_quotes(so):
            priced = q.status == 'PRICED'
            vivo[line.pk] = q.value_rmb() if priced else None
            vivo_usd[line.pk] = q.value() if priced else None
    # RESULTADO por linha, quando já houve acerto (dono, 2026-08-18: a tela do
    # CLIENTE tem que ser a mesma tabela — "é o mais importante do vendedor
    # saber"). Sem acerto, recusados = 0 e aprovados = enviados.
    recusas = {}
    inv = next((i for i in so.invoices.all() if i.status != 'cancelled'), None)
    if inv is not None and inv.settlement_id:
        recusas = {sl.order_line_id: sl for sl in inv.settlement.lines.all()}
    elif com_rascunho:
        # ⚠ `com_rascunho` é OPT-IN, e o padrão é não. Esta função desenha a
        #   tela do COMPRADOR e a do CLIENTE (`vendas/views.py`), e o rascunho
        #   é só do comprador (dono, 2026-09-07): recusa pela metade na tela do
        #   cliente lê como acusação, e ele reagiria a um total que o comprador
        #   ainda está montando. O cliente vê a recusa quando o resultado
        #   fecha — ou no PDF parcial, que é mandado quando o comprador QUER
        #   começar a conversa.
        #
        #   Só ANTES da fatura: depois dela quem responde é o acerto, e o
        #   `clear_draft` do fechamento já apagou o rascunho.
        # O rascunho entra pelo MESMO mapa que o acerto, agora com o preço
        # junto: uma linha pode ter só recusa, só repactuação, ou as duas.
        precos = draft_prices(so)
        recusas = {pk: _RascunhoDaLinha(qtd, precos.pop(pk, None))
                   for pk, qtd in draft_rejections(so).items()}
        # …e o que sobrou é repactuação SEM recusa, que também é uma linha.
        for pk, novo in precos.items():
            recusas[pk] = _RascunhoDaLinha(0, novo)
    grupos = {}
    for line in so.lines.all():
        g = grupos.setdefault(line.brand or '—',
                              {'brand': line.brand or '—', 'lines': [],
                               'qty': 0, 'rmb': Decimal('0.00'),
                               'sem_preco': 0, 'rejected': 0, 'accepted': 0,
                               # US$ do grupo (dono, 2026-09-02): a tela do
                               # comprador passou a mostrar o par nas três
                               # colunas de dinheiro, e a FAIXA da marca tem de
                               # somar exatamente as linhas dela nas DUAS
                               # moedas. Somar só ¥ e converter a faixa pela
                               # taxa daria um número que não bate com a soma
                               # dos US$ das linhas — divergência de centavos
                               # que aparece justamente no total.
                               'usd': Decimal('0.00'),
                               'pago_usd': Decimal('0.00'),
                               # ¥ que a RECUSA tirou do grupo (2026-09-07).
                               # Mora aqui e não na tela porque a faixa da
                               # marca tem de somar exatamente as linhas dela
                               # — faixa dizendo um número e linhas dizendo
                               # outro é o erro que só aparece depois.
                               'perda_rmb': Decimal('0.00'),
                               # ¥ do que sobrou de pé no grupo. Existe desde
                               # 2026-08-27, quando a conferência ganhou a
                               # coluna de RESULTADO por linha: o subtotal da
                               # marca precisa somar a mesma coisa que as
                               # linhas dela, senão a faixa do grupo diz um
                               # número e as linhas embaixo dizem outro.
                               'pago_rmb': Decimal('0.00')})
        # ── DOIS PREÇOS POR LINHA, e confundi-los é o bug (2026-09-09) ────
        #   CONGELADO → o combinado. Alimenta o ESPERADO, e NÃO se move nunca:
        #     é ele que permite mostrar "combinado × conferido" lado a lado,
        #     que é como o cliente entende uma queda em vez de levar um susto.
        #   APLICADO  → o que virou dinheiro. É o congelado, ou o repactuado
        #     quando o comprador mexeu no preço.
        #
        # O `unit` sozinho alimentava os dois. Repactuar sem separá-los faria
        # o ESPERADO andar junto com o RESULTADO — e a diferença, que é a
        # informação inteira, desapareceria da tela.
        if so.status == STATUS_DRAFT:
            cong, cong_usd, estimado = (vivo.get(line.pk),
                                        vivo_usd.get(line.pk), True)
        else:
            cong, cong_usd, estimado = line.unit_rmb, line.unit_usd, False
        total = (cong * line.quantity) if cong is not None else None
        # ⚠ ESPERADO em US$: `usd_da_linha` do CONGELADO, não `cong_usd ×
        #   quantidade`. O `cong_usd` é o unitário de exibição, arredondado em
        #   centavos; multiplicá-lo é o defeito de 10/09 (US$ 28,67 numa OV).
        #   ⚠ No RASCUNHO a taxa da OV ainda não existe — ali o `cong_usd` vem
        #     da cotação viva e continua sendo a base, porque não há o que
        #     congelar ainda.
        if estimado:
            total_usd = ((cong_usd * line.quantity)
                         if cong_usd is not None else None)
        else:
            total_usd = usd_da_linha(cong, line.quantity, so.fx_usd_rate)
        sl = recusas.get(line.pk)
        rej = sl.qty_rejected if sl else 0
        novo = getattr(sl, 'new_unit_rmb', None) if sl is not None else None
        unit, unit_usd = cong, cong_usd
        if novo is not None and cong is not None:
            unit = novo
            # ⚠ O US$ da linha REPACTUADA é derivado da taxa TRAVADA da OV —
            #   o `new_unit_rmb` não tem par em dólar para vir congelado. É a
            #   mesma conta que o `settlement_totals` faz para a fatura e que
            #   o `_monta_documento` faz para o papel: arredonda em CENTAVOS
            #   por linha e só então multiplica pela quantidade. Derivar o
            #   TOTAL da taxa continua proibido — o que se deriva aqui é o
            #   UNITÁRIO, e o total segue sendo soma de linhas.
            unit_usd = ((novo * so.fx_usd_rate).quantize(_CENT, ROUND_HALF_UP)
                        if so.fx_usd_rate else None)
        ace = line.quantity - rej
        # PAGO em US$ pela mesma fonte única — é o número que tem de fechar
        # com a fatura, e a fatura usa o `usd_da_linha`.
        pago_usd = (((unit_usd * ace) if unit_usd is not None else None)
                    if estimado else usd_da_linha(unit, ace, so.fx_usd_rate))
        g['lines'].append({
            'pk': line.pk,
            'type': line.type_label,
            'capacity': line.capacity_label or '—',
            # Código de caixa: o vocabulário que ele e a bancada compartilham.
            'wtc': CategoryCode.label_for_key(line.kind, line.gen,
                                              line.tier_value, line.tier_unit,
                                              create=False) or '—',
            'qty': line.quantity,
            'rejected': rej,
            'accepted': ace,
            # ⚠ O QUANTO a recusa custou, em ¥ — e agora vem do SERVIDOR
            #   (2026-09-07). Antes só existia enquanto ele digitava: o número
            #   aparecia com a tecla e sumia no F5, o que é a definição de
            #   estar no lugar errado. `None` sem preço: inventar zero ali
            #   diria que a recusa não custou nada.
            'perda_rmb': (unit * rej) if (unit is not None and rej) else None,
            # UNITÁRIO = o APLICADO. É o que a tela mostra na coluna e o que a
            # fórmula da planilha multiplica pelos aprovados; se aqui viesse o
            # congelado, o RESULTADO da planilha sairia errado depois de uma
            # repactuação.
            'unit_rmb': unit,
            'unit_usd': unit_usd,
            # ⚠ ESPERADO = o CONGELADO × enviados. Não se move.
            'total_rmb': total,
            'total_usd': total_usd,
            # A REPACTUAÇÃO, para a tela desenhar a seta e dizer de onde veio.
            # `novo_rmb` é None quando o preço não foi tocado — é essa
            # ausência que apaga a seta, e não uma comparação refeita na tela.
            'novo_rmb': novo,
            'congelado_rmb': cong,
            'congelado_usd': cong_usd,
            # Os dois campos CRUS da capacidade, para a ordenação (`_grandeza`)
            # não ter de reparsear o rótulo — e para a planilha e o papel
            # ordenarem pela MESMA conta que a tela.
            'tier_value': line.tier_value,
            'tier_unit': line.tier_unit,
            # ¥/US$ do que foi ACEITO — é o que virou dinheiro de verdade.
            'pago_rmb': (unit * ace) if unit is not None else None,
            'pago_usd': pago_usd,
            'estimado': estimado,
            'sem_preco': unit is None,
            'tem_resultado': inv is not None,
        })
        g['qty'] += line.quantity
        g['rejected'] += rej
        g['accepted'] += ace
        if total is not None:
            # ESPERADO do grupo: congelado. PAGO e PERDA: aplicado.
            g['rmb'] += total
            g['pago_rmb'] += (unit * ace)
            g['perda_rmb'] += (unit * rej)
        # ⚠ A FAIXA soma os MESMÍSSIMOS valores que as linhas mostram — os
        #   locais `total_usd` e `pago_usd`, não uma segunda conta a partir do
        #   unitário. É o que garante que a banda da marca feche com o que
        #   está escrito embaixo dela; recalcular aqui era como o PDF acabava
        #   com faixas que não somavam o total (defeito de 10/09).
        #
        #   Condição PRÓPRIA, e não o `else` do ¥: o par pode ter ¥ sem US$
        #   (rascunho com cotação viva sem taxa). Pendurar o US$ no mesmo `if`
        #   faria o grupo somar zero em silêncio nesse caso.
        if total_usd is not None:
            g['usd'] += total_usd
        if pago_usd is not None:
            g['pago_usd'] += pago_usd
        if cong_usd is None:
            g['sem_preco'] += line.quantity
    for g in grupos.values():
        # Tipo em ordem alfabética; dentro do tipo, capacidade CRESCENTE — em
        # bytes, não no rótulo (ver `_grandeza`).
        g['lines'].sort(key=lambda r: (r['type'],
                                       _grandeza(r['tier_value'],
                                                 r['tier_unit'])))
    return sorted(grupos.values(), key=lambda g: g['brand'])


def _entry_spec(e) -> str:
    """A spec que o comprador confere no PN: capacidade, ou NAND+RAM no
    combo (é assim que eMCP/uMCP são anunciados e conferidos)."""
    if e.is_emcp and (e.emcp_nand or e.emcp_ram):
        return ' + '.join(p for p in (e.emcp_nand, e.emcp_ram) if p)
    return e.capacity or '—'


def lot_chips(so):
    """TODO chip do lote, PN a PN — a aba de detalhe do comprador (dono,
    2026-08-18: "seria aí onde o comprador olha detalhe por detalhe").

    Cada linha traz PN, marca, tipo, spec, quantidade, a CAIXA WTC em que ele
    foi despachado e o preço da categoria. O preço vem da OV (congelado) ou do
    grid vivo (rascunho) — a MESMA fonte da tabela de cima, casando pela chave
    de preço (marca × kind/gen/faixa). PN sem chave de preço aparece com "—":
    ele viaja na caixa mas não entra no comércio, e o comprador precisa ver
    isso em vez de achar que sumiu.

    ⚠ Roda DENTRO do `company_scope` da dona (o `buyer_order` abre) — o lote é
    da empresa-cliente e o RLS devolveria zero linhas fora dele.
    """
    from estoque.models import InventoryEntry
    from pricing.models import CategoryCode
    vivo = {}
    if so.status == STATUS_DRAFT:
        for line, q in live_quotes(so):
            vivo[line.pk] = q.value_rmb() if q.status == 'PRICED' else None
    precos = {}
    for line in so.lines.all():
        unit = vivo.get(line.pk) if so.status == STATUS_DRAFT else line.unit_rmb
        precos[(line.brand or '', line.kind, line.gen,
                line.tier_value, line.tier_unit)] = unit

    linhas, total_qty, total_rmb = [], 0, Decimal('0.00')
    for e in (InventoryEntry.objects.filter(lot=so.lot)
              .order_by('brand', 'part_number')):
        chave = (e.brand or '', e.price_kind, e.price_gen,
                 e.price_tier_value, e.price_tier_unit)
        unit = precos.get(chave)
        total = (unit * e.quantity) if unit is not None else None
        linhas.append({
            'pn': e.part_number,
            'brand': e.brand or '—',
            'type': e.chip_type or '—',
            'spec': _entry_spec(e),
            'qty': e.quantity,
            'wtc': (CategoryCode.label_for_key(
                e.price_kind, e.price_gen, e.price_tier_value,
                e.price_tier_unit, create=False) or '—') if e.price_kind else '—',
            'unit_rmb': unit,
            'total_rmb': total,
        })
        total_qty += e.quantity
        if total is not None:
            total_rmb += total
    return {'linhas': linhas, 'qty': total_qty, 'rmb': total_rmb}


#: Etapas da compra, na ordem em que acontecem. Chaves CANÔNICAS (nunca
#: traduzem); o rótulo é montado no template.
STEP_FECHADO, STEP_ENVIADO, STEP_RECEBIDO = 'fechado', 'enviado', 'recebido'
STEP_RESULTADO, STEP_PAGAMENTO = 'resultado', 'pagamento'


def order_steps(so):
    """O card de etapas: por onde a compra passou, onde está, para onde vai.

    Cinco etapas, cada uma com data REAL. "Enviado" entrou com a F4 (o cliente
    registra transportadora, rastreio e data).

    Cada item: ``{key, date, state}``:

      · ``done``    — tem data;
      · ``current`` — a primeira SEM data que ainda não foi ultrapassada: é o
        que falta fazer AGORA;
      · ``pulado``  — sem data, mas uma etapa POSTERIOR já aconteceu. É o
        cliente que esqueceu de registrar o envio e a caixa chegou assim
        mesmo — nada bloqueia isso, e a tela não pode mentir dizendo que a
        compra está "aguardando envio" com o resultado já fechado;
      · ``todo``    — ainda vem pela frente.
    """
    inv = next((i for i in so.invoices.all() if i.status != 'cancelled'), None)
    pago = inv.balance_usd <= 0 if inv is not None else False
    passos = [
        {'key': STEP_FECHADO,   'date': so.lot.closed_at if so.lot_id else None},
        {'key': STEP_ENVIADO,   'date': so.shipped_at},
        {'key': STEP_RECEBIDO,  'date': so.received_at},
        {'key': STEP_RESULTADO, 'date': inv.settlement.created_at if inv else None},
        {'key': STEP_PAGAMENTO, 'date': (inv.payments.order_by('-paid_at')
                                         .values_list('paid_at', flat=True)
                                         .first() if pago else None)},
    ]
    ultimo_com_data = max((i for i, p in enumerate(passos)
                           if p['date'] is not None), default=-1)
    corrente = True
    for i, p in enumerate(passos):
        if p['date'] is not None:
            p['state'] = 'done'
        elif i < ultimo_com_data:
            p['state'] = 'pulado'
        elif corrente:
            p['state'] = 'current'
            corrente = False
        else:
            p['state'] = 'todo'
    return passos


#: Rastreio clicável por transportadora. Chave = o que o cliente digita,
#: normalizado (minúsculas, sem espaço). Transportadora desconhecida cai no
#: texto puro — melhor sem link do que com link quebrado.
# As seis que a spec v2 do comprador §3.13 nomeia. Fora da lista o código fica
# em TEXTO PURO copiável — melhor sem link do que com link quebrado, que é o
# que acontece quando se chuta o padrão de URL de uma transportadora regional.
TRACKING_URL = {
    'dhl': 'https://www.dhl.com/global-en/home/tracking.html?tracking-id={}',
    'fedex': 'https://www.fedex.com/fedextrack/?trknbr={}',
    'ups': 'https://www.ups.com/track?tracknum={}',
    'sfexpress': 'https://www.sf-express.com/chn/en/dynamic_function/waybill/#search/bill-number/{}',
    'ems': 'https://www.ems.com.cn/english/queryOrder?number={}',
    'correios': 'https://rastreamento.correios.com.br/app/index.php?objetos={}',
}


def tracking_url(carrier, tracking):
    """URL de rastreio, ou None. Nunca levanta — link é conveniência."""
    if not carrier or not tracking:
        return None
    chave = ''.join(c for c in carrier.lower() if c.isalnum())
    modelo = TRACKING_URL.get(chave)
    return modelo.format(tracking.strip()) if modelo else None


def mark_shipped(so, carrier, tracking, quando, user):
    """Registra (ou CORRIGE) o despacho do lote — F4, dono 2026-08-18.

    Quem embarca é o CLIENTE: transportadora, rastreio e data saem da mão de
    quem leva a caixa. Uma caixa por lote (decisão do dono) — daí os campos
    morarem na própria OV.

    ⚠ **Editável de propósito**, ao contrário do `received_at`: número de
    rastreio digitado errado tem que ser corrigível, e às vezes ele só aparece
    horas depois do despacho. O pghistory guarda cada correção.

    Data é obrigatória (é ela que a etapa mostra); rastreio pode entrar depois.
    """
    quando = quando or timezone.localdate()
    if not (carrier or '').strip():
        raise ValidationError('Informe a transportadora.')
    if quando > timezone.localdate():
        raise ValidationError('A data do despacho não pode ser no futuro.')
    novo_despacho = so.shipped_at is None
    so.carrier = (carrier or '').strip()[:40]
    so.tracking = (tracking or '').strip()[:60]
    so.shipped_at = quando
    so.shipped_by = user
    so.save(update_fields=['carrier', 'tracking', 'shipped_at', 'shipped_by'])
    # ── O DESPACHO é que CONGELA a venda (dono, 2026-08-18) ────────────────
    # Fechar o lote é ato de bancada; a venda só existe de verdade quando a
    # caixa SAI. Daqui em diante o ¥ para de andar e a ordem aparece para o
    # comprador.
    # ⚠ Padrão F8: NUNCA levanta. Categoria sem preço no grid do comprador não
    # pode impedir de registrar que a caixa saiu — o fato físico aconteceu. A
    # ordem fica em rascunho DESPACHADO, aparece para o comprador assim mesmo
    # (é ele quem completa a tabela) e congela quando o preço entrar.
    if novo_despacho and so.status == STATUS_DRAFT:
        try:
            confirm(so, user)
        except ValidationError:
            logger.info('mark_shipped: OV %s despachada sem congelar (falta '
                        'preço no grid do comprador)', so.pk)
        except Exception:                        # noqa: BLE001
            logger.exception('mark_shipped: falha ao congelar a OV %s', so.pk)
    return so


def mark_received(so, quando=None):
    """Marca a chegada da caixa. Idempotente: a primeira data vale — remarcar
    reescreveria um fato do passado."""
    if so.received_at is not None:
        return so
    so.received_at = quando or timezone.now()
    so.save(update_fields=['received_at'])
    return so


def category_glossary(so=None):
    """O dicionário da convenção WTC: ``A-01`` = o quê, exatamente.

    Existe porque o comprador recebe as caixas rotuladas com o código e
    precisa ir se adaptando à convenção (dono, 2026-08-18). Mostra a tabela
    INTEIRA — é uma convenção universal, não uma lista deste lote — e marca as
    categorias que vieram NESTA compra, que são por onde ele começa a ler.

    ⚠ Ordem por LETRA e número, a mesma da caixa física. Nunca por preço nem
    por capacidade: a escadinha de capacidade é justamente o que a máscara F12
    esconde (`pricing/convention.py`).
    """
    from pricing.models import CategoryCode
    from pricing.convention import KIND_LETTER
    no_lote = set()
    if so is not None:
        for line in so.lines.all():
            rotulo = CategoryCode.label_for_key(line.kind, line.gen,
                                                line.tier_value, line.tier_unit,
                                                create=False)
            if rotulo:
                no_lote.add(rotulo)
    linhas = []
    for c in CategoryCode.objects.all():
        nesta = c.label in no_lote
        # Categoria APOSENTADA sai da lista — ela não faz mais parte da
        # convenção viva. Exceção: se veio NESTA compra, entra; a caixa com o
        # rótulo antigo está fisicamente na mão dele, e ele precisa saber o
        # que aquele código significa.
        if getattr(c, 'retired_at', None) is not None and not nesta:
            continue
        linhas.append({
            'code': c.label,
            'letter': KIND_LETTER.get(c.kind, '?'),
            'type': c.gen or dict(_KIND_LABEL()).get(c.kind, c.kind),
            'capacity': (f'{c.tier_value.normalize():f}{c.tier_unit}'
                         if c.tier_unit else '—'),
            'no_lote': nesta,
            'retired': getattr(c, 'retired_at', None) is not None,
        })
    return sorted(linhas, key=lambda l: (l['letter'], l['code']))


def _KIND_LABEL():
    from pricing.models import KIND_CHOICES
    return KIND_CHOICES


def draft_pendencias(grupos):
    """As categorias do rascunho que não têm preço no grid do comprador —
    o que ele precisa cotar para a ordem congelar. Lista curta e nomeada:
    "faltam N categorias" sem dizer QUAIS não ajuda ninguém."""
    return [f"{l['type']} {l['capacity']}".strip()
            for g in grupos for l in g['lines'] if l['sem_preco']]
