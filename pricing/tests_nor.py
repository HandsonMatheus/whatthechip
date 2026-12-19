"""
pricing/tests_nor.py — NOR Flash vira tipo VENDÁVEL (dono, 2026-12-19).

    "NOR vai mudar para rentável, de todas as capacidades, mas claro preciso
     dos campos lá no painel do comprador para ele definir o preço de cada."

O que esta bateria trava, ponta a ponta (regra do dono: script E interface):

  · RENTABILIDADE — NOR com capacidade é RENTÁVEL em QUALQUER capacidade; sem
    capacidade é INDETERMINADO (padrão SSD) e deixa de ser sucata por tipo.
  · CHAVE DE PREÇO — ('nor', '', faixa em Mb, 'Mb'). Mb porque o tier guarda UMA
    casa decimal: em GB o NOR de 16MB colapsaria em 0,0.
  · PORTÃO — NOR com capacidade em BIT ('128Mb') é recusado: o leitor do engine
    é case-insensitive e leria 128 MB, 8× o chip.
  · CAIXA — letra I (próxima livre da convenção), cunhada na aprovação.
  · PAINEL — o comprador vê a grade do NOR (uma linha por capacidade, com o
    mesmo chip em bytes ao lado) e o catálogo em PDF ganha a seção.
  · BANCADA — um NOR confirmado entra no lote com a chave materializada; a
    torneira origem × tipo não o barra.

Como rodar:
    python manage.py test pricing.tests_nor --settings=core.settings_test
"""

from decimal import Decimal
from io import StringIO
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from chips.models import Brand, KnownPart
from tenancy.models import Company

from .models import (Buyer, Price, PriceList, STATUS_QUOTED, STATUS_UNQUOTED,
                     nor_mb_hint)

#: A escada que o dono roda no add_price_row (PRECIFICACAO §12.24).
ESCADA_NOR = ('0.5', '1', '2', '4', '8', '16', '32', '64', '128', '256',
              '512', '1024', '2048')


def _nor(capacity='16MB', **over):
    """Resultado mínimo de classify() de um NOR (com a F0 anexada, como o
    classify público entrega)."""
    from chips.engine import _attach_numeric_specs
    r = {'chip_type': 'NOR Flash', 'subtype': 'SPI NOR', 'brand': 'Spansion',
         'capacity': capacity, 'emcp_ram': '', 'emcp_nand': '', 'is_emcp': False,
         'interface': 'SPI', 'dram_density': ''}
    r.update(over)
    return _attach_numeric_specs(r)


# ── RENTABILIDADE ─────────────────────────────────────────────────────────────

class NorRentabilidadeTests(TestCase):
    """TestCase (não Simple): assess_profitability lê a ProfitabilityConfig."""

    def test_script_nor_com_capacidade_e_rentavel_em_qualquer_capacidade(self):
        from chips.engine import assess_profitability
        for cap in ('64KB', '512KB', '1MB', '2MB', '8MB', '16MB', '32MB',
                    '128MB', '256MB'):
            with self.subTest(cap=cap):
                self.assertEqual(assess_profitability(_nor(cap)), 'RENTÁVEL')

    def test_script_nor_sem_capacidade_e_indeterminado_nao_sucata(self):
        """Sem capacidade não há faixa de preço nem caixa — nunca chute. E o NOR
        deixou de ser sucata POR TIPO: o descarte automático não o pega mais."""
        from chips.engine import assess_profitability, is_dead_by_generation
        r = _nor('')
        self.assertEqual(assess_profitability(r), 'INDETERMINADO')
        self.assertFalse(is_dead_by_generation(r))
        self.assertFalse(is_dead_by_generation(_nor('16MB')))

    def test_script_vizinhos_continuam_sucata(self):
        """A porta abriu SÓ para o NOR: NAND cru, MCP e OneNAND seguem sucata."""
        from chips.engine import assess_profitability
        for tipo in ('NAND Flash', 'MCP', 'OneNAND'):
            with self.subTest(tipo=tipo):
                self.assertEqual(
                    assess_profitability(_nor('16MB', chip_type=tipo,
                                              subtype='')),
                    'NÃO RENTÁVEL')

    def test_script_gateway_aprova_nor_confirmado(self):
        """O funil da bancada: NOR confirmado + capacidade = aprovado, rentável,
        lança, e a caixa fala a mesma unidade do preço."""
        from estoque.views import _compute_destination, _compute_gateway
        r = _nor('16MB', classification_source='banco de dados',
                 confidence='manual', known_exact=True)
        g = _compute_gateway(r, has_cap=True)
        self.assertEqual(g['destination'], 'aprovado')
        self.assertEqual(g['profitable'], 'RENTÁVEL')
        self.assertTrue(g['entra_no_estoque'])
        self.assertEqual(_compute_destination(r), ('NOR 128Mb', 'nor'))
        self.assertEqual(_compute_destination(_nor('')), ('NOR', 'nor'))


# ── CHAVE DE PREÇO ────────────────────────────────────────────────────────────

class NorChaveDePrecoTests(SimpleTestCase):

    def test_script_chave_em_megabit(self):
        from pricing.engine import derive_price_key
        for cap, mbit in (('16MB', '128'), ('64KB', '0.5'), ('1MB', '8'),
                          ('256MB', '2048'), ('32MB', '256')):
            with self.subTest(cap=cap):
                err, key = derive_price_key(_nor(cap))
                self.assertIsNone(err)
                self.assertEqual(key, ('nor', '', Decimal(mbit), 'Mb'))

    def test_script_sem_capacidade_fica_sem_chave_com_motivo(self):
        from pricing.engine import NO_KEY, derive_price_key
        err, key = derive_price_key(_nor(''))
        self.assertIsNone(key)
        self.assertEqual(err.status, NO_KEY)
        self.assertIn('capacidade do NOR', err.reason)

    def test_script_faixa_que_nao_cabe_nunca_arredonda(self):
        """32KB = 0,25 Mb: com uma casa decimal viraria 0,3 (outra faixa) em
        silêncio. Fica SEM chave, com motivo — nunca arredonda."""
        from pricing.engine import NO_KEY, derive_price_key, nor_tier_mbit
        err, key = derive_price_key(_nor('32KB'))
        self.assertIsNone(key)
        self.assertEqual(err.status, NO_KEY)
        self.assertIn('fora da escada', err.reason)
        self.assertIsNone(nor_tier_mbit(0))
        self.assertIsNone(nor_tier_mbit(None))

    def test_script_dica_em_bytes_so_para_mb(self):
        self.assertEqual(nor_mb_hint(Decimal('128'), 'Mb'), '16MB')
        self.assertEqual(nor_mb_hint(Decimal('0.5'), 'Mb'), '64KB')
        self.assertEqual(nor_mb_hint(Decimal('2048'), 'Mb'), '256MB')
        self.assertEqual(nor_mb_hint(Decimal('64'), 'GB'), '')
        self.assertEqual(nor_mb_hint(Decimal('8'), 'Gb'), '')

    def test_script_ordem_da_capacidade_entende_megabit(self):
        """A OV ordena por grandeza em BYTES. Sem o ramo Mb, um NOR de 128Mb
        entraria como '128 GB' e iria para depois de um eMMC de 64GB."""
        from vendas.services import _grandeza
        nor = _grandeza(Decimal('128'), 'Mb')
        self.assertLess(nor, _grandeza(Decimal('64'), 'GB'))
        self.assertLess(nor, _grandeza(Decimal('1'), 'Gb'))
        self.assertEqual(nor, Decimal('128') / 8 / 1024)


# ── PORTÃO (NOR em bit) ───────────────────────────────────────────────────────

class NorPortaoCapacidadeTests(TestCase):

    def test_script_regra_pura(self):
        from chips.knowledge.convention import nor_capacity_problem
        self.assertIn('BIT', nor_capacity_problem('NOR Flash', '128Mb'))
        self.assertIn('BIT', nor_capacity_problem('nor', '1Gb'))
        self.assertIsNone(nor_capacity_problem('NOR Flash', '16MB'))
        self.assertIsNone(nor_capacity_problem('NOR Flash', ''))
        self.assertIsNone(nor_capacity_problem('DDR3', '2Gb'))   # DDR: legítimo
        self.assertIsNone(nor_capacity_problem('', '128Mb'))     # fail-open

    def test_script_modelo_recusa_nor_em_bit(self):
        marca = Brand.objects.create(name='Spansion T', code='SPNT')
        with self.assertRaises(ValidationError) as ctx:
            KnownPart.objects.create(brand=marca, part_number='FLTESTEBIT',
                                     chip_type='NOR Flash', capacity='128Mb',
                                     confidence='manual')
        self.assertIn('capacity', ctx.exception.message_dict)
        ok = KnownPart.objects.create(brand=marca, part_number='FLTESTEBYTE',
                                      chip_type='NOR Flash', capacity='16MB',
                                      confidence='manual')
        self.assertEqual(ok.capacity, '16MB')

    def test_script_submissao_recusa_nor_em_bit(self):
        from chips.knowledge.schema import KnownPartSpec
        with self.assertRaises(ValueError):
            KnownPartSpec(part_number='FLTESTE', chip_type='NOR Flash',
                          capacity='128Mb', confidence='manual')
        KnownPartSpec(part_number='FLTESTE', chip_type='NOR Flash',
                      capacity='16MB', confidence='manual')


# ── GRADE, CAIXA E PAINEL ─────────────────────────────────────────────────────

class _CompradorComNor(TestCase):
    """Comprador com a escada do NOR criada pelo add_price_row — o mesmo
    caminho que o dono roda."""

    @classmethod
    def setUpTestData(cls):
        cls.company = Company.objects.create(name='NorCo', slug='norco')
        cls.buyer = Buyer.all_companies.create(company=cls.company,
                                               name='Wuquan NOR', slug='wq-nor')
        cls.marca = Brand.objects.create(name='Spansion NOR', code='SPNNOR')
        cls.l_marca = PriceList.all_companies.create(buyer=cls.buyer,
                                                     brand=cls.marca)
        cls.l_gen = PriceList.all_companies.create(buyer=cls.buyer, brand=None)
        User = get_user_model()
        cls.partner = User.objects.create_user('parceiro_nor')
        cls.buyer.users.add(cls.partner)

    def setUp(self):
        # O comando chama scope_command_to_company(), que deixa o contextvar
        # setado — sem este cleanup o escopo vaza para a PRÓXIMA classe de
        # teste do processo (pegou 6 testes do tenancy na suíte inteira).
        from tenancy.scope import set_current_company
        self.addCleanup(set_current_company, None)

    def _escada(self, commit=True):
        out = StringIO()
        args = ['add_price_row', '--buyer', 'wq-nor', '--company', 'norco',
                '--kind', 'nor', '--unit', 'Mb', '--tier', ','.join(ESCADA_NOR)]
        if commit:
            args.append('--commit')
        call_command(*args, stdout=out)
        return out.getvalue()


class NorGradeTests(_CompradorComNor):

    def test_script_add_price_row_cria_a_escada_so_na_generica(self):
        saida = self._escada(commit=False)
        self.assertIn('DRY-RUN', saida)
        self.assertFalse(Price.all_companies.filter(kind='nor').exists())
        self._escada()
        linhas = Price.all_companies.filter(kind='nor')
        self.assertEqual(linhas.count(), len(ESCADA_NOR))
        self.assertEqual(set(linhas.values_list('price_list_id', flat=True)),
                         {self.l_gen.pk})                 # unificado: só genérica
        self.assertEqual(set(linhas.values_list('status', flat=True)),
                         {STATUS_UNQUOTED})
        self.assertEqual(set(linhas.values_list('tier_unit', flat=True)), {'Mb'})
        # idempotente: rodar de novo não cria nada
        self.assertIn('pulada', self._escada())
        self.assertEqual(Price.all_companies.filter(kind='nor').count(),
                         len(ESCADA_NOR))

    def test_script_add_price_row_recusa_faixa_que_nao_cabe(self):
        with self.assertRaises(CommandError):
            call_command('add_price_row', '--buyer', 'wq-nor',
                         '--company', 'norco', '--kind', 'nor', '--unit', 'Mb',
                         '--tier', '0.25', stdout=StringIO())
        with self.assertRaises(CommandError):        # unidade errada p/ o kind
            call_command('add_price_row', '--buyer', 'wq-nor',
                         '--company', 'norco', '--kind', 'nor', '--unit', 'GB',
                         '--tier', '16', stdout=StringIO())

    def test_script_portao_do_preco(self):
        """Unificado (só genérica), unidade Mb, sem geração."""
        base = dict(kind='nor', gen='', tier_value=Decimal('128'),
                    tier_unit='Mb', status=STATUS_UNQUOTED)
        Price.all_companies.create(price_list=self.l_gen, **base)
        with self.assertRaises(ValidationError):
            Price.all_companies.create(price_list=self.l_marca,
                                       **{**base, 'tier_value': Decimal('64')})
        with self.assertRaises(ValidationError):
            Price.all_companies.create(price_list=self.l_gen,
                                       **{**base, 'tier_value': Decimal('16'),
                                          'tier_unit': 'GB'})
        with self.assertRaises(ValidationError):
            Price.all_companies.create(price_list=self.l_gen,
                                       **{**base, 'tier_value': Decimal('32'),
                                          'gen': 'SPI'})

    def test_script_preco_resolve_pela_generica(self):
        """A marca tem lista própria, mas NOR é unificado: o preço vem da
        genérica — qualquer fabricante, mesmo preço por capacidade."""
        from pricing.engine import PRICED, price
        Price.all_companies.create(
            price_list=self.l_gen, kind='nor', gen='', tier_value=Decimal('128'),
            tier_unit='Mb', status=STATUS_QUOTED,
            price_min=Decimal('1.50'), price_max=Decimal('1.50'))
        q = price(_nor('16MB', brand='Spansion NOR'), self.buyer)
        self.assertEqual(q.status, PRICED)
        self.assertEqual(q.rmb_min, Decimal('1.50'))
        q2 = price(_nor('16MB', brand='Macronix'), self.buyer)   # sem lista
        self.assertEqual(q2.status, PRICED)

    def test_script_caixa_letra_I_cunhada_na_aprovacao(self):
        from pricing.convention import KIND_LETTER
        from pricing.models import CategoryCode
        self.assertEqual(KIND_LETTER['nor'], 'I')
        # leitura nunca cunha:
        self.assertIsNone(CategoryCode.label_for_key(
            'nor', '', Decimal('128'), 'Mb', create=False))
        self.assertEqual(CategoryCode.label_for_key(
            'nor', '', Decimal('128'), 'Mb'), 'I-01')
        self.assertEqual(CategoryCode.label_for_key(
            'nor', '', Decimal('256'), 'Mb'), 'I-02')
        self.assertEqual(CategoryCode.label_for_key(
            'nor', '', Decimal('128.0'), 'Mb'), 'I-01')   # mesmo código, sempre

    def test_script_catalogo_pdf_tem_a_secao_nor(self):
        from pricing.pdf import catalog_data
        self._escada()
        Price.all_companies.filter(kind='nor', tier_value=Decimal('128')).update(
            status=STATUS_QUOTED, price_min=Decimal('1.50'),
            price_max=Decimal('1.50'))
        secoes = {s['title']: s for s in catalog_data(self.buyer, currency='rmb')}
        self.assertIn('NOR', secoes)
        rotulos = [r['label'] for r in secoes['NOR']['rows']]
        self.assertIn('128Mb = 16MB', rotulos)
        self.assertIn('0.5Mb = 64KB', rotulos)

    def _pagina(self, **headers):
        self.client.force_login(self.partner)
        resp = self.client.get(reverse('pricing:partner_kind', args=['nor']),
                               **headers)
        self.assertEqual(resp.status_code, 200)
        return resp.content.decode()

    def test_interface_painel_do_comprador_mostra_a_grade_do_nor(self):
        self._escada()
        html = self._pagina(HTTP_ACCEPT_LANGUAGE='pt-br')
        self.assertIn('NOR', html)
        # uma linha por capacidade, em Mb, com o MESMO chip em bytes ao lado
        self.assertIn('128Mb', html)
        self.assertIn('= 16MB', html)
        self.assertIn('2048Mb', html)
        self.assertIn('= 256MB', html)
        self.assertIn('0.5Mb', html)
        self.assertIn('= 64KB', html)
        # é o grid UNIFICADO (uma coluna, todas as marcas)
        self.assertIn('PREÇO UNIFICADO', html)
        # e cada linha tem o campo de preço editável
        self.assertEqual(html.count('placeholder="sem cotação"'), len(ESCADA_NOR))
        # o que a página NÃO pode ter (sintaxe de template vazando)
        for lixo in ('{%', '{#', '{{'):
            self.assertNotIn(lixo, html)

    def test_interface_barra_de_tipos_leva_ao_nor(self):
        self._escada()
        html = self._pagina()
        self.assertIn(reverse('pricing:partner_kind', args=['nor']), html)

    def test_interface_descricao_traduzida_em_chines(self):
        self._escada()
        html = self._pagina(HTTP_ACCEPT_LANGUAGE='zh-hans')
        self.assertIn('NOR', html)
        self.assertNotIn('memória NOR de placa', html)   # não ficou em PT
        self.assertIn('128Mb', html)

    def test_interface_comprador_envia_preco_do_nor(self):
        """O envio da grade (moderado) funciona para o NOR: vira pedido
        pendente, como qualquer linha do comprador."""
        from pricing.models import PriceChangeRequest
        self._escada()
        linha = Price.all_companies.get(kind='nor', tier_value=Decimal('128'))
        self.client.force_login(self.partner)
        resp = self.client.post(
            reverse('pricing:partner_kind_save', args=['nor']),
            {f'p{linha.pk}': '1.5'})
        self.assertIn(resp.status_code, (200, 302))
        pedido = PriceChangeRequest.all_companies.get(price=linha)
        self.assertEqual(pedido.new_price, Decimal('1.5'))


# ── BANCADA (classify real + lançamento) ─────────────────────────────────────

class NorBancadaTests(TestCase):
    """Sem mock: KnownPart NOR real, classify real, lançamento real."""

    def setUp(self):
        from estoque.models import Lot
        from estoque.tests import _grant, _scope
        User = get_user_model()
        self.user = User.objects.create_user(username='op_nor', password='x')
        self.company = _grant(self.user)
        _scope(self, self.company)
        marca = Brand.objects.create(name='Spansion', code='SPNB')
        KnownPart.objects.create(
            brand=marca, part_number='FL128SAIHZ0', chip_type='NOR Flash',
            subtype='SPI NOR', interface='SPI', capacity='16MB',
            confidence='manual', notes='teste')
        self.lot = Lot.objects.create(number=0, origin='pcb',
                                      operator=self.user, company=self.company)
        self.client.login(username='op_nor', password='x')

    def test_script_torneira_nao_barra_nor(self):
        from estoque.politica_origem import bloqueio_de_origem
        for origem in ('phone', 'pcb', 'ram', 'mixed', 'k9'):
            with self.subTest(origem=origem):
                self.assertIsNone(bloqueio_de_origem(origem, 'nor'))

    def test_interface_card_do_operador_mostra_a_caixa_I(self):
        """O operador (empresa-cliente, card MASCARADO) bipa o NOR e vê só o
        código da caixa — letra I, cunhada porque o chip VAI para a prateleira
        (aprovado + rentável). Nada de tipo nem capacidade no card."""
        from pricing.models import CategoryCode
        r = self.client.get(reverse('estoque:preview', args=[self.lot.pk]),
                            {'pn': 'FL128SAIHZ0'})
        self.assertEqual(r.status_code, 200)
        html = r.content.decode()
        cat = CategoryCode.objects.get(kind='nor')
        self.assertEqual(cat.label, 'I-01')
        self.assertEqual((cat.tier_value, cat.tier_unit), (Decimal('128'), 'Mb'))
        self.assertIn('I-01', html)
        for vaza in ('NOR Flash', '16MB', '128Mb'):     # máscara F12
            self.assertNotIn(vaza, html)

    def test_interface_nor_confirmado_entra_no_lote_com_a_chave(self):
        from estoque.models import InventoryEntry
        r = self.client.post(reverse('estoque:add', args=[self.lot.pk]),
                             {'pn': 'FL128SAIHZ0', 'qty': '3', 'has_cap': 'true',
                              'submit_token': uuid4().hex})
        self.assertEqual(r.status_code, 200)
        e = InventoryEntry.objects.get(lot=self.lot, part_number='FL128SAIHZ0')
        self.assertEqual(e.quantity, 3)
        self.assertEqual(e.chip_type, 'NOR Flash')
        self.assertEqual(e.capacity, '16MB')
        self.assertEqual((e.price_kind, e.price_gen, e.price_tier_unit),
                         ('nor', '', 'Mb'))
        self.assertEqual(e.price_tier_value, Decimal('128'))
        self.assertEqual(e.price_key_reason, '')
