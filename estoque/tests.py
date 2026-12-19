"""
Testes do gateway de triagem do estoque (Fase 1).

Rodar sempre com o settings de teste (SQLite em memória, Gemini off):

    python manage.py test estoque --settings=core.settings_test

Dois blocos:
  - GatewayDestinationTests: _compute_gateway como função pura (dicts sintéticos),
    sem banco — prova a ordem identificação → fonte → rentabilidade e a regra
    conservadora (INDETERMINADO → aprovado).
  - AddChipHardBlockTests: integra a view add_chip com classify() mockado, para
    isolar a lógica de roteamento (estoque / fila / reprovado / desconhecido) do
    engine de classificação.
"""

import threading
from datetime import timedelta
from unittest import skipUnless
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from chips.engine import is_dead_by_generation
from chips.models import UnknownChip
from tenancy.models import Company, Membership
from tenancy.scope import (CompanyScopedManager, CompanyScopeMissing,
                           company_scope, set_current_company)

from .models import (InventoryEntry, Lot, PendingEntry, RejectedEntry,
                     SubmitToken)
from .views import _compute_gateway


def _grant(user, role=Membership.ROLE_OPERATOR):
    """Vincula o usuário de teste a uma empresa com papel (T1: as views do
    estoque exigem Membership ativo — tenancy.access.role_required)."""
    # v3.1 (dono 2026-07-23): is_platform NÃO desmascara mais (só superuser).
    # A eMiner dos testes segue is_platform (campo mantido p/ outros usos), mas
    # os testes que precisam da VISÃO COMPLETA marcam o usuário is_superuser.
    company, _ = Company.objects.get_or_create(
        name='eMiner', defaults={'slug': 'eminer', 'is_platform': True})
    Membership.objects.update_or_create(
        user=user, company=company, defaults={'role': role, 'active': True})
    return company


def _scope(testcase, company):
    """Escopo AMBIENTE de empresa para o corpo do teste (T3: os managers do
    estoque são fail-closed — asserts diretos no ORM precisam de escopo, como
    um comando precisaria). Cleanup força None (comandos chamados no meio do
    teste também setam o contextvar; o reset por token não se aplica)."""
    set_current_company(getattr(company, 'pk', company))
    testcase.addCleanup(set_current_company, None)


def _result(**over):
    """Dict de classificação mínimo, sobrescrevível por teste."""
    base = {
        'chip_type': '', 'subtype': '', 'brand': '',
        'capacity': '', 'emcp_ram': '', 'emcp_nand': '', 'is_emcp': False,
        'interface': '', 'dram_density': '',
        'classification_source': '', 'confidence': '', 'fuzzy_suggestions': [],
    }
    base.update(over)
    return base


class GatewayDestinationTests(TestCase):
    """_compute_gateway: destino correto + estados das 3 etapas.

    TestCase (não SimpleTestCase): assess_profitability / is_dead_by_generation
    leem ProfitabilityConfig do banco (get_config cria o singleton default)."""

    def test_confirmado_rentavel_aprovado(self):
        r = _result(chip_type='eMMC', capacity='16GB',
                    classification_source='banco de dados', confidence='confirmed')
        g = _compute_gateway(r, has_cap=True)
        self.assertEqual(g['destination'], 'aprovado')
        self.assertEqual(g['profitable'], 'RENTÁVEL')
        self.assertEqual(g['profitable_key'], 'rentavel')
        self.assertEqual([s['status'] for s in g['steps']], ['pass', 'pass', 'pass'])

    def test_confirmado_nao_rentavel_reprovado(self):
        r = _result(chip_type='eMMC', capacity='2GB',  # < 4GB (default) → NÃO RENTÁVEL
                    classification_source='banco de dados', confidence='confirmed')
        g = _compute_gateway(r, has_cap=True)
        self.assertEqual(g['destination'], 'reprovado')
        self.assertEqual(g['profitable'], 'NÃO RENTÁVEL')
        self.assertEqual([s['status'] for s in g['steps']], ['pass', 'pass', 'fail'])

    def test_confirmado_indeterminado_aprovado(self):
        # Tipo de catálogo sem regra de rentabilidade → INDETERMINADO → aprovado
        # (regra conservadora). Antes usava chip_type='NOR'; agora 'NOR' é
        # reconhecido como NOR Flash = sucata (dead) pela fonte única
        # (chips/chip_types.py), então usamos 'SoC', que é genuinamente INDETERMINADO.
        r = _result(chip_type='SoC', capacity='8GB', confidence='manual')
        g = _compute_gateway(r, has_cap=True)
        self.assertEqual(g['destination'], 'aprovado')       # não é descarte…
        self.assertEqual(g['profitable'], 'INDETERMINADO')
        self.assertEqual(g['profitable_key'], 'indeterminado')
        # …mas NÃO lança (dono 2026-07-31): botão desabilitado no card.
        self.assertFalse(g['can_add'])
        # F1b: o 3º passo NÃO é 'pass' (verde "sim") — é 'warn' (âmbar "indeterminado").
        # Antes mostrava "Rentável: sim" mentiroso num chip não avaliado.
        self.assertEqual([s['status'] for s in g['steps']], ['pass', 'pass', 'warn'])

    def test_nao_confirmado_vai_para_fila(self):
        # Mesmo sendo eMMC 16GB (rentável), a fonte falha antes da rentabilidade.
        r = _result(chip_type='eMMC', capacity='16GB',
                    classification_source='gramática', confidence='estimated')
        g = _compute_gateway(r, has_cap=True)
        self.assertEqual(g['destination'], 'fila')
        self.assertEqual([s['status'] for s in g['steps']], ['pass', 'fail', 'skip'])
        self.assertEqual(g['profitable'], '')  # rentabilidade nem avaliada

    def test_distribuidor_entra_no_estoque(self):
        # Decisão do dono (2026-07-08): registro de DISTRIBUIDOR é elegível pro
        # estoque (tem registro no banco), mesmo classificando pela gramática. As
        # specs seguem vindo da gramática (distribuidor não vence o engine).
        r = _result(chip_type='eMMC', capacity='16GB',
                    classification_source='gramática', confidence='distributor')
        g = _compute_gateway(r, has_cap=True)
        self.assertEqual(g['destination'], 'aprovado')
        self.assertEqual([s['status'] for s in g['steps']], ['pass', 'pass', 'pass'])
        self.assertTrue(g['can_add'])                        # rentável → lança

    def test_gramatica_pura_sem_registro_vai_para_fila(self):
        # "GRAMÁTICA JAMAIS": sem registro no banco (confidence vazio), mesmo com
        # specs decodificadas pela gramática, NÃO entra no estoque → fila.
        r = _result(chip_type='eMMC', capacity='16GB',
                    classification_source='gramática', confidence='')
        g = _compute_gateway(r, has_cap=True)
        self.assertEqual(g['destination'], 'fila')
        self.assertEqual([s['status'] for s in g['steps']], ['pass', 'fail', 'skip'])

    def test_sem_specs_desconhecido(self):
        g = _compute_gateway(_result(), has_cap=False)
        self.assertEqual(g['destination'], 'desconhecido')
        self.assertEqual([s['status'] for s in g['steps']], ['fail', 'skip', 'skip'])

    def test_typo_e_paralelo_ao_destino(self):
        # Sugestões fuzzy aparecem independentemente do destino (rede de segurança).
        r = _result(fuzzy_suggestions=['KLMAG1JETD', 'KLMAG1JET4'])
        g = _compute_gateway(r, has_cap=False)
        self.assertEqual(g['destination'], 'desconhecido')
        self.assertTrue(g['typo']['has'])
        self.assertEqual(len(g['typo']['suggestions']), 2)

    def test_sem_typo(self):
        g = _compute_gateway(_result(chip_type='eMMC', capacity='16GB',
                                     confidence='confirmed'), has_cap=True)
        self.assertFalse(g['typo']['has'])

    # ── Morto por geração (DERIVADO da rentabilidade) ───────────────────────
    def test_is_dead_by_generation(self):
        # Geração morta — independe da capacidade (eMCP exige RAM e NAND, como no real).
        self.assertTrue(is_dead_by_generation(_result(
            chip_type='eMCP', is_emcp=True,
            emcp_ram='LPDDR2 ⚠ cap. não mapeada', emcp_nand='eMMC ⚠ cap. não mapeada')))
        self.assertTrue(is_dead_by_generation(_result(chip_type='DDR', subtype='DDR2')))
        self.assertTrue(is_dead_by_generation(_result(chip_type='MCP')))
        # Geração viva
        self.assertFalse(is_dead_by_generation(_result(
            chip_type='eMCP', is_emcp=True, emcp_ram='LPDDR4 2GB', emcp_nand='eMMC 16GB')))
        # Não-rentável por CAPACIDADE NÃO conta como morto por geração
        self.assertFalse(is_dead_by_generation(_result(chip_type='eMMC', capacity='2GB')))
        self.assertFalse(is_dead_by_generation(_result(
            chip_type='eMCP', is_emcp=True, emcp_ram='LPDDR3 0.5GB', emcp_nand='eMMC 16GB')))

    def test_gen_dead_nao_confirmado_vai_reprovado(self):
        # KMN5W000ZM-like: eMCP LPDDR2 por gramática, capacidade não mapeada (has_cap
        # False). Antes caía em DESCONHECIDO; agora vai direto pra REPROVADO por geração.
        r = _result(chip_type='eMCP', is_emcp=True, subtype='LPDDR2 + eMMC',
                    emcp_ram='LPDDR2 ⚠ cap. não mapeada', emcp_nand='eMMC ⚠ cap. não mapeada',
                    classification_source='gramática', confidence='estimated')
        g = _compute_gateway(r, has_cap=False)
        self.assertEqual(g['destination'], 'reprovado')
        self.assertTrue(g['reject_by_generation'])
        self.assertEqual([s['status'] for s in g['steps']], ['pass', 'fail', 'fail'])

    def test_gen_dead_confirmado_segue_fluxo_normal(self):
        # eMCP LPDDR2 CONFIRMADO → reprovado normal (sem rótulo de geração).
        r = _result(chip_type='eMCP', is_emcp=True, subtype='LPDDR2 + eMMC',
                    emcp_ram='LPDDR2 1GB', emcp_nand='eMMC 8GB',
                    classification_source='banco de dados', confidence='confirmed')
        g = _compute_gateway(r, has_cap=True)
        self.assertEqual(g['destination'], 'reprovado')
        self.assertFalse(g['reject_by_generation'])
        self.assertEqual([s['status'] for s in g['steps']], ['pass', 'pass', 'fail'])

    # ── Caixa física: DRAM = geração(subtype, LITERAL)+densidade; NAND por GB ──
    def test_caixa_dram_geracao_mais_densidade(self):
        from estoque.views import _compute_destination
        # Geração vem do subtype, literal — MENOS o ruído "SDRAM" (toda DDR é SDRAM).
        # A variante (DDR3/DDR3L/LPDDR3) é preservada. interface pode ser config de
        # barramento ("x16 @ 800MHz") → NÃO vira rótulo. Densidade do dram_density (Gb).
        # Categoria CSS (split jun/2026): DDR/DDR3L → 'ddr' (marrom); LPDDR* → 'lpddr'
        # (azul). O rótulo (DDR3L+2G) é o mesmo; só a cor da caixa muda.
        self.assertEqual(_compute_destination(_result(
            chip_type='RAM', subtype='DDR3L SDRAM', interface='x16 @ 800MHz',
            capacity='256MB', dram_density='2Gb = por die [✓]')), ('DDR3L+2G', 'ddr'))
        # LPDDR móvel = pacote MULTI-DIE → caixa pela CAPACIDADE do pacote em GB
        # (sufixo "GB", convenção CLAUDE.md §6), não pela densidade do die. H9CC 4GB
        # (4 dies de 8Gb) → "LPDDR3+4GB", NUNCA "LPDDR3+32G" (bug do fallback
        # bytes→Gbit assumindo 1 die).
        self.assertEqual(_compute_destination(_result(
            chip_type='RAM', subtype='LPDDR3', interface='LPDDR3',
            capacity='4GB', dram_density=None)), ('LPDDR3+4GB', 'lpddr'))
        # P/ LPDDR a capacidade VENCE a densidade do die (prova que usa capacity):
        # 6GB de pacote, dram_density de 8Gb por die → "LPDDR4+6GB" (6, não 8).
        self.assertEqual(_compute_destination(_result(
            chip_type='LPDDR4', subtype='LPDDR4',
            capacity='6GB', dram_density='8Gb = 1GB por die [✓]')), ('LPDDR4+6GB', 'lpddr'))
        # SK Hynix H5TQ confirmado: dram_density VAZIO + subtype "DDR3 SDRAM".
        # Strip de SDRAM + fallback bytes→Gb (256MB→2G) → 'DDR3+2G'.
        self.assertEqual(_compute_destination(_result(
            chip_type='RAM', subtype='DDR3 SDRAM', interface='DDR3',
            capacity='256MB', dram_density=None)), ('DDR3+2G', 'ddr'))
        # 1GB por chip → 8G (teto físico DDR3)
        self.assertEqual(_compute_destination(_result(
            chip_type='RAM', subtype='DDR3 SDRAM',
            capacity='1GB', dram_density=None)), ('DDR3+8G', 'ddr'))
        # NAND continua por capacidade em GB (não afetado pelo fallback de densidade)
        self.assertEqual(_compute_destination(_result(
            chip_type='eMMC', capacity='16GB')), ('EMMC16GB', 'emmc'))


class AddChipHardBlockTests(TestCase):
    """add_chip: roteamento estoque / fila / reprovado / desconhecido."""

    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(username='op', password='x')
        self.company = _grant(self.user)       # T1: operador precisa de vínculo
        _scope(self, self.company)             # T3: asserts diretos no ORM
        self.lot = Lot.objects.create(number=0, origin='phone', operator=self.user,
                                      company=self.company)
        self.client.login(username='op', password='x')
        self.url = reverse('estoque:add', args=[self.lot.pk])

    @patch('estoque.views.classify')
    def test_confirmado_nao_rentavel_vira_rejected(self, mock_classify):
        mock_classify.return_value = _result(
            chip_type='eMMC', capacity='2GB',  # < 4GB → NÃO RENTÁVEL por capacidade
            classification_source='banco de dados', confidence='confirmed')
        self.client.post(self.url, {'pn': 'TESTREJECT01', 'qty': '2', 'has_cap': 'true'})
        self.assertEqual(
            RejectedEntry.objects.filter(lot=self.lot, part_number='TESTREJECT01').count(), 1)
        self.assertFalse(
            InventoryEntry.objects.filter(lot=self.lot, part_number='TESTREJECT01').exists())

    @patch('estoque.views.classify')
    def test_reprovado_nao_emcp_com_none_nao_quebra(self, mock_classify):
        # Chip não-eMCP (LPDDR2): classify devolve emcp_ram/emcp_nand = None.
        # Antes do fix, o insert no RejectedEntry dava NotNullViolation (500).
        mock_classify.return_value = _result(
            chip_type='LPDDR2', capacity='1GB', interface='LPDDR2',
            emcp_ram=None, emcp_nand=None,
            classification_source='banco de dados', confidence='confirmed')
        resp = self.client.post(self.url, {'pn': 'K4P8G304EQ', 'qty': '1', 'has_cap': 'true'})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            RejectedEntry.objects.filter(lot=self.lot, part_number='K4P8G304EQ').count(), 1)

    @patch('estoque.views.classify')
    def test_confirmado_rentavel_entra_no_estoque(self, mock_classify):
        mock_classify.return_value = _result(
            chip_type='eMMC', capacity='16GB',
            classification_source='banco de dados', confidence='confirmed')
        self.client.post(self.url, {
            'pn': 'TESTOK16', 'qty': '1', 'has_cap': 'true',
            'chip_type': 'eMMC', 'capacity': '16GB',
            'classification_source': 'banco de dados'})
        self.assertTrue(
            InventoryEntry.objects.filter(lot=self.lot, part_number='TESTOK16').exists())
        self.assertFalse(RejectedEntry.objects.filter(part_number='TESTOK16').exists())

    @patch('estoque.views.classify')
    def test_confirmado_indeterminado_nao_lanca(self, mock_classify):
        # Dono 2026-07-31: sem rentabilidade AVALIADA não entra no estoque —
        # o card desabilita o botão e ESTA é a barreira real (POST forjado).
        # Nada é gravado (nem Rejected, nem Pending — o chip fica na bancada).
        mock_classify.return_value = _result(
            chip_type='SoC', capacity='8GB',
            classification_source='banco de dados', confidence='confirmed')
        resp = self.client.post(self.url, {'pn': 'TESTINDET01', 'qty': '1',
                                           'has_cap': 'true'})
        self.assertContains(resp, 'Sem avaliação de rentabilidade')
        self.assertFalse(InventoryEntry.objects.filter(
            part_number='TESTINDET01').exists())
        self.assertFalse(RejectedEntry.objects.filter(
            part_number='TESTINDET01').exists())
        self.assertFalse(PendingEntry.objects.filter(
            part_number='TESTINDET01').exists())

    @patch('estoque.views.classify')
    def test_intake_carimba_snapshot_catalog_version(self, mock_classify):
        """Passo 2: a entrada no estoque carimba a edição ATUAL do catálogo (data de atualização)."""
        from chips.models import CatalogVersion
        mock_classify.return_value = _result(
            chip_type='eMMC', capacity='16GB',
            classification_source='banco de dados', confidence='confirmed')
        self.client.post(self.url, {
            'pn': 'TESTVER01', 'qty': '1', 'has_cap': 'true',
            'chip_type': 'eMMC', 'capacity': '16GB',
            'classification_source': 'banco de dados'})
        entry = InventoryEntry.objects.get(lot=self.lot, part_number='TESTVER01')
        self.assertEqual(entry.snapshot_catalog_version, CatalogVersion.current())
        self.assertGreaterEqual(entry.snapshot_catalog_version, 1)

    @patch('estoque.views.classify')
    def test_intake_grava_chave_de_preco(self, mock_classify):
        """F11.1: o lançamento materializa a CHAVE DE PREÇO (kind/gen/tier) —
        a valoração resolve por join na tabela viva, sem reclassificar."""
        from decimal import Decimal
        mock_classify.return_value = _result(
            chip_type='eMMC', capacity='16GB', cap_gb=16.0,
            classification_source='banco de dados', confidence='confirmed')
        self.client.post(self.url, {'pn': 'TESTKEY16', 'qty': '1', 'has_cap': 'true'})
        e = InventoryEntry.objects.get(lot=self.lot, part_number='TESTKEY16')
        self.assertEqual((e.price_kind, e.price_gen, e.price_tier_unit),
                         ('emmc', '', 'GB'))
        self.assertEqual(e.price_tier_value, Decimal('16'))
        self.assertEqual(e.price_key_reason, '')

    def test_sem_chave_produz_o_motivo(self):
        """F11.1: chip fora do mercado de preço carrega o MOTIVO do NO_KEY
        nos campos de chave. Era um teste de add_chip com SoC INDETERMINADO —
        mas desde a regra do dono (2026-07-31) indeterminado NÃO entra mais
        no estoque, então o caminho vivo desse campo é o LEGADO (resnapshot);
        aqui provamos a função que o produz."""
        from estoque.views import _price_key_fields
        campos = _price_key_fields(_result(chip_type='SoC', capacity='8GB',
                                           confidence='manual'))
        self.assertIsNone(campos.get('price_tier_value'))
        self.assertIn('fora do mercado', campos['price_key_reason'])

    @patch('estoque.views.classify')
    def test_nao_confirmado_vai_para_pending(self, mock_classify):
        mock_classify.return_value = _result(
            chip_type='eMMC', capacity='16GB',
            classification_source='gramática', confidence='estimated')
        self.client.post(self.url, {'pn': 'TESTGRAM01', 'qty': '1', 'has_cap': 'true'})
        self.assertTrue(
            PendingEntry.objects.filter(lot=self.lot, part_number='TESTGRAM01').exists())
        self.assertFalse(InventoryEntry.objects.filter(part_number='TESTGRAM01').exists())
        self.assertFalse(RejectedEntry.objects.filter(part_number='TESTGRAM01').exists())

    def test_has_cap_false_vai_para_unknown(self):
        # has_cap=false e chip não-reconhecido → UnknownChip (classify roda, mas
        # não é morto por geração nem confirmado).
        self.client.post(self.url, {'pn': 'TESTUNK01', 'qty': '1', 'has_cap': 'false'})
        self.assertTrue(UnknownChip.objects.filter(part_number='TESTUNK01').exists())

    @patch('estoque.views.classify')
    def test_gen_dead_nao_confirmado_vira_rejected_geracao(self, mock_classify):
        # eMCP LPDDR2 por gramática, capacidade não mapeada, has_cap=false:
        # antes ia pra UnknownChip; agora vai direto pra reprovado POR GERAÇÃO.
        mock_classify.return_value = _result(
            chip_type='eMCP', is_emcp=True, subtype='LPDDR2 + eMMC',
            emcp_ram='LPDDR2 ⚠ cap. não mapeada', emcp_nand='eMMC ⚠ cap. não mapeada',
            classification_source='gramática', confidence='estimated')
        self.client.post(self.url, {'pn': 'KMN5W000ZM', 'qty': '1', 'has_cap': 'false'})
        rej = RejectedEntry.objects.filter(lot=self.lot, part_number='KMN5W000ZM')
        self.assertEqual(rej.count(), 1)
        self.assertEqual(rej.first().rejection_reason, 'NÃO RENTÁVEL (geração)')
        self.assertFalse(UnknownChip.objects.filter(part_number='KMN5W000ZM').exists())

    @patch('estoque.views.classify')
    def test_distribuidor_entra_com_source_banco_de_dados(self, mock_classify):
        """Lote 41 (2026-07-13): registro DISTRIBUIDOR cujas specs a gramática
        completou (classification_source='gramática') É elegível (decisão 2026-07-08)
        e, por TER registro no banco, entra com o rótulo 'banco de dados' — nunca
        'gramática' (que parecia chip sem registro e disparava falso alarme)."""
        mock_classify.return_value = _result(
            chip_type='eMMC', capacity='16GB',
            classification_source='gramática', confidence='distributor')
        self.client.post(self.url, {'pn': 'THGBMBG7D4KBAIW', 'qty': '1', 'has_cap': 'true'})
        e = InventoryEntry.objects.get(lot=self.lot, part_number='THGBMBG7D4KBAIW')
        self.assertEqual(e.classification_source, 'banco de dados')


class AddChipIdempotencyTests(TestCase):
    """Idempotência do add_chip (bug Mundo Metal LOT/002/08/26, 2026-08-10).

    POST duplicado — duplo clique, re-clique em rede lenta (Venezuela), retry
    após queda de conexão — NÃO pode somar duas vezes. O card embute um
    ``submit_token`` por render; o 1º POST o reivindica (``SubmitToken``,
    unique no banco) e escreve; o reenvio do MESMO token re-renderiza o estado
    atual sem escrever nada (estoque, fila E log de descarte)."""

    RENTAVEL = dict(chip_type='eMMC', capacity='16GB',
                    classification_source='banco de dados',
                    confidence='confirmed')

    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(username='op_idem', password='x')
        self.company = _grant(self.user)
        _scope(self, self.company)
        self.lot = Lot.objects.create(number=0, origin='phone',
                                      operator=self.user, company=self.company)
        self.client.login(username='op_idem', password='x')
        self.url = reverse('estoque:add', args=[self.lot.pk])

    def _post(self, pn, qty, token):
        data = {'pn': pn, 'qty': str(qty), 'has_cap': 'true'}
        if token is not None:
            data['submit_token'] = token
        return self.client.post(self.url, data)

    @patch('estoque.views.classify')
    def test_token_repetido_nao_soma_no_estoque(self, mock_classify):
        # O caso do operador: lança 15, a resposta demora, clica de novo.
        mock_classify.return_value = _result(**self.RENTAVEL)
        tok = uuid4().hex
        r1 = self._post('TESTDUP01', 15, tok)
        r2 = self._post('TESTDUP01', 15, tok)
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r2.status_code, 200)
        e = InventoryEntry.objects.get(lot=self.lot, part_number='TESTDUP01')
        self.assertEqual(e.quantity, 15)          # e NÃO 30
        # A duplicata REPLICA a resposta original (tabela + HX-Trigger/toast) —
        # é a confirmação que o operador perdeu quando a conexão caiu.
        self.assertIn('HX-Trigger', r2)
        self.assertEqual(SubmitToken.objects.filter(token=tok).count(), 1)

    @patch('estoque.views.classify')
    def test_tokens_diferentes_somam(self, mock_classify):
        # 2 cards distintos = 2 cliques legítimos: tem que somar como sempre.
        mock_classify.return_value = _result(**self.RENTAVEL)
        self._post('TESTDUP02', 10, uuid4().hex)
        self._post('TESTDUP02', 5, uuid4().hex)
        e = InventoryEntry.objects.get(lot=self.lot, part_number='TESTDUP02')
        self.assertEqual(e.quantity, 15)

    @patch('estoque.views.classify')
    def test_sem_token_mantem_comportamento_antigo(self, mock_classify):
        # Aba aberta ANTES do deploy (form sem o hidden): sem dedupe — cada
        # POST soma, como sempre. Janela curta e aceita de propósito
        # (exigir o token quebraria a bancada de quem estava logado na virada).
        mock_classify.return_value = _result(**self.RENTAVEL)
        self._post('TESTDUP03', 7, None)
        self._post('TESTDUP03', 7, None)
        e = InventoryEntry.objects.get(lot=self.lot, part_number='TESTDUP03')
        self.assertEqual(e.quantity, 14)

    @patch('estoque.views.classify')
    def test_token_repetido_fila_nao_soma(self, mock_classify):
        # A fila de conferência sofria do MESMO bug (F('quantity') + qty).
        mock_classify.return_value = _result(
            chip_type='eMMC', capacity='16GB',
            classification_source='gramática', confidence='estimated')
        tok = uuid4().hex
        self._post('TESTDUPFILA', 8, tok)
        r2 = self._post('TESTDUPFILA', 8, tok)
        self.assertEqual(r2.status_code, 200)
        p = PendingEntry.objects.get(lot=self.lot, part_number='TESTDUPFILA')
        self.assertEqual(p.quantity, 8)           # e NÃO 16

    @patch('estoque.views.classify')
    def test_token_repetido_descarte_loga_uma_vez(self, mock_classify):
        # RejectedEntry é append-only (1 linha POR TENTATIVA REAL — sinal de
        # calibração): reenvio do mesmo clique não pode virar 2 linhas.
        mock_classify.return_value = _result(
            chip_type='eMMC', capacity='2GB',     # < 4GB → NÃO RENTÁVEL
            classification_source='banco de dados', confidence='confirmed')
        tok = uuid4().hex
        self._post('TESTDUPREJ', 3, tok)
        self._post('TESTDUPREJ', 3, tok)
        self.assertEqual(RejectedEntry.objects.filter(
            lot=self.lot, part_number='TESTDUPREJ').count(), 1)

    @patch('estoque.views.classify')
    def test_token_invalido_e_ignorado(self, mock_classify):
        # Token fora do formato uuid4().hex não deduplica nem explode (e não
        # deixa lixo na tabela).
        mock_classify.return_value = _result(**self.RENTAVEL)
        self._post('TESTDUP04', 2, 'nao-e-token')
        self._post('TESTDUP04', 2, 'nao-e-token')
        e = InventoryEntry.objects.get(lot=self.lot, part_number='TESTDUP04')
        self.assertEqual(e.quantity, 4)
        self.assertEqual(SubmitToken.objects.count(), 0)

    @patch('estoque.views.classify')
    def test_poda_tokens_velhos(self, mock_classify):
        # Poda lazy: um lançamento novo apaga tokens com mais de 48h.
        mock_classify.return_value = _result(**self.RENTAVEL)
        velho = SubmitToken.objects.create(token=uuid4().hex)
        SubmitToken.objects.filter(pk=velho.pk).update(
            created_at=timezone.now() - timedelta(hours=72))
        self._post('TESTDUP05', 1, uuid4().hex)
        self.assertFalse(SubmitToken.objects.filter(pk=velho.pk).exists())

    def test_preview_embute_token_e_travas(self):
        # O card renderizado (mascarado — usuário comum, v3.1) embute o hidden
        # submit_token e as travas anti-duplo-clique (classify REAL, sem mock:
        # qualquer destino renderiza o form com a proteção).
        url = reverse('estoque:preview', args=[self.lot.pk])
        resp = self.client.get(url, {'pn': 'ZZZZ9999XX'})
        self.assertContains(resp, 'name="submit_token"')
        self.assertContains(resp, 'hx-sync="this:drop"')
        self.assertContains(resp, 'hx-disabled-elt')


class DisplaySourceTests(TestCase):
    """_display_source: rótulo 'Source' do ESTOQUE = 'banco de dados' para tudo que
    tem registro no banco (confirmed/manual/distributor) — inclusive distribuidor com
    specs por gramática. Gramática PURA (sem registro) preserva 'gramática'. O motor
    e o site NÃO mudam. (Diagnóstico do lote 41, 2026-07-13.)"""

    def test_distribuidor_com_specs_por_gramatica_vira_banco(self):
        from estoque.views import _display_source
        self.assertEqual(
            _display_source(_result(classification_source='gramática',
                                    confidence='distributor')),
            'banco de dados')

    def test_confirmado_e_banco(self):
        from estoque.views import _display_source
        self.assertEqual(
            _display_source(_result(classification_source='banco de dados',
                                    confidence='confirmed')),
            'banco de dados')

    def test_confirmado_sem_familia_source_vazio_vira_banco(self):
        # Micron JZ###: known_exact True, source vazio → 'banco de dados' (não apaga).
        from estoque.views import _display_source
        self.assertEqual(
            _display_source(_result(classification_source='', confidence='confirmed',
                                    known_exact=True)),
            'banco de dados')

    def test_gramatica_pura_preserva_rotulo(self):
        # Sem registro (estimated) → NÃO elegível → mantém 'gramática'.
        from estoque.views import _display_source
        self.assertEqual(
            _display_source(_result(classification_source='gramática',
                                    confidence='estimated')),
            'gramática')


class RefreshLoteRelabelTests(TestCase):
    """refresh_lote reescreve o Source das entradas JÁ gravadas ao vivo: distribuidor
    com specs por gramática ('gramática' antigo) → 'banco de dados' (fix do lote 41)."""

    def setUp(self):
        self.user = get_user_model().objects.create_user(username='op41', password='x')
        self.company = _grant(self.user)
        _scope(self, self.company)
        self.lot = Lot.objects.create(number=41, origin='phone', operator=self.user,
                                      company=self.company)

    @patch('estoque.management.commands.refresh_lote.classify')
    def test_relabela_distribuidor_gramatica_para_banco(self, mock_classify):
        from django.core.management import call_command
        e = InventoryEntry.objects.create(
            lot=self.lot, part_number='THGBMBG7D4KBAIW', chip_type='eMMC',
            capacity='16GB', classification_source='gramática')
        mock_classify.return_value = _result(
            chip_type='eMMC', capacity='16GB',
            classification_source='gramática', confidence='distributor')
        call_command('refresh_lote', '--lot', '41', '--commit')
        e.refresh_from_db()
        self.assertEqual(e.classification_source, 'banco de dados')


class PreviewFuzzyPopupTests(TestCase):
    """O popup de sugestões (fuzzy) renderiza no card e ABRE SOZINHO quando o chip
    cai em fila/desconhecido — as operadoras ignoravam o inline e mandavam typo pra
    fila (pedido 2026-07-13). Em aprovado NÃO auto-abre (não incomoda decode válido)."""

    def setUp(self):
        # v3.1 (dono 2026-07-23): o popup fuzzy vive no card COMPLETO (não
        # mascarado). Só o superuser vê o card completo → o usuário de
        # visão-plena aqui é superuser (não afrouxa a máscara; ver is_unmasked).
        self.user = get_user_model().objects.create_user(
            username='op55', password='x', is_superuser=True)
        self.company = _grant(self.user)
        _scope(self, self.company)
        self.client.force_login(self.user)
        self.lot = Lot.objects.create(number=55, origin='phone', operator=self.user,
                                      company=self.company)

    @patch('estoque.views.classify')
    def test_popup_abre_sozinho_em_fila(self, mock_classify):
        # eMMC 16GB por gramática (não confirmado) → fila; com sugestão fuzzy.
        mock_classify.return_value = _result(
            chip_type='eMMC', capacity='16GB',
            classification_source='gramática', confidence='estimated',
            fuzzy_suggestions=['KLMAG1JETD'])
        url = reverse('estoque:preview', args=[self.lot.pk])
        body = self.client.get(url, {'pn': 'KLMAG1JET0'}).content.decode()
        self.assertIn('fuzzy-modal-overlay', body)          # popup presente
        self.assertIn("ov.style.display='flex'", body)      # abre sozinho (fila)
        self.assertIn('KLMAG1JETD', body)                   # sugestão aparece
        # trava: comentário de template NÃO pode vazar na página (bug do {# #}
        # multi-linha, corrigido 2026-07-13 — {# #} do Django é só de UMA linha).
        self.assertNotIn('força a conferência', body)

    @patch('estoque.views.classify')
    def test_popup_nao_auto_abre_em_aprovado(self, mock_classify):
        # Confirmado + rentável → aprovado; mesmo com sugestão, popup NÃO auto-abre.
        mock_classify.return_value = _result(
            chip_type='eMMC', capacity='16GB',
            classification_source='banco de dados', confidence='confirmed',
            fuzzy_suggestions=['KLMAG1JETD'])
        url = reverse('estoque:preview', args=[self.lot.pk])
        body = self.client.get(url, {'pn': 'KLMAG1JETD'}).content.decode()
        self.assertIn('fuzzy-modal-overlay', body)          # markup existe
        self.assertNotIn("ov.style.display='flex'", body)   # mas NÃO auto-abre


class PreviewFuzzyPopupMascaradoTests(TestCase):
    """O popup do fuzzy tem que valer para GERENTE e OPERADOR também.

    Bug relatado pelo dono (2026-08-19): *"para user admin ele mostra o fuzzy
    em popup, mas para gerente e operador, não, mostra embaixo, como era
    antes"*. O modal nasceu só no `confirm_card.html` (card de plataforma) e
    nunca foi portado pro `confirm_card_masked.html` — quem NÃO é superuser
    ficou com a lista inline, que é exatamente a UI que as operadoras
    ignoravam e que motivou o popup em 2026-07-13.

    E a ironia: quem mais precisa do alerta é justamente o operador — o typo
    DELE é que vira lançamento errado no lote. Hoje os dois cards incluem o
    mesmo `partials/_fuzzy_modal.html`."""

    def setUp(self):
        # SEM is_superuser de propósito: é o card MASCARADO que se quer testar.
        self.user = get_user_model().objects.create_user(
            username='op56', password='x')
        self.company = _grant(self.user)
        _scope(self, self.company)
        self.client.force_login(self.user)
        self.lot = Lot.objects.create(number=56, origin='phone',
                                      operator=self.user, company=self.company)

    def _preview(self, pn):
        url = reverse('estoque:preview', args=[self.lot.pk])
        return self.client.get(url, {'pn': pn}).content.decode()

    @patch('estoque.views.classify')
    def test_popup_abre_sozinho_para_operador(self, mock_classify):
        mock_classify.return_value = _result(
            chip_type='eMMC', capacity='16GB',
            classification_source='gramática', confidence='estimated',
            fuzzy_suggestions=['KLMAG1JETD'])
        body = self._preview('KLMAG1JET0')
        self.assertIn('dcard', body)                        # é o card MASCARADO
        self.assertIn('fuzzy-modal-overlay', body)          # popup presente
        self.assertIn("ov.style.display='flex'", body)      # abre sozinho
        self.assertIn('KLMAG1JETD', body)

    @patch('estoque.views.classify')
    def test_popup_nao_auto_abre_em_aprovado_mascarado(self, mock_classify):
        mock_classify.return_value = _result(
            chip_type='eMMC', capacity='16GB',
            classification_source='banco de dados', confidence='confirmed',
            fuzzy_suggestions=['KLMAG1JETD'])
        body = self._preview('KLMAG1JETD')
        self.assertIn('fuzzy-modal-overlay', body)
        self.assertNotIn("ov.style.display='flex'", body)

    @patch('estoque.views.classify')
    def test_popup_mascarado_nao_vaza_spec(self, mock_classify):
        """O popup entrou num card de SIGILO: só PN pode aparecer nele."""
        mock_classify.return_value = _result(
            chip_type='eMMC', capacity='16GB', brand='Samsung',
            classification_source='gramática', confidence='estimated',
            fuzzy_suggestions=['KLMAG1JETD'])
        body = self._preview('KLMAG1JET0')
        ini = body.index('fuzzy-modal-overlay')
        modal = body[ini:body.index('est-modal-footer', ini)]
        for vazamento in ('eMMC', '16GB', 'Samsung'):
            self.assertNotIn(vazamento, modal,
                             f'{vazamento!r} vazou dentro do popup mascarado')

    def test_os_dois_cards_usam_o_MESMO_partial(self):
        """A garantia de que não desalinha de novo: um card não pode ganhar o
        popup sem o outro, porque o markup é um arquivo só."""
        import pathlib
        from django.conf import settings
        base = (pathlib.Path(settings.BASE_DIR) / 'estoque' / 'templates'
                / 'estoque' / 'partials')
        include = '{% include "estoque/partials/_fuzzy_modal.html" %}'
        for nome in ('confirm_card.html', 'confirm_card_masked.html'):
            texto = (base / nome).read_text(encoding='utf-8')
            self.assertIn(include, texto, f'{nome} não inclui o popup')
            self.assertNotIn('fuzzy-modal-overlay', texto,
                             f'{nome} tem markup PRÓPRIO do popup — o ponto '
                             f'do partial é justamente não haver dois')
        self.assertTrue((base / '_fuzzy_modal.html').exists())

    # ── 2026-08-24 · a lista COMPLETA no popup ────────────────────────────
    #
    # Segundo relato do dono, com print: digitou `K4B4G16`, o chip na mão era
    # `…46E` (aprovado no banco) e o popup mostrou 5 PNs, nenhum deles o 46E.
    # A causa está no engine (corte alfabético — SugestaoPrefixoRankingTests
    # cobre lá). Aqui trava o LADO DA TELA: o popup mostra tudo o que o engine
    # mandar, e a nuvem inline é que fica curta.

    _DOZE = ['K4B4G1646B', 'K4B4G1646D', 'K4B4G1646E', 'K4B4G1646Q',
             'K4B4G1646DBCK0', 'K4B4G1646DBCNB', 'K4B4G1646DBYK0',
             'K4B4G1646DBYNB', 'K4B4G1646EBCK0', 'K4B4G1646EBCMA',
             'K4B4G1646EBYK0', 'K4B4G1646EBYMA']

    @patch('estoque.views.classify')
    def test_popup_mostra_TODAS_as_sugestoes(self, mock_classify):
        """Nada de 'top 5' silencioso: se o engine mandou 12, o popup tem 12."""
        mock_classify.return_value = _result(
            chip_type='DDR3', classification_source='gramática',
            confidence='estimated', fuzzy_suggestions=self._DOZE)
        body = self._preview('K4B4G16')
        ini = body.index('fuzzy-list')
        lista = body[ini:body.index('est-modal-footer', ini)]
        for pn in self._DOZE:
            self.assertIn(pn, lista, f'{pn} não está na lista do popup')
        self.assertEqual(lista.count('wtc-fz-row'), len(self._DOZE))

    @patch('estoque.views.classify')
    def test_o_46E_do_dono_esta_no_popup(self, mock_classify):
        """O caso literal do print — guarda contra regressão de UI."""
        mock_classify.return_value = _result(
            chip_type='DDR3', classification_source='gramática',
            confidence='estimated', fuzzy_suggestions=self._DOZE)
        self.assertIn('K4B4G1646E', self._preview('K4B4G16'))

    @patch('estoque.views.classify')
    def test_lista_longa_ganha_filtro_e_contador(self, mock_classify):
        mock_classify.return_value = _result(
            chip_type='DDR3', classification_source='gramática',
            confidence='estimated', fuzzy_suggestions=self._DOZE)
        body = self._preview('K4B4G16')
        # o ELEMENTO, não a string: a classe CSS e o getElementById do script
        # saem sempre, então procurar 'fuzzy-filter' cru não prova nada.
        self.assertIn('id="fuzzy-filter"', body, 'lista de 12 sem campo de filtro')
        self.assertIn('id="fuzzy-count"', body, 'lista de 12 sem contador')
        self.assertIn('>12<', body, 'contador não mostra o total')

    @patch('estoque.views.classify')
    def test_lista_curta_NAO_ganha_filtro(self, mock_classify):
        """Com 3 PNs o filtro é ruído na tela do operador — limiar é 6."""
        mock_classify.return_value = _result(
            chip_type='DDR3', classification_source='gramática',
            confidence='estimated', fuzzy_suggestions=self._DOZE[:3])
        self.assertNotIn('id="fuzzy-filter"', self._preview('K4B4G16'))

    @patch('estoque.views.classify')
    def test_nuvem_inline_fica_CURTA(self, mock_classify):
        """O popup cresceu; a nuvem inline não pode crescer junto, senão 12
        chips empurram o card inteiro pra fora da tela."""
        mock_classify.return_value = _result(
            chip_type='DDR3', classification_source='gramática',
            confidence='estimated', fuzzy_suggestions=self._DOZE)
        body = self._preview('K4B4G16')
        inline = body[:body.index('fuzzy-modal-overlay')]
        chips = inline.count('dcard-chip"') + inline.count('wtc-chip"')
        self.assertEqual(chips, 5,
                         f'a nuvem inline devia ter 5 chips, tem {chips}')

    def test_popup_nao_inventou_msgid(self):
        """i18n: o popup reusa 3 strings que já existem nos catálogos.
        String nova sem tradução é bug de produto para 3 dos 4 públicos."""
        import pathlib, re
        from django.conf import settings
        alvo = (pathlib.Path(settings.BASE_DIR) / 'estoque' / 'templates'
                / 'estoque' / 'partials' / '_fuzzy_modal.html')
        texto = alvo.read_text(encoding='utf-8')
        usados = set(re.findall(r"""{%\s*trans\s+['"](.+?)['"]\s*%}""", texto))
        self.assertTrue(usados <= {'VOCÊ QUIS DIZER?', 'Cancelar', 'Filtrar por PN…'},
                        f'msgid novo no popup: {usados}')


class ResnapshotLoteTests(TestCase):
    """Passo 2: o resnapshot_lote revalua as entradas DEFASADAS (catálogo melhorou)."""

    def setUp(self):
        self.user = get_user_model().objects.create_user(username='op2', password='x')
        self.company = _grant(self.user)
        _scope(self, self.company)
        self.lot = Lot.objects.create(number=77, origin='phone', operator=self.user,
                                      company=self.company)

    @patch('chips.engine.classify')
    def test_revalua_entrada_defasada(self, mock_classify):
        from chips.models import CatalogVersion
        from django.core.management import call_command
        v0 = CatalogVersion.current()
        e = InventoryEntry.objects.create(
            lot=self.lot, part_number='MTSTALE1', chip_type='RAM', capacity='48GB',
            snapshot_catalog_version=v0)
        CatalogVersion.bump()                       # catálogo melhora → versão sobe
        cur = CatalogVersion.current()
        self.assertGreater(cur, v0)
        mock_classify.return_value = {
            'chip_type': 'LPDDR4', 'capacity': '6GB',
            'classification_source': 'banco de dados'}
        call_command('resnapshot_lote', '--lot', '77', '--commit')
        e.refresh_from_db()
        self.assertEqual(e.snapshot_catalog_version, cur)   # saiu da defasagem
        self.assertEqual(e.capacity, '6GB')                 # 48GB → 6GB
        self.assertEqual(e.chip_type, 'LPDDR4')

    @patch('chips.engine.classify')
    def test_nao_apaga_source_de_confirmado_sem_familia(self, mock_classify):
        """JZ###: confirmado SEM família casada → classify não devolve Source, mas o
        resnapshot deriva 'banco de dados' (não apaga o rótulo)."""
        from chips.models import CatalogVersion
        from django.core.management import call_command
        v0 = CatalogVersion.current()
        e = InventoryEntry.objects.create(
            lot=self.lot, part_number='JZ109', chip_type='eMMC',
            classification_source='banco de dados', snapshot_catalog_version=v0)
        CatalogVersion.bump()
        mock_classify.return_value = {
            'chip_type': 'eMMC', 'confidence': 'confirmed', 'classification_source': ''}
        call_command('resnapshot_lote', '--lot', '77', '--commit')
        e.refresh_from_db()
        self.assertEqual(e.classification_source, 'banco de dados')  # NÃO apagou

    @patch('chips.engine.classify')
    def test_backfill_da_chave_de_preco(self, mock_classify):
        """F11.1: entrada LEGADA (sem chave — pré-F11.1, aprovação de
        pendência, restore) ganha a chave no resnapshot (backfill)."""
        from decimal import Decimal
        from chips.models import CatalogVersion
        from django.core.management import call_command
        v0 = CatalogVersion.current()
        e = InventoryEntry.objects.create(
            lot=self.lot, part_number='LEGADO16', chip_type='eMMC',
            capacity='16GB', snapshot_catalog_version=v0)
        self.assertEqual(e.price_kind, '')                  # nasceu legada
        CatalogVersion.bump()
        cur = CatalogVersion.current()
        # Legada com o carimbo EM DIA: o backfill tem que pegar mesmo assim
        # (o filtro do resnapshot inclui "sem chave", não só "defasada").
        e2 = InventoryEntry.objects.create(
            lot=self.lot, part_number='LEGADOCUR', chip_type='eMMC',
            capacity='16GB', snapshot_catalog_version=cur)
        mock_classify.return_value = {
            'chip_type': 'eMMC', 'capacity': '16GB', 'cap_gb': 16.0,
            'classification_source': 'banco de dados'}
        call_command('resnapshot_lote', '--lot', '77', '--commit')
        e.refresh_from_db()
        e2.refresh_from_db()
        self.assertEqual((e.price_kind, e.price_tier_unit), ('emmc', 'GB'))
        self.assertEqual(e.price_tier_value, Decimal('16'))
        self.assertEqual(e2.price_kind, 'emmc')             # backfill sem bump

    @patch('chips.engine.classify')
    def test_dry_run_explicito_nao_grava(self, mock_classify):
        """`--dry-run` (explícito) NÃO grava — mesmo com uma entrada defasada."""
        from chips.models import CatalogVersion
        from django.core.management import call_command
        v0 = CatalogVersion.current()
        e = InventoryEntry.objects.create(
            lot=self.lot, part_number='MTDRY1', chip_type='RAM', capacity='48GB',
            snapshot_catalog_version=v0)
        CatalogVersion.bump()
        mock_classify.return_value = {'chip_type': 'LPDDR4', 'capacity': '6GB'}
        call_command('resnapshot_lote', '--lot', '77', '--dry-run')  # NÃO deve gravar
        e.refresh_from_db()
        self.assertEqual(e.capacity, '48GB')                  # intacto
        self.assertEqual(e.snapshot_catalog_version, v0)      # ainda defasado


class OnReadDisplayTests(TestCase):
    """Passo 2: a TELA do estoque mostra o valor ATUAL (cálculo na leitura/on-read)
    das entradas defasadas — sem gravar — e exibe a data de última atualização."""

    def setUp(self):
        # v3.1 (dono 2026-07-23): visão completa (specs on-read) = só superuser.
        self.user = get_user_model().objects.create_user(username='op3', password='x',
                                                         is_superuser=True)
        self.company = _grant(self.user)       # T1: operador precisa de vínculo
        _scope(self, self.company)             # T3
        self.client.force_login(self.user)
        self.lot = Lot.objects.create(number=88, origin='phone', operator=self.user,
                                      company=self.company)

    def _get_table(self):
        resp = self.client.get(reverse('estoque:lot_detail', args=[self.lot.pk]))
        self.assertEqual(resp.status_code, 200)
        return resp.content.decode()

    @patch('estoque.views.classify')
    def test_onread_mostra_valor_atual_de_entrada_defasada(self, mock_classify):
        """Catálogo melhorou desde o intake → a tela mostra o valor ATUAL, não o
        snapshot velho — e NÃO persiste (quem grava é o resnapshot_lote)."""
        from chips.models import CatalogVersion
        v0 = CatalogVersion.current()
        e = InventoryEntry.objects.create(
            lot=self.lot, part_number='MTSTALE9', chip_type='RAM', capacity='48GB',
            snapshot_catalog_version=v0)
        CatalogVersion.bump()                       # catálogo melhora → entrada defasa
        mock_classify.return_value = _result(
            chip_type='LPDDR4', capacity='6GB', classification_source='banco de dados')

        body = self._get_table()
        self.assertIn('6GB', body)                  # valor ATUAL na tela
        self.assertNotIn('48GB', body)              # o defasado não aparece

        e.refresh_from_db()                         # banco INTACTO (on-read não grava)
        self.assertEqual(e.capacity, '48GB')
        self.assertEqual(e.snapshot_catalog_version, v0)

    @patch('estoque.views.classify')
    def test_onread_nao_recalcula_entrada_em_dia(self, mock_classify):
        """Entrada já na versão atual do catálogo → nem chama o classify."""
        from chips.models import CatalogVersion
        InventoryEntry.objects.create(
            lot=self.lot, part_number='MTFRESH9', chip_type='eMMC', capacity='16GB',
            snapshot_catalog_version=CatalogVersion.current())
        body = self._get_table()
        mock_classify.assert_not_called()
        self.assertIn('16GB', body)

    def test_tabela_mostra_data_de_ultima_atualizacao(self):
        from chips.models import CatalogVersion
        InventoryEntry.objects.create(
            lot=self.lot, part_number='MTDATE9', chip_type='eMMC', capacity='16GB',
            snapshot_catalog_version=CatalogVersion.current())
        self.assertIn('atualizado', self._get_table())


# ═══════════════════════════════════════════════════════════════════════════
# T1 (PLANO_MULTITENANT.md) — matriz PAPEL × VIEW (prova do objetivo O1)
# ═══════════════════════════════════════════════════════════════════════════

class RoleMatrixTests(TestCase):
    """§8 do plano vira parametrização: cada view sensível × cada papel →
    status esperado. Esconder botão NUNCA é a única barreira — o gate é a view.

    operador → busca/preview/adicionar/lista/detalhe (403 no resto)
    gerente+ → abrir/fechar/reabrir/exportar
    sem vínculo (logado) → 403 em tudo do estoque
    anônimo → redirect ao login
    """

    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.company = Company.objects.create(name='eMiner', slug='eminer')
        cls.users = {}
        for username, role in [('mx_op', Membership.ROLE_OPERATOR),
                               ('mx_mgr', Membership.ROLE_MANAGER),
                               ('mx_adm', Membership.ROLE_ADMIN)]:
            u = User.objects.create_user(username=username, password='x')
            Membership.objects.create(user=u, company=cls.company, role=role)
            cls.users[role] = u
        # Logado mas SEM vínculo com empresa (ex.: conta órfã) → 403 em tudo.
        cls.users['none'] = User.objects.create_user(username='mx_orfao', password='x')
        # Lote aberto por um GERENTE — o operador trabalha nele (lote é da empresa).
        cls.lot = Lot.all_companies.create(number=900, origin='phone', operator=cls.users['manager'],
                                           company=cls.company)

    def setUp(self):
        _scope(self, self.company)   # T3: asserts diretos no ORM do teste

    def _as(self, who):
        self.client.logout()
        if who is not None:
            self.client.force_login(self.users[who])

    # ── A matriz em si ───────────────────────────────────────────────────────
    def test_matriz_papel_view(self):
        lot_pk = self.lot.pk
        # (nome, método, url, dados, {papel: status esperado})
        # 200 = ok · 302 = redirect pós-ação (ok) · 403 = barrado
        matrix = [
            ('painel', 'get', reverse('painel'), {},
             {'operator': 200, 'manager': 200, 'admin': 200, 'none': 403}),
            ('lot_list', 'get', reverse('estoque:index'), {},
             {'operator': 200, 'manager': 200, 'admin': 200, 'none': 403}),
            ('lot_detail', 'get', reverse('estoque:lot_detail', args=[lot_pk]), {},
             {'operator': 200, 'manager': 200, 'admin': 200, 'none': 403}),
            ('preview', 'get', reverse('estoque:preview', args=[lot_pk]), {'pn': 'KM'},
             {'operator': 200, 'manager': 200, 'admin': 200, 'none': 403}),
            ('export', 'get', reverse('estoque:export', args=[lot_pk]), {},
             {'operator': 403, 'manager': 200, 'admin': 200, 'none': 403}),
            ('lot_close', 'post', reverse('estoque:lot_close', args=[lot_pk]), {},
             {'operator': 403, 'manager': 302, 'admin': 302, 'none': 403}),
            ('lot_reopen', 'post', reverse('estoque:lot_reopen', args=[lot_pk]), {},
             {'operator': 403, 'manager': 302, 'admin': 302, 'none': 403}),
            # excluir é gerente+ (operador barrado); sem confirm_code o POST só
            # redireciona (não apaga) — o efeito real é o LotDeleteTests.
            ('lot_delete', 'post', reverse('estoque:lot_delete', args=[lot_pk]), {},
             {'operator': 403, 'manager': 302, 'admin': 302, 'none': 403}),
            ('lot_create', 'post', reverse('estoque:lot_create'),
             {'description': 't', 'origin': 'phone'},
             {'operator': 403, 'manager': 302, 'admin': 302, 'none': 403}),
        ]
        for name, method, url, data, expected in matrix:
            for who, status in expected.items():
                with self.subTest(view=name, papel=who):
                    self._as(who)
                    resp = getattr(self.client, method)(url, data)
                    self.assertEqual(resp.status_code, status)
            # Estado do lote pode ter mudado (close/reopen) — restaura.
            Lot.objects.filter(pk=lot_pk).update(
                status=Lot.STATUS_OPEN, closed_at=None)

    def test_anonimo_redireciona_ao_login(self):
        self._as(None)
        resp = self.client.get(reverse('estoque:index'))
        self.assertEqual(resp.status_code, 302)
        self.assertIn('/login/', resp['Location'])

    @patch('estoque.views.classify')
    def test_operador_adiciona_chip_em_lote_aberto(self, mock_classify):
        """O trabalho do operador continua intacto (O2): adicionar a lote aberto
        — inclusive lote aberto pelo GERENTE (lote é ativo da empresa)."""
        mock_classify.return_value = _result(
            chip_type='eMMC', capacity='16GB',
            classification_source='banco de dados', confidence='confirmed')
        self._as('operator')
        resp = self.client.post(reverse('estoque:add', args=[self.lot.pk]),
                                {'pn': 'MATRIXOK16', 'qty': '1'})
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(InventoryEntry.objects.filter(
            lot=self.lot, part_number='MATRIXOK16').exists())

    @patch('estoque.views.classify')
    def test_operador_remove_so_de_lote_aberto(self, mock_classify):
        """Remoção: p/ operador é correção de lançamento (só lote ABERTO);
        gerente também mexe em lote fechado (comportamento de hoje preservado)."""
        mock_classify.return_value = _result(   # p/ o on-read do render da tabela
            chip_type='eMMC', capacity='16GB',
            classification_source='banco de dados', confidence='confirmed')
        entry = InventoryEntry.objects.create(
            lot=self.lot, part_number='MATRIXRM1', quantity=5)
        url = reverse('estoque:remove', args=[self.lot.pk, entry.pk])

        self._as('operator')
        self.assertEqual(self.client.post(url, {'qty': '1'}).status_code, 200)

        Lot.objects.filter(pk=self.lot.pk).update(status=Lot.STATUS_CLOSED)
        self.assertEqual(self.client.post(url, {'qty': '1'}).status_code, 403)

        self._as('manager')
        self.assertEqual(self.client.post(url, {'qty': '1'}).status_code, 200)
        Lot.objects.filter(pk=self.lot.pk).update(status=Lot.STATUS_OPEN)

    def test_template_esconde_acoes_de_gerente_do_operador(self):
        """Navegação por papel (§9): operador não vê 'Novo Lote' nem Fechar/
        Exportar; gerente vê. (UX — a barreira real é a matriz acima.)"""
        self._as('operator')
        body = self.client.get(reverse('estoque:index')).content.decode()
        self.assertNotIn('Novo lote', body)
        detail = self.client.get(
            reverse('estoque:lot_detail', args=[self.lot.pk])).content.decode()
        self.assertNotIn('Fechar Lote', detail)
        self.assertNotIn('Exportar', detail)

        self._as('manager')
        body = self.client.get(reverse('estoque:index')).content.decode()
        self.assertIn('Novo lote', body)
        detail = self.client.get(
            reverse('estoque:lot_detail', args=[self.lot.pk])).content.decode()
        self.assertIn('Fechar Lote', detail)
        self.assertIn('Exportar', detail)

    def test_operador_ve_lote_de_outro_usuario(self):
        """Lote é ativo da EMPRESA (não do usuário): o operador enxerga e
        trabalha no lote que o gerente abriu — mudança intencional da T1
        (antes cada usuário só via os próprios lotes; ver _get_lot)."""
        self._as('operator')
        resp = self.client.get(reverse('estoque:index'))
        self.assertIn('-0900', self.lot.code)   # nomenclatura (convenção 09-02)
        self.assertContains(resp, self.lot.code)


class LotDeleteTests(TestCase):
    """Exclusão DEFINITIVA do lote (dono 2026-08-05). O gate de PAPEL (operador
    barrado; gerente+ passa) está na RoleMatrixTests; aqui vão o EFEITO (apaga +
    cascata), o type-to-confirm (código do lote) e o require_POST."""

    def setUp(self):
        self.mgr = get_user_model().objects.create_user('del_mgr', password='x')
        self.company = _grant(self.mgr, role=Membership.ROLE_MANAGER)
        _scope(self, self.company)
        self.client.force_login(self.mgr)
        self.lot = Lot.objects.create(number=930, origin='phone',
                                      operator=self.mgr, company=self.company)
        InventoryEntry.objects.create(lot=self.lot, part_number='DELPN1',
                                      quantity=3)
        self.url = reverse('estoque:lot_delete', args=[self.lot.pk])

    def test_codigo_certo_apaga_e_redireciona_pra_lista(self):
        resp = self.client.post(self.url, {'confirm_code': self.lot.code})
        self.assertRedirects(resp, reverse('estoque:index'),
                             fetch_redirect_response=False)
        self.assertFalse(Lot.all_companies.filter(pk=self.lot.pk).exists())
        # Cascata FK: as entradas do lote somem junto.
        self.assertFalse(InventoryEntry.all_companies.filter(
            part_number='DELPN1').exists())

    def test_codigo_errado_nao_apaga(self):
        resp = self.client.post(self.url, {'confirm_code': 'ERRADO'})
        self.assertEqual(resp.status_code, 302)          # volta ao detalhe c/ erro
        self.assertTrue(Lot.all_companies.filter(pk=self.lot.pk).exists())

    def test_get_nao_apaga(self):
        # require_POST: nunca apaga por GET (crawler/prefetch/link).
        self.assertEqual(self.client.get(self.url).status_code, 405)
        self.assertTrue(Lot.all_companies.filter(pk=self.lot.pk).exists())


class LotPaginationTests(TestCase):
    """F11.0b (2026-07-16): a página do lote renderizava TODAS as entradas
    (lote 42 = ~700KB de HTML). Agora pagina em 100/página; filtros e POSTs
    resetam pra página 1 (não enviam ?p=); valoração/export seguem cobrindo
    o lote inteiro (testado em ExportPriceColumnsTests/BenchAndLot)."""

    @classmethod
    def setUpTestData(cls):
        from chips.models import CatalogVersion
        User = get_user_model()
        cls.company = Company.objects.create(name='PgCo', slug='pg-co')
        cls.op = User.objects.create_user('pg_op', password='x')
        Membership.objects.create(user=cls.op, company=cls.company,
                                  role=Membership.ROLE_OPERATOR)
        cls.lot = Lot.all_companies.create(number=700, origin='phone', operator=cls.op,
                                           company=cls.company)
        cur = CatalogVersion.current()
        for i in range(105):
            # snapshot_catalog_version atual → o on-read NÃO reclassifica.
            InventoryEntry.all_companies.create(
                lot=cls.lot, part_number=f'PG{i:04d}', quantity=1,
                chip_type='eMMC', company=cls.company,
                snapshot_catalog_version=cur)

    def setUp(self):
        _scope(self, self.company)

    def test_pagina_1_e_2(self):
        self.client.force_login(self.op)
        url = reverse('estoque:lot_detail', args=[self.lot.pk])
        resp = self.client.get(url)
        # class=" — o seletor .wtc-stock-row do CSS não entra na conta.
        self.assertEqual(resp.content.decode().count('class="erow"'), 100)
        self.assertContains(resp, 'página 1 de 2')
        self.assertContains(resp, 'Próxima')
        resp2 = self.client.get(url, {'p': '2'})
        self.assertEqual(resp2.content.decode().count('class="erow"'), 5)
        self.assertContains(resp2, 'página 2 de 2')
        self.assertContains(resp2, 'Anterior')

    def test_filtro_htmx_reseta_e_esconde_paginacao_com_pouco_resultado(self):
        self.client.force_login(self.op)
        url = reverse('estoque:lot_detail', args=[self.lot.pk])
        resp = self.client.get(url, {'q': 'PG0001'}, HTTP_HX_REQUEST='true')
        self.assertEqual(resp.content.decode().count('class="erow"'), 1)
        self.assertNotContains(resp, 'página 1 de')     # 1 página → sem rodapé


class PainelTests(TestCase):
    """/painel/ (lançadeira pós-login): hero = lote aberto → 1 clique para a
    bancada; empty-state orienta por papel; stats do dia como contexto."""

    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.company = Company.objects.create(name='eMiner', slug='eminer')
        cls.op = User.objects.create_user('pn_op', password='x')
        cls.mgr = User.objects.create_user('pn_mgr', password='x')
        Membership.objects.create(user=cls.op, company=cls.company,
                                  role=Membership.ROLE_OPERATOR)
        Membership.objects.create(user=cls.mgr, company=cls.company,
                                  role=Membership.ROLE_MANAGER)

    def setUp(self):
        _scope(self, self.company)   # T3

    def test_hero_mostra_lote_aberto_com_cta(self):
        lot = Lot.objects.create(number=500, origin='phone', operator=self.mgr,
                                 company=self.company,
                                 description='Compra Jul/26')
        self.client.force_login(self.op)
        resp = self.client.get(reverse('painel'))
        # Nomenclatura F11.2 — o número é perpétuo; o código da empresa entrou
        # no prefixo em 2026-08-18 (LOT/EMI/500/…), por isso a asserção é
        # sobre o `code` do lote e não sobre um literal.
        self.assertIn('-0500', lot.code)          # convenção de 2026-09-02
        self.assertContains(resp, lot.code)
        self.assertContains(resp, 'Continuar triagem')
        self.assertContains(resp, reverse('estoque:lot_detail', args=[lot.pk]))

    def test_lote_fechado_nao_vira_hero(self):
        Lot.objects.create(number=501, origin='phone', operator=self.mgr, company=self.company,
                           status=Lot.STATUS_CLOSED)
        self.client.force_login(self.op)
        resp = self.client.get(reverse('painel'))
        self.assertContains(resp, 'Nenhum lote aberto')
        self.assertNotContains(resp, 'Continuar triagem')

    def test_empty_state_orienta_por_papel(self):
        """Sem lote aberto: gerente ganha CTA de abrir; operador, a instrução
        de pedir ao gerente (ele não pode abrir — matriz §8)."""
        self.client.force_login(self.mgr)
        resp = self.client.get(reverse('painel'))
        self.assertContains(resp, 'Abrir um lote')

        self.client.force_login(self.op)
        resp = self.client.get(reverse('painel'))
        self.assertNotContains(resp, 'Abrir um lote')
        self.assertContains(resp, 'Peça ao gerente')

    def test_stats_do_dia(self):
        """ATUALIZADO ao redesenho do painel (f9da4a9, "limpeza do painel"): a
        seção "Números de hoje" SAIU do template — as métricas viraram contexto
        do HERÓI (Unidades = lot.total_qty; Tipos/Categorias = lot.chip_count,
        rótulo conforme access.is_unmasked). O teste valida o layout novo com
        DADOS reais do lote (1 entrada de qty 1 → "1" nas duas métricas) — e
        documenta que o layout antigo não volta por acidente."""
        lot = Lot.objects.create(number=502, origin='phone', operator=self.mgr,
                                 company=self.company)
        InventoryEntry.objects.create(lot=lot, part_number='PNHOJE1')
        PendingEntry.objects.create(lot=lot, part_number='PNFILA1',
                                    operator=self.op)
        self.client.force_login(self.op)
        resp = self.client.get(reverse('painel'))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'Unidades')
        self.assertContains(resp, 'Categorias')     # rótulo mascarado (operador)
        # As métricas do hero carregam os dados do LOTE: 1 un., 1 PN.
        self.assertContains(resp, '<div class="mv">1</div>', count=2)
        self.assertNotContains(resp, 'Números de hoje')   # layout antigo saiu


# ═══════════════════════════════════════════════════════════════════════════
# T2 (PLANO_MULTITENANT.md §7) — numeração de lote atômica (prova do O3)
# ═══════════════════════════════════════════════════════════════════════════

class LotNumberSequenceTests(TestCase):
    """open_for_company em série: contador incrementa, herda seed, auto-cura
    drift (lote criado por fora do contador). Roda em qualquer banco."""

    def setUp(self):
        self.user = get_user_model().objects.create_user('seq_user')
        self.company = Company.objects.create(name='SeqCo', slug='seqco')

    def test_empresa_nova_comeca_no_lote_1(self):
        lot = Lot.open_for_company(self.company, self.user, 'primeiro', origin='phone')
        self.assertEqual(lot.number, 1)          # "Lote #001" (§5.2 do plano)
        self.assertEqual(Lot.open_for_company(self.company, self.user, origin='phone').number, 2)

    def test_herda_seed_do_contador(self):
        """⚠ O contador mudou de casa em 2026-09-02: era `Company.
        last_lot_number`, virou uma linha do `DocSequence` por (empresa, ano) —
        porque o número passou a reiniciar em 1º de janeiro."""
        from django.utils import timezone
        from vendas.models import DocSequence, SEQ_LOT
        DocSequence.all_companies.create(
            company=self.company, kind=SEQ_LOT,
            year=timezone.localdate().year, last_number=40)
        self.assertEqual(Lot.open_for_company(self.company, self.user, origin='phone').number, 41)

    def test_o_numero_reinicia_a_cada_ano(self):
        """`LOT-2026-0041` → `LOT-2027-0001`. A chave de unicidade é
        (empresa, ano, número), então os dois lotes 1 coexistem."""
        from vendas.models import DocSequence, SEQ_LOT
        primeiro = Lot.open_for_company(self.company, self.user, origin='phone')
        self.assertEqual(primeiro.number, 1)
        # o ano vira: o contador do ano NOVO começa do zero
        self.assertEqual(
            DocSequence.next_number(self.company, SEQ_LOT,
                                    primeiro.doc_year + 1), 1)

    def test_auto_cura_drift_do_contador(self):
        """Lote criado POR FORA do contador (legado/manual) não gera colisão:
        o guard max(contador, Max(number)) pula para depois dele."""
        Lot.all_companies.create(number=77, origin='phone', operator=self.user,
                                 company=self.company)      # fora do contador
        lot = Lot.open_for_company(self.company, self.user, origin='phone')
        self.assertEqual(lot.number, 78)
        self.company.refresh_from_db()
        self.assertEqual(self.company.last_lot_number, 78)  # contador curado


class LotNumeroDevolvidoNaExclusaoTests(TestCase):
    """Abrir um lote e apagá-lo em seguida DEVOLVE o número (dono, 2026-09-02).

    O relato: "abro um lote, apago, e o próximo começa um número depois". Era
    verdade — ninguém recuava o contador, e a auto-cura só empurra para cima.

    ⚠ Isto contraria o §4 do contrato ("número emitido nunca se reusa"), e o
    ALCANCE é o que preserva o espírito da regra: só volta o número que nunca
    virou documento. Lote que chegou a FECHAR emitiu o PDF de conferência com o
    código dentro — esse número está no mundo e não volta, nem que o lote seja
    apagado depois. Buraco no meio também não se preenche: fechar buraco é
    trabalho do `renumerar_lotes_eminer`, com dry-run e revert, nunca efeito
    colateral de um clique."""

    def setUp(self):
        self.user = get_user_model().objects.create_user('del_user')
        self.company = Company.objects.create(name='DelCo', slug='delco')

    def _abrir(self):
        return Lot.open_for_company(self.company, self.user, origin='phone')

    def test_abrir_apagar_abrir_devolve_o_mesmo_numero(self):
        primeiro = self._abrir()
        self.assertEqual(primeiro.number, 1)
        primeiro.delete()
        self.assertEqual(self._abrir().number, 1)

    def test_lote_do_MEIO_nao_devolve_o_numero(self):
        """Devolver o 1 com o 2 e o 3 vivos faria dois lotes diferentes
        carregarem `LOT-2026-0001` ao longo do tempo."""
        primeiro, _segundo = self._abrir(), self._abrir()
        primeiro.delete()
        self.assertEqual(self._abrir().number, 3)

    def test_lote_que_ja_foi_FECHADO_nao_devolve(self):
        """O código dele saiu no PDF de conferência: está no mundo."""
        lot = self._abrir()
        lot.status = Lot.STATUS_CLOSED
        lot.save(update_fields=['status'])
        lot.refresh_from_db()
        self.assertTrue(lot.ever_closed)
        lot.delete()
        self.assertEqual(self._abrir().number, 2)

    def test_lote_REABERTO_tambem_nao_devolve(self):
        """⚠ Reabrir zera `closed_at`/`closed_by` — por isso a marca é um campo
        próprio, que não volta para False. Sem ela, um lote que já imprimiu
        pareceria virgem."""
        lot = self._abrir()
        lot.status = Lot.STATUS_CLOSED
        lot.save(update_fields=['status'])
        lot.status = Lot.STATUS_OPEN          # reabertura
        lot.closed_at = None
        lot.save(update_fields=['status', 'closed_at'])
        lot.refresh_from_db()
        self.assertTrue(lot.ever_closed)
        self.assertFalse(lot.devolve_numero_ao_excluir)
        lot.delete()
        self.assertEqual(self._abrir().number, 2)

    def test_a_devolucao_nao_atravessa_empresa(self):
        outra = Company.objects.create(name='OutraCo', slug='outraco')
        Lot.open_for_company(outra, self.user, origin='phone')
        lot = self._abrir()
        lot.delete()
        self.assertEqual(
            Lot.open_for_company(outra, self.user, origin='phone').number, 2)

    def test_a_devolucao_nao_atravessa_ANO(self):
        from vendas.models import DocSequence, SEQ_LOT
        lot = self._abrir()
        ano_seguinte = lot.doc_year + 1
        DocSequence.all_companies.create(company=self.company, kind=SEQ_LOT,
                                         year=ano_seguinte, last_number=7)
        lot.delete()
        self.assertEqual(
            DocSequence.all_companies.get(company=self.company, kind=SEQ_LOT,
                                          year=ano_seguinte).last_number, 7)

    def test_a_propriedade_diz_a_mesma_coisa_que_o_delete(self):
        """O modal de exclusão avisa o gerente lendo ESTA propriedade — se ela
        divergir do `delete()`, a tela promete o que o sistema não faz."""
        lot = self._abrir()
        self.assertTrue(lot.devolve_numero_ao_excluir)
        segundo = self._abrir()
        self.assertFalse(lot.devolve_numero_ao_excluir)   # deixou de ser o último
        self.assertTrue(segundo.devolve_numero_ao_excluir)


class LotNumberRaceTests(TransactionTestCase):
    """O3 (§7 do plano): N threads abrindo lote JUNTAS → números sequenciais sem
    buraco, zero IntegrityError.

    ⚠ Postgres-only: select_for_update é NO-OP no SQLite e o settings_test usa
    SQLite em memória — aqui a prova passaria sem provar nada. Rodar de verdade:

        python manage.py test estoque.tests.LotNumberRaceTests
        # (settings default → seu Postgres local)
    """

    N_THREADS = 8

    @skipUnless(connection.vendor == 'postgresql',
                'select_for_update é no-op no SQLite — rodar contra Postgres')
    def test_corrida_de_numeracao(self):
        user = get_user_model().objects.create_user('race_user')
        company = Company.objects.create(name='RaceCo', slug='raceco')

        barrier = threading.Barrier(self.N_THREADS)   # todas partem juntas
        numbers, errors = [], []

        def worker():
            try:
                barrier.wait()
                # company_scope (T4): além do contextvar, seta o GUC do RLS na
                # conexão DESTA thread — com FORCE RLS o insert seria rejeitado.
                with company_scope(company):
                    lot = Lot.open_for_company(company, user, origin='phone')
                numbers.append(lot.number)
            except Exception as exc:                  # IntegrityError incluso
                errors.append(exc)
            finally:
                connection.close()                    # conexão da thread

        threads = [threading.Thread(target=worker) for _ in range(self.N_THREADS)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(errors, [])                             # zero quebra
        self.assertEqual(sorted(numbers),
                         list(range(1, self.N_THREADS + 1)))     # sem buraco
        company.refresh_from_db()
        self.assertEqual(company.last_lot_number, self.N_THREADS)


# ═══════════════════════════════════════════════════════════════════════════
# T3 (PLANO_MULTITENANT.md §12.1) — HANDSHAKE DE TENANCY (prova do O4)
# A fronteira comercial absoluta: a empresa A JAMAIS vê lote/estoque/fila da B.
# ═══════════════════════════════════════════════════════════════════════════

_PROBE_ROLE = 'wtc_rls_probe'


def enter_non_superuser(testcase, cur):
    """Armadilha §6.2.1: role SUPERUSER bypassa RLS por completo (até com
    FORCE) — e o dev local costuma conectar como super (o Render não). Se o
    role atual é super, troca para um role de sondagem SEM superuser (membro
    do role original → mesmos privilégios, RLS aplica); cleanup faz RESET+DROP.
    Reutilizado pelos testes de RLS do estoque e do pricing."""
    cur.execute('SELECT rolsuper FROM pg_roles WHERE rolname = current_user')
    if not cur.fetchone()[0]:
        return          # já é não-super (prod-like): RLS vale direto
    cur.execute('SELECT current_user')
    original = cur.fetchone()[0]

    def _leave():
        with connection.cursor() as c:
            c.execute('RESET ROLE')
            c.execute(f'DROP ROLE IF EXISTS {_PROBE_ROLE}')
    testcase.addCleanup(_leave)

    cur.execute(f'DROP ROLE IF EXISTS {_PROBE_ROLE}')
    cur.execute(f'CREATE ROLE {_PROBE_ROLE}')            # sem SUPER/LOGIN
    cur.execute(f'GRANT "{original}" TO {_PROBE_ROLE}')  # herda privilégios
    cur.execute(f'SET ROLE {_PROBE_ROLE}')

class TenancyHandshakeTests(TestCase):
    """Permanente na suíte (no espírito do golden/handshake de rentabilidade):
    cria empresas A e B com dados e prova que A não lê/edita/deleta/exporta
    NADA de B — via manager padrão (Camada A) e via views. A camada B (RLS,
    SQL cru) entra na T4 com o teste próprio."""

    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.a = Company.objects.create(name='eMiner', slug='eminer')
        cls.b = Company.objects.create(name='Brasil Reciclagem', slug='brasil')
        cls.mgr_a = User.objects.create_user('hs_mgr_a', password='x')
        cls.mgr_b = User.objects.create_user('hs_mgr_b', password='x')
        Membership.objects.create(user=cls.mgr_a, company=cls.a,
                                  role=Membership.ROLE_MANAGER)
        Membership.objects.create(user=cls.mgr_b, company=cls.b,
                                  role=Membership.ROLE_MANAGER)
        cls.lot_a = Lot.open_for_company(cls.a, cls.mgr_a, 'lote da eMiner', origin='phone')
        cls.lot_b = Lot.open_for_company(cls.b, cls.mgr_b, 'lote da Brasil', origin='phone')
        # company dos filhos herda do lote no save() (CompanyBoundByLot).
        cls.entry_a = InventoryEntry.all_companies.create(
            lot=cls.lot_a, part_number='PN_DA_EMINER', quantity=3)
        cls.entry_b = InventoryEntry.all_companies.create(
            lot=cls.lot_b, part_number='PN_DA_BRASIL', quantity=5)
        PendingEntry.all_companies.create(
            lot=cls.lot_b, part_number='PEND_DA_BRASIL', operator=cls.mgr_b)
        RejectedEntry.all_companies.create(
            lot=cls.lot_b, part_number='REJ_DA_BRASIL', operator=cls.mgr_b)

    # ── Numeração por empresa ────────────────────────────────────────────────
    def test_cada_empresa_tem_sua_sequencia(self):
        self.assertEqual(self.lot_a.number, 1)
        self.assertEqual(self.lot_b.number, 1)   # mesmo nº, empresas diferentes
        self.assertEqual(self.entry_b.company_id, self.b.pk)  # denormalizado

    # ── Fail-closed (Camada A) ───────────────────────────────────────────────
    def test_sem_escopo_explode_nunca_vaza_todos(self):
        for Model in (Lot, InventoryEntry, PendingEntry, RejectedEntry):
            with self.subTest(model=Model.__name__):
                with self.assertRaises(CompanyScopeMissing):
                    list(Model.objects.all())

    # ── ORM escopado: leitura e escrita ──────────────────────────────────────
    def test_orm_da_a_nao_le_nem_edita_a_b(self):
        with company_scope(self.a):
            self.assertEqual(
                list(Lot.objects.values_list('description', flat=True)),
                ['lote da eMiner'])
            self.assertFalse(
                InventoryEntry.objects.filter(part_number='PN_DA_BRASIL').exists())
            self.assertEqual(PendingEntry.objects.count(), 0)
            self.assertEqual(RejectedEntry.objects.count(), 0)
            # Escrita cross-company pelo manager padrão = 0 linhas afetadas.
            self.assertEqual(
                InventoryEntry.objects.filter(pk=self.entry_b.pk).update(quantity=99), 0)
            self.assertEqual(Lot.objects.filter(pk=self.lot_b.pk).delete()[0], 0)
        with company_scope(self.b):
            self.entry_b.refresh_from_db()
            self.assertEqual(self.entry_b.quantity, 5)         # intacta
            self.assertTrue(Lot.objects.filter(pk=self.lot_b.pk).exists())

    # ── Views: gerente da B tentando o lote da A ─────────────────────────────
    def test_views_da_a_devolvem_404_para_a_b(self):
        self.client.force_login(self.mgr_b)
        casos = [
            ('detail', 'get', reverse('estoque:lot_detail', args=[self.lot_a.pk]), {}),
            ('export', 'get', reverse('estoque:export', args=[self.lot_a.pk]), {}),
            ('preview', 'get', reverse('estoque:preview', args=[self.lot_a.pk]),
             {'pn': 'KMQX10013M'}),
            ('add', 'post', reverse('estoque:add', args=[self.lot_a.pk]),
             {'pn': 'KMQX10013M', 'qty': '1'}),
            ('close', 'post', reverse('estoque:lot_close', args=[self.lot_a.pk]), {}),
            ('remove', 'post',
             reverse('estoque:remove', args=[self.lot_a.pk, self.entry_a.pk]),
             {'qty': '1'}),
        ]
        for nome, metodo, url, data in casos:
            with self.subTest(view=nome):
                resp = getattr(self.client, metodo)(url, data)
                self.assertEqual(resp.status_code, 404)   # nem existe para a B

    def test_lista_e_painel_mostram_so_a_propria_empresa(self):
        self.client.force_login(self.mgr_b)
        body = self.client.get(reverse('estoque:index')).content.decode()
        self.assertIn('lote da Brasil', body)
        self.assertNotIn('lote da eMiner', body)
        painel = self.client.get(reverse('painel')).content.decode()
        self.assertNotIn('lote da eMiner', painel)


class RLSHandshakeTests(TransactionTestCase):
    """T4 (§12.1) — handshake da CAMADA B: prova por SQL CRU que o Postgres
    filtra sozinho (RLS + FORCE), sem confiar em nenhuma linha de Python.
    É o teste que remove a confiança no código: query bugada não cruza empresa.

    ⚠ Postgres-only (no SQLite as policies nem existem; a Camada A cobre lá):

        python manage.py test estoque.tests.RLSHandshakeTests

    ⚠ Armadilha §6.2.1: role SUPERUSER bypassa RLS por completo (até com
    FORCE) — e o dev local costuma conectar como super (o Render não). Se o
    role atual é super, o teste troca para um role de sondagem SEM superuser
    (membro do role atual → mesmos privilégios, RLS aplica) só nas asserções.
    """

    @skipUnless(connection.vendor == 'postgresql', 'RLS é Postgres-only')
    def test_sql_cru_respeita_o_rls(self):
        User = get_user_model()
        a = Company.objects.create(name='RlsA', slug='rlsa')
        b = Company.objects.create(name='RlsB', slug='rlsb')
        ua = User.objects.create_user('rls_ua')
        ub = User.objects.create_user('rls_ub')
        with company_scope(a):
            lot_a = Lot.open_for_company(a, ua, 'lote RLS A', origin='phone')
            InventoryEntry.objects.create(lot=lot_a, part_number='RLSPN_A')
        with company_scope(b):
            lot_b = Lot.open_for_company(b, ub, 'lote RLS B', origin='phone')

        def _clear_gucs():
            with connection.cursor() as c:
                c.execute("SELECT set_config('app.company_id', '', false)")
                c.execute("SELECT set_config('app.platform', '', false)")
        self.addCleanup(_clear_gucs)
        _clear_gucs()

        with connection.cursor() as cur:
            enter_non_superuser(self, cur)   # §6.2.1: super bypassa RLS
            # 1) SEM GUC → FORCE RLS vale até para o dono da tabela: 0 linhas.
            cur.execute('SELECT count(*) FROM estoque_lot')
            self.assertEqual(cur.fetchone()[0], 0)
            cur.execute('SELECT count(*) FROM estoque_inventoryentry')
            self.assertEqual(cur.fetchone()[0], 0)

            # 2) GUC da empresa A → SÓ as linhas da A; a da B "não existe"
            #    nem pedindo explicitamente por WHERE.
            cur.execute("SELECT set_config('app.company_id', %s, false)",
                        [str(a.pk)])
            cur.execute('SELECT company_id FROM estoque_lot')
            self.assertEqual([r[0] for r in cur.fetchall()], [a.pk])
            cur.execute('SELECT count(*) FROM estoque_lot WHERE company_id = %s',
                        [b.pk])
            self.assertEqual(cur.fetchone()[0], 0)

            # 3) Escrita cruzada barrada NO BANCO: insert com company da B sob
            #    o GUC da A viola o WITH CHECK da policy.
            from django.db import Error as DBError
            with self.assertRaises(DBError):
                cur.execute(
                    "INSERT INTO estoque_rejectedentry "
                    "(lot_id, part_number, quantity, chip_type, brand, capacity,"
                    " emcp_ram, emcp_nand, is_emcp, interface,"
                    " classification_source, confidence, rejection_reason,"
                    " operator_id, created_at, company_id) "
                    "VALUES (%s, 'HACK', 1, '', '', '', '', '', false, '', '',"
                    " '', 'X', %s, now(), %s)",
                    [lot_b.pk, ub.pk, b.pk])

            # 4) GUC de plataforma → enxerga as duas (Django admin/superuser).
            cur.execute("SELECT set_config('app.company_id', '', false)")
            cur.execute("SELECT set_config('app.platform', '1', false)")
            cur.execute('SELECT count(*) FROM estoque_lot')
            self.assertEqual(cur.fetchone()[0], 2)


class PlatformAdminFormTests(TestCase):
    """Regressão do bug 2026-07-09 (produção): superuser de PLATAFORMA (sem
    Membership) criando registro tenant-scoped pelo Django admin explodia com
    CompanyScopeMissing — o Django 5 valida UniqueConstraint de formulário via
    `_default_manager`, que era o fail-closed. Com `default_manager_name =
    'all_companies'`, o form valida e salva; o escopo das VIEWS segue explícito
    (Model.objects)."""

    def setUp(self):
        User = get_user_model()
        self.company = Company.objects.create(name='eMiner', slug='eminer')
        self.platform = User.objects.create_superuser('plat_admin', password='x')
        self.client.force_login(self.platform)   # sem Membership de propósito

    def test_plataforma_cria_lote_pelo_admin_sem_escopo(self):
        operador = get_user_model().objects.create_user('adm_form_op')
        resp = self.client.post('/admin/estoque/lot/add/', {
            'number': '77', 'company': str(self.company.pk),
            'operator': str(operador.pk), 'description': 'via admin',
            'status': 'open', 'origin': 'phone',
        })
        # Sucesso = redirect pro changelist (antes: CompanyScopeMissing/500).
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(Lot.all_companies.filter(
            number=77, company=self.company).exists())

    def test_plataforma_cria_comprador_pelo_admin_sem_escopo(self):
        """O caso EXATO do bug em produção (/admin/pricing/buyer/add/)."""
        from pricing.models import Buyer
        resp = self.client.post('/admin/pricing/buyer/add/', {
            'company': str(self.company.pk), 'name': 'Wu Quan',
            'slug': 'wu-quan', 'active': 'on', 'notes': '',
            'fx_usd_rate': '0.14',   # F10.1: taxa contratual ¥→US$
        })
        self.assertEqual(resp.status_code, 302)
        buyer = Buyer.all_companies.get(slug='wu-quan')
        self.assertEqual(buyer.company_id, self.company.pk)


class ExportPriceColumnsTests(TestCase):
    """Export .xlsx com preço (feature 2026-07-09): colunas "Preço unit./Total —
    <comprador> (USD)" **SÓ para ADMIN** (matriz §8: gerente não vê preço — ele
    exporta a planilha sem as colunas; operador nem exporta, gate manager+ já
    provado na RoleMatrixTests)."""

    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.company = Company.objects.create(name='eMiner', slug='eminer',
                                             is_platform=True)   # F12
        # v3.1: visão completa (colunas de spec) = só superuser; os papéis
        # (admin/gerente) seguem valendo pro gate SEPARADO de preço.
        cls.adm = User.objects.create_user('xp_adm', password='x', is_superuser=True)
        cls.mgr = User.objects.create_user('xp_mgr', password='x', is_superuser=True)
        Membership.objects.create(user=cls.adm, company=cls.company,
                                  role=Membership.ROLE_ADMIN)
        Membership.objects.create(user=cls.mgr, company=cls.company,
                                  role=Membership.ROLE_MANAGER)
        cls.lot = Lot.all_companies.create(number=600, origin='phone', operator=cls.adm,
                                           company=cls.company)
        InventoryEntry.all_companies.create(
            lot=cls.lot, part_number='KLMAG1JETD',
            chip_type='eMMC', capacity='16GB', quantity=3)
        # Catálogo: PN confirmado (o price_lot reclassifica cada PN on-read).
        from chips.models import Brand as ChipBrand, KnownPart
        brand = ChipBrand.objects.create(name='Samsung', code='SAM')
        KnownPart.objects.create(part_number='KLMAG1JETD', brand=brand,
                                 chip_type='eMMC', capacity='16GB',
                                 confidence='confirmed', review_status='approved')
        # Comprador com preço: eMMC 16GB = ¥ 15 (lista genérica). F10 (RMB
        # canônico): o banco guarda ¥; o export segue em USD DERIVADO pela
        # taxa contratual default 0.14 → US$ 2,10 unitário.
        from pricing.models import Buyer, Price, PriceList
        buyer = Buyer.all_companies.create(name='Wuquan', slug='wuquan',
                                           company=cls.company)
        pl = PriceList.all_companies.create(buyer=buyer, company=cls.company)
        Price.all_companies.create(price_list=pl, kind='emmc', gen='', origin='phone',
                                   tier_value=16, tier_unit='GB',
                                   status='quoted', price_min='15',
                                   price_max='15', company=cls.company)

    def _sheet(self, user):
        import io as _io
        import openpyxl
        self.client.force_login(user)
        resp = self.client.get(reverse('estoque:export', args=[self.lot.pk]))
        self.assertEqual(resp.status_code, 200)
        return openpyxl.load_workbook(_io.BytesIO(resp.content)).active

    def test_admin_exporta_com_preco_unitario_e_total(self):
        ws = self._sheet(self.adm)
        headers = [c.value for c in ws[1]]
        # F11.3: contraparte é o WhatTheChip — nome do comprador nunca sai.
        # PLANO_FX Fase A: ¥ primeiro (coluna própria) + US$ como "≈"
        self.assertIn('Preço unit. — WhatTheChip (¥ RMB)', headers)
        self.assertIn('Preço unit. — WhatTheChip (US$ ≈)', headers)
        self.assertIn('Total — WhatTheChip (US$ ≈)', headers)
        rmb_col = headers.index('Preço unit. — WhatTheChip (¥ RMB)') + 1
        self.assertEqual(ws.cell(row=2, column=rmb_col).value, 15.0)  # ¥15
        unit_col = headers.index('Preço unit. — WhatTheChip (US$ ≈)') + 1
        # USD DERIVADO (F10): ¥15 × 0.14 = 2.10 — o export NUNCA vê ¥.
        self.assertEqual(ws.cell(row=2, column=unit_col).value, 2.1)
        self.assertEqual(ws.cell(row=2, column=unit_col + 1).value, 6.3)  # 3 × 2,10
        self.assertEqual(ws.cell(row=3, column=unit_col + 1).value, 6.3)  # TOTAL geral

    def test_gerente_exporta_sem_colunas_de_preco(self):
        """Gerente continua exportando (papel dele) — mas a planilha vem SEM
        preço (a decisão 'gerente não vê preço' vale em toda superfície)."""
        ws = self._sheet(self.mgr)
        headers = [c.value for c in ws[1]]
        self.assertEqual(len(headers), 8)                 # só as colunas base
        self.assertFalse(any('Preço' in str(h) for h in headers if h))


class MaskingTests(TestCase):
    """F12 (dono, 2026-07-17): o conhecimento "PN → o que é → quanto vale" é
    o ativo do negócio. Empresa-CLIENTE vê só o código de caixa (bancada com
    card whitelist SEM data-debug, tabela, export); só o SUPERUSER (v3.1,
    dono 2026-07-23) vê tudo — nem membro da eMiner mais."""

    @classmethod
    def setUpTestData(cls):
        from decimal import Decimal
        from pricing.models import CategoryCode
        User = get_user_model()
        cls.plat = Company.objects.create(name='eMiner HQ', slug='mask-plat',
                                          is_platform=True)
        cls.cli = Company.objects.create(name='Cliente X', slug='mask-cli')
        cls.users = {}
        for tag, co in (('plat', cls.plat), ('cli', cls.cli)):
            # v3.1 (dono 2026-07-23): SÓ superuser vê tudo — o membro da
            # plataforma vira superuser; o cliente segue mascarado.
            u = User.objects.create_user(f'mask_{tag}', password='x',
                                         is_superuser=(tag == 'plat'))
            Membership.objects.create(user=u, company=co,
                                      role=Membership.ROLE_MANAGER)  # export
            cls.users[tag] = u
        # v3: emmc = letra B (pricing/convention.py) → rótulo 'B-53'.
        cls.code = CategoryCode.objects.create(
            kind='emmc', gen='', tier_value=Decimal('16'), tier_unit='GB',
            code=53)
        # Confirmado no catálogo → bancada aprova (gate "só confirmados").
        from chips.models import Brand as ChipBrand, KnownPart
        b = ChipBrand.objects.create(name='Samsung MK', code='SAMMK')
        KnownPart.objects.create(part_number='MASKPN16', brand=b,
                                 chip_type='eMMC', capacity='16GB',
                                 confidence='confirmed',
                                 review_status='approved')

    def _lot(self, company, user):
        set_current_company(company.pk)
        self.addCleanup(set_current_company, None)
        lot = Lot.all_companies.create(number=800 + company.pk, origin='phone',
                                       operator=user, company=company)
        return lot

    def test_bancada_cliente_mascarada_plataforma_completa(self):
        lot_c = self._lot(self.cli, self.users['cli'])
        self.client.login(username='mask_cli', password='x')
        resp = self.client.get(
            reverse('estoque:preview', args=[lot_c.pk]), {'pn': 'MASKPN16'})
        body = resp.content.decode()
        self.assertIn('B-53', body)                   # código da categoria (v3)
        self.assertIn('Caixa', body)
        self.assertNotIn('eMMC', body)                # specs NÃO vazam
        self.assertNotIn('16GB', body)
        self.assertNotIn('data-debug', body)          # o JSON inteiro tampouco
        self.assertNotIn('Rentável', body)            # veredito nominal some
        # Plataforma: card completo, com specs e debug.
        lot_p = self._lot(self.plat, self.users['plat'])
        self.client.login(username='mask_plat', password='x')
        resp = self.client.get(
            reverse('estoque:preview', args=[lot_p.pk]), {'pn': 'MASKPN16'})
        body = resp.content.decode()
        self.assertIn('eMMC', body)
        self.assertIn('data-debug', body)

    def test_preview_pn_nao_encontrado_nao_quebra(self):
        """Regressão (2026-08-05): PN não classificado → classify devolve dict
        REDUZIDO (in_review_queue, SEM as chaves de spec string). O confirm_card
        acessava result.capacity como ARGUMENTO de filtro → VariableDoesNotExist
        (500). A view agora garante as chaves-padrão; o preview responde 200 sem
        specs (exposto ao digitar o prefixo de um PN em fila de revisão — ESMT M15T)."""
        lot = self._lot(self.plat, self.users['plat'])
        self.client.login(username='mask_plat', password='x')
        resp = self.client.get(
            reverse('estoque:preview', args=[lot.pk]), {'pn': 'ZZUNKNOWNPN9'})
        self.assertEqual(resp.status_code, 200)   # antes do fix: 500

    def test_tabela_e_export_mascarados(self):
        from decimal import Decimal
        from chips.models import CatalogVersion
        lot = self._lot(self.cli, self.users['cli'])
        InventoryEntry.all_companies.create(
            lot=lot, part_number='MASKPN16', quantity=3, brand='Samsung MK',
            chip_type='eMMC', capacity='16GB', company=self.cli,
            snapshot_catalog_version=CatalogVersion.current(),
            price_kind='emmc', price_gen='', price_tier_value=Decimal('16'),
            price_tier_unit='GB')
        self.client.login(username='mask_cli', password='x')
        page = self.client.get(
            reverse('estoque:lot_detail', args=[lot.pk])).content.decode()
        self.assertIn('B-53', page)
        self.assertNotIn('>eMMC<', page)              # badge de tipo sumiu
        import io as _io
        import openpyxl
        resp = self.client.get(reverse('estoque:export', args=[lot.pk]))
        ws = openpyxl.load_workbook(_io.BytesIO(resp.content)).active
        headers = [c.value for c in ws[1]]
        self.assertIn('Category', headers)
        self.assertNotIn('Type', headers)             # colunas de spec sumiram
        self.assertNotIn('Capacity', headers)
        self.assertEqual(ws.cell(row=2, column=2).value, 'B-53')


class SeedCategoryCodesTests(TestCase):
    """F12 v3 (convenção universal, dono 2026-07-23): o seed é DETERMINÍSTICO
    — carrega exatamente a TABELA FUNDADORA de pricing/convention.py (mesmos
    códigos em qualquer deploy do mundo). Idempotente; divergência banco ×
    convenção é ERRO alto; --reset recarrega (pré-deploy). A categoria deriva
    do CHIP — existe SEM preço/grid ("preço até pode ficar sem, categoria
    não"); o Geral/C-000 foi DESFEITO; leitura nunca cunha."""

    def test_seed_deterministico_e_convencao(self):
        from decimal import Decimal
        from io import StringIO
        from django.core.management import call_command
        from pricing.convention import FOUNDING_TABLE, KIND_LETTER
        from pricing.models import CategoryCode

        out = StringIO()
        call_command('seed_category_codes', stdout=out)          # dry-run
        self.assertEqual(CategoryCode.objects.count(), 0)
        call_command('seed_category_codes', commit=True, stdout=out)
        self.assertEqual(CategoryCode.objects.count(), len(FOUNDING_TABLE))
        # Determinístico: re-rodar não muda NADA (e confere linha a linha).
        call_command('seed_category_codes', commit=True, stdout=out)
        self.assertEqual(CategoryCode.objects.count(), len(FOUNDING_TABLE))
        # A convenção do dono (v3.1): eMCP 64GB = A-02 — SÓ pelo NAND.
        self.assertEqual(CategoryCode.label_for_key(
            'emcp', '', Decimal('64'), 'GB'), 'A-02')
        # Qualquer geração de RAM cai na MESMA caixa (fold → vazio):
        self.assertEqual(CategoryCode.label_for_key(
            'emcp', 'LPDDR4X', Decimal('64'), 'GB'), 'A-02')
        self.assertEqual(CategoryCode.label_for_key(
            'emcp', 'LPDDR3', Decimal('64'), 'GB'), 'A-02')
        # Números são POR LETRA: A-06 e B-06 coexistem (emmc 16GB = B-06).
        self.assertEqual(CategoryCode.label_for_key(
            'emmc', '', Decimal('16'), 'GB'), 'B-06')

        # Categoria INÉDITA nasce na APROVAÇÃO, SEM depender de grid/preço
        # (zero Price no banco deste teste) — próximo número livre DA letra:
        n_ufs = CategoryCode.objects.filter(kind='ufs').count()
        lbl = CategoryCode.label_for_key('ufs', '', Decimal('2048'), 'GB')
        self.assertEqual(lbl, f'D-{n_ufs + 1:02d}')

        # LEITURA nunca cunha (create=False) e kind fora da convenção → None:
        antes = CategoryCode.objects.count()
        self.assertIsNone(CategoryCode.label_for_key(
            'ddr', 'DDR2', Decimal('1'), 'Gb', create=False))
        self.assertIsNone(CategoryCode.label_for_key(
            'gddr', 'GDDR5', Decimal('8'), 'Gb'))   # kind extinto
        self.assertEqual(CategoryCode.objects.count(), antes)

        # --reset recarrega a tabela fundadora (some o D-#### inédito local).
        call_command('seed_category_codes', commit=True, reset=True,
                     stdout=out)
        self.assertEqual(CategoryCode.objects.count(), len(FOUNDING_TABLE))
        # Sanidade da convenção: letras batem com KIND_LETTER.
        for c in CategoryCode.objects.all():
            self.assertIn(c.kind, KIND_LETTER)
            self.assertTrue(c.label.startswith(f'{KIND_LETTER[c.kind]}-'))


class DebugButtonGateTests(TestCase):
    """O 📋 (copiar diagnóstico) é ferramenta de suporte da PLATAFORMA — só
    SUPERUSER vê (dono, 2026-07-20): nem admin de empresa, nem operador da
    plataforma. v3.1 (dono 2026-07-23): o card COMPLETO (com data-debug) agora
    também é só do superuser — o admin de empresa passou a receber o card
    MASCARADO (sem data-debug e sem o botão). Superuser recebe os dois."""

    def setUp(self):
        self.user = get_user_model().objects.create_user(username='dbg_op',
                                                         password='x')
        self.company = _grant(self.user, role=Membership.ROLE_ADMIN)
        _scope(self, self.company)
        self.lot = Lot.objects.create(number=571, origin='phone', operator=self.user,
                                      company=self.company)
        self.url = reverse('estoque:preview', args=[self.lot.pk])

    def _body(self, user):
        self.client.force_login(user)
        with patch('estoque.views.classify') as mock_classify:
            mock_classify.return_value = _result(
                chip_type='eMMC', capacity='16GB',
                classification_source='banco de dados', confidence='confirmed')
            return self.client.get(self.url, {'pn': 'KLMAG1JETD'}).content.decode()

    def test_admin_de_empresa_nao_ve_o_botao(self):
        # v3.1: admin de empresa é MASCARADO — não recebe o card completo
        # (data-debug) nem o botão 📋. Antes (is_platform) via o card completo
        # sem o botão; agora não vê nenhum dos dois.
        body = self._body(self.user)
        self.assertNotIn('data-debug', body)         # card MASCARADO (cliente)
        self.assertNotIn('est-debug-btn', body)      # botão 📋 NÃO

    def test_superuser_ve_o_botao(self):
        su = get_user_model().objects.create_superuser(username='dbg_su',
                                                       password='x')
        # Superuser navega o app com Membership REAL (sem bypass nos gates).
        Membership.objects.create(user=su, company=self.company,
                                  role=Membership.ROLE_OPERATOR)
        body = self._body(su)
        self.assertIn('est-debug-btn', body)


class MaskedFuzzyDiffTests(TestCase):
    """Card MASCARADO mantém o diff visual do typo (verde = o que falta do
    digitado) — regressão apontada pelo dono 2026-07-20. Só caracteres de PN:
    nenhuma spec entra na sugestão."""

    def setUp(self):
        User = get_user_model()
        self.cli = Company.objects.create(name='Cliente FZ', slug='cli-fz')
        self.user = User.objects.create_user('fz_cli', password='x')
        Membership.objects.create(user=self.user, company=self.cli,
                                  role=Membership.ROLE_OPERATOR)
        _scope(self, self.cli)
        self.lot = Lot.all_companies.create(number=572, origin='phone', operator=self.user,
                                            company=self.cli)
        self.client.force_login(self.user)

    @patch('estoque.views.classify')
    def test_diff_verde_presente_no_card_mascarado(self, mock_classify):
        mock_classify.return_value = _result(
            fuzzy_suggestions=['KLMAG1JETD'])
        url = reverse('estoque:preview', args=[self.lot.pk])
        body = self.client.get(url, {'pn': 'KLMAG1JET0'}).content.decode()
        self.assertIn('wtc-fuzzy-pn', body)                    # span do diff
        self.assertIn('data-suggestion="KLMAG1JETD"', body)
        self.assertIn('#198038', body)                         # verde do diff
        self.assertNotIn('data-debug', body)                   # máscara intacta
        self.assertNotIn('est-debug-btn', body)


class TemplateMultilineCommentTests(TestCase):
    """PORTÃO (3ª ocorrência do erro, 2026-07-16 — CLAUDE.md §7): `{# #}` do
    Django é SÓ single-line; com quebra de linha o "comentário" VAZA como
    texto puro na página. Comentário longo = {% comment %}. Este teste varre
    todos os templates dos apps e deixa a suíte vermelha na hora."""

    def test_nenhum_template_tem_comentario_hash_multilinha(self):
        import pathlib
        from django.conf import settings
        base = pathlib.Path(settings.BASE_DIR)
        maus = []
        raizes = [base / app for app in
                  ('chips', 'estoque', 'pages', 'tenancy', 'pricing',
                   'vendas')] + [base / 'templates']
        for raiz in raizes:
            for p in raiz.glob('**/templates/**/*.html'):
                self._scan(p, base, maus)
            if raiz.name == 'templates':
                for p in raiz.glob('**/*.html'):
                    self._scan(p, base, maus)
        self.assertEqual(
            maus, [],
            '{# #} multiline VAZA como texto — troque por {% comment %}: '
            + ', '.join(maus))

    @staticmethod
    def _scan(path, base, maus):
        t = path.read_text(encoding='utf-8')
        i = 0
        while True:
            s = t.find('{#', i)
            if s == -1:
                return
            e = t.find('#}', s)
            if e == -1 or '\n' in t[s:e]:
                maus.append(f'{path.relative_to(base)}:{t[:s].count(chr(10)) + 1}')
                if e == -1:
                    return
            i = e + 2


class TenancyDeclarationTests(TestCase):
    """§12.1: "tabela sem decisão de tenancy = suíte vermelha". Todo modelo dos
    apps do projeto ou está na lista GLOBAL declarada (PRECIFICACAO §10), ou é
    escopado (campo company + CompanyScopedManager como manager padrão).
    Criou modelo novo e este teste quebrou? Decida o tenancy dele AQUI."""

    GLOBAL_DECLARADOS = {
        # Catálogo/produto — o "Google dos chips" é um cérebro só (§10).
        'chips.Brand', 'chips.ChipFamily', 'chips.DecodeMap', 'chips.KnownPart',
        'chips.Source', 'chips.SearchLog', 'chips.UnknownChip',
        'chips.CorrectionRequest', 'chips.ChipSubmission',
        'chips.ProfitabilityConfig', 'chips.CatalogVersion',
        # CMS de documentação.
        'pages.Page',
        # O próprio tecido do tenancy.
        'tenancy.Company', 'tenancy.Branch', 'tenancy.Membership',
        # E4 (B4+B7): blob do logo, 1-pra-1 com a Company (o pk É a company).
        # Branding é PÚBLICO — a view company_logo serve ANÔNIMO (tela de
        # login do subdomínio); manager fail-closed ali seria contrassenso.
        # Sem RLS, como o resto do tecido de tenancy (§6 do PLANO).
        'tenancy.CompanyLogo',
        # i18n: a preferência de idioma é da PESSOA, não da empresa (um técnico
        # chinês numa empresa paraguaia lê 中文) — GLOBAL. Ver I18N.md §3.
        'tenancy.UserLanguage',
        # Config do sistema de preços — singleton GLOBAL (padrão
        # ProfitabilityConfig; PRECIFICACAO §3.4). Buyer/PriceList/Price são
        # ESCOPADOS (company + CompanyScopedManager + RLS em pricing/0002).
        'pricing.PricingConfig',
        'pricing.FxRate',           # câmbio mid-market diário — dado de plataforma (PLANO_FX)
        # F12: dicionário GLOBAL código C-### ↔ categoria (chave de
        # preço) — mesma tabela para todo cliente (decisão do dono:
        # auditabilidade > embaralhamento por empresa).
        'pricing.CategoryCode',
        # Idempotência do add_chip (bug Mundo Metal, 2026-08-10): ledger de
        # tokens uuid4 + timestamp, SEM dado de tenant DE PROPÓSITO (nenhum
        # pn/lote/empresa) — não há o que isolar, e um uuid4 não colide entre
        # empresas. Fora do RLS; poda lazy de 48h no próprio add_chip.
        'estoque.SubmitToken',
        # A TORNEIRA origem × tipo (dono 2026-09-02): régua do NEGÓCIO,
        # combinada com o comprador — não de cada empresa-cliente. Mesmo
        # padrão do ProfitabilityConfig: global, sem RLS. Quem cobra linha
        # para vocabulário novo é o PoliticaOrigemDeclaracaoTests.
        'estoque.PoliticaOrigemTipo',
    }
    # F11.2: 'vendas' entra — SalesOrder/SalesOrderLine/DocSequence são
    # ESCOPADOS (company + CompanyScopedManager + RLS em vendas/0002).
    APPS_DO_PROJETO = {'chips', 'estoque', 'pages', 'tenancy', 'pricing',
                       'vendas'}

    def test_toda_tabela_declara_tenancy(self):
        from django.apps import apps as django_apps
        faltando = []
        for model in django_apps.get_models():
            if model._meta.app_label not in self.APPS_DO_PROJETO:
                continue    # django/pghistory internos
            if hasattr(model, 'pgh_tracked_model'):
                continue    # tabela de evento pghistory (espelha a rastreada;
                            # ganha policy própria na T4)
            label = f'{model._meta.app_label}.{model.__name__}'
            if label in self.GLOBAL_DECLARADOS:
                continue
            has_company = any(f.name == 'company' for f in model._meta.fields)
            # Convenção completa (bug 2026-07-09): `objects` = escopado
            # fail-closed (o caminho EXPLÍCITO das views), e o DEFAULT = cru
            # ('all_companies') — a validação de UniqueConstraint do Django 5
            # e o admin usam _default_manager, que não pode ser fail-closed.
            objects_scoped = isinstance(getattr(model, 'objects', None),
                                        CompanyScopedManager)
            default_cru = model._meta.default_manager_name == 'all_companies'
            if not (has_company and objects_scoped and default_cru):
                faltando.append(label)
        self.assertEqual(
            faltando, [],
            'Modelo(s) SEM decisão de tenancy completa: ou adicione à lista '
            'GLOBAL_DECLARADOS (com justificativa no PR), ou dê a ele campo '
            'company + objects=CompanyScopedManager + all_companies + '
            "Meta.base_manager_name/default_manager_name='all_companies' + "
            f'caso no TenancyHandshakeTests: {faltando}')


class ReplicateLotXlsxTests(TestCase):
    """replicate_lot_xlsx (2026-07-31): réplica de lote a partir do export —
    reclassifica TUDO no engine local (bypass do portão de propósito: é
    material que JÁ ESTÁ em prod) e cria o lote com snapshot+chave daqui."""

    @classmethod
    def setUpTestData(cls):
        import openpyxl
        import tempfile
        from chips.models import Brand as ChipBrand, ChipFamily, DecodeMap
        User = get_user_model()
        cls.su = User.objects.create_superuser('root_rep', password='x')
        cls.company = Company.objects.create(name='RepCo', slug='repco')
        sam = ChipBrand.objects.create(name='Samsung REP', code='SAMREP')
        DecodeMap.objects.create(map_name='CAP_REP', char_key='A',
                                 val_primary='16GB', val_secondary='',
                                 brand=sam)
        ChipFamily.objects.create(brand=sam, prefix='KLM', chip_type='eMMC',
                                  subtype='', decode_cap_pos=3,
                                  decode_cap_map='CAP_REP', is_emcp=False,
                                  active=True, priority=50)
        # ⚠ 2026-09-04: o `_families_for_version`/`_decode_map_for_version` é
        # `lru_cache` chaveado pelo `catalog_version`. Em produção a versão é
        # MONOTÔNICA e a chave nunca se repete; no teste o banco reinicia e o
        # mesmo número passa a valer para catálogos DIFERENTES — então o
        # catálogo de um teste anterior fica servido a este, a família KLM
        # criada acima não é vista, e `KLMAG1JETD` sai sem capacidade
        # (`price_tier_value=None`). Sintoma: passa sozinho e quebra na suíte.
        #
        # O `core.test_runner.EngineCacheIsolationRunner` resolve isto
        # centralmente, mas só entra pelo `--settings=core.settings_test` (ou
        # `--testrunner=`). Esta linha faz o teste não depender de COMO ele foi
        # invocado — é o mesmo cuidado que `chips/tests.py` repete em doze
        # lugares, com o mesmo comentário.
        from chips.engine import clear_engine_cache
        clear_engine_cache()
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(['Part Number', 'Category', 'Qty.', 'Last Added',
                   'Preço unit.', 'Total'])
        ws.append(['KLMAG1JETD', 'B-05', 7, '31/07/2026', 1.0, 7.0])
        ws.append(['ZZDESCONHECIDO1', '—', 2, '31/07/2026', 'sem preço', None])
        ws.append(['TOTAL', None, 9, None, None, None])
        fh = tempfile.NamedTemporaryFile(suffix='.xlsx', delete=False)
        wb.save(fh.name)
        cls.xlsx = fh.name

    def test_dry_run_projeta_e_nao_grava(self):
        from django.core.management import call_command
        from io import StringIO
        out = StringIO()
        call_command('replicate_lot_xlsx', self.xlsx, '--company', 'repco',
                     '--origin', 'phone', stdout=out)
        self.assertIn('2 PNs · 9 un.', out.getvalue())
        self.assertIn('DRY-RUN', out.getvalue())
        set_current_company(self.company)
        try:
            self.assertFalse(Lot.objects.exists())
        finally:
            set_current_company(None)

    def test_commit_cria_lote_com_chave_local(self):
        from django.core.management import call_command
        from io import StringIO
        out = StringIO()
        call_command('replicate_lot_xlsx', self.xlsx, '--company', 'repco',
                     '--origin', 'phone', '--commit', stdout=out)
        self.assertIn('✅', out.getvalue())
        set_current_company(self.company)
        try:
            lot = Lot.objects.get()
            self.assertEqual(lot.operator, self.su)
            e = InventoryEntry.objects.get(lot=lot, part_number='KLMAG1JETD')
            self.assertEqual(e.quantity, 7)
            # a chave nasce do engine LOCAL (eMMC 16GB — grid novo)
            self.assertEqual((e.price_kind, float(e.price_tier_value)),
                             ('emmc', 16.0))
            # o desconhecido entra MESMO ASSIM (réplica, não lançamento)
            zz = InventoryEntry.objects.get(lot=lot,
                                            part_number='ZZDESCONHECIDO1')
            self.assertEqual(zz.quantity, 2)
            self.assertTrue(zz.price_key_reason)
        finally:
            set_current_company(None)


class LotOriginTests(TestCase):
    """v4 (dono, 2026-08-01): origem do lote OBRIGATÓRIA e sem default na
    abertura — celular × PCB; define a tabela de preço do eMMC."""

    def setUp(self):
        User = get_user_model()
        self.mgr = User.objects.create_user(username='orig_mgr', password='x')
        self.company = _grant(self.mgr, role='manager')
        self.client.login(username='orig_mgr', password='x')

    def test_abrir_sem_origem_nao_cria(self):
        resp = self.client.post(reverse('estoque:lot_create'),
                                {'description': 'sem origem'}, follow=True)
        self.assertContains(resp, 'ORIGEM')
        _scope(self, self.company)
        self.assertFalse(Lot.objects.filter(description='sem origem').exists())

    def test_abrir_com_origem_pcb(self):
        self.client.post(reverse('estoque:lot_create'),
                         {'description': 'lote pcb', 'origin': 'pcb'})
        _scope(self, self.company)
        lot = Lot.objects.get(description='lote pcb')
        self.assertEqual(lot.origin, 'pcb')

    def test_open_for_company_valida_origem(self):
        from django.core.exceptions import ValidationError
        with self.assertRaises(ValidationError):
            Lot.open_for_company(self.company, self.mgr, 'x', origin='')
        with self.assertRaises(ValidationError):
            Lot.open_for_company(self.company, self.mgr, 'x', origin='misto')


class FxLockOnCloseTests(TestCase):
    """PLANO_FX Fase C (2026-08-01): fechar o lote TRAVA a taxa de mercado do
    dia (atômico com o CLOSED); reabrir é EXCLUSIVO do superuser (destrava;
    re-fechar captura taxa nova — pghistory loga); OV herda a taxa travada."""

    def setUp(self):
        from datetime import date
        from decimal import Decimal
        from pricing.models import FxRate
        globals()['Decimal'] = Decimal          # usado pelos testes da classe
        User = get_user_model()
        self.mgr = User.objects.create_user(username='fxc_mgr', password='x')
        self.company = _grant(self.mgr, role='manager')
        self.client.login(username='fxc_mgr', password='x')
        FxRate.objects.create(date=date.today(), rate=Decimal('0.1478'),
                              source='mid-market teste')
        _scope(self, self.company)
        self.lot = Lot.objects.create(number=910, origin='phone',
                                      operator=self.mgr, company=self.company)
        set_current_company(None)

    def _close(self):
        return self.client.post(reverse('estoque:lot_close',
                                        args=[self.lot.pk]),
                                {'confirm_code': self.lot.code})

    def test_fechar_trava_a_taxa_do_dia(self):
        self._close()
        _scope(self, self.company)
        self.lot.refresh_from_db()
        set_current_company(None)
        self.assertEqual(self.lot.status, 'closed')
        self.assertEqual(self.lot.fx_rate, Decimal('0.1478'))
        self.assertEqual(self.lot.fx_source, 'mid-market teste')
        self.assertIsNotNone(self.lot.fx_locked_at)
        self.assertFalse(self.lot.fx_is_fallback)
        # selo na página do lote
        resp = self.client.get(reverse('estoque:lot_detail',
                                       args=[self.lot.pk]))
        self.assertContains(resp, '1 ¥ = US$ 0.1478')

    def test_reabrir_e_so_do_superuser_e_destrava(self):
        self._close()
        # gerente (e admin de empresa) NÃO reabrem mais
        resp = self.client.post(reverse('estoque:lot_reopen',
                                        args=[self.lot.pk]), follow=True)
        self.assertContains(resp, 'exclusiva da plataforma')
        _scope(self, self.company)
        self.lot.refresh_from_db()
        set_current_company(None)
        self.assertEqual(self.lot.status, 'closed')       # seguiu fechado
        # superuser reabre → destrava o câmbio
        User = get_user_model()
        su = User.objects.create_superuser('fxc_root', password='x')
        Membership.objects.create(user=su, company=self.company,
                                  role='manager')
        self.client.logout()
        self.client.login(username='fxc_root', password='x')
        self.client.post(reverse('estoque:lot_reopen', args=[self.lot.pk]))
        _scope(self, self.company)
        self.lot.refresh_from_db()
        set_current_company(None)
        self.assertEqual(self.lot.status, 'open')
        self.assertIsNone(self.lot.fx_rate)
        self.assertIsNone(self.lot.fx_locked_at)

    def test_modal_mostra_a_taxa_que_sera_travada(self):
        resp = self.client.get(reverse('estoque:lot_detail',
                                       args=[self.lot.pk]))
        self.assertContains(resp, 'Câmbio que será TRAVADO')
        self.assertContains(resp, '0.1478')

    def test_ov_herda_a_taxa_travada_do_lote(self):
        from datetime import date
        from pricing.models import Buyer, FxRate, Price, PriceList
        from vendas.models import SalesOrder
        _scope(self, self.company)
        try:
            buyer = Buyer.objects.create(company=self.company, name='Wu C',
                                         slug='wu-fxc')
            pl = PriceList.all_companies.create(buyer=buyer, brand=None)
            Price.all_companies.create(
                price_list=pl, kind='emmc', gen='', origin='phone',
                tier_value=Decimal('16'), tier_unit='GB', status='quoted',
                price_min=Decimal('10'), price_max=Decimal('10'),
                quote_date=date.today())
            InventoryEntry.objects.create(
                lot=self.lot, part_number='FXCEMMC16', quantity=2,
                chip_type='eMMC', price_kind='emmc', price_gen='',
                price_tier_value=Decimal('16'), price_tier_unit='GB')
        finally:
            set_current_company(None)
        self._close()                                    # trava 0.1478
        # a taxa de MERCADO muda DEPOIS do fechamento (dia seguinte)…
        from datetime import timedelta
        FxRate.objects.create(date=date.today() + timedelta(days=1),
                              rate=Decimal('0.1600'), source='t2')
        _scope(self, self.company)
        try:
            # RE-ESPECIFICADO 2× (dono, 2026-08-18): quem congela é o
            # DESPACHO. O que este teste prova continua o mesmo: a taxa que
            # congela é a TRAVADA no lote, e não a vigente no dia do embarque.
            from vendas import services as vendas_services
            so = SalesOrder.all_companies.get(lot=self.lot)
            vendas_services.mark_shipped(so, 'DHL', '', None, None)
            so.refresh_from_db()
            self.assertEqual(so.status, 'confirmed')
            # …e a OV usa a TRAVADA do lote (não a vigente 0.16):
            self.assertEqual(so.fx_usd_rate, Decimal('0.1478'))
            # ¥10 × 2 un = ¥20 → US$ 2.96 pela taxa travada
            self.assertEqual(so.total_usd, Decimal('2.96'))
        finally:
            set_current_company(None)


class FxHeaderBadgeTests(TestCase):
    """Dono (2026-08-01): "deixar mais claro no frontend o câmbio em tempo
    real" — o header do painel interno estampa a taxa vigente + carimbo."""

    def test_header_mostra_taxa_do_dia(self):
        from datetime import date
        from decimal import Decimal
        from pricing.models import FxRate
        User = get_user_model()
        u = User.objects.create_user(username='fxh_op', password='x')
        _grant(u)
        self.client.login(username='fxh_op', password='x')
        # sem taxa: aviso discreto (bootstrap sem carimbo)
        resp = self.client.get(reverse('estoque:index'))
        self.assertContains(resp, 'rode fetch_fx_rate')
        # com taxa: valor + carimbo mid-market
        FxRate.objects.create(date=date.today(), rate=Decimal('0.1478'),
                              source='mid-market teste')
        resp = self.client.get(reverse('estoque:index'))
        self.assertContains(resp, '1 ¥ ≈ US$ 0.1478')
        self.assertContains(resp, 'mid-market')


class AutoRefreshTests(TestCase):
    """Auto-refresh sem F5 (dono, 2026-08-01): o header faz polling do
    parcial da taxa; a valoração do lote refaz em est:added/60s — valores
    continuam atrás do gate de admin."""

    def setUp(self):
        from datetime import date
        from decimal import Decimal
        from pricing.models import FxRate
        User = get_user_model()
        self.op = User.objects.create_user(username='ar_op', password='x')
        self.company = _grant(self.op)
        self.adm = User.objects.create_user(username='ar_adm', password='x')
        Membership.objects.update_or_create(
            user=self.adm, company=self.company,
            defaults={'role': Membership.ROLE_ADMIN, 'active': True})
        FxRate.objects.create(date=date.today(), rate=Decimal('0.1478'),
                              source='mid-market teste')
        _scope(self, self.company)
        from pricing.models import Buyer
        Buyer.objects.create(company=self.company, name='Wu AR',
                             slug='wu-ar')
        self.lot = Lot.objects.create(number=920, origin='phone',
                                      operator=self.op, company=self.company)
        set_current_company(None)

    def test_fx_badge_para_qualquer_papel(self):
        self.client.login(username='ar_op', password='x')
        resp = self.client.get(reverse('estoque:fx_badge'))
        self.assertContains(resp, '1 ¥ ≈ US$ 0.1478')
        self.assertContains(resp, 'mid-market')

    def test_valoracao_viva_so_admin_ve_valores(self):
        url = reverse('estoque:lot_valuation', args=[self.lot.pk])
        # operador: parcial VAZIO (gate — nunca vaza valor)
        self.client.login(username='ar_op', password='x')
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        self.assertNotContains(resp, '💰')
        # admin: valoração ¥ ≈ US$
        self.client.logout()
        self.client.login(username='ar_adm', password='x')
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, '💰')

    def test_pagina_do_lote_carrega_os_gatilhos(self):
        self.client.login(username='ar_adm', password='x')
        resp = self.client.get(reverse('estoque:lot_detail',
                                       args=[self.lot.pk]))
        self.assertContains(resp, 'est:added from:body')
        self.assertContains(resp, 'every 60s')

    def test_fmt_card_devolve_valor_compacto(self):
        self.client.login(username='ar_adm', password='x')
        url = reverse('estoque:lot_valuation', args=[self.lot.pk])
        resp = self.client.get(url, {'fmt': 'card'})
        self.assertEqual(resp.status_code, 200)
        self.assertNotContains(resp, '💰')            # formato compacto
        self.assertContains(resp, '¥')

    def test_listagem_tem_polling_e_radios_de_origem(self):
        from django.contrib.auth import get_user_model as _gum
        mgr = _gum().objects.create_user(username='ar_mgr', password='x')
        Membership.objects.update_or_create(
            user=mgr, company=self.company,
            defaults={'role': Membership.ROLE_MANAGER, 'active': True})
        self.client.login(username='ar_mgr', password='x')
        resp = self.client.get(reverse('estoque:index'))
        # radios da origem (cartões, obrigatórios)
        self.assertContains(resp, 'name="origin"')
        self.assertContains(resp, 'value="phone"')
        self.assertContains(resp, 'value="pcb"')
        # o admin vê o valor com polling nos lotes ABERTOS
        self.client.logout()
        self.client.login(username='ar_adm', password='x')
        resp = self.client.get(reverse('estoque:index'))
        self.assertContains(resp, 'fmt=card')
        self.assertContains(resp, 'every 60s')


class K9BenchTests(TestCase):
    """K9 na bancada (dono 2026-08-14, HANDOFF_K9): o operador digita o
    pseudo-código "K9" (exceção ao mínimo de 4 chars — server aqui, client no
    estoque.html) e lança quantidade SEM marca/capacidade. Sem mock: o
    classify real curto-circuita no pseudo-código. Card confirmado (manual) +
    RENTÁVEL; caixa dedicada 'K9' (código K-01); chave (k9, '', 1, '')."""

    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(username='op_k9', password='x')
        self.company = _grant(self.user)
        _scope(self, self.company)
        # ⚠ origin='pcb', e é a régua do dono (2026-09-02): "o K9 vamos aposentar,
        # ele só pode vir dentro do PCB". Este lote era 'phone' porque a origem
        # era irrelevante quando o teste nasceu — agora não é mais.
        self.lot = Lot.objects.create(number=0, origin='pcb',
                                      operator=self.user, company=self.company)
        self.client.login(username='op_k9', password='x')

    def test_preview_aceita_k9(self):
        r = self.client.get(reverse('estoque:preview', args=[self.lot.pk]),
                            {'pn': 'k9'})
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, 'K9')

    def test_preview_segue_bloqueando_curtos(self):
        # A exceção é SÓ para o pseudo-código — 3 chars comuns seguem mudos.
        r = self.client.get(reverse('estoque:preview', args=[self.lot.pk]),
                            {'pn': 'K4B'})
        self.assertEqual(r.content, b'')

    def test_add_chip_k9_entra_com_chave_materializada(self):
        from decimal import Decimal
        r = self.client.post(reverse('estoque:add', args=[self.lot.pk]),
                             {'pn': 'K9', 'qty': '50', 'has_cap': 'true',
                              'submit_token': uuid4().hex})
        self.assertEqual(r.status_code, 200)
        e = InventoryEntry.objects.get(lot=self.lot, part_number='K9')
        self.assertEqual(e.quantity, 50)
        self.assertEqual(e.chip_type, 'K9')
        self.assertEqual((e.brand, e.capacity), ('', ''))   # plano de propósito
        self.assertEqual(e.price_kind, 'k9')
        self.assertEqual(e.price_gen, '')
        self.assertEqual(e.price_tier_value, Decimal('1'))
        self.assertEqual(e.price_tier_unit, '')
        self.assertEqual(e.price_key_reason, '')

    def test_add_chip_curto_segue_invalido(self):
        r = self.client.post(reverse('estoque:add', args=[self.lot.pk]),
                             {'pn': 'K4B', 'qty': '1',
                              'submit_token': uuid4().hex})
        self.assertContains(r, 'PN inválido')
        self.assertFalse(InventoryEntry.objects.filter(lot=self.lot).exists())

    def test_caixa_k9(self):
        from estoque.views import _compute_destination
        self.assertEqual(_compute_destination({'chip_type': 'K9'}),
                         ('K9', 'k9'))

    def test_categoria_mascarada_k01(self):
        # Empresa-cliente vê o código da caixa: K-01 (cunhada na aprovação —
        # mesma chave plana da convenção fundadora; nunca H-00).
        # ⚠ 2026-08-18: a cunhagem virou EXPLÍCITA (portão de rentabilidade).
        # O K9 é sempre RENTÁVEL, então na bancada real o portão abre; aqui a
        # chamada é direta, então o `cunhar` vem na mão — e o par de asserções
        # deixa a regra visível: fechado NÃO cunha, aberto cunha.
        from estoque.views import _masked_category
        from pricing.models import CategoryCode
        self.assertEqual(_masked_category({'chip_type': 'K9'}, cunhar=False),
                         ('H-00', True))
        self.assertFalse(CategoryCode.objects.filter(kind='k9').exists())
        self.assertEqual(_masked_category({'chip_type': 'K9'}, cunhar=True),
                         ('K-01', False))


class QtyCeilingTests(TestCase):
    """Teto de quantidade por lançamento (dono 2026-08-17).

    O input do card nascia com ``max="9999"`` e o navegador barrava lote grande
    de verdade — o caso concreto foi 22.000 chips de um PN só ("Value must be
    less than or equal to 9999"). O teto agora é ``MAX_QTY_POR_LANCAMENTO``
    (1 milhão), publicado no HTML **e** aplicado no servidor: quem ignora o
    formulário (curl, aba antiga em cache, extensão) não fura o limite, e qty
    não-numérico vira 1 em vez de derrubar a request em 500."""

    RENTAVEL = dict(chip_type='eMMC', capacity='16GB',
                    classification_source='banco de dados',
                    confidence='confirmed')

    def setUp(self):
        # superuser p/ o card COMPLETO no preview (mesma razão de
        # PreviewFuzzyPopupTests); o vínculo de operador é o que libera o add.
        self.user = get_user_model().objects.create_user(
            username='op_qty', password='x', is_superuser=True)
        self.company = _grant(self.user)
        _scope(self, self.company)
        self.client.force_login(self.user)
        self.lot = Lot.objects.create(number=0, origin='phone',
                                      operator=self.user, company=self.company)
        self.url = reverse('estoque:add', args=[self.lot.pk])

    def _post(self, pn, qty):
        return self.client.post(self.url, {'pn': pn, 'qty': str(qty),
                                           'has_cap': 'true',
                                           'submit_token': uuid4().hex})

    @patch('estoque.views.classify')
    def test_bancada_lanca_22_mil_de_uma_vez(self, mock_classify):
        # O caso que motivou o fix: o lançamento tem que entrar INTEIRO.
        mock_classify.return_value = _result(**self.RENTAVEL)
        r = self._post('TESTQTY22K', 22000)
        self.assertEqual(r.status_code, 200)
        e = InventoryEntry.objects.get(lot=self.lot, part_number='TESTQTY22K')
        self.assertEqual(e.quantity, 22000)

    @patch('estoque.views.classify')
    def test_servidor_prende_acima_do_teto(self, mock_classify):
        from .views import MAX_QTY_POR_LANCAMENTO
        mock_classify.return_value = _result(**self.RENTAVEL)
        self._post('TESTQTYMAX', MAX_QTY_POR_LANCAMENTO * 9)
        e = InventoryEntry.objects.get(lot=self.lot, part_number='TESTQTYMAX')
        self.assertEqual(e.quantity, MAX_QTY_POR_LANCAMENTO)

    @patch('estoque.views.classify')
    def test_qty_lixo_nao_derruba_a_bancada(self, mock_classify):
        # Antes: int('vinte mil') → ValueError → 500 na cara da operadora.
        mock_classify.return_value = _result(**self.RENTAVEL)
        r = self._post('TESTQTYLIXO', 'vinte mil')
        self.assertEqual(r.status_code, 200)
        e = InventoryEntry.objects.get(lot=self.lot, part_number='TESTQTYLIXO')
        self.assertEqual(e.quantity, 1)

    @patch('estoque.views.classify')
    def test_card_publica_o_teto_no_html(self, mock_classify):
        from .views import MAX_QTY_POR_LANCAMENTO
        mock_classify.return_value = _result(**self.RENTAVEL)
        body = self.client.get(reverse('estoque:preview', args=[self.lot.pk]),
                               {'pn': 'TESTQTYCARD'}).content.decode()
        self.assertIn('id="confirm-qty"', body)
        self.assertIn(f'max="{MAX_QTY_POR_LANCAMENTO}"', body)

    def test_os_dois_cards_seguem_a_constante(self):
        """PORTÃO: HTML e servidor não podem divergir. Mexeu no teto de um
        lado, mexa no outro — inclusive no card MASCARADO (cliente), que não
        aparece no teste de render acima."""
        import pathlib
        from django.conf import settings
        from .views import MAX_QTY_POR_LANCAMENTO
        base = pathlib.Path(settings.BASE_DIR) / 'estoque' / 'templates' / 'estoque' / 'partials'
        for nome in ('confirm_card.html', 'confirm_card_masked.html'):
            t = (base / nome).read_text(encoding='utf-8')
            self.assertIn('id="confirm-qty"', t, nome)
            self.assertIn(f'max="{MAX_QTY_POR_LANCAMENTO}"', t,
                          f'{nome}: teto do input divergiu de MAX_QTY_POR_LANCAMENTO')

    @patch('estoque.views.classify')
    def test_remocao_com_qty_lixo_nao_quebra(self, mock_classify):
        # Mesmo parser na baixa: lixo = 1 unidade, não 500.
        mock_classify.return_value = _result(**self.RENTAVEL)
        self._post('TESTQTYDEL', 5)
        e = InventoryEntry.objects.get(lot=self.lot, part_number='TESTQTYDEL')
        r = self.client.post(reverse('estoque:remove', args=[self.lot.pk, e.pk]),
                             {'qty': ''})
        self.assertEqual(r.status_code, 200)
        e.refresh_from_db()
        self.assertEqual(e.quantity, 4)


class TemplateCsrfTokenTests(TestCase):
    """PORTÃO (2026-08-18): todo `<form method="post">` de template NOSSO tem
    que carregar `{% csrf_token %}`. Sem ele o clique morre em 403 "CSRF token
    missing" — e o sintoma é indistinguível de problema de cookie/sessão, o que
    manda o depurador para o lado errado (foi o que aconteceu: os botões Fechar
    e Reabrir da LISTA de lotes nunca funcionaram, e a caçada foi parar em
    DEBUG/SESSION_COOKIE_DOMAIN).

    O portão é barato: 22 formulários no projeto inteiro. Se um dia existir um
    POST legítimo para fora (outro domínio), a exceção entra aqui explicitada."""

    def test_todo_form_post_tem_csrf_token(self):
        import pathlib
        import re
        from django.conf import settings
        base = pathlib.Path(settings.BASE_DIR)
        raizes = [base / app for app in
                  ('chips', 'estoque', 'pages', 'tenancy', 'pricing',
                   'vendas')] + [base / 'templates']
        maus = []
        for raiz in raizes:
            arquivos = list(raiz.glob('**/templates/**/*.html'))
            if raiz.name == 'templates':
                arquivos += list(raiz.glob('**/*.html'))
            for path in arquivos:
                if 'venv' in path.parts or '_to_delete' in path.parts:
                    continue
                t = path.read_text(encoding='utf-8')
                for m in re.finditer(r'<form\b[^>]*>', t, re.I):
                    if not re.search(r'method\s*=\s*["\']post["\']',
                                     m.group(0), re.I):
                        continue
                    fim = t.find('</form>', m.end())
                    corpo = t[m.end(): fim if fim != -1 else len(t)]
                    if '{% csrf_token %}' not in corpo:
                        maus.append(f'{path.relative_to(base)}:'
                                    f'{t[:m.start()].count(chr(10)) + 1}')
        self.assertEqual(
            maus, [],
            'form method="post" SEM {% csrf_token %} (dá 403 no clique): '
            + ', '.join(maus))


class PortaoCunhagemCategoriaTests(TestCase):
    """F12 — o PORTÃO DA CUNHAGEM (bug do dono, 2026-08-18).

    O dono viu no admin de prod códigos de caixa criados para geração LEGADA
    (DDR1/DDR2/LPDDR1/LPDDR2) e para capacidade abaixo do limiar. Causa: o
    ``_masked_category`` cunhava categoria no simples RENDER do card de
    conferência — bastava BIPAR o chip. O card nem mostrava o código (chip
    reprovado exibe R-00), mas o número da convenção já tinha sido gasto.

    A régua agora é a MESMA que autoriza o lançamento
    (``gateway['entra_no_estoque']`` = aprovado + RENTÁVEL), lida da
    ProfitabilityConfig viva. Categoria que JÁ existe segue sendo exibida —
    caixa é física, nunca renomeia."""

    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.cli = Company.objects.create(name='Cliente Caixa', slug='cx-cli')
        cls.u = User.objects.create_user('cx_op', password='x')
        Membership.objects.create(user=cls.u, company=cls.cli,
                                  role=Membership.ROLE_MANAGER)
        from chips.models import Brand as ChipBrand, KnownPart
        b = ChipBrand.objects.create(name='Marca CX', code='CX')
        comum = dict(brand=b, confidence='confirmed', review_status='approved')
        # Sucata por GERAÇÃO — a bancada manda pro R-00 refino.
        KnownPart.objects.create(part_number='CXDDR2PN', chip_type='DDR2',
                                 density_gbit='1Gb', **comum)
        # Rentável, categoria INÉDITA (nenhum CategoryCode no banco deste teste).
        KnownPart.objects.create(part_number='CXEMMC16', chip_type='eMMC',
                                 capacity='16GB', **comum)
        # Rentável no TIPO, mas capacidade ABAIXO do limiar (emmc mín. 4GB).
        KnownPart.objects.create(part_number='CXEMMC02', chip_type='eMMC',
                                 capacity='2GB', **comum)

    def _preview(self, pn):
        set_current_company(self.cli.pk)
        self.addCleanup(set_current_company, None)
        lot = Lot.all_companies.create(number=901, origin='phone',
                                       operator=self.u, company=self.cli)
        self.client.login(username='cx_op', password='x')
        resp = self.client.get(reverse('estoque:preview', args=[lot.pk]),
                               {'pn': pn})
        self.assertEqual(resp.status_code, 200)
        return resp.content.decode()

    def test_geracao_morta_nao_cunha_codigo(self):
        """DDR2 é sucata por geração: vai pro refino e NÃO gasta número."""
        from pricing.models import CategoryCode
        body = self._preview('CXDDR2PN')
        self.assertFalse(CategoryCode.objects.filter(kind='ddr').exists())
        self.assertIn('R-00', body)          # destino é o refino
        self.assertNotIn('E-01', body)       # nenhuma caixa comercial oferecida

    def test_abaixo_do_limiar_nao_cunha_codigo(self):
        """eMMC 2GB (limiar 4GB) é NÃO RENTÁVEL — mesma régua, mesmo bloqueio."""
        from pricing.models import CategoryCode
        self._preview('CXEMMC02')
        self.assertFalse(CategoryCode.objects.filter(kind='emmc').exists())

    def test_rentavel_inedito_cunha_e_aparece(self):
        """O caminho legítimo continua igual: categoria nova nasce e é exibida."""
        from pricing.models import CategoryCode
        body = self._preview('CXEMMC16')
        c = CategoryCode.objects.get(kind='emmc')
        self.assertEqual(c.label, 'B-01')    # 1º número livre da letra B
        self.assertIn('B-01', body)

    def test_categoria_ja_existente_de_sucata_continua_resolvendo(self):
        """Caixa é FÍSICA: código já atribuído nunca some nem renomeia — o
        portão só impede a criação de número NOVO."""
        from decimal import Decimal
        from pricing.models import CategoryCode
        velho = CategoryCode.objects.create(kind='ddr', gen='DDR2',
                                            tier_value=Decimal('1'),
                                            tier_unit='Gb', code=42)
        self._preview('CXDDR2PN')
        velho.refresh_from_db()              # não apagou
        self.assertEqual(CategoryCode.objects.filter(kind='ddr').count(), 1)
        self.assertEqual(velho.code, 42)     # não renumerou

    def test_gateway_expoe_o_predicado_unico(self):
        """`entra_no_estoque` é a fonte única: mesma régua do botão de lançar
        e da cunhagem. INDETERMINADO aprova no funil mas NÃO entra."""
        from estoque.views import _compute_gateway
        for result, esperado in (
                ({'chip_type': 'DDR2', 'density_gbit': '1Gb'}, False),
                ({'chip_type': 'GDDR5', 'density_gbit': '8Gb'}, False)):
            g = _compute_gateway(result, has_cap=True)
            self.assertIs(g['entra_no_estoque'], esperado)
            # can_add segue com a semântica antiga (botão por destino)
            self.assertIs(g['can_add'], g['destination'] != 'aprovado'
                          or g['profitable'] == 'RENTÁVEL')


class AuditCategoryCodesTests(TestCase):
    """`audit_category_codes` — READ-ONLY: a foto que o dono roda em prod pra
    decidir o que fazer com os códigos que o portão não teria deixado nascer.

    O veredito NÃO é reimplementado: o comando monta um `result` sintético a
    partir da CHAVE e chama o `assess_profitability` de verdade. Se um dia o
    dono baixar `ddr_min_gen` para 2 no admin, esta auditoria muda junto —
    é o que o último teste prova."""

    @classmethod
    def setUpTestData(cls):
        from decimal import Decimal
        from pricing.models import CategoryCode
        cls.co = Company.objects.create(name='Cliente Aud', slug='aud-cli')
        cls.op = get_user_model().objects.create_user('aud_op', password='x')
        # Legítimo E na convenção (tabela fundadora: emmc 16GB = B-06).
        cls.bom = CategoryCode.objects.create(kind='emmc', gen='',
                                              tier_value=Decimal('16'),
                                              tier_unit='GB', code=6)
        # Sucata por geração, fora da convenção — o alvo da auditoria.
        cls.ruim = CategoryCode.objects.create(kind='ddr', gen='DDR2',
                                               tier_value=Decimal('1'),
                                               tier_unit='Gb', code=16)
        # Legítimo mas AUSENTE da tabela fundadora (precisa ser anexado lá).
        # ⚠ Capacidade PROPOSITALMENTE absurda (99999GB), e a razão é uma lição
        # de 2026-09-09: este teste usava `emmc 1024GB = B-08`, que era um buraco
        # REAL da convenção. Quando o buraco foi tapado (o audit em prod apontou
        # B-08 e F-25, e as duas foram anexadas em convention.py), o teste caiu —
        # ele estava preso a um DADO que existia para ser consertado.
        # Fixture não pode depender de defeito que a gente pretende corrigir:
        # o dia em que o defeito some, o teste vira alarme falso e alguém
        # "conserta" o teste em vez de comemorar. Uma capacidade que nunca vai
        # existir no mundo real nunca vai ser anexada à convenção.
        cls.novo = CategoryCode.objects.create(kind='emmc', gen='',
                                               tier_value=Decimal('99999'),
                                               tier_unit='GB', code=99)

    def _run(self, **opts):
        from io import StringIO
        from django.core.management import call_command
        out = StringIO()
        call_command('audit_category_codes', stdout=out, **opts)
        return out.getvalue()

    def test_marca_indevidos_e_nao_escreve_nada(self):
        from pricing.models import CategoryCode
        antes = CategoryCode.objects.count()
        saida = self._run()
        self.assertIn('E-16', saida)
        self.assertIn('⛔', saida)
        self.assertIn('1 que HOJE a bancada NÃO cunharia', saida)
        self.assertIn('0 COM lançamento em estoque', saida)
        self.assertEqual(CategoryCode.objects.count(), antes)   # read-only

    def test_aponta_legitimo_fora_da_convencao(self):
        saida = self._run()
        self.assertIn('legítimo(s) FORA da convenção', saida)
        self.assertIn('B-99', saida)          # emmc 99999GB não está na fundadora
        self.assertNotIn('B-06,', saida)      # esse está — não entra na lista

    def test_conta_lancamentos_atras_do_codigo(self):
        """O número que decide se dá pra aposentar: tem estoque nessa caixa?"""
        from decimal import Decimal
        set_current_company(self.co.pk)
        self.addCleanup(set_current_company, None)
        # origin='pcb': a fixture lança um DDR, e DDR mora em lote de PCB
        # (política origem × tipo, 2026-09-02). A origem é incidental para o
        # que este teste mede — mas fixture mentirosa é dívida.
        lot = Lot.all_companies.create(number=902, origin='pcb',
                                       operator=self.op, company=self.co)
        InventoryEntry.all_companies.create(
            lot=lot, company=self.co, part_number='AUDPN1', quantity=7,
            price_kind='ddr', price_gen='DDR2', price_tier_value=Decimal('1'),
            price_tier_unit='Gb')
        saida = self._run()
        self.assertIn('1 COM lançamento em estoque', saida)
        # A linha do E-16 mostra 1 lançamento / 7 peças / 1 empresa.
        linha = next(l for l in saida.splitlines() if 'E-16' in l)
        self.assertRegex(linha, r'\b1\b.*\b7\b.*\b1\b')

    def test_veredito_segue_a_config_viva(self):
        """Baixar os limiares no admin RE-LEGITIMA a categoria, SEM deploy —
        prova de que o comando não tem régua própria (chama o
        assess_profitability real, que lê a ProfitabilityConfig)."""
        from chips.models import ProfitabilityConfig
        self.assertIn('1 que HOJE a bancada NÃO cunharia', self._run())
        cfg = ProfitabilityConfig.get_config()
        cfg.ddr_min_gen = 2          # DDR2 passa a valer…
        cfg.ddr3_min_gbit = 1.0      # …e 1 Gb passa a bastar
        cfg.save()
        saida = self._run()
        self.assertIn('0 que HOJE a bancada NÃO cunharia', saida)
        linha = next(l for l in saida.splitlines() if 'E-16' in l)
        self.assertNotIn('⛔', linha)        # a linha perdeu a marca

    def test_filtro_indevidos(self):
        saida = self._run(indevidos=True)
        self.assertIn('E-16', saida)
        self.assertNotIn('B-06', saida)

    def test_tripwire_de_estoque_zerado(self):
        """Banco INTEIRO sem lançamento é suspeito, não é prova.

        "Nenhuma caixa tem estoque" é a resposta que AUTORIZA aposentar um
        código — e é exatamente a resposta que o RLS devolve, em silêncio,
        quando a leitura roda sem GUC de plataforma (management command roda
        fora de request). O comando tem que gritar em vez de deixar o zero
        passar por verdade."""
        saida = self._run()
        self.assertIn('0 lançamento(s) de estoque varrido(s)', saida)
        self.assertIn('ZERO lançamentos no banco INTEIRO', saida)

    def test_sem_tripwire_quando_ha_estoque(self):
        from decimal import Decimal
        set_current_company(self.co.pk)
        self.addCleanup(set_current_company, None)
        lot = Lot.all_companies.create(number=903, origin='phone',
                                       operator=self.op, company=self.co)
        InventoryEntry.all_companies.create(
            lot=lot, company=self.co, part_number='AUDPN2', quantity=3,
            price_kind='emmc', price_gen='', price_tier_value=Decimal('16'),
            price_tier_unit='GB')
        saida = self._run()
        self.assertIn('1 lançamento(s) de estoque varrido(s)', saida)
        self.assertNotIn('ZERO lançamentos', saida)


class AposentarCategoryCodeTests(TestCase):
    """Aposentadoria de código de caixa (dono, 2026-08-18).

    A pergunta do dono foi *"como corrigir sem afetar os clientes que já
    fizeram suas caixas?"*. A resposta é: **não apagando**. O próximo número
    sai de ``MAX(code)+1``, então apagar E-15 faz o próximo DDR inédito
    renascer como E-15 — e esse número pode estar escrito numa gaveta. Estes
    testes prendem as três propriedades que tornam a aposentadoria segura:
    o número não volta, o código continua resolvendo, e a categoria pode
    voltar ao serviço COM O MESMO código."""

    @classmethod
    def setUpTestData(cls):
        from decimal import Decimal
        from pricing.models import CategoryCode
        cls.co = Company.objects.create(name='Cliente Ret', slug='ret-cli')
        cls.op = get_user_model().objects.create_user('ret_op', password='x')
        # Legítimo (fica), sucata (sai) e sucata COM estoque (protegido).
        cls.bom = CategoryCode.objects.create(kind='emmc', gen='',
                                              tier_value=Decimal('16'),
                                              tier_unit='GB', code=6)
        cls.sucata = CategoryCode.objects.create(kind='ddr', gen='DDR2',
                                                 tier_value=Decimal('1'),
                                                 tier_unit='Gb', code=16)
        cls.sucata_cheia = CategoryCode.objects.create(kind='ddr', gen='DDR2',
                                                       tier_value=Decimal('2'),
                                                       tier_unit='Gb', code=17)

    def _lanca(self, kind, gen, tier, unit, qtd=1, numero=910):
        from decimal import Decimal
        set_current_company(self.co.pk)
        self.addCleanup(set_current_company, None)
        lot = Lot.all_companies.create(number=numero, origin='pcb',
                                       operator=self.op, company=self.co)
        return InventoryEntry.all_companies.create(
            lot=lot, company=self.co, part_number=f'RETPN{numero}',
            quantity=qtd, price_kind=kind, price_gen=gen,
            price_tier_value=Decimal(tier), price_tier_unit=unit)

    def _run(self, **opts):
        from io import StringIO
        from django.core.management import call_command
        out = StringIO()
        call_command('retire_category_codes', stdout=out, **opts)
        return out.getvalue()

    # ── as três propriedades ────────────────────────────────────────────────
    def test_aposentar_nao_libera_o_numero(self):
        """O ponto INTEIRO da aposentadoria: E-16 aposentado, o próximo DDR
        inédito é E-17 — nunca E-16 de novo."""
        from decimal import Decimal
        from django.utils import timezone
        from pricing.models import CategoryCode
        self.sucata_cheia.delete()                  # deixa E-16 como maior
        self.sucata.retired_at = timezone.now()
        self.sucata.save(update_fields=['retired_at'])
        novo = CategoryCode.label_for_key('ddr', 'DDR4', Decimal('4'), 'Gb')
        self.assertEqual(novo, 'E-17')

    def test_codigo_aposentado_continua_resolvendo(self):
        """A caixa é física: quem tem E-16 na etiqueta continua vendo E-16."""
        from decimal import Decimal
        from django.utils import timezone
        from pricing.models import CategoryCode
        self.sucata.retired_at = timezone.now()
        self.sucata.save(update_fields=['retired_at'])
        self.assertEqual(
            CategoryCode.label_for_key('ddr', 'DDR2', Decimal('1'), 'Gb',
                                       create=False), 'E-16')

    def test_categoria_que_volta_reativa_com_o_mesmo_codigo(self):
        """Se o dono baixar o limiar e a categoria voltar, ela volta como
        E-16 — não ganha número novo (senão haveria DUAS caixas do mesmo
        chip, uma delas já etiquetada)."""
        from decimal import Decimal
        from django.utils import timezone
        from pricing.models import CategoryCode
        self.sucata.retired_at = timezone.now()
        self.sucata.retired_reason = 'sucata'
        self.sucata.save(update_fields=['retired_at', 'retired_reason'])
        self.assertEqual(
            CategoryCode.label_for_key('ddr', 'DDR2', Decimal('1'), 'Gb'),
            'E-16')
        self.sucata.refresh_from_db()
        self.assertIsNone(self.sucata.retired_at)
        self.assertEqual(self.sucata.retired_reason, '')

    # ── o comando ───────────────────────────────────────────────────────────
    def test_dry_run_nao_grava(self):
        self._lanca('emmc', '', '16', 'GB')
        saida = self._run()
        self.assertIn('DRY-RUN', saida)
        self.assertIn('E-16', saida)
        self.sucata.refresh_from_db()
        self.assertIsNone(self.sucata.retired_at)

    def test_commit_aposenta_so_os_reprovados(self):
        self._lanca('emmc', '', '16', 'GB')
        self._run(commit=True, motivo='sucata (bug 2026-08-18)')
        self.sucata.refresh_from_db()
        self.bom.refresh_from_db()
        self.assertIsNotNone(self.sucata.retired_at)
        self.assertEqual(self.sucata.retired_reason, 'sucata (bug 2026-08-18)')
        self.assertIsNone(self.bom.retired_at)      # rentável não é tocado

    def test_recusa_aposentar_caixa_com_chip_dentro(self):
        """Caixa com chip é decisão humana — o comando não decide sozinho."""
        self._lanca('ddr', 'DDR2', '2', 'Gb', qtd=5, numero=911)
        saida = self._run(commit=True)
        self.sucata_cheia.refresh_from_db()
        self.assertIsNone(self.sucata_cheia.retired_at)   # protegido
        self.assertIn('COM chip na caixa', saida)
        self.sucata.refresh_from_db()
        self.assertIsNotNone(self.sucata.retired_at)      # o vazio foi

    def test_force_ignora_a_trava(self):
        self._lanca('ddr', 'DDR2', '2', 'Gb', qtd=5, numero=912)
        self._run(commit=True, force=True)
        self.sucata_cheia.refresh_from_db()
        self.assertIsNotNone(self.sucata_cheia.retired_at)

    def test_reativar_desfaz(self):
        self._lanca('emmc', '', '16', 'GB')
        self._run(commit=True)
        self._run(reativar='e-16', commit=True)      # aceita minúsculo
        self.sucata.refresh_from_db()
        self.assertIsNone(self.sucata.retired_at)

    def test_trava_quando_o_banco_inteiro_veio_vazio(self):
        """Espelho do tripwire da auditoria — mas aqui é ESCRITA, então em vez
        de avisar, ABORTA. Zero lançamento é o que autoriza aposentar, e é
        exatamente o que o RLS devolve quando barra a leitura."""
        from django.core.management.base import CommandError
        with self.assertRaises(CommandError) as ctx:
            self._run(commit=True)
        self.assertIn('ZERO lançamentos', str(ctx.exception))
        self.sucata.refresh_from_db()
        self.assertIsNone(self.sucata.retired_at)


class DelegatedHandlerGuardTests(TestCase):
    """PORTÃO (2026-08-19): num handler delegado, a guarda tem que ser sobre a
    MESMA variável que o `closest()` acabou de declarar.

    Incidente: o botão 📋 Debug da bancada parou de copiar. Ele continuava na
    tela, o clique não fazia nada e nenhum erro aparecia para o operador. O
    código estava assim:

        var uib = e.target.closest('.est-debug-btn');
        if (!btn) return;                 // ← `btn` não existe no escopo

    Um replace global de `btn`→`uib` (rename da classe CSS do redesenho v2)
    renomeou a VARIÁVEL do JS junto e deixou a guarda para trás. Como `btn`
    não existe, o listener morria com `ReferenceError` em **todo clique da
    página** — não só no botão. Custo do bug: dias com o Debug morto (já
    estava anotado como "btn/uib" e ninguém tinha ligado os pontos), e o dono
    sem a ferramenta justamente quando precisava dela para diagnosticar PN
    não identificado.

    O portão é barato e pega a CLASSE do erro: qualquer handler delegado que
    declare com `closest()` e guarde outro nome. Não depende de rodar
    navegador nenhum."""

    #: `var X = <algo>.closest(...)` seguido da guarda `if (!Y) ...`
    PADRAO = r'(?:var|let|const)\s+(\w+)\s*=\s*[\w.]+\.closest\([^)]*\);\s*\n\s*if\s*\(\s*!\s*(\w+)\s*\)'

    def _templates(self):
        import pathlib
        from django.conf import settings
        base = pathlib.Path(settings.BASE_DIR)
        raizes = [base / app for app in
                  ('chips', 'estoque', 'pages', 'tenancy', 'pricing',
                   'vendas')] + [base / 'templates']
        for raiz in raizes:
            for arq in raiz.glob('**/*.html'):
                yield arq

    def test_guarda_confere_com_a_variavel_declarada(self):
        import re
        maus = []
        vistos = 0
        for arq in self._templates():
            for declarada, guardada in re.findall(
                    self.PADRAO, arq.read_text(encoding='utf-8')):
                vistos += 1
                if declarada != guardada:
                    maus.append(f'{arq.name}: declarou {declarada!r}, '
                                f'guardou {guardada!r}')
        self.assertFalse(maus, 'Handler delegado guardando variável que não '
                                'existe (ReferenceError em todo clique):\n  '
                                + '\n  '.join(maus))
        self.assertGreater(vistos, 0, 'o scanner não achou handler nenhum — '
                                      'o padrão provavelmente enferrujou')

    def test_handler_do_debug_esta_coerente(self):
        """O caso concreto, nomeado: o botão que o dono usa todo dia."""
        import pathlib
        import re
        from django.conf import settings
        arq = (pathlib.Path(settings.BASE_DIR) / 'estoque' / 'templates' /
               'estoque' / 'estoque.html')
        texto = arq.read_text(encoding='utf-8')
        bloco = re.search(
            r"\.closest\('\.est-debug-btn'\);(.*?)\n  \}\);", texto, re.S)
        self.assertIsNotNone(bloco, 'handler do 📋 Debug sumiu do template')
        corpo = bloco.group(1)
        self.assertIn('if (!btn) return;', corpo)
        self.assertIn("btn.closest('[data-debug]')", corpo)
        # `uib` é classe CSS do redesenho — nunca variável de JS aqui.
        self.assertNotIn('uib', corpo,
                         'o rename btn→uib voltou a vazar para o JavaScript')


class CartaoVelhoNaBancadaTests(TestCase):
    """PORTÃO (2026-09-24): o cartão da bancada é SEMPRE do PN que o servidor
    classificou — o campo de busca nunca o reescreve.

    Incidente: na conferência da F7 o dono colou `M15T4G16256A` no campo e
    clicou no 📋 Debug sem apertar Enter. O texto saiu com o PN do M15T e TODOS
    os dados do `K4B1G1646D`, o chip anterior, que ainda estava na tela. O
    banco estava certo; o Debug trocava o PN do cartão pelo do campo.

    Por baixo havia coisa pior, desde o commit original da bancada (`c68d208b`,
    13/05/2026): um "sync" reescrevia o `pn` escondido do cartão a cada tecla.
    Como a bancada só decodifica com Enter/Decodificar, o cartão na tela seguia
    sendo o do chip ANTERIOR (caixa, veredito, preço), mas o Adicionar já
    postava o PN NOVO — o servidor gravava um chip e o operador guardava a peça
    na caixa do outro. Valia também para o cartão mascarado dos operadores. E o
    `hx-include="[name='pn']"` do campo dependia desse sync: ele levava junto o
    `pn` escondido do cartão, e o Django fica com o ÚLTIMO valor.

    Regra agora: campo mudou → o cartão some; resposta que chega com o campo já
    mudado → some também; o preview leva só o campo; o Debug usa o PN do cartão
    e avisa se o campo tiver outro. Portão estático (o repo não roda navegador),
    no padrão do DelegatedHandlerGuardTests."""

    def _template(self):
        import pathlib
        from django.conf import settings
        arq = (pathlib.Path(settings.BASE_DIR) / 'estoque' / 'templates' /
               'estoque' / 'estoque.html')
        return arq.read_text(encoding='utf-8')

    def test_o_preview_leva_so_o_pn_do_campo(self):
        import re
        campo = re.search(r'<input id="pn-input"[^>]*>', self._template(), re.S)
        self.assertIsNotNone(campo, 'o campo de PN da bancada sumiu')
        self.assertIn('hx-include="#pn-input"', campo.group(0))
        self.assertNotIn("[name='pn']", campo.group(0),
                         'o preview voltou a levar o pn escondido do cartão velho')

    def test_nada_reescreve_o_pn_do_cartao(self):
        texto = self._template()
        self.assertNotIn('syncConfirmPn', texto)
        self.assertNotIn("""querySelectorAll('#confirm-area input[name="pn"]')""", texto,
                         'voltou código que reescreve o pn escondido do cartão')

    def test_campo_mudado_apaga_o_cartao_velho(self):
        texto = self._template()
        self.assertRegex(
            texto,
            r"if \(pnTooShort\(this\.value\) \|\| cartaoDeOutroPn\(this\.value\)\) \{\s*"
            r"document\.getElementById\('confirm-area'\)\.innerHTML = '';")
        # a resposta do preview que chega com o campo já mudado também some
        self.assertRegex(
            texto,
            r"htmx:afterSwap'[\s\S]{0,200}?cartaoDeOutroPn\(pnInput\.value\)\)\s*\{\s*"
            r"e\.detail\.target\.innerHTML = '';")
        # a comparação é com o pn escondido do cartão, normalizado como o servidor
        self.assertRegex(
            texto,
            r"function cartaoDeOutroPn\(val\) \{\s*"
            r"var inp = document\.querySelector\('#confirm-area input\[name=\"pn\"\]'\);\s*"
            r"return !!inp && inp\.value !== normPn\(val\);")

    def test_normpn_do_js_espelha_o_servidor(self):
        import re
        from estoque.views import _normalise_pn
        m = re.search(r"function normPn\(val\) \{\s*return \(val \|\| ''\)\.trim\(\)"
                      r"\.toUpperCase\(\)\.replace\(/(\[[^/]+\])/g, ''\);", self._template())
        self.assertIsNotNone(m, 'normPn sumiu ou mudou de forma')
        classe = m.group(1)
        for amostra in ('  mt62f768m64d4wt-031 xt:b ', 'K4B1G1646D', 'k4b1g1646d-hcf8',
                        'M15T4G16256A', 'KLMAG2GESD-B03Q', 'k9', 'H5TC2G43BFR/', ''):
            self.assertEqual(re.sub(classe, '', amostra.strip().upper()),
                             _normalise_pn(amostra),
                             f'o JS e o servidor normalizam {amostra!r} diferente')

    def test_debug_usa_o_pn_do_cartao(self):
        import re
        texto = self._template()
        bloco = re.search(r"\.closest\('\.est-debug-btn'\);(.*?)\n  \}\);", texto, re.S)
        self.assertIsNotNone(bloco, 'handler do 📋 Debug sumiu do template')
        corpo = bloco.group(1)
        self.assertNotIn('d.pn = pnInput.value', corpo,
                         'o Debug voltou a trocar o PN do cartão pelo do campo')
        self.assertIn('normPn(campo) === d.pn', corpo)
        self.assertIn('buildDebugText(d, avisoCampo)', corpo)
        self.assertRegex(texto, r"function buildDebugText\(d, avisoCampo\) \{[\s\S]{0,700}?"
                                r"if \(avisoCampo\) \{\s*lines\.push\('⚠ ATENÇÃO")


class OrigemRamTests(TestCase):
    """Terceira origem de lote: `ram` (módulo de memória) — 2026-08-24.

    O que ela É: procedência declarada do material. O que ela NÃO é: chave de
    preço. O `pricing/engine.py::_row_origin` só usa origem no **eMMC** (celular
    × PCB, acordo com o comprador de 2026-08-01) e manda qualquer outro valor
    para o fallback conservador `'phone'`. Isso é deliberado e está testado
    abaixo — sem o teste, alguém "conserta" o fallback um dia e o eMMC de lote
    RAM muda de preço sem ninguém pedir.
    """

    def setUp(self):
        self.user = get_user_model().objects.create_user(username='opram', password='x')
        self.company = _grant(self.user, role='manager')
        _scope(self, self.company)

    def test_abrir_lote_com_origem_ram(self):
        from estoque.models import Lot
        lot = Lot.open_for_company(self.company, self.user,
                                   description='teste RAM',
                                   origin=Lot.ORIGIN_RAM)
        self.assertEqual(lot.origin, 'ram')
        self.assertEqual(lot.get_origin_display(), 'Módulo de memória')

    # ── O BADGE (bug de prod 2026-08-28) ────────────────────────────────
    #
    # O lote LOT/050/08/26 foi aberto com origem `ram` — e o cabeçalho mostrou
    # "📱 ORIGEM: CELULAR". O DADO estava certo; quem mentia era a TELA: dois
    # templates decidiam o rótulo com `{% if lot.origin == 'pcb' %}…{% else %}`,
    # de dois caminhos, e a 3ª origem caía no `else`. É a 3ª vez que uma lista
    # de origens escrita fora do modelo quebra (antes: a tupla do `lot_create`,
    # 2026-08-27, e o `choices=` do `replicate_lot_xlsx`). Por isso os testes
    # abaixo passam pela VIEW e pelo TEMPLATE de verdade — testar o modelo de
    # novo não pegaria nada: o modelo sempre esteve certo.

    def _abre(self, origem, descricao=''):
        from estoque.models import Lot
        return Lot.open_for_company(self.company, self.user,
                                    description=descricao, origin=origem)

    def test_o_cabecalho_do_lote_NAO_mente_sobre_a_origem(self):
        from django.urls import reverse
        from estoque.models import Lot
        self.client.force_login(self.user)
        for origem, rotulo in Lot.ORIGIN_CHOICES:
            lot = self._abre(origem)
            with self.subTest(origem):
                html = self.client.get(
                    reverse('estoque:lot_detail', args=[lot.pk])
                ).content.decode()
                self.assertIn(str(rotulo), html,
                              f'o cabeçalho não mostra {rotulo!r} para origem {origem!r}')
                self.assertIn(Lot.ORIGIN_ICONS[origem], html,
                              f'ícone errado para origem {origem!r}')

    def test_o_cabecalho_de_RAM_nao_pode_dizer_CELULAR(self):
        """A asserção que descreve o bug exatamente como o dono o viu."""
        from django.urls import reverse
        from estoque.models import Lot
        self.client.force_login(self.user)
        lot = self._abre(Lot.ORIGIN_RAM)
        html = self.client.get(
            reverse('estoque:lot_detail', args=[lot.pk])).content.decode()
        self.assertNotIn('Celular', html, 'lote de RAM anunciado como celular')
        self.assertNotIn('📱', html, 'lote de RAM com o ícone de celular')
        self.assertIn('Módulo de memória', html)

    def test_a_LISTA_de_lotes_NAO_mente_sobre_a_origem(self):
        from django.urls import reverse
        from estoque.models import Lot
        self.client.force_login(self.user)
        for origem, _rot in Lot.ORIGIN_CHOICES:
            self._abre(origem)
        html = self.client.get(reverse('estoque:index')).content.decode()
        for origem, rotulo in Lot.ORIGIN_CHOICES:
            with self.subTest(origem):
                self.assertIn(str(rotulo), html)

    def test_nenhum_template_decide_ORIGEM_por_comparacao(self):
        """A trava de CLASSE, não de instância. Enquanto um template comparar
        `lot.origin` com um literal, a próxima origem volta a cair no `else` de
        alguém — foi assim três vezes. Rótulo/ícone/cor vêm do modelo
        (`get_origin_display`, `origin_icon`, `badge--origem-{{ lot.origin }}`).

        ⚠ **A varredura era só de `estoque/templates/` — e por isso não pegou a
        QUARTA quebra** (2026-09-01): a lista de compras do COMPRADOR e o
        detalhe da venda do CLIENTE, os dois em `vendas/templates/`, tinham o
        mesmo `if origin == …` de dois caminhos. Na tela do comprador o rótulo
        estava DIGITADO no template, então nem traduzia: o comprador chinês
        lia "CELULAR" em português. E lote de RAM/MIXED/K9 ficava sem selo num
        caso e era chamado de "Celular" no outro.

        Hoje varre **todos** os `*/templates/` do projeto. A lição é a do
        alcance: uma trava escrita no app onde o bug aconteceu protege aquele
        app, não a CLASSE do erro — e a classe deste erro é "template decide
        vocabulário", que pode acontecer em qualquer template."""
        import os
        import re
        raiz = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        # comentários explicam o bug e CITAM o padrão — não são código.
        sem_comentario = re.compile(
            r'\{%\s*comment\s*%\}.*?\{%\s*endcomment\s*%\}|\{#.*?#\}', re.S)
        culpados = []
        for pasta, _dirs, arquivos in os.walk(raiz):
            # só as pastas de template dos apps — `venv`, `staticfiles` e
            # `node_modules` têm HTML de terceiro que não é nosso vocabulário.
            if os.sep + 'templates' + os.sep not in pasta + os.sep:
                continue
            if any(x in pasta for x in ('venv', 'site-packages', 'staticfiles',
                                        'node_modules', '_to_delete')):
                continue
            for nome in arquivos:
                if not nome.endswith('.html'):
                    continue
                caminho = os.path.join(pasta, nome)
                with open(caminho, encoding='utf-8') as fh:
                    corpo = sem_comentario.sub('', fh.read())
                for m in re.finditer(r"\.origin\s*[=!]=\s*['\"]", corpo):
                    rel = os.path.relpath(caminho, raiz)
                    culpados.append(
                        f"{rel}: …{corpo[max(0, m.start()-40):m.end()+20]}…")
        self.assertEqual(
            culpados, [],
            'template comparando `origin` com literal — use '
            '`get_origin_display`/`origin_icon`/`badge--origem-{{ lot.origin }}`:\n'
            + '\n'.join(culpados))

    def test_replicate_lot_xlsx_aceita_as_TRES_origens(self):
        """O `choices=` do comando também era uma lista na mão."""
        from django.core.management import load_command_class
        from estoque.models import Lot
        cmd = load_command_class('estoque', 'replicate_lot_xlsx')
        parser = cmd.create_parser('manage.py', 'replicate_lot_xlsx')
        acao = next(a for a in parser._actions if '--origin' in a.option_strings)
        self.assertEqual(sorted(acao.choices),
                         sorted(c for c, _r in Lot.ORIGIN_CHOICES))

    def test_origem_invalida_continua_recusada(self):
        """A origem segue OBRIGATÓRIA e fechada — abrir o vocabulário não pode
        virar 'aceita qualquer coisa'."""
        from django.core.exceptions import ValidationError
        from estoque.models import Lot
        for ruim in ('', 'RAM', 'memoria', 'ddr'):
            with self.assertRaises(ValidationError, msg=f'aceitou {ruim!r}'):
                Lot.open_for_company(self.company, self.user, origin=ruim)

    def test_abrir_lote_ram_PELA_VIEW(self):
        """BUG DE PROD 2026-08-27 — o que faltava na entrega de ontem.

        A origem `ram` entrou em `ORIGIN_CHOICES`, em `open_for_company()` e na
        CheckConstraint. Mas a VIEW tinha a lista dela, escrita na mão
        (`if origin not in (ORIGIN_PHONE, ORIGIN_PCB)`), e o gerente levava
        "escolha celular ou PCB" ao abrir o lote novo. O teste da entrega
        exercitava `open_for_company()` — o MODELO, não a PORTA. Este vai pelo
        POST, que é o caminho do usuário.

        Trava contra a REGRESSÃO REAL: qualquer origem futura tem que funcionar
        pela view sem ninguém lembrar de editar uma segunda lista.

        ⚠ Percorre `origin_choices_novas()`, não `ORIGIN_CHOICES` (2026-09-01):
        o vocabulário passou a ter origens LEGADAS (MIXED, K9) que existem só
        para rotular lote importado do controle antigo e que a view recusa de
        propósito — ver `test_a_view_recusa_origem_legada` logo abaixo."""
        from django.urls import reverse
        from estoque.models import Lot
        self.client.force_login(self.user)
        for origem, _rot in Lot.origin_choices_novas():
            r = self.client.post(reverse('estoque:lot_create'),
                                 {'origin': origem, 'description': f'lote {origem}'})
            self.assertEqual(r.status_code, 302)
            lote = Lot.all_companies.order_by('-pk').first()
            self.assertEqual(lote.origin, origem,
                             f"a view recusou a origem {origem!r} que o modelo aceita")

    def test_a_view_recusa_origem_legada(self):
        """O outro lado da moeda (dono, 2026-09-01): MIXED e K9 estão no
        vocabulário para a TELA saber rotular o lote antigo, mas ninguém pode
        abrir lote novo com eles. Se um dia caírem no formulário, este quebra."""
        from django.urls import reverse
        from estoque.models import Lot
        self.client.force_login(self.user)
        antes = Lot.all_companies.count()
        for legada in sorted(Lot.ORIGIN_LEGACY):
            r = self.client.post(reverse('estoque:lot_create'),
                                 {'origin': legada, 'description': f'x {legada}'})
            self.assertEqual(r.status_code, 302)
        self.assertEqual(Lot.all_companies.count(), antes,
                         'a view deixou abrir lote novo com origem legada')

    def test_view_continua_recusando_origem_invalida(self):
        """Ler do modelo não pode virar 'aceita qualquer coisa'."""
        from django.urls import reverse
        from estoque.models import Lot
        self.client.force_login(self.user)
        antes = Lot.all_companies.count()
        for ruim in ('', 'RAM', 'memoria', 'ddr'):
            r = self.client.post(reverse('estoque:lot_create'),
                                 {'origin': ruim, 'description': 'x'})
            self.assertEqual(r.status_code, 302)
        self.assertEqual(Lot.all_companies.count(), antes,
                         'a view abriu lote com origem fora do vocabulário')

    def test_a_mensagem_de_erro_nao_enumera_as_origens(self):
        """A mensagem antiga dizia "(celular ou PCB)" — texto que envelhece
        junto com a lista e vira mentira na tela do gerente, exatamente como
        aconteceu. Ela não pode voltar a enumerar."""
        import re as _re
        fonte = open('estoque/views.py', encoding='utf-8').read()
        bloco = fonte[fonte.index('def lot_create'):]
        bloco = bloco[:bloco.index("return redirect('estoque:lot_detail")]
        # ⚠ só as linhas de CÓDIGO: a 1ª versão deste teste reprovou o próprio
        # comentário que explica o bug (ele cita "celular ou PCB" de propósito).
        codigo = "\n".join(l for l in bloco.splitlines()
                           if not l.strip().startswith('#'))
        msg = _re.search(r"messages\.error\(request,\s*_\((.*?)\)\)", codigo, _re.S)
        self.assertIsNotNone(msg, 'não achei a mensagem de erro da origem')
        self.assertNotIn('celular', msg.group(1).lower(),
                         'a mensagem voltou a enumerar as origens — texto que '
                         'envelhece junto com a lista e vira mentira na tela')
        # A intenção é "lê do MODELO", não um nome específico: em 2026-09-01 a
        # fonte virou `origin_choices_novas()`, que é ORIGIN_CHOICES menos as
        # legadas. Qualquer uma das duas serve; lista escrita na mão, não.
        self.assertRegex(
            codigo, r'Lot\.(ORIGIN_CHOICES|origin_choices_novas\(\))',
            'a view voltou a ter lista própria em vez de ler do modelo')

    def test_ram_NAO_muda_o_preco_do_emmc(self):
        """O eMMC de um lote RAM é cotado como CELULAR (fallback conservador).
        Não é descuido: é o mesmo tratamento de material sem origem declarada."""
        from pricing.engine import _row_origin
        self.assertEqual(_row_origin('emmc', 'ram'), 'phone')
        self.assertEqual(_row_origin('emmc', 'pcb'), 'pcb')
        self.assertEqual(_row_origin('emmc', 'phone'), 'phone')
        # e para todo o resto a origem é irrelevante, com RAM como com as outras
        for kind in ('ddr', 'lpddr', 'emcp', 'ufs'):
            self.assertEqual(_row_origin(kind, 'ram'), '')

    def test_o_template_oferece_as_TRES(self):
        """O cartão tem que existir na tela — modelo aberto sem template é
        origem que ninguém consegue escolher."""
        import pathlib
        from django.conf import settings
        html = (pathlib.Path(settings.BASE_DIR) / 'estoque' / 'templates'
                / 'estoque' / 'lotes.html').read_text(encoding='utf-8')
        for valor in ('phone', 'pcb', 'ram'):
            self.assertIn(f'value="{valor}"', html, f'sem cartão para {valor!r}')

    def test_constraint_do_banco_conhece_ram(self):
        """A `CheckConstraint` é SQL congelado na migration — `choices` do
        Django não a atualiza sozinha. Se alguém somar origem no modelo e
        esquecer a migration, o INSERT estoura só em produção."""
        from estoque.models import Lot
        cond = next(c.condition for c in Lot._meta.constraints
                    if c.name == 'lot_origin_vocab')
        self.assertEqual(set(cond.children[0][1]), set(dict(Lot.ORIGIN_CHOICES)),
                         'a constraint do banco e os choices do modelo divergiram')


class CapacidadeNoCardTests(TestCase):
    """A coluna CAPACIDADE do card de conferência (`display_cap`).

    Achado do dono em 2026-08-27 com o K4E8E304ED (Samsung LPDDR3 1GB): o debug
    mostrava `capacity='1GB'`, o rótulo da caixa saía `LPDDR3+1GB`, e a coluna
    do card mostrava `—`. O card se contradizia.

    Não era dado faltando: era supressão DELIBERADA em `preview_chip`
    (`elif dest_cat == 'lpddr': display_cap = ''`), justificada por "geração e
    densidade já estão no rótulo". Vale para DDR DISCRETA — lá o rótulo traz a
    DENSIDADE do die (`DDR3+8G`) e a `capacity` traz bytes POR DIE (`256MB`),
    grandezas diferentes. Em LPDDR não: não há densidade (`dram_density` é
    None) e o rótulo é montado A PARTIR da `capacity`. A regra apagava o único
    número que o chip tinha. Decisão do dono: mostrar TODAS as capacidades.

    ⚠ Estes testes vão pela VIEW (`preview_chip`), não por uma reimplementação
    da regra. A 1ª versão deles montava o `display_cap` na mão e passou numa
    mutação que reintroduzia a supressão — testava o meu código, não o do
    produto. É o mesmo erro que deixou o bug da origem `ram` passar."""

    def setUp(self):
        from django.contrib.auth import get_user_model
        from tenancy.models import Company, Membership
        from estoque.models import Lot
        self.company = Company.objects.create(name="eMiner", slug="eminer")
        self.user = get_user_model().objects.create_user("op", password="x")
        Membership.objects.create(user=self.user, company=self.company, role="manager")
        self.lot = Lot.open_for_company(self.company, self.user, origin="phone")
        self.client.force_login(self.user)

    def _preview(self, pn, resultado):
        """Chama a VIEW de verdade, com o classify mockado."""
        from unittest.mock import patch
        from django.urls import reverse
        base = {"pn": pn, "chip_type": "", "subtype": "", "capacity": "",
                "dram_density": None, "emcp_nand": "", "emcp_ram": "",
                "is_emcp": False, "interface": "", "known": True,
                "known_exact": True, "confidence": "confirmed", "brand": "Samsung",
                "profitable": "RENTÁVEL", "fuzzy_suggestions": []}
        base.update(resultado)
        with patch("estoque.views.classify", return_value=base):
            r = self.client.get(
                reverse("estoque:preview", args=[self.lot.pk]), {"pn": pn})
        return r

    def test_lpddr_avulso_mostra_a_capacidade(self):
        """O caso do dono: a caixa diz LPDDR3+1GB, a coluna tem que dizer 1GB."""
        r = self._preview("K4E8E304ED", {"chip_type": "LPDDR3", "subtype": "LPDDR3",
                                         "capacity": "1GB"})
        self.assertEqual(r.context["display_cap"], "1GB",
                         "a coluna ficou vazia enquanto o rótulo da caixa traz a "
                         "capacidade — o card se contradiz")
        self.assertIn("1GB", r.context["destination"],
                      "o rótulo da caixa perdeu a capacidade")

    def test_ddr_discreta_continua_mostrando_o_que_tem(self):
        r = self._preview("K4B2G0846D", {"chip_type": "DDR3", "subtype": "DDR3",
                                         "capacity": "256MB",
                                         "dram_density": "2Gb = 256MB por die"})
        self.assertTrue(r.context["display_cap"])

    def test_emcp_continua_com_nand_e_ram(self):
        r = self._preview("KMQ310006A", {"chip_type": "eMCP", "subtype": "LPDDR3",
                                         "is_emcp": True, "emcp_nand": "16GB",
                                         "emcp_ram": "LPDDR3 2GB"})
        self.assertEqual(r.context["display_cap"], "16GB / LPDDR3 2GB")

    def test_nenhum_tipo_perde_a_capacidade_que_tem(self):
        """A regressão que importa: se alguém reintroduzir supressão por tipo,
        este teste diz QUAL tipo perdeu o número."""
        for ct, cap in (("LPDDR4X", "6GB"), ("LPDDR3", "1GB"), ("LPDDR2", "512MB"),
                        ("DDR4", "512MB"), ("eMMC", "16GB"), ("UFS", "128GB")):
            r = self._preview("PN" + ct, {"chip_type": ct, "subtype": ct, "capacity": cap})
            self.assertTrue(r.context["display_cap"],
                            f"{ct} ficou com a coluna VAZIA tendo capacity={cap!r}")


class OrigensLegadasTests(TestCase):
    """MIXED e K9 — as origens do controle antigo (dono, 2026-09-01).

    Entraram no vocabulário porque a reconciliação traz para dentro do sistema
    lotes que a planilha classificava assim, e o dono quer o tipo REAL na tela.
    Traduzir MIXED para 'celular' seria o sistema inventar procedência.
    """

    def test_estao_no_vocabulario_com_o_rotulo_da_planilha(self):
        from estoque.models import Lot
        d = dict(Lot.ORIGIN_CHOICES)
        self.assertEqual(d['mixed'], 'MIXED')
        self.assertEqual(d['k9'], 'K9')

    def test_o_rotulo_delas_NAO_traduz(self):
        """MIXED e K9 são token canônico, como 'PCB' — texto puro, sem _lazy."""
        from django.utils.functional import Promise
        from estoque.models import Lot
        for v, rot in Lot.ORIGIN_CHOICES:
            if v in Lot.ORIGIN_LEGACY:
                self.assertNotIsInstance(rot, Promise,
                                         f'{v}: rótulo canônico não traduz')

    def test_tem_icone_como_toda_origem(self):
        """Origem sem ícone cai no 📦 genérico — o bug de 2026-08-28 de novo."""
        from estoque.models import Lot
        for v, _rot in Lot.ORIGIN_CHOICES:
            self.assertIn(v, Lot.ORIGIN_ICONS, f'{v} sem ícone')
        self.assertNotEqual(Lot.ORIGIN_ICONS['mixed'], Lot.ORIGIN_ICONS['k9'])

    def test_toda_origem_tem_rotulo_de_documento(self):
        """O `origin_doc_label` é o que sai no PDF do resultado (2026-09-04).

        Origem sem entrada no `ORIGIN_DOC` cai no token em caixa alta — que é
        feio mas HONESTO. O que não pode acontecer é o de 2026-08-28: rótulo
        de outra origem, com o papel mentindo sobre a procedência declarada.
        """
        from estoque.models import Lot
        for v, _rot in Lot.ORIGIN_CHOICES:
            rotulo = Lot(origin=v).origin_doc_label
            self.assertTrue(rotulo, f'{v} saiu sem rótulo de documento')
            if v in Lot.ORIGIN_LEGACY:
                # token canônico: sai sozinho, sem par em chinês
                self.assertEqual(rotulo, v.upper())
            else:
                self.assertIn(v, Lot.ORIGIN_DOC, f'{v} sem par inglês/中文')
                self.assertIn('(', rotulo)
        # e nenhuma origem empresta o rótulo de outra
        rotulos = [Lot(origin=v).origin_doc_label
                   for v, _ in Lot.ORIGIN_CHOICES]
        self.assertEqual(len(rotulos), len(set(rotulos)))

    def test_o_rotulo_de_documento_NAO_traduz(self):
        """⚠ O motivo de o `ORIGIN_DOC` existir em vez de reusar o
        `get_origin_display()`.

        O display passa pelo `_lazy` e sai no idioma da INTERFACE de quem
        clicou. O PDF do resultado é sempre inglês + 中文 — um papel que muda
        de língua conforme o operador não é documento, é tela impressa.
        """
        from django.utils import translation
        from estoque.models import Lot
        lote = Lot(origin='phone')
        for idioma in ('pt-br', 'es', 'zh-hans', 'en'):
            with translation.override(idioma):
                self.assertEqual(lote.origin_doc_label, 'Mobile phone (手機)')
                # e o display SEGUE traduzindo — não quebrei a tela
                self.assertTrue(lote.get_origin_display())

    def test_NAO_sao_oferecidas_para_lote_novo(self):
        from estoque.models import Lot
        novas = dict(Lot.origin_choices_novas())
        self.assertNotIn('mixed', novas)
        self.assertNotIn('k9', novas)
        self.assertEqual(set(novas), {'phone', 'pcb', 'ram'})

    def test_a_view_de_criar_recusa_origem_legada(self):
        """A porta é o POST, não o modelo — foi assim que o 'ram' escapou em
        2026-08-27: o teste exercitava open_for_company() e não a view."""
        import re
        import pathlib
        from django.conf import settings
        src = (pathlib.Path(settings.BASE_DIR) / 'estoque' / 'views.py').read_text()
        bloco = re.search(r"origin = \(request\.POST.*?redirect\('estoque:index'\)",
                          src, re.S)
        self.assertIsNotNone(bloco, 'não achei a validação de origem na view')
        self.assertIn('origin_choices_novas()', bloco.group(0),
                      'a view voltou a validar contra o vocabulário INTEIRO — '
                      'com isso o gerente consegue abrir lote novo como MIXED')

    def test_o_template_oferece_todas_as_NAO_legadas(self):
        import pathlib
        from django.conf import settings
        from estoque.models import Lot
        html = (pathlib.Path(settings.BASE_DIR) / 'estoque' / 'templates'
                / 'estoque' / 'lotes.html').read_text(encoding='utf-8')
        for v, _rot in Lot.origin_choices_novas():
            self.assertIn(f'value="{v}"', html, f'sem cartão para {v!r}')
        for v in Lot.ORIGIN_LEGACY:
            self.assertNotIn(f'name="origin" value="{v}"', html,
                             f'{v!r} é legada e não pode ter cartão de criação')

    def test_os_dois_templates_tem_cor_para_elas(self):
        """Badge sem classe fica sem cor — e o lote legado se confunde com um
        aberto hoje. Uma classe por valor, nos dois templates."""
        import pathlib
        from django.conf import settings
        from estoque.models import Lot
        base = pathlib.Path(settings.BASE_DIR) / 'estoque' / 'templates' / 'estoque'
        for arq in ('lotes.html', 'estoque.html'):
            css = (base / arq).read_text(encoding='utf-8')
            for v, _rot in Lot.ORIGIN_CHOICES:
                self.assertIn(f'.badge--origem-{v}{{', css,
                              f'{arq}: sem cor para a origem {v!r}')

    def test_nao_mudam_o_preco_do_emmc(self):
        """Como o 'ram': fora de phone/pcb, o eMMC cai no fallback conservador.
        Origem legada é PROCEDÊNCIA declarada, não tabela de preço."""
        from pricing.engine import _row_origin
        self.assertEqual(_row_origin('emmc', 'mixed'), 'phone')
        self.assertEqual(_row_origin('emmc', 'k9'), 'phone')
        for kind in ('ddr', 'lpddr', 'emcp', 'ufs'):
            self.assertEqual(_row_origin(kind, 'mixed'), '')

    def test_a_constraint_do_banco_conhece_as_duas(self):
        """A CheckConstraint é SQL congelado na migration — se alguém somar
        origem no modelo e esquecer a migration, o INSERT estoura só em prod."""
        from estoque.models import Lot
        cond = next(c.condition for c in Lot._meta.constraints
                    if c.name == 'lot_origin_vocab')
        self.assertEqual(set(cond.children[0][1]), set(dict(Lot.ORIGIN_CHOICES)))


# ═════════════════════════════════════════════════════════════════════════════
# POLÍTICA ORIGEM × TIPO (dono, 2026-09-02) — "a torneira"
# ═════════════════════════════════════════════════════════════════════════════
# "Proibir tipos de chip em tipos de lote a que eles não pertencem", editável no
# admin, com semântica de TORNEIRA: fechar um tipo para de aceitar lançamento
# NOVO; o que já entrou não é tocado.
#
# ⚠ O que estes testes NÃO são: prova de que DESTINO/RENTABILIDADE/PREÇO não
# mudaram. Essa régua (o baseline das três colunas) é vácua aqui por
# construção — esta feature não encosta em `classify`, `assess_profitability`,
# `_compute_destination` nem `derive_price_key`. Ela decide, DEPOIS de tudo
# isso, se a linha é gravada. A prova que esta feature precisa é a de baixo.


class PoliticaOrigemDeclaracaoTests(TestCase):
    """A tabela é COMPLETA por construção — e este teste é o que cobra isso.

    `bloqueio_de_origem` é fail-closed: kind de mercado sem linha BARRA. Isso só
    é seguro se toda combinação existir. Origem nova (as legadas MIXED/K9 de
    2026-09-01 foram exatamente isso) ou kind novo no pricing deixam a suíte
    vermelha até alguém decidir a régua — que é o ponto."""

    def test_toda_combinacao_origem_x_kind_tem_linha(self):
        from pricing.models import KINDS
        from .models import PoliticaOrigemTipo
        faltando = [
            f'{origem} × {kind}'
            for origem, _rot in Lot.ORIGIN_CHOICES
            for kind in sorted(KINDS)
            if not PoliticaOrigemTipo.objects.filter(origin=origem, kind=kind).exists()
        ]
        self.assertEqual(
            faltando, [],
            'Combinação(ões) origem × tipo SEM linha na política. O '
            '`bloqueio_de_origem` é fail-closed: sem linha ele BARRA o tipo '
            'inteiro naquela origem. Semeie na migração e decida a régua: '
            f'{faltando}')

    def test_tabela_do_dono_esta_semeada(self):
        """A régua de 2026-09-02, literal. Editar a semente sem querer é
        exatamente o erro que este teste existe para pegar."""
        from .models import PoliticaOrigemTipo

        def abertos(origem):
            return set(PoliticaOrigemTipo.objects
                       .filter(origin=origem, permitido=True)
                       .values_list('kind', flat=True))

        # NOR nas DUAS (2026-12-19, estoque/0027): virou tipo vendável e entra
        # aberto pela mesma régua da semente — feche só o que foi VERIFICADO.
        self.assertEqual(abertos('phone'),
                         {'emcp', 'umcp', 'emmc', 'ufs', 'lpddr', 'nor'})
        # LPDDR em PCB (2026-09-08): o comprador mandou foto de um LPDDR numa
        # placa de PCB. A lista original era o que o dono SABE que vai ali, não
        # o que ele verificou que nunca vai.
        self.assertEqual(abertos('pcb'),
                         {'ddr', 'emmc', 'k9', 'ssd', 'lpddr', 'nor'})
        # eMMC nos DOIS de propósito (dono): o preço do eMMC varia com a origem,
        # então ele é legítimo dos dois lados — não é engano de semente.
        self.assertIn('emmc', abertos('phone'))
        self.assertIn('emmc', abertos('pcb'))

    def test_ram_e_legadas_nascem_abertas(self):
        """RAM é FASE 2 (depende da largura de barramento, outro eixo); MIXED e
        K9 são rótulos do passado. Semear qualquer uma delas fechada mudaria
        comportamento HOJE sem regra pronta."""
        from pricing.models import KINDS
        from .models import PoliticaOrigemTipo
        for origem in ('ram', *sorted(Lot.ORIGIN_LEGACY)):
            fechados = list(PoliticaOrigemTipo.objects
                            .filter(origin=origem, permitido=False)
                            .values_list('kind', flat=True))
            self.assertEqual(fechados, [], f'{origem} deveria nascer 100% aberta')
            self.assertEqual(
                PoliticaOrigemTipo.objects.filter(origin=origem).count(), len(KINDS))


class PoliticaOrigemRegraTests(TestCase):
    """`bloqueio_de_origem` — a fonte única, como função."""

    def test_permitido_libera(self):
        from .politica_origem import bloqueio_de_origem
        self.assertIsNone(bloqueio_de_origem('phone', 'emcp'))
        self.assertIsNone(bloqueio_de_origem('pcb', 'ddr'))

    def test_proibido_diz_ONDE_o_chip_entra(self):
        """Recusa sem destino faz o chip voltar pra bancada e virar problema de
        outra pessoa. A mensagem tem que ser acionável."""
        from .politica_origem import bloqueio_de_origem
        motivo = bloqueio_de_origem('phone', 'ddr')
        self.assertIsNotNone(motivo)
        self.assertIn('DDR', motivo)
        self.assertIn('PCB', motivo)          # onde ele ENTRA

    def test_nao_manda_o_operador_para_um_lote_que_ele_nao_pode_abrir(self):
        """MIXED e K9 são rótulos do PASSADO (Lot.ORIGIN_LEGACY) — não aparecem
        na tela de abrir lote. Sugeri-los é mandar o operador procurar uma opção
        que não existe, que é pior do que não sugerir nada."""
        from .politica_origem import bloqueio_de_origem
        motivo = bloqueio_de_origem('phone', 'ddr')
        for legada in Lot.ORIGIN_LEGACY:
            rotulo = str(dict(Lot.ORIGIN_CHOICES)[legada])
            self.assertNotIn(rotulo, motivo)

    def test_nao_sugere_origem_que_nao_fecha_nada(self):
        """Dono, 2026-09-09: *"remova onde diz MÓDULO DE MEMÓRIA, ainda não
        temos chips pra isso agora"*.

        A régua não é "ram é especial" — é: **origem que não FECHA nada não teve
        régua decidida**, e origem que aceita tudo não é conselho sobre onde
        ESTE chip vai. Vale pra RAM hoje e pra qualquer origem nova amanhã, sem
        ninguém lembrar de mexer no código."""
        from .politica_origem import bloqueio_de_origem, origens_que_aceitam
        ram = str(dict(Lot.ORIGIN_CHOICES)['ram'])
        self.assertNotIn(ram, bloqueio_de_origem('phone', 'ddr'))
        self.assertNotIn(ram, origens_que_aceitam('ddr'))
        # PCB continua sendo conselho — ele FECHA emcp/ufs/umcp
        self.assertIn('PCB', origens_que_aceitam('ddr'))

    def test_origem_volta_a_ser_conselho_quando_decide_a_regua(self):
        """A auto-manutenção, provada: no dia em que a RAM fechar o primeiro
        tipo, ela volta ao conselho SOZINHA. Se este teste quebrar, alguém
        trocou a regra por uma lista fixa — que é a 4ª vez que este projeto
        escreveria vocabulário fechado fora do modelo."""
        from .models import PoliticaOrigemTipo
        from .politica_origem import origens_que_aceitam
        ram = str(dict(Lot.ORIGIN_CHOICES)['ram'])
        self.assertNotIn(ram, origens_que_aceitam('ddr'))
        PoliticaOrigemTipo.objects.filter(origin='ram', kind='k9').update(permitido=False)
        self.assertIn(ram, origens_que_aceitam('ddr'))

    def test_a_ordem_do_conselho_e_a_do_formulario(self):
        from .politica_origem import origens_que_aceitam
        from .models import PoliticaOrigemTipo
        PoliticaOrigemTipo.objects.filter(origin='ram', kind='k9').update(permitido=False)
        ordem_form = [str(r) for _v, r in Lot.origin_choices_novas()]
        conselho = [str(x) for x in origens_que_aceitam('emmc')]
        self.assertEqual(conselho, [r for r in ordem_form if r in conselho])

    def test_tipo_fora_do_mercado_nao_e_assunto_desta_regra(self):
        """Sucata por tipo (GDDR/SDRAM) já é barrada pela RENTABILIDADE, e
        indeterminado (`none`, vazio) é falta de COBERTURA DE CATÁLOGO, não lote
        errado. Barrar aqui seria reimplementar rentabilidade num 2º lugar e
        transformar todo buraco de gramática em chip recusado na bancada."""
        from .politica_origem import bloqueio_de_origem
        for kind in ('', 'none', 'gddr', 'sdram', 'nand'):
            for origem, _r in Lot.ORIGIN_CHOICES:
                self.assertIsNone(bloqueio_de_origem(origem, kind),
                                  f'{origem} × {kind!r} não devia ser barrado aqui')

    def test_origem_desconhecida_falha_FECHADO(self):
        from .politica_origem import bloqueio_de_origem
        motivo = bloqueio_de_origem('marte', 'emcp')
        self.assertIsNotNone(motivo)
        self.assertIn('marte', motivo)

    def test_linha_ausente_falha_FECHADO(self):
        """Linha apagada = decisão que ninguém tomou, não permissão. É o
        oposto do zero silencioso."""
        from .models import PoliticaOrigemTipo
        from .politica_origem import bloqueio_de_origem
        PoliticaOrigemTipo.objects.filter(origin='phone', kind='emcp').delete()
        motivo = bloqueio_de_origem('phone', 'emcp')
        self.assertIsNotNone(motivo)
        self.assertIn('EMCP', motivo)

    def test_torneira_fecha_na_hora_sem_deploy(self):
        from .models import PoliticaOrigemTipo
        from .politica_origem import bloqueio_de_origem
        self.assertIsNone(bloqueio_de_origem('phone', 'emcp'))
        PoliticaOrigemTipo.objects.filter(origin='phone', kind='emcp').update(permitido=False)
        self.assertIsNotNone(bloqueio_de_origem('phone', 'emcp'))


def _ddr3_rentavel(**over):
    """Classificação de um DDR3 4Gb: RENTÁVEL, `price_kind='ddr'`. É o chip que
    NÃO pode entrar em lote de celular (e pode em PCB)."""
    base = dict(chip_type='DDR3', subtype='DDR3 SDRAM', capacity='512MB',
                dram_density='4Gb = 512MB por die [✓]', density_gbit_num=4,
                classification_source='banco de dados', confidence='confirmed')
    base.update(over)
    return _result(**base)


def _lpddr_rentavel(**over):
    """LPDDR4 4GB: RENTÁVEL, `price_kind='lpddr'`. É o chip da foto do comprador
    (2026-09-08) — LPDDR numa placa de PCB."""
    base = dict(chip_type='LPDDR4', subtype='LPDDR4', capacity='4GB', cap_gb=4,
                ram_gen='LPDDR4',
                classification_source='banco de dados', confidence='confirmed')
    base.update(over)
    return _result(**base)


def _emmc_rentavel(**over):
    base = dict(chip_type='eMMC', capacity='16GB', cap_gb=16,
                classification_source='banco de dados', confidence='confirmed')
    base.update(over)
    return _result(**base)


class PoliticaOrigemBancadaTests(TestCase):
    """A barreira REAL: `add_chip`. O card desabilitar o botão é experiência;
    template nunca é a única barreira (POST forjado / página velha)."""

    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(username='op_pol', password='x')
        self.company = _grant(self.user)
        _scope(self, self.company)
        self.lot_phone = Lot.objects.create(number=940, origin='phone',
                                            operator=self.user, company=self.company)
        self.lot_pcb = Lot.objects.create(number=941, origin='pcb',
                                          operator=self.user, company=self.company)
        self.client.login(username='op_pol', password='x')

    def _post(self, lot, pn, qty=1):
        return self.client.post(reverse('estoque:add', args=[lot.pk]),
                                {'pn': pn, 'qty': str(qty), 'has_cap': 'true',
                                 'submit_token': uuid4().hex})

    @patch('estoque.views.classify')
    def test_ddr_em_lote_de_celular_e_recusado_e_NADA_e_gravado(self, mock_classify):
        mock_classify.return_value = _ddr3_rentavel()
        r = self._post(self.lot_phone, 'DDRNOFONE1')
        self.assertEqual(r.status_code, 200)
        # ⚠ a frase do OPERADOR não diz o que o chip é (dono 2026-09-09)
        self.assertContains(r, 'Este chip não pode ser enviado com este lote')
        self.assertFalse(InventoryEntry.objects.filter(part_number='DDRNOFONE1').exists())
        # Lote errado NÃO é sucata: o chip volta pra bancada e vai pro lote
        # certo. Gerar RejectedEntry aqui poluiria a auditoria de descarte com
        # material que tem valor.
        self.assertFalse(RejectedEntry.objects.filter(part_number='DDRNOFONE1').exists())
        self.assertFalse(PendingEntry.objects.filter(part_number='DDRNOFONE1').exists())

    @patch('estoque.views.classify')
    def test_o_mesmo_ddr_entra_no_lote_de_PCB(self, mock_classify):
        """Prova que a recusa é da ORIGEM, não do chip."""
        mock_classify.return_value = _ddr3_rentavel()
        self._post(self.lot_pcb, 'DDRNOPCB1')
        self.assertTrue(InventoryEntry.objects.filter(
            lot=self.lot_pcb, part_number='DDRNOPCB1').exists())

    @patch('estoque.views.classify')
    def test_LPDDR_entra_em_lote_de_PCB(self, mock_classify):
        """2026-09-08, foto do comprador: LPDDR existe em placa de PCB, e está
        caro. A lista original do dono ('PCB recebe DDR/eMMC/K9/SSD') era o que
        ele SABE que vai ali, não o que ele verificou que nunca vai.

        ⚠ Este teste protege o material BOM. O bloqueio mora depois da fila e
        depois da rentabilidade, então uma célula fechada por engano só
        consegue barrar chip que o sistema já conhece E já avaliou como
        rentável — exatamente o que o comprador está pagando caro."""
        mock_classify.return_value = _lpddr_rentavel()
        r = self._post(self.lot_pcb, 'LPDDRNOPCB1', qty=2)
        self.assertNotContains(r, 'não entra em lote de')
        e = InventoryEntry.objects.get(lot=self.lot_pcb, part_number='LPDDRNOPCB1')
        self.assertEqual(e.quantity, 2)
        self.assertEqual(e.price_kind, 'lpddr')
        # e segue entrando no lote de celular, que é a origem "natural" dele
        mock_classify.return_value = _lpddr_rentavel()
        self._post(self.lot_phone, 'LPDDRNOFONE1')
        self.assertTrue(InventoryEntry.objects.filter(
            lot=self.lot_phone, part_number='LPDDRNOFONE1').exists())

    @patch('estoque.views.classify')
    def test_fechar_a_torneira_barra_o_INCREMENTO_tambem(self, mock_classify):
        """O buraco que a checagem no modelo NÃO cobriria: quando o PN já existe
        no lote, o `get_or_create` do add_chip não cria nada — faz `.update()`
        de queryset, que não dispara `save()` nem sinal. Sem a checagem na VIEW,
        cada PN já lançado viraria torneira permanentemente aberta naquele lote."""
        from .models import PoliticaOrigemTipo
        mock_classify.return_value = _emmc_rentavel()
        self._post(self.lot_phone, 'EMMCINCR', qty=3)
        e = InventoryEntry.objects.get(lot=self.lot_phone, part_number='EMMCINCR')
        self.assertEqual(e.quantity, 3)

        PoliticaOrigemTipo.objects.filter(origin='phone', kind='emmc').update(permitido=False)

        r = self._post(self.lot_phone, 'EMMCINCR', qty=5)
        self.assertContains(r, 'Este chip não pode ser enviado com este lote')
        e.refresh_from_db()
        self.assertEqual(e.quantity, 3, 'o incremento passou pela torneira fechada')

    @patch('estoque.views.classify')
    def test_sucata_no_lote_errado_AINDA_gera_RejectedEntry(self, mock_classify):
        """A ORDEM importa: a checagem de origem roda DEPOIS da rentabilidade.
        Sucata é terminal (vai pro descarte de qualquer jeito); lote errado é só
        endereço. Se a origem viesse antes, a auditoria de sucata perderia a
        linha — e é a auditoria que calibra as regras."""
        mock_classify.return_value = _result(
            chip_type='DDR2', subtype='DDR2 SDRAM', capacity='256MB',
            dram_density='2Gb', density_gbit_num=2,
            classification_source='banco de dados', confidence='confirmed')
        self._post(self.lot_phone, 'DDR2SUCATA')
        self.assertEqual(RejectedEntry.objects.filter(
            lot=self.lot_phone, part_number='DDR2SUCATA').count(), 1)
        self.assertFalse(InventoryEntry.objects.filter(part_number='DDR2SUCATA').exists())

    def test_gateway_bloqueado_nao_cunha_codigo_de_caixa(self):
        """`entra_no_estoque` é lido TAMBÉM pela cunhagem do código F12, e código
        de caixa é ETERNO. Chip que não vai entrar não pode queimar um número."""
        g_ok = _compute_gateway(_ddr3_rentavel(), True, lot=self.lot_pcb)
        g_no = _compute_gateway(_ddr3_rentavel(), True, lot=self.lot_phone)
        self.assertTrue(g_ok['entra_no_estoque'])
        self.assertFalse(g_no['entra_no_estoque'])
        self.assertFalse(g_no['can_add'])
        self.assertIn('não entra em lote de', g_no['origem_bloqueada'])
        self.assertEqual(g_ok['origem_bloqueada'], '')
        # A rentabilidade NÃO é contaminada: o chip continua rentável, só está
        # no endereço errado. (Se esta linha cair, a regra virou rentabilidade.)
        self.assertEqual(g_no['profitable'], 'RENTÁVEL')
        self.assertEqual(g_no['destination'], 'aprovado')

    @patch('estoque.views.classify')
    def test_o_card_DIZ_o_motivo_antes_do_clique(self, mock_classify):
        """Tooltip não serve na bancada — ninguém passa o mouse por cima de um
        botão apagado. O aviso é visível, e diz onde o chip ENTRA."""
        mock_classify.return_value = _ddr3_rentavel()
        r = self.client.get(reverse('estoque:preview', args=[self.lot_phone.pk]),
                            {'pn': 'DDRPREVIEW1'})
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, 'Este chip não pode ser enviado com este lote')
        self.assertContains(r, 'disabled')

    @patch('estoque.views.classify')
    def test_o_aviso_TOMA_O_LUGAR_do_cartao_de_destino(self, mock_classify):
        """Dono, 2026-09-09: o aviso substitui o cartão de destino inteiro —
        mesmo desenho, conteúdo oposto. O CÓDIGO DA CAIXA some: mostrar "A-02 /
        Caixa" e, embaixo, "não vai neste lote" é a tela dando duas ordens
        contrárias ao mesmo tempo."""
        mock_classify.return_value = _ddr3_rentavel()
        r = self.client.get(reverse('estoque:preview', args=[self.lot_phone.pk]),
                            {'pn': 'DDRPREVIEW3'})
        corpo = r.content.decode()
        # ⚠ 'dcard dcard--outro' e não 'dcard--outro': o segundo aparece
        # também no <style>, e uma asserção que casa com o CSS passa mesmo
        # com o cartão nunca renderizado.
        self.assertIn('dcard dcard--outro', corpo)
        self.assertIn('Este chip não pode ser enviado com este lote', corpo)
        self.assertNotIn('dcard dcard--box', corpo)  # o cartão verde saiu de cena
        self.assertNotIn('>Caixa<', corpo)
        # a faixa vermelha separada saiu (ver o gêmeo no card completo)
        self.assertNotIn('est-msg est-msg--error', corpo)

    @patch('estoque.views.classify')
    def test_o_card_do_OPERADOR_nao_revela_o_TIPO_do_chip(self, mock_classify):
        """Dono, 2026-09-09: *"não é para revelar o tipo do chip na frase,
        empregados não podem ter acesso a isso"*.

        O que sai é **só o TIPO**. O LOTE DE DESTINO fica — e essa distinção é a
        correção de um exagero meu: eu tinha tirado os dois, e a tela virou uma
        recusa sem saída ("não pode, fale com o gestor" e ponto). Dono:
        *"o destino dele pode voltar, pode mostrar que é celular ou pcb, não tem
        problema"*. Máscara é sobre o que o chip É, não sobre o que fazer com ele.
        """
        mock_classify.return_value = _ddr3_rentavel()
        r = self.client.get(reverse('estoque:preview', args=[self.lot_phone.pk]),
                            {'pn': 'ZZ9SEMPISTA'})   # PN sem 'DDR' dentro:
        # o PN é exibido de propósito (é o que o operador escaneou), então um PN
        # que contenha o tipo faria a asserção falhar por motivo errado.
        corpo = r.content.decode()
        # o que FICA: o destino e a instrução
        self.assertIn('Este chip vai em', corpo)
        self.assertIn('PCB', corpo)
        self.assertIn('Este chip não pode ser enviado com este lote', corpo)
        self.assertIn('Comunique ao seu gestor', corpo)
        # o que SAI: o tipo, em qualquer forma
        self.assertNotIn('DDR', corpo)
        self.assertNotIn('não entra em lote de', corpo)

    @patch('estoque.views.classify')
    def test_o_POST_forcado_tambem_e_mascarado(self, mock_classify):
        """O pior lugar possível para vazar: a resposta do `add_chip` só
        aparece quando alguém FORÇA o envio com o botão desabilitado — ou seja,
        quando alguém está fuçando. Ela mostrava a frase completa."""
        mock_classify.return_value = _ddr3_rentavel()
        r = self._post(self.lot_phone, 'ZZ9FORCADO')
        corpo = r.content.decode()
        self.assertIn('Este chip não pode ser enviado com este lote', corpo)
        self.assertNotIn('DDR', corpo)          # o TIPO, não
        self.assertFalse(InventoryEntry.objects.filter(
            part_number='ZZ9FORCADO').exists())

    @patch('estoque.views.classify')
    def test_a_PLATAFORMA_continua_vendo_tudo(self, mock_classify):
        """A contrapartida: quem decide precisa do dado. Superusuário vê o tipo,
        o lote de destino e a frase completa — no card E na resposta do POST.
        Sem este teste, "mascarar" viraria "esconder de todo mundo", e o gestor
        ficaria sem saber o que fazer com o chip."""
        User = get_user_model()
        adm = User.objects.create_user(username='plat_leak', password='x',
                                       is_superuser=True)
        _grant(adm)
        self.client.force_login(adm)
        mock_classify.return_value = _ddr3_rentavel()

        corpo = self.client.get(reverse('estoque:preview', args=[self.lot_phone.pk]),
                                {'pn': 'DDRPLAT'}).content.decode()
        self.assertIn('Este chip vai em', corpo)
        self.assertIn('PCB', corpo)
        self.assertIn('não entra em lote de', corpo)

        corpo = self._post(self.lot_phone, 'DDRPLATPOST').content.decode()
        self.assertIn('não entra em lote de', corpo)

    @patch('estoque.views.classify')
    def test_o_cartao_de_destino_normal_continua_intacto(self, mock_classify):
        """Controle: no lote certo, o cartão verde com o código da caixa segue
        exatamente como era. A torneira só troca a tela quando barra."""
        mock_classify.return_value = _ddr3_rentavel()
        r = self.client.get(reverse('estoque:preview', args=[self.lot_pcb.pk]),
                            {'pn': 'DDRPREVIEW4'})
        corpo = r.content.decode()
        self.assertIn('dcard dcard--box', corpo)
        self.assertIn('>Caixa<', corpo)
        self.assertNotIn('dcard dcard--outro', corpo)
        self.assertNotIn('Este chip vai em', corpo)

    @patch('estoque.views.classify')
    def test_no_card_COMPLETO_a_barra_de_destino_tambem_troca(self, mock_classify):
        """O mesmo tratamento no card da PLATAFORMA (superusuário): a barra
        `rc__dest` diz o bloqueio no lugar da caixa, e não sobra faixa
        duplicada. Dois templates, uma decisão — se um mudar sozinho, a bancada
        e a plataforma passam a contar histórias diferentes."""
        User = get_user_model()
        adm = User.objects.create_user(username='plat_pol', password='x',
                                       is_superuser=True)
        _grant(adm)
        self.client.force_login(adm)
        mock_classify.return_value = _ddr3_rentavel()

        r = self.client.get(reverse('estoque:preview', args=[self.lot_phone.pk]),
                            {'pn': 'DDRPREVIEW5'})
        corpo = r.content.decode()
        self.assertIn('rc__dest rc__dest--o', corpo)
        self.assertIn('Este chip vai em', corpo)
        self.assertNotIn('→ Caixa', corpo)
        # A faixa vermelha separada saiu — dois avisos pra mesma coisa é um
        # a mais pra ignorar. (A frase ainda aparece 2x de propósito: na
        # barra e no `title` do botão desabilitado. Contar ocorrências da
        # frase seria fixar o tooltip sem querer.)
        self.assertNotIn('est-msg est-msg--error', corpo)

        r = self.client.get(reverse('estoque:preview', args=[self.lot_pcb.pk]),
                            {'pn': 'DDRPREVIEW6'})
        corpo = r.content.decode()
        self.assertIn('→ Caixa', corpo)
        self.assertNotIn('rc__dest rc__dest--o', corpo)

    @patch('estoque.views.classify')
    def test_sucata_no_lote_errado_mostra_DESCARTE_no_card(self, mock_classify):
        """O gêmeo VISUAL do `test_sucata_no_lote_errado_AINDA_gera_RejectedEntry`.

        Bug meu de 2026-09-09: o cartão de "vai em outro lote" vinha ANTES do de
        descarte no template, então um DDR2 em lote de celular mostrava
        "Este chip vai em PCB" com o botão "Registrar descarte" embaixo — a tela
        dando duas ordens contrárias, e a errada em cima. Quem pegou foi o
        `PortaoCunhagemCategoriaTests`, que nem é desta feature.

        A ordem agora é resolvida no GATEWAY, uma vez, e não em cada template:
        a pergunta "pertence a este lote?" só existe pro chip que ENTRARIA."""
        mock_classify.return_value = _result(
            chip_type='DDR2', subtype='DDR2 SDRAM', capacity='256MB',
            dram_density='2Gb', density_gbit_num=2,
            classification_source='banco de dados', confidence='confirmed')
        r = self.client.get(reverse('estoque:preview', args=[self.lot_phone.pk]),
                            {'pn': 'DDR2NOFONE'})
        corpo = r.content.decode()
        self.assertIn('R-00', corpo)                        # destino é o refino
        self.assertNotIn('dcard dcard--outro', corpo)
        self.assertNotIn('Este chip vai em', corpo)

    @patch('estoque.views.classify')
    def test_indeterminado_no_lote_errado_nao_vira_aviso_de_origem(self, mock_classify):
        """Mesma ordem, o outro caso: sem rentabilidade AVALIADA o chip não
        lança por falta de dado — e essa é a etapa que vem primeiro no
        `add_chip`. Dizer "vai em PCB" aqui mandaria o operador levar pra outro
        lote um chip que não entra em lote nenhum enquanto o dado não completar."""
        mock_classify.return_value = _result(
            chip_type='DDR3', subtype='DDR3 SDRAM', capacity='',
            classification_source='banco de dados', confidence='confirmed')
        r = self.client.get(reverse('estoque:preview', args=[self.lot_phone.pk]),
                            {'pn': 'DDRSEMDADO'})
        corpo = r.content.decode()
        self.assertNotIn('dcard dcard--outro', corpo)
        self.assertNotIn('Este chip vai em', corpo)

    @patch('estoque.views.classify')
    def test_o_card_do_lote_certo_nao_avisa_nada(self, mock_classify):
        mock_classify.return_value = _ddr3_rentavel()
        r = self.client.get(reverse('estoque:preview', args=[self.lot_pcb.pk]),
                            {'pn': 'DDRPREVIEW2'})
        self.assertNotContains(r, 'não entra em lote de')

    def test_gateway_sem_lote_nao_julga_origem(self):
        """Sem lote não há origem para julgar — a regra desliga em vez de
        chutar. (`_compute_gateway` tem chamadas fora de um lote.)"""
        g = _compute_gateway(_ddr3_rentavel(), True)
        self.assertEqual(g['origem_bloqueada'], '')
        self.assertTrue(g['entra_no_estoque'])


class PoliticaOrigemBackstopTests(TestCase):
    """O sinal `pre_save` — cobre quem cria `InventoryEntry` DIRETO, sem passar
    pelo funil: a aprovação de `PendingEntry` no admin e o `replicate_lot_xlsx`."""

    def setUp(self):
        from django.core.exceptions import ValidationError
        self.ValidationError = ValidationError
        User = get_user_model()
        self.user = User.objects.create_user(username='op_bs', password='x')
        self.company = _grant(self.user)
        _scope(self, self.company)
        self.lot_phone = Lot.objects.create(number=950, origin='phone',
                                            operator=self.user, company=self.company)

    def test_create_direto_com_tipo_proibido_levanta(self):
        with self.assertRaises(self.ValidationError):
            InventoryEntry.objects.create(
                lot=self.lot_phone, part_number='BSDDR1', quantity=1,
                chip_type='DDR3', price_kind='ddr', price_gen='DDR3',
                company=self.company)

    def test_entrada_LEGADA_sem_chave_nao_levanta(self):
        """Entrada legada (pré-F11.1) tem `price_kind` vazio. Barrá-la
        transformaria toda réplica de lote antigo numa parede."""
        InventoryEntry.objects.create(
            lot=self.lot_phone, part_number='BSLEGADO', quantity=1,
            chip_type='DDR3', price_kind='', company=self.company)
        self.assertTrue(InventoryEntry.objects.filter(part_number='BSLEGADO').exists())

    def test_save_de_entrada_EXISTENTE_fora_da_regra_NAO_levanta(self):
        """A semântica de TORNEIRA, no ponto onde ela mais importa: o que já
        entrou não é tocado. Sem isto, o `resnapshot_lote` — que dá `save()` em
        entradas existentes — quebraria em todo lote antigo com material fora da
        régua (medido em 2026-09-02: 608 de 3.282 linhas em prod)."""
        from .models import PoliticaOrigemTipo
        e = InventoryEntry.objects.create(
            lot=self.lot_phone, part_number='BSEMMC1', quantity=1,
            chip_type='eMMC', price_kind='emmc', company=self.company)
        PoliticaOrigemTipo.objects.filter(origin='phone', kind='emmc').update(permitido=False)
        e.quantity = 9
        e.save()                      # não pode levantar
        e.refresh_from_db()
        self.assertEqual(e.quantity, 9)
