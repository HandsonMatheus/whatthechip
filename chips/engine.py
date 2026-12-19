"""
WhatTheChip — Engine de Classificação de Chips
===============================================
Classifica um Part Number em três camadas:

  1. Banco exato (KnownPart confirmado)  → resultado completo e verificado
       Só registros com confidence em (confirmed, manual) são autoritativos —
       verificados por humano/datasheet. Vencem a gramática.
  2. Gramática da família (ChipFamily)   → decodificação posicional do PN
       Cobre a cauda longa: qualquer PN não confirmado é decodificado pelas
       regras da família. O resultado é marcado pn_not_in_db (não confirmado).
  3. Fuzzy matching                      → sugestões para erros de digitação

Fonte da verdade:
    Um KnownPart só vence a gramática quando confidence ∈ (confirmed, manual).
    Não há enriquecimento automático: as specs vêm de confirmação manual
    (populate_*/import_*/fix_* + revisão no admin), nunca de IA. O antigo
    campo KnownPart.status (raw/enriched) e o fallback Gemini foram removidos.

"""

import json
import logging
import os
import re
from functools import lru_cache

logger = logging.getLogger(__name__)

from django.db.models import CharField, Q, Value
from django.db.models.functions import Length, Replace

from .models import Brand, ChipFamily, DecodeMap, KnownPart, ProfitabilityConfig, SearchLog, Source, UnknownChip
from .chip_types import canonical_chip_type, label_kind, profit_family
from .conventions import canonical_gen, is_bus_width, is_ram_generation
from .knowledge.convention import (DENSITY_KINDS, RX_DENSITY_BARE, RX_DIE_GB,
                                   RX_DIE_MB)
from .normalize import normalize_pn


# ── Fuzzy matching ─────────────────────────────────────────────────────────────

COMMON_CONFUSIONS = [
    ("O", "0"), ("I", "1"), ("B", "8"), ("V", "Y"), ("Z", "2"), ("S", "5"),
]

# ── Matriz de confusão visual — chips IC gravados a laser ──────────────────────
# Pares de caracteres visualmente ambíguos em silkscreen/laser de chips.
# Custo < 1.0 = confusão de leitura mais provável que substituição aleatória.
# Custo padrão para pares não listados = 1.0 (substituição arbitrária).
# Uso: _visual_edit_distance prioriza esses pares na ordenação fuzzy, garantindo
# que sugestões visualmente prováveis apareçam antes de vizinhos alfabéticos.
_CHIP_VISUAL_COST: dict = {
    frozenset({'O', '0'}): 0.1,   # letra O vs dígito zero — confusão mais comum
    frozenset({'O', 'Q'}): 0.1,   # Q tem cauda pequena; em laser de baixa resolução parece O
    frozenset({'Q', '0'}): 0.1,   # Q vs zero (mesma família circular)
    frozenset({'1', 'I'}): 0.1,   # um vs I maiúsculo
    frozenset({'B', '8'}): 0.1,   # B vs 8 — clássico do mercado de reciclagem
    frozenset({'L', '1'}): 0.2,   # L vs 1 em fontes sem serifa
    frozenset({'S', '5'}): 0.2,   # S vs 5
    frozenset({'Z', '2'}): 0.2,   # Z vs 2
    frozenset({'M', 'W'}): 0.2,   # M vs W (espelhado)
    frozenset({'U', 'V'}): 0.3,   # U vs V
    frozenset({'C', 'G'}): 0.3,   # C vs G (arco quase fechado)
    frozenset({'D', '0'}): 0.3,   # D vs zero em fontes monospace
    frozenset({'K', 'X'}): 0.4,   # K vs X em fontes comprimidas
}


def _edit_distance(a: str, b: str) -> int:
    """Distância de Levenshtein inteira (usada em paths não-FBGA)."""
    if len(a) > len(b):
        a, b = b, a
    distances = range(len(a) + 1)
    for c2 in b:
        distances_ = [distances[0] + 1]
        for i, c1 in enumerate(a):
            distances_.append(
                min(distances_[-1] + 1, distances[i + 1] + 1, distances[i] + (c1 != c2))
            )
        distances = distances_
    return distances[-1]


def _visual_edit_distance(a: str, b: str) -> float:
    """Distância de edição ponderada por confusão visual em chips IC.

    Similar ao Levenshtein padrão, mas substituições entre caracteres visualmente
    ambíguos em silkscreen/laser de chips custam < 1.0 (ver _CHIP_VISUAL_COST).
    Inserções e deleções sempre custam 1.0 — diferença de comprimento é objetiva.

    Resultado: candidatos visualmente prováveis (ex: O↔Q, B↔8, O↔0) ordenam-se
    ANTES de vizinhos alfabéticos aleatórios, mesmo com a mesma distância inteira.

    Exemplos para D9SGO:
        D9SGQ → 0.1  (O→Q, confusão visual — aparece primeiro)
        D9SG0 → 0.1  (O→0, confusão visual — aparece primeiro)
        D9SGB → 1.0  (O→B, sem confusão especial)
        D9SGG → 1.0  (O→G, sem confusão especial)
    """
    if a == b:
        return 0.0
    if len(a) > len(b):
        a, b = b, a
    prev = [float(i) for i in range(len(a) + 1)]
    for c2 in b:
        curr = [prev[0] + 1.0]
        for j, c1 in enumerate(a):
            if c1 == c2:
                sub_cost = 0.0
            else:
                sub_cost = _CHIP_VISUAL_COST.get(frozenset({c1, c2}), 1.0)
            curr.append(min(
                curr[-1] + 1.0,       # inserção
                prev[j + 1] + 1.0,   # deleção
                prev[j] + sub_cost,  # substituição (visual)
            ))
        prev = curr
    return prev[-1]


# Níveis de confiança elegíveis para sugestão fuzzy/prefixo.
# Inclui 'distributor' por decisão do dono (2026-07-08): registro de distribuidor é
# legítimo (também entra no estoque — estoque/views.py), então o operador PODE ser
# direcionado a ele. Só 'estimated' fica de fora (baixa confiança / Wayback). ⚠ Isto é
# SUGESTÃO/descoberta, não AUTORIDADE: distribuidor continua sem vencer a gramática
# (_CONFIRMED_CONFIDENCE abaixo segue confirmed/manual).
_SUGGESTION_CONFIDENCE = ("confirmed", "manual", "distributor")

# Níveis de confiança que VENCEM a gramática (autoridade / precedência). São os
# verificados por humano/datasheet. Ver _result_from_known() (human_verified).
_CONFIRMED_CONFIDENCE = ("confirmed", "manual")

# Gate de VISIBILIDADE do banco — substitui fielmente o antigo status="enriched".
# Um KnownPart entra na camada 1 (é reconhecido como registro do banco) quando
# REPRESENTA UM CHIP REAL: tem alguma capacidade preenchida (capacity / emcp_ram /
# emcp_nand / density_gbit), de QUALQUER confidence (confirmed, manual, distributor
# ou estimated); OU é confirmed/manual (humano avalizou o PN mesmo sem capacidade).
# Exclui placeholders vazios — a antiga "fila de revisão" raw, que tinha só
# chip_type e nenhuma capacidade.
#
# ⚠ VISIBILIDADE ≠ PRECEDÊNCIA. Distribuidor/estimado COM specs voltam a ser
# reconhecidos (known_exact=True), mas continuam SEM vencer a gramática completa:
# quem sobrepõe o decode posicional é só confirmed/manual (_result_from_known).
# Isto restaura o comportamento de quando o gate era status="enriched", que casava
# qualquer confidence desde que o registro estivesse enriquecido com dados.
_HAS_SPECS = (
    ~Q(capacity="") | ~Q(emcp_ram="") | ~Q(emcp_nand="") | ~Q(density_gbit="")
)
# Opção 2 — revisão in-DB: SÓ registros 'approved' são visíveis/autoritativos. Rascunho/
# submetido/reprovado/obsoleto ficam ocultos do engine. Legado + pipelines de máquina têm
# review_status='approved' por default → comportamento idêntico ao de antes desta camada.
_APPROVED = Q(review_status="approved")

#: Teto de sugestões devolvidas ao front (prefixo + fuzzy, já mescladas).
#: Era 5 e o 5 ERA O BUG (ver _prefix_candidates): com 12 variantes aprovadas de
#: um mesmo PN base, cortar em 5 escondia revisões inteiras sem avisar ninguém.
#: 40 é "todos" na prática — `min_prefix_len=7` já limita o alcance — e ainda
#: protege o JSON/DOM de um prefixo patológico. O popup rola; a nuvem de chips
#: inline continua curta (o template fatia).
_MAX_SUGESTOES = 40
_USABLE = (_HAS_SPECS | Q(confidence__in=_CONFIRMED_CONFIDENCE)) & _APPROVED


def _fuzzy_candidates(pn: str, threshold: int = 2) -> list:
    """Retorna KnownParts parecidos — ordena por distância visual (confusões comuns primeiro).
    Restrito a confidence confirmed/manual: só PNs verificados são sugeridos.
    """
    all_parts = (
        KnownPart.objects
        .filter(confidence__in=_SUGGESTION_CONFIDENCE, review_status="approved")
        .values_list("part_number", flat=True)
    )
    matches = []
    for candidate in all_parts:
        if abs(len(candidate) - len(pn)) > threshold:
            continue
        dist = _visual_edit_distance(pn, candidate)
        if dist <= threshold:
            matches.append((dist, candidate))
    matches.sort()
    top_pns = [c for _, c in matches[:5]]
    if not top_pns:
        return []
    # BUG-5: substituído N+1 get() individuais por um único filter com select_related.
    parts_by_pn = {
        p.part_number: p
        for p in KnownPart.objects
            .filter(part_number__in=top_pns, confidence__in=_SUGGESTION_CONFIDENCE, review_status="approved")
            .select_related("brand", "family")
    }
    return [parts_by_pn[c] for _, c in matches[:5] if c in parts_by_pn]


def _prefix_candidates(pn: str, min_prefix_len: int = 7) -> list:
    """Retorna KnownParts cujo part_number começa com o PN digitado.

    Cobre o caso de PN incompleto: o operador para de digitar antes do sufixo
    (ex: H5TQ2G83 → H5TQ2G83CFR, KMQ3100 → KMQ310006B-A).

    Diferente de _fuzzy_candidates: não compara por distância de edição —
    simplesmente filtra `part_number__startswith=pn`. Isso captura qualquer
    sufixo sem custo de edição alto demais (H5TQ2G83 vs H5TQ2G83CFR: diff=3,
    acima do threshold=2 do fuzzy, então o fuzzy nunca os capturaria).

    min_prefix_len evita retornar ruído para prefixos muito curtos (< 7 chars).
    Restrito a _SUGGESTION_CONFIDENCE (confirmed/manual/distributor): PNs com registro no banco.
    Retorna lista de KnownPart objects (mesmo padrão que _fuzzy_candidates).

    ⚠ ORDENAÇÃO É POR RELEVÂNCIA, NUNCA ALFABÉTICA (bug de bancada 2026-08-24).
    Até esta data era ``.order_by("part_number")[:5]`` — alfabético e cortado em 5.
    Isso não é "ranking ruim", é AUSÊNCIA de ranking: para ``K4B4G16`` existem 12
    variantes aprovadas e as 5 primeiras letras de revisão (B, D…) enchiam a lista
    inteira, então TODA a linhagem ``46E`` — a revisão que o operador tinha na mão —
    era invisível, sempre, e **em silêncio**. Consequência real: o operador conclui
    que o chip não está no catálogo e DESCARTA material bom.

    Agora ordena por ``(comprimento, alfabético)``: a completude mais CURTA vem
    primeiro porque é a mais próxima do que foi digitado. Na prática isso mostra as
    revisões distintas (``…46B``, ``…46D``, ``…46E``, ``…46Q``) antes das variantes
    longas de grade/embalagem de uma revisão só — que é exatamente a decisão que o
    operador precisa tomar primeiro. O corte sobe de 5 para ``_MAX_SUGESTOES``, alto
    o bastante para ser "todos" na prática; o template rola.
    """
    if len(pn) < min_prefix_len:
        return []
    return list(
        KnownPart.objects
        .filter(
            confidence__in=_SUGGESTION_CONFIDENCE,
            review_status="approved",
            part_number__startswith=pn,
        )
        .exclude(part_number=pn)
        .select_related("brand", "family")
        .order_by(Length("part_number"), "part_number")[:_MAX_SUGESTOES]
    )


def _combined_suggestions(pn: str) -> list:
    """Combina sugestões de prefixo (PN incompleto) e fuzzy visual (typo).

    Prefixo vem primeiro — certeza maior, pois o digitado é literalmente o
    início do PN completo. Fuzzy completa a lista com confusões de caracteres.
    Retorna lista de strings (part_numbers), sem duplicatas, máx. `_MAX_SUGESTOES`.
    ⚠ O prefixo vem inteiro ANTES do fuzzy — com o teto antigo de 5, um PN base com
    5+ variantes deixava o fuzzy com ZERO vagas (dois cortes em série).

    Exemplos:
        H5TQ2G83    → [H5TQ2G83CFR, ...]  (prefixo: faltou o sufixo)
        D9SGO       → [D9SGQ, D9SG0, ...]  (fuzzy visual: O↔Q, O↔0)
        KMQ3100068  → [KMQ310006B, ...]    (fuzzy visual: 8↔B)
    """
    prefix = _prefix_candidates(pn)
    fuzzy  = _fuzzy_candidates(pn)
    seen: set = set()
    merged: list = []
    for s in prefix:
        if s.part_number not in seen:
            seen.add(s.part_number)
            merged.append(s.part_number)
    for s in fuzzy:
        if s.part_number not in seen:
            seen.add(s.part_number)
            merged.append(s.part_number)
    return merged[:_MAX_SUGESTOES]


def _fuzzy_fbga_candidates(pn: str, threshold: int = 2) -> list:
    """Retorna códigos FBGA parecidos — ordena por distância visual (confusões comuns primeiro).

    Diferente de _fuzzy_candidates (que busca por part_number), esta função
    busca pelo campo fbga_code — necessário porque o operador digitou o código
    gravado a laser (ex: D9SGO) e queremos sugerir outros FBGAs próximos
    (ex: D9SGQ), não os PNs completos Micron (ex: MT52L...).

    Usa _visual_edit_distance: D9SGQ (O→Q, custo 0.1) ordena antes de D9SGB
    (O→B, custo 1.0), mesmo que ambos tenham Levenshtein inteiro = 1.

    Retorna lista de strings (os códigos FBGA), não objetos KnownPart.
    """
    all_fbga = (
        KnownPart.objects
        .filter(confidence__in=_SUGGESTION_CONFIDENCE, review_status="approved")
        .exclude(fbga_code__isnull=True)
        .exclude(fbga_code="")
        .values_list("fbga_code", flat=True)
    )
    matches = []
    for candidate in all_fbga:
        if abs(len(candidate) - len(pn)) > threshold:
            continue
        dist = _visual_edit_distance(pn, candidate)
        if dist <= threshold:
            matches.append((dist, candidate))
    matches.sort()
    return [c for _, c in matches[:5]]


# ── Carimbo de edição do catálogo (cache POR VERSÃO) ──────────────────────────
#
# O cache do engine é keyed no `catalog_version` (chips/models.py::CatalogVersion).
# Quando a gramática muda (populate_*/admin), o carimbo sobe (sinais em apps.py) e
# cada worker do gunicorn recarrega o catálogo SOZINHO na leitura seguinte — sem
# reinício. (Antes: `lru_cache` sem argumento → a chave nunca mudava, e o servidor
# servia gramática velha até reiniciar — a antiga "regra de ouro #3".)

def _catalog_version() -> int:
    """Edição atual do catálogo. Fallback 0 se a tabela ainda não existe (durante
    o primeiro migrate / em testes antes da migração)."""
    try:
        from .models import CatalogVersion
        return CatalogVersion.current()
    except Exception:
        return 0


# ── Mapa de decodificação ──────────────────────────────────────────────────────
@lru_cache(maxsize=512)
def _decode_map_for_version(version: int, map_name: str) -> dict:
    rows = DecodeMap.objects.filter(map_name=map_name).values("char_key", "val_primary", "val_secondary")
    return {r["char_key"]: (r["val_primary"], r["val_secondary"]) for r in rows}


def _load_decode_map(map_name: str) -> dict:
    """Mapa de decodificação (cacheado por edição do catálogo)."""
    return _decode_map_for_version(_catalog_version(), map_name)


# ── Match de família ──────────────────────────────────────────────────────────
@lru_cache(maxsize=8)
def _families_for_version(version: int) -> list:
    """Famílias ativas, ordenadas por prioridade e comprimento (cache por versão)."""
    return list(
        ChipFamily.objects
        .filter(active=True)
        .annotate(prefix_len=Length("prefix"))
        .order_by("priority", "-prefix_len")
        .select_related("doc_page")
    )


def _get_all_families() -> list:
    """Todas as famílias ativas, ordenadas (cacheado por edição do catálogo)."""
    return _families_for_version(_catalog_version())


def _match_family(pn: str):
    """Retorna ChipFamily com o prefixo mais longo que bater no PN."""
    for fam in _get_all_families():
        if pn.startswith(fam.prefix):
            return fam
    return None


def clear_engine_cache():
    """Invalida os caches em memória do engine. (Hoje o carimbo `catalog_version`
    já auto-invalida em todos os workers; mantido para os populate_* existentes e
    para os testes.)"""
    _decode_map_for_version.cache_clear()
    _families_for_version.cache_clear()


# ── URL da documentação ────────────────────────────────────────────────────────

def _doc_url(family) -> str | None:
    """Retorna a URL da página de documentação ligada à família, se existir."""
    if family and family.doc_page_id:
        try:
            return family.doc_page.get_absolute_url()
        except Exception:
            pass
    return None


# ── EMCP_RAM_TYPES — decodificação de tipo RAM Samsung legacy ─────────────────
#
# ESCOPO: EXCLUSIVAMENTE famílias Samsung sem decode_gen_map configurado.
#         (Caminho 3 do bloco eMCP — ver comentário abaixo.)
#
# ISOLAMENTO GARANTIDO POR CÓDIGO: o engine só consulta este dicionário quando
# fam.decode_gen_map está vazio/None. Qualquer família de qualquer marca que
# tenha decode_gen_map configurado NUNCA chega aqui — mesmo que o lookup
# no mapa próprio falhe (Caminho 2 retorna mensagem neutra em vez disso).
#
# Letras: convenção Samsung — 3ª posição do PN (ex: KM[R]x1000B → R=LPDDR4/4X).
# Famílias modernas Samsung (KMG, KML, KMD…) têm decode_gen_map="SAM_EMCP_GEN"
# e portanto também não chegam aqui.
# V=LPDDR2 porque o único prefixo legacy sem decode_gen_map que usa V é o
# KMV (Samsung eMCP 2010-2013, LPDDR2) — não confundir com uMCP moderno.

EMCP_RAM_TYPES = {
    # LPDDR / LPDDR2 (legado)
    "J": "LPDDR (legado)",
    "Z": "LPDDR2 / LPDDR (?)",
    "K": "LPDDR2 (legado)",
    "Y": "LPDDR2",
    "V": "LPDDR2 (legado)",   # KMV antigo (2010-2013) — NÃO confundir com uMCP moderno
    # LPDDR3
    "Q": "LPDDR3",
    "F": "LPDDR3",
    "N": "LPDDR3",
    "G": "LPDDR3",
    # LPDDR4 / LPDDR4X
    # R = assinatura oficial Samsung para LPDDR4/LPDDR4X (série KMR, Galaxy A 2016-2019).
    # Confirmado via datasheets: KMRH60014A-B614 (A7 2017) = LPDDR4; KMRY60014A = LPDDR4.
    # A confusão anterior vinha do prefixo KMRP (KMRP6001AM, S5 Mini) que é LPDDR3 —
    # mas KMRP é uma sub-série legada; na codificação padrão KMR a 3ª letra R = LPDDR4.
    "R": "LPDDR4/4X",
    # S = LPDDR1 — letra de família KMS (legado 2012-2013, Galaxy Centura era).
    # NÃO confundir com SAM_EMCP_GEN['S']="LPDDR4X" (esse mapa é para famílias
    # com decode_gen_map configurado; EMCP_RAM_TYPES só é consultado quando
    # decode_gen_map está vazio — Caminho 3 do engine).
    "S": "LPDDR1",
    "D": "LPDDR4X",
    "E": "LPDDR4/4X",
    # LPDDR5
    "L": "LPDDR5",
}


# ── Regex de capacidade (usada em múltiplos lugares) ──────────────────────────
# T (terabyte) incluído a partir de 2026-06-26 para suportar UFS 1TB+ (Kioxia).
# (?:\.\d+)? incluído em 2026-06-27 para suportar capacidades decimais (ex.: "1.5GB").
# Sem isso, re.search("(\d+)\s*([TGMK])B", "1.5GB") casa "5GB" → retorna 5.0
# em vez de 1.5, fazendo chips abaixo do threshold serem marcados RENTÁVEL.
# Chip revelador: K4E2E304EA (LPDDR3 1.5GB Samsung) → extract_gib retornava 5.0.
_CAP_RE = re.compile(r"(\d+(?:\.\d+)?)\s*([TGMK])B", re.I)

# ── Regex de detecção de código FBGA ─────────────────────────────────────────
# Padrão Micron: 5 caracteres alfanuméricos, 2º char numérico.
# DRAM mobile (LPDDR3/4/4X): D9XXX  ex: D9VFC, D9TBH, D9WFJ, D9SHD
# NAND / flash:               D8XXX  ex: D8TXF, D8WXW
# eMCP / LPDDR / eMMC / UFS:  JWB11, JY106, JY938, etc. (duas letras no início)
#
# Padrão ampliado: qualquer 5 chars alfanuméricos começando com letra maiúscula.
# Critério de não-conflito com PNs reais: PNs têm 8+ chars (MT53B..., MTFC...).
_FBGA_RE = re.compile(r'^[A-Z][A-Z0-9]{4}$')

# ── Regex para geração LPDDR / DDR (usada em assess_profitability) ────────────
_LPDDR_GEN_RE = re.compile(r'LPDDR(\d+)?', re.I)
_DDR_GEN_RE   = re.compile(r'(?<![A-Z])DDR(\d+)?', re.I)  # DDR mas não LPDDR
# Nota: _DDR_GEN_RE é usado com findall() para capturar TODAS as ocorrências
# (ex: "DDR DDR3/DDR3L" → [gen1, gen3, gen3]) e retornar o máximo.
# search() pegaria apenas o "DDR" genérico do chip_type e devolveria geração 1.

# Gigabits (case-sensitive: "Gb" ≠ "GB") — para densidade DRAM ex: "8Gb = 1GB por die"
_GBIT_RE = re.compile(r'(\d+(?:\.\d+)?)\s*Gb\b')


def _clean(s: str) -> str:
    """Normaliza espaços internos e trim.

    Garante que strings vindas do banco (às vezes com espaços duplos,
    ex: 'eMMC   8GB', 'LPDDR2  1GB') fiquem legíveis na UI.
    """
    return " ".join(str(s or "").split())


# ── Resultado base da família ──────────────────────────────────────────────────

def _result_from_family(pn: str, fam) -> dict:
    """Decodifica o PN usando as regras da família. Retorna resultado parcial."""
    # BUG-4: json.loads defensivo — JSON inválido no admin não crasha o engine.
    # 2026-08-15: nível DEBUG de propósito. O `load_brands` grava o `reasoning`
    # do yaml como TEXTO LIVRE (a fonte Tier-1 da regra, p/ humanos) — não é
    # erro, é o formato normal das famílias yaml-nativas (M15T, SDIN, SDAD…).
    # Em WARNING isso inundava o log de prod a cada classify dessas famílias
    # (visto ao vivo na virada da T7). O resultado segue [] como sempre —
    # comportamento idêntico, só sem o alarme falso.
    try:
        _reasoning = json.loads(fam.reasoning) if fam.reasoning else []
    except (json.JSONDecodeError, TypeError):
        logger.debug("ChipFamily.reasoning não-JSON (texto livre do yaml) em prefix=%s", fam.prefix)
        _reasoning = []

    r = {
        "pn":            pn,
        "known":         True,
        "known_exact":   False,
        "chip_type":     fam.chip_type,
        "subtype":       fam.subtype,
        "interface":     fam.interface,
        # Largura: o valor FIXO da família (quando ela tem um só). Pode ser
        # sobrescrito abaixo pela gramática e, no merge, pelo registro.
        "bus_width":       fam.bus_width,
        "bus_width_source": "familia" if fam.bus_width else "",
        "family_prefix": fam.prefix,
        "brand":         fam.brand.name,
        "is_emcp":       fam.is_emcp,
        "tip":           fam.tip or "",
        "reasoning":     _reasoning,
        "doc_url":       _doc_url(fam),
        "capacity":      None,
        "dram_density":  None,
        "emcp_ram":      None,
        "emcp_nand":     None,
        "emcp_device":   None,
        "emcp_source":   None,
        "device":        None,
        "confidence":         "estimated",
        "source_url":         None,
        "from_web":           False,
        "suffix_note":        None,
        "fuzzy_suggestions":  [],
        "classification_source": "gramática",
        # Família sem documentação pública verificável (ex: H28M).
        # True ativa banner de contribuição na UI.
        "family_undocumented": not getattr(fam, "is_documented", True),
    }

    # ── Geração / tipo RAM (decode_gen_map) ──────────────────────────────────
    # Funciona tanto para eMMC (geração: "eMMC 5.1") quanto para eMCP.
    # Para Samsung eMCP: chave de 1 char → tipo RAM (ex: "R"→"LPDDR4/4X").
    # Para SK Hynix eMCP: chave de 2 chars → RAM completa (ex: "AC"→"LPDDR3 4GB").
    # decode_gen_len controla o comprimento da chave (padrão=1 para compat Samsung).
    _decoded_gen = None
    if fam.decode_gen_pos is not None and fam.decode_gen_map:
        gen_map = _load_decode_map(fam.decode_gen_map)
        pos     = fam.decode_gen_pos
        gen_len = (fam.decode_gen_len or 1)
        if len(pn) >= pos + gen_len:
            entry = gen_map.get(pn[pos:pos + gen_len])
            if entry:
                _decoded_gen = entry[0]  # ex: "LPDDR4/4X", "eMMC 5.1", "LPDDR3 4GB"
                if not fam.is_emcp:
                    r["interface"] = _decoded_gen  # eMMC/UFS: seta interface direto

    # ── LARGURA DE BARRAMENTO decodificada do PN (2026-09) ───────────────────
    # A "válvula de escape" da largura, igual à densidade: o BANCO (datasheet)
    # vence, a gramática cobre a cauda longa em LEITURA. Genérico, zero `if` por
    # marca — quem diz a posição e o mapa é o yaml da família.
    #
    # ⚠ SÓ família PROVADA pelo coletor declara `decode_width_*`: >=5 acordos
    # independentes, 0 divergências, >=2 larguras distintas. A regra posicional
    # ACERTA quase sempre e erra em família específica — o K4N da Samsung
    # decodifica x16 e o datasheet diz x32. Sem a barra, a regra concordaria
    # consigo mesma e ninguém perceberia (HANDOFF §3, circularidade).
    #
    # ⚠ E isto NUNCA volta para o catálogo: o resultado carrega
    # `bus_width_source='gramatica'` justamente para que o backfill, o
    # `bless_base` e a aprovação de pendência saibam recusá-lo.
    if fam.decode_width_pos is not None and fam.decode_width_map:
        w_map = _load_decode_map(fam.decode_width_map)
        w_pos = fam.decode_width_pos
        w_len = (fam.decode_width_len or 1)
        if len(pn) >= w_pos + w_len:
            entry = w_map.get(pn[w_pos:w_pos + w_len])
            if entry and is_bus_width(entry[0]):
                r["bus_width"] = entry[0].strip().lower()
                r["bus_width_source"] = "gramatica"

    # ── Capacidade eMMC / UFS / NAND (não-eMCP) ──────────────────────────────
    if fam.decode_cap_pos is not None and fam.decode_cap_map and not fam.is_emcp:
        cap_map = _load_decode_map(fam.decode_cap_map)
        pos = fam.decode_cap_pos
        cap_len = fam.decode_cap_len if fam.decode_cap_len and fam.decode_cap_len > 1 else 1
        if len(pn) >= pos + cap_len:
            key = pn[pos:pos + cap_len]
            entry = cap_map.get(key)
            if entry:
                r["capacity"] = entry[0]

    # ── eMCP / uMCP: capacidade dual via mapa ─────────────────────────────────
    # Cada marca tem seus próprios mapas — o engine nunca mistura dados entre marcas.
    #
    # NAND: decode_cap_map + decode_cap_len → val_primary = capacidade NAND
    # RAM:  decode_gen_map + decode_gen_len → val_primary = tipo+capacidade RAM
    #       (ou val_secondary do NAND map para padrão Samsung com chave única)
    #
    # Fallback EMCP_RAM_TYPES (Samsung legacy) só é ativado quando
    # fam.decode_gen_map está vazio — garantido por código, ver bloco abaixo.
    if fam.is_emcp:
        _nand_cap = None
        _ram_cap  = None

        if fam.decode_cap_pos is not None and fam.decode_cap_map:
            cap_map = _load_decode_map(fam.decode_cap_map)
            pos = fam.decode_cap_pos
            cap_len = fam.decode_cap_len if fam.decode_cap_len and fam.decode_cap_len > 1 else 1
            if len(pn) >= pos + cap_len:
                key = pn[pos:pos + cap_len]
                entry = cap_map.get(key)
                if entry:
                    _nand_cap = entry[0] or None   # ex: "64GB"
                    _ram_cap  = entry[1] or None   # ex: "4GB"

        # Tipo RAM — três caminhos mutuamente exclusivos:
        #
        # Caminho 1 — decode_gen_map configurado E chave encontrada
        #   Qualquer marca que tenha decode_gen_map usa seu próprio mapa.
        #   Resultado: o que o mapa retornar (ex: "LPDDR4/4X", "LPDDR3 4GB").
        #
        # Caminho 2 — decode_gen_map configurado MAS chave ausente do mapa
        #   A família tem mapa próprio mas o código desse PN ainda não foi catalogado.
        #   Extrai o tipo LPDDR do subtype como melhor esforço e sinaliza ao operador.
        #   NUNCA consulta EMCP_RAM_TYPES — esse dicionário é exclusivo Samsung.
        #
        # Caminho 3 — decode_gen_map NÃO configurado (famílias Samsung legacy)
        #   Decodifica pela 3ª letra do PN (convenção exclusiva Samsung: KMR→R=LPDDR4/4X).
        #   EMCP_RAM_TYPES só é acessado aqui — nunca para outras marcas.
        if _decoded_gen:
            # Caminho 1: mapa próprio retornou resultado (qualquer marca)
            ram_type = _decoded_gen
        elif fam.decode_gen_map:
            # Caminho 2: família tem mapa próprio, código ainda não catalogado.
            # Extrai tipo LPDDR do subtype (ex: "eMCP LPDDR3" → "LPDDR3").
            m = re.search(r'LPDDR[\dX/]+', fam.subtype or '')
            ram_type = (
                f"{m.group(0)} (código não mapeado — atualizar populate)"
                if m else "RAM não mapeada — consultar datasheet"
            )
        else:
            # Caminho 3: RAM pela 3ª letra do PN — convenção EXCLUSIVA Samsung
            # (EMCP_RAM_TYPES é o dict da nomenclatura KMx). O gate REAL é a MARCA, não só
            # "decode_gen_map vazio": uma família eMCP de OUTRA marca sem decode_gen_map
            # (Toshiba TYC/TYD, SanDisk SDEM, Kingston EMCP…) NÃO segue a convenção Samsung —
            # a 3ª letra dela colidia com o dict e sobrescrevia o subtype REAL (ex.: TYD 'D'
            # → "LPDDR4X" num chip LPDDR3). Gate por marca (fix 2026-07-15).
            ram_char = pn[2] if len(pn) > 2 else "?"
            _is_samsung = (getattr(fam.brand, "name", "") or "").strip().lower() == "samsung"
            if not _is_samsung:
                # Qualquer OUTRA marca sem decode_gen_map: a 3ª letra NÃO é código Samsung.
                # Extrai a geração do próprio subtype. Fallback SEGURO quando o subtype não
                # traz geração (ex.: SanDisk SDAD, subtype vazio): placeholder que cai em
                # INDETERMINADO — NUNCA bare "LPDDR", que a rentabilidade lê como LPDDR1 e
                # mandaria ao descarte um chip de geração DESCONHECIDA (2026-07-15).
                m = re.search(r'LPDDR[\dX/]+', fam.subtype or '')
                ram_type = m.group(0) if m else "RAM não mapeada — consultar datasheet"
            elif ram_char.isdigit():
                # Família NUMÉRICA Samsung (KM4/KM8/KM5…): o dígito é parte do prefixo, não
                # letra de geração. Extrai do subtype (comportamento ORIGINAL preservado).
                m = re.search(r'LPDDR[\dX/]+', fam.subtype or '')
                ram_type = m.group(0) if m else "LPDDR"
            else:
                # Samsung legacy sem mapa (KMV/KML/KMS/KAT…): a letra É a geração (dict Samsung).
                ram_type = EMCP_RAM_TYPES.get(ram_char, f"tipo '{ram_char}' — consultar datasheet")

        # Versão NAND eMMC/UFS: usa a parte ANTES do "+" da interface.
        # fam.interface para eMCP SK Hynix contém a string combinada (ex: "eMMC 5.1 + LPDDR4X").
        # Para emcp_nand só queremos a parte NAND — "eMMC 5.1" ou "UFS 2.1".
        # BUG-7 FIX: sem o split, emcp_nand ficava "eMMC 5.1 + LPDDR4X 128GB" (LPDDR vaza no campo NAND).
        nand_version = (fam.interface or "eMMC").split("+")[0].strip()

        # Monta strings finais
        if _nand_cap:
            r["emcp_nand"] = f"{nand_version} {_nand_cap}".strip()
        else:
            # Decode incompleto: tipo sem capacidade numérica.
            # Label explícito para o operador não confundir com dado real —
            # "eMMC 5.0" sem GB é INDISTINGUÍVEL de "eMMC 5.0 64GB" no estoque.
            # Adicionar mais entradas ao decode map (populate_micron_mcp --overwrite)
            # ou enriquecer via fill_capacity_from_micron_api para resolver.
            r["emcp_nand"] = f"{nand_version} ⚠ cap. não mapeada"

        if _ram_cap:
            r["emcp_ram"] = f"{ram_type} {_ram_cap}".strip()
        elif _CAP_RE.search(ram_type):
            # BUG-7 FIX: gen map SK Hynix já embute capacidade no val_primary
            # (ex: HYX_LPDDR4X_RAM_CAP: "AE" → "LPDDR4X 6GB").
            # Como _ram_cap vem do val_secondary (vazio nesses mapas), caia no else
            # e adicionava "⚠ cap. não mapeada" a um string que já tinha a capacidade.
            r["emcp_ram"] = ram_type
        else:
            r["emcp_ram"] = f"{ram_type} ⚠ cap. não mapeada"

        # Considera decode completo se:
        #   - NAND via decode_cap_map E RAM via val_secondary (padrão Samsung), OU
        #   - NAND via decode_cap_map E RAM via decode_gen_map com capacidade embutida
        #     (padrão SK Hynix: "LPDDR3 4GB" vem do gen map, _ram_cap é None).
        _ram_from_gen = _decoded_gen and bool(_CAP_RE.search(_decoded_gen))
        r["emcp_source"] = "gramática" if (_nand_cap and (_ram_cap or _ram_from_gen)) else "parcial (gramática)"

        # interface já está codificada em emcp_nand (ex: "eMMC 5.1 64GB").
        # Exibi-la separadamente causaria redundância/confusão na UI ("Interface: LPDDR+eMMC").
        r["interface"] = ""

        # Sincroniza `subtype` com o tipo RAM decodificado pelo gen map (Caminho 1).
        # Sem isso, subtype fica com o default da família (ex: "LPDDR3" para MT29TZZZ),
        # enquanto emcp_ram já contém o tipo correto (ex: "LPDDR2 1GB"). Necessário
        # para MT29TZZZ Gen A onde o tipo varia por PN (dígito→LPDDR2, letra→LPDDR3+).
        # Só sincroniza quando _decoded_gen é tipo limpo (sem capacidade embutida) para
        # não tornar subtype = "LPDDR4X 6GB" (SK Hynix embute capacidade no gen map).
        if _decoded_gen and not _CAP_RE.search(_decoded_gen):
            r["subtype"] = _decoded_gen

    # ── Densidade DRAM ───────────────────────────────────────────────────────
    # Modo escolhido por ChipFamily.decode_density_type (DADO, por família — mesma
    # filosofia do resto do decode: lógica genérica no engine, config no populate):
    #   'pc' / 'mobile' → lookup posicional num DecodeMap (DRAM_PC / DRAM_MOBILE);
    #   'micron'        → FÓRMULA depth×width (nomenclatura JEDEC da Micron).
    # Adicionar um modo aqui (uma vez) cobre uma família/marca inteira sem código
    # novo por marca.
    if fam.decode_density_type and not fam.is_emcp:
        dtype = fam.decode_density_type
        if dtype in ("pc", "mobile"):
            density_map = _load_decode_map("DRAM_PC" if dtype == "pc" else "DRAM_MOBILE")
            if dtype == "pc" and len(pn) >= 5:
                code = pn[3:5]
                entry = density_map.get(code)
                if entry and entry[0]:
                    conf = "✓" if code in ("4G", "8G", "16", "32", "64") else "~"
                    r["dram_density"] = f"{entry[0]} = {entry[1]} por die [{conf}]"
                else:
                    r["dram_density"] = f"Código '{code}' não mapeado — consultar datasheet"
            elif dtype == "mobile" and len(pn) >= 4:
                code = pn[3]
                entry = density_map.get(code)
                if entry and entry[0]:
                    conf = "✓" if code in ("4", "8", "G", "H") else "~"
                    r["dram_density"] = f"{entry[0]} = {entry[1]} por die [{conf}]"
                else:
                    r["dram_density"] = f"Código '{code}' não mapeado — consultar datasheet"
        elif dtype == "micron":
            # FÓRMULA (Micron LPDDR/DDR MT4x/MT5x/MT6x): o bloco
            # [profundidade][unidade M|G][largura] após o prefixo dá a densidade
            # TOTAL do dispositivo = profundidade × largura. Capacidade do pacote
            # = total ÷ 8. ⚠ O sufixo D{N} (dies/canais) NÃO multiplica — o total já
            # é depth×width (datasheet Micron: MT53E768M32D4 = 24Gb total = 3GB, nunca
            # 96Gb/12GB). Mesma conta de fix_micron_capacity e MICRON.md, agora no
            # classify() — cobre toda a cauda MT5x de uma vez, sem script offline.
            mm = re.match(r"^MT\d{2}[A-Z]+?(\d+)([MG])(\d+)", pn)
            if mm:
                rows, unit, bus = int(mm.group(1)), mm.group(2).upper(), int(mm.group(3))
                total_gbit = rows * (1024 if unit == "G" else 1) * bus // 1024
                gb = total_gbit / 8
                if gb >= 1:
                    r["capacity"] = f"{int(gb)}GB" if gb == int(gb) else f"{gb:.1f}GB"
                else:
                    r["capacity"] = f"{int(round(gb * 1024))}MB"
                r["dram_density"] = f"{total_gbit}Gb total [✓]"

    # ── Densidade DERIVADA (raiz do bug lote 40, 2026-07-11) ─────────────────
    # Família DDR-kind SEM decode de densidade próprio (SK Hynix, Nanya,
    # PieceMakers, Micron MT40A/MT41K, Samsung K4D/J/N/R/Z, GigaDevice GDQ):
    # o cap_map grava BYTES POR DIE no capacity ('256MB'). A densidade é a
    # MESMA informação em outra unidade (MB × 8 ÷ 1024 = Gb), então derivamos
    # aqui — UMA vez, para todas as marcas — em vez de operar cada yaml (as
    # posições de PN variam por marca; o decode 'pc' fixo em pn[3:5] não
    # serve pra elas — foi por isso que nasceram com cap_map). Guarda: dentro
    # de DENSITY_KINDS o capacity é PER-DIE por convenção (§6), então além de
    # 'NNNMB' e Gbit pelado ('2G'/'2Gb') aceitamos 'NGB' per-die (GB×8=Gb —
    # caso H5AN, lote 042: 8G→'1GB'→8Gb; o tip do yaml valida AG=2GB=16Gb).
    # Fora deste escopo 'GB' segue sendo PACOTE e nunca vira densidade.
    if not r.get("dram_density") and not fam.is_emcp and r.get("capacity"):
        _kind = label_kind(canonical_chip_type(r.get("chip_type") or "",
                                               r.get("subtype") or ""))
        if _kind in DENSITY_KINDS:
            _cap = str(r["capacity"]).strip()
            _m = RX_DIE_MB.match(_cap)
            if _m:
                _g = float(_m.group(1)) * 8 / 1024
                r["dram_density"] = f"{_g:g}Gb = {_cap} por die [✓]"
            else:
                _m = RX_DIE_GB.match(_cap)
                if _m:
                    _g = float(_m.group(1)) * 8
                    r["dram_density"] = f"{_g:g}Gb = {_cap} por die [✓]"
                else:
                    _m = RX_DENSITY_BARE.match(_cap)
                    if _m:
                        r["dram_density"] = f"{_m.group(1)}Gb por die [✓]"

    # ── Sufixo ───────────────────────────────────────────────────────────────
    if fam.suffix_rules:
        try:
            sfx = json.loads(fam.suffix_rules)
        except (json.JSONDecodeError, TypeError):
            logger.warning("JSON inválido em ChipFamily.suffix_rules para prefix=%s", fam.prefix)
            sfx = {}
        for s, data in sfx.items():
            if pn.endswith(s):
                r["suffix_note"] = data.get("note", "")
                break
        else:
            r["suffix_note"] = f"Sufixo não mapeado — verificar: {list(sfx.keys())}"

    return r


def _known_dram_density(known):
    """`dram_density` a partir do `density_gbit` do KnownPart (ou None).

    Fonte única da expressão usada pelos TRÊS caminhos que servem um KnownPart
    (com família, e os dois sem-família de `_classify_impl`). Sem isto, chip
    confirmado sem família nunca exibia densidade mesmo com `density_gbit`
    preenchido (metade Nanya do bug do lote 40, 2026-07-11)."""
    if not known.density_gbit:
        return None
    return (f"{known.density_gbit} = {known.density_gb} por die [✓]"
            if known.density_gb else f"{known.density_gbit} por die [✓]")


def _result_from_known(pn: str, known, fam) -> dict:
    """
    Sobrepõe resultado da família com dados do KnownPart.

    Prioridade:
      - confirmed / manual / distributor → DB sempre vence (verificado por humano)
      - ai_* / estimated + gramática completa → gramática vence
        (corrigir o gabarito corrige o resultado imediatamente, sem re-enriquecer)
      - gramática incompleta → DB complementa
    """
    r = _result_from_family(pn, fam)

    # Verifica se a gramática produziu resultado completo (decode posicional total)
    grammar_emcp_ok = fam.is_emcp and bool(
        _CAP_RE.search(str(r.get("emcp_ram")  or "")) and
        _CAP_RE.search(str(r.get("emcp_nand") or ""))
    )
    grammar_cap_ok = (not fam.is_emcp) and bool(
        _CAP_RE.search(str(r.get("capacity") or r.get("dram_density") or ""))
    )
    grammar_complete = grammar_emcp_ok or grammar_cap_ok

    # Entradas verificadas por humano sempre vencem a gramática.
    # ATENÇÃO: "distributor" foi removido daqui intencionalmente.
    # Dados de distribuidor (wolfchip, censtry, aliexpress, etc.) são raspados
    # por robôs e frequentemente contêm erros de capacidade RAM. A gramática
    # interna (baseada na codificação oficial Samsung) é mais confiável que
    # qualquer catálogo de atacadista. Distribuidor só complementa quando a
    # gramática está incompleta (cap_key ausente do mapa).
    human_verified = known.confidence in ("confirmed", "manual")

    # Gramática vence DB para campos técnicos quando: resultado completo + não verificado
    grammar_wins = grammar_complete and not human_verified

    if fam.is_emcp:
        if grammar_wins:
            # Gramática completa: usa resultado integral (RAM type + capacidade).
            r["emcp_source"] = r.get("emcp_source", "gramática")
        else:
            # Gramática incompleta: DB complementa campos faltantes.
            #
            # Tipo RAM quando decode_gen_map está configurado:
            #   - Não verificado por humano (ai_*, estimated, distributor):
            #       Tipo da gramática prevalece sobre o DB — distribuidores frequentemente
            #       têm tipos desatualizados (ex: "LPDDR3" para chip LPDDR4X).
            #   - Verificado por humano (confirmed / manual):
            #       DB é autoridade total — tipo E capacidade do DB são usados.
            #       A gramática pode estar errada para exceções de família
            #       (ex: KMR310001M = LPDDR3, mas R no SAM_EMCP_GEN → LPDDR4/4X).
            grammar_ram = r.get("emcp_ram") or ""
            if fam.decode_gen_map and grammar_ram and not _CAP_RE.search(grammar_ram) and not human_verified:
                # Gramática tem o TIPO mas não a capacidade (cap_key ausente do mapa).
                # Complementa com a capacidade que o DB já tem.
                # Só aplicado quando não verificado por humano: se confidence=confirmed,
                # o DB tem tipo E capacidade corretos — usamos o DB inteiro (cai no else abaixo).
                db_ram = _clean(known.emcp_ram) or ""
                cap_match = _CAP_RE.search(db_ram)
                if cap_match:
                    r["emcp_ram"]    = f"{grammar_ram} {cap_match.group(0)}"
                    r["emcp_source"] = "gramática+db"
                else:
                    # DB também não tem capacidade — deixa o tipo parcial
                    r["emcp_source"] = "gramática (cap. não mapeada)"
            else:
                # DB vence na capacidade.
                #
                # Quando NÃO verificado por humano (ai_*, estimated, distributor):
                #   O TIPO RAM é definido pelo decode_gen_map da família — distribuidores
                #   e IA frequentemente têm o tipo errado (ex: "LPDDR3" para chip LPDDR4X).
                #   Neste caso, combinamos o tipo da gramática com a capacidade do DB.
                #
                # Quando verificado por humano (confirmed / manual):
                #   O DB é totalmente confiável — não sobrescrever tipo nem capacidade.
                #   Ex: KMR310001M tem confidence=confirmed com LPDDR3 2GB no banco.
                #   A gramática diz LPDDR4/4X 1GB (errado — exceção de família).
                #   Forçar grammar_type aqui produziria "LPDDR4/4X 2GB" — tipo incorreto.
                db_ram = _clean(known.emcp_ram) or ""
                if fam.decode_gen_map and grammar_ram and not human_verified:
                    # Não-humano: tipo da gramática corrige o DB (proteção contra dados de distribuidor)
                    grammar_type = grammar_ram.split()[0]   # ex: "LPDDR4X"
                    cap_match    = _CAP_RE.search(db_ram)
                    if cap_match and grammar_type:
                        r["emcp_ram"] = f"{grammar_type} {cap_match.group(0)}"
                    else:
                        r["emcp_ram"] = db_ram or r["emcp_ram"]
                else:
                    # Humano-verificado (confirmed/manual): DB é autoridade quando tem capacidade.
                    #
                    # BUG-6 FIX: Se DB tem apenas tipo sem capacidade (ex: "LPDDR3") mas a gramática
                    # decodificou tipo+capacidade (ex: "LPDDR2 1GB"), usa a gramática.
                    # Cenário típico: chip confirmado via enrich_micron_fbga antes da chave "8D5"
                    # existir no MIC_MCP_CAP. O DB ficou com "LPDDR3" (incompleto) + tipo errado.
                    # Após populate_micron_mcp --overwrite, a gramática produz o resultado correto
                    # mas o DB "confirmado" impedia o override. Esta regra corrige isso.
                    if db_ram and _CAP_RE.search(db_ram):
                        # DB tem tipo E capacidade → DB é autoridade (ex: KMR310001M LPDDR3 2GB)
                        r["emcp_ram"] = db_ram
                    # else: DB vazio ou sem capacidade → mantém valor da gramática (já em r["emcp_ram"])
                r["emcp_source"] = known.confidence

            # NAND: a interface física (UFS vs eMMC) é definida pela família,
            # não pelo banco de dados. Distribuidores frequentemente preenchem
            # "eMMC" para chips uMCP UFS por copy-paste de catálogo genérico.
            db_nand   = _clean(known.emcp_nand) or ""
            _gram_nand = r.get("emcp_nand") or ""
            if db_nand:
                if fam.interface and "UFS" in fam.interface and "eMMC" in db_nand:
                    # BUG-2: Família é UFS mas DB diz "eMMC" → corrige o rótulo
                    # preservando apenas a capacidade numérica.
                    # Antes: db_nand.replace("eMMC", fam.interface.split()[0])
                    #   → perdia a versão ("UFS 3.1" virava "UFS") ou gerava
                    #   versão errada ("UFS 5.1 32GB" quando DB tinha "eMMC 5.1 32GB").
                    # Agora: extrai o número de capacidade e reconstrói com interface completa.
                    _nand_cap_match = _CAP_RE.search(db_nand)
                    # BUG-7 FIX: fam.interface pode conter "+ LPDDR4X" (ex: "UFS 2.1 + LPDDR4X").
                    # Para emcp_nand usar apenas a parte UFS/eMMC antes do "+".
                    _nand_iface = (fam.interface or "").split("+")[0].strip() or (fam.interface or "UFS")
                    if _nand_cap_match:
                        r["emcp_nand"] = f"{_nand_iface} {_nand_cap_match.group(0)}"
                    else:
                        r["emcp_nand"] = _nand_iface  # sem capacidade: ao menos corrige interface
                elif not _CAP_RE.search(db_nand) and _CAP_RE.search(_gram_nand):
                    # BUG-6: DB tem NAND sem número de capacidade (ex: "eMMC 5.0") mas gramática
                    # decodificou a capacidade (ex: "eMMC 5.0 8GB"). Manter gramática.
                    # Ocorre após populate --overwrite preencher chave antes inexistente (ex: "8D5").
                    pass  # mantém _gram_nand que já está em r["emcp_nand"]
                else:
                    r["emcp_nand"] = db_nand
            # (se db_nand vazio, mantém o valor da gramática)

        # ── BUG-3: Micron MCP — interface correta via source_url ────────────
        #
        # PROBLEMA: A família MT29VZZZ tem chip_type="eMCP" e interface="eMMC 5.1"
        # como padrão, mas a família cobre DOIS tipos de chips fisicamente distintos:
        #   - emmc-based-mcp → eMCP: NAND eMMC + LPDDR4 RAM (bancada eMMC)
        #   - ufs-based-mcp  → uMCP: NAND UFS  + LPDDR4 RAM (bancada UFS)
        #
        # Usar o chip UFS no programador eMMC causa dano permanente ao hardware.
        #
        # SOLUÇÃO: A API FBGA da Micron classifica cada chip na URL do produto:
        #   "...multichip-packages/ufs-based-mcp/..."  → uMCP / UFS 2.2
        #   "...multichip-packages/emmc-based-mcp/..." → eMCP / eMMC 5.1
        #
        # Quando source_url indica UFS mas emcp_nand foi montado como "eMMC 5.1 xxGB"
        # (pela gramática usando fam.interface="eMMC 5.1"), corrigimos aqui.
        # Mesma lógica para emmc-based-mcp quando a família for uMCP (ex: MT30AZZZ
        # com algumas variantes eMMC futuras).
        #
        # Prioridade: source_url da API Micron > fam.interface > gramática.
        # Aplica-se APENAS a chips com source_url da API Micron (confidence=confirmed
        # via enrich_micron_fbga). Não afeta chips sem source_url ou de outras fontes.
        if known.source_url:
            _src = known.source_url
            if "ufs-based-mcp" in _src:
                # source_url confirma: é chip UFS-based (uMCP)
                _nand_str = r.get("emcp_nand") or ""
                if "eMMC" in _nand_str:
                    # Gramática/família disse eMMC mas Micron diz UFS — corrige
                    _cap_m = _CAP_RE.search(_nand_str)
                    _cap_s = f" {_cap_m.group(0)}" if _cap_m else ""
                    r["emcp_nand"] = f"UFS 2.2{_cap_s}"
                r["chip_type"] = "uMCP"
                r["is_emcp"]   = True   # continua sendo chip composto (NAND+RAM)
            elif "emmc-based-mcp" in _src:
                # source_url confirma: é chip eMMC-based (eMCP)
                _nand_str = r.get("emcp_nand") or ""
                if "UFS" in _nand_str:
                    # Família disse UFS mas Micron diz eMMC — corrige
                    _cap_m = _CAP_RE.search(_nand_str)
                    _cap_s = f" {_cap_m.group(0)}" if _cap_m else ""
                    r["emcp_nand"] = f"eMMC 5.1{_cap_s}"
                r["chip_type"] = "eMCP"
                r["is_emcp"]   = True

        r["emcp_device"] = known.device or None
        r["source_url"]  = known.source_url
    else:
        if not grammar_wins:
            if known.capacity:
                r["capacity"] = _clean(known.capacity)
            _dd = _known_dram_density(known)
            if _dd:
                r["dram_density"] = _dd
        if known.device:
            r["device"] = known.device

    r["confidence"]  = known.confidence
    r["source_url"]  = known.source_url or r["source_url"]
    r["known_exact"] = True

    # Subtype: para chips confirmados/manual que são exceções da família
    # (ex: KMR310001M = LPDDR3, mas família KMR = LPDDR4/4X), usa o subtype
    # salvo no KnownPart em vez do subtype da família.
    # Não afeta outros chips da família — só registros com known.subtype preenchido
    # e confidence=confirmed/manual.
    if human_verified and known.subtype:
        r["subtype"] = known.subtype

    # Largura: dado do REGISTRO é mais específico que o da família e que a
    # gramática — mas só verificado por humano VENCE. `distributor`/`estimated`
    # apenas COMPLEMENTA o que está vazio, a mesma doutrina da capacidade
    # (regra de ouro #2/#6: visibilidade não é autoridade).
    # Precedência final: banco confirmado > gramática > família > banco não
    # confirmado > vazio.
    if known.bus_width and (human_verified or not r.get("bus_width")):
        r["bus_width"] = known.bus_width
        r["bus_width_source"] = "banco"

    # classification_source reflete qual camada dominou o resultado.
    if grammar_wins:
        r["classification_source"] = "gramática"
    elif r.get("emcp_source") == "gramática+db":
        r["classification_source"] = "gramática+db"
    else:
        r["classification_source"] = "banco de dados"
    return r


def _extract_gib(text: str) -> float | None:
    """Extrai capacidade em GB a partir de string como '4GB', '512MB'."""
    if not text:
        return None
    m = _CAP_RE.search(text)
    if not m:
        return None
    val, unit = float(m.group(1)), m.group(2).upper()
    if unit == "T":
        return val * 1024  # TB → GB (ex: 1TB = 1024GB)
    if unit == "K":
        return val / 1024 / 1024
    if unit == "M":
        return val / 1024
    return val  # GB


# ── Helpers de logging ─────────────────────────────────────────────────────────
# ⚠ Escopo destes helpers: SÓ anotação de log (§14.1 do PLANO_MULTITENANT.md).
# Nada aqui toca a CLASSIFICAÇÃO — a saída de classify() não muda.

def _scope_company_id():
    """Empresa corrente (contextvar do tenancy) para ANOTAR nos logs — ou None
    (busca pública/anônima, comando sem escopo). Nunca explode: SearchLog/
    UnknownChip são GLOBAIS; a empresa é atributo de análise, não filtro."""
    try:
        from tenancy.scope import current_company_id
        return current_company_id()
    except Exception:
        return None


def _log_search(pn: str, found: bool, source_used: str = ""):
    try:
        SearchLog.objects.create(part_number=pn, found=found,
                                 source_used=source_used,
                                 company_id=_scope_company_id())
    except Exception:
        logger.exception("Erro ao gravar SearchLog para PN=%s", pn)


def _log_unknown(pn: str):
    try:
        UnknownChip.objects.get_or_create(
            part_number=pn,
            defaults={"company_id": _scope_company_id()})
    except Exception:
        logger.exception("Erro ao gravar UnknownChip para PN=%s", pn)


# ── Rentabilidade comercial ────────────────────────────────────────────────────

def _lpddr_generation(text: str) -> int | None:
    """
    Extrai a geração LPDDR como inteiro a partir de uma string de especificação.
        LPDDR / LPDDR (legado)  → 1
        LPDDR2                  → 2
        LPDDR3                  → 3
        LPDDR4 / LPDDR4X / LPDDR4/4X → 4
        LPDDR5 / LPDDR5X        → 5
    Retorna None se não encontrar nenhuma correspondência.

    Usa findall() + max() (espelho de _ddr_generation): quando o chip_type genérico
    "LPDDR" é concatenado ao subtype específico (combined="LPDDR LPDDR4"), o .search()
    pegava o primeiro "LPDDR" (sem número → geração 1) e marcava um LPDDR4/4X como
    LPDDR1 → sucata ERRADA. max() devolve a geração real. (Bug latente exposto pela
    migração da convenção; gen no chip_type genérico envenenava a extração.)
    """
    matches = _LPDDR_GEN_RE.findall(text or "")
    if not matches:
        return None
    gens = [1 if not g else int(g[0]) for g in matches]
    return max(gens)


def _extract_gbit(text: str) -> float | None:
    """
    Extrai valor em Gigabits de strings de densidade DRAM.
    Case-sensitive: "Gb" = Gigabit, "GB" = Gigabyte — não confundir.
    Ex: "8Gb = 1GB por die [✓]" → 8.0
        "2Gb = 256MB por die"   → 2.0
        "1Gb = 128MB por die"   → 1.0
    """
    m = _GBIT_RE.search(text or "")
    if not m:
        return None
    return float(m.group(1))


def _ddr_generation(text: str) -> int | None:
    """
    Extrai a geração DDR (não-LPDDR) como inteiro.
        DDR (sem número) → 1
        DDR2 → 2, DDR3 → 3, DDR4 → 4, DDR5 → 5
    Retorna None se não encontrar.

    Usa findall() + max() para lidar com strings como "DDR DDR3/DDR3L" onde
    chip_type="DDR" e subtype="DDR3/DDR3L" são concatenados em combined.
    search() pegaria o "DDR" genérico primeiro e devolveria geração 1 erroneamente.
    """
    # Verifica LPDDR primeiro: se o texto tem LPDDR, não é DDR standalone
    if _LPDDR_GEN_RE.search(text or ""):
        return None
    matches = _DDR_GEN_RE.findall(text or "")
    if not matches:
        return None
    # findall() com grupo captura a parte numérica (ou "" para DDR sem número)
    gens = [1 if (not g) else int(g[0]) for g in matches]
    return max(gens)


def assess_profitability(result: dict) -> str:
    """
    Avalia a rentabilidade comercial de um chip identificado.

    Retorna:
        "RENTÁVEL"      — chip atende os critérios mínimos de mercado
        "NÃO RENTÁVEL"  — chip abaixo dos critérios mínimos
        "INDETERMINADO" — dados insuficientes para avaliação confiável

    Os limiares são lidos de ProfitabilityConfig (singleton no banco).
    Para alterar as regras sem redeploy: Admin Django → Configuração de Rentabilidade.

    Regras aplicadas (valores default):

        eMCP / uMCP:
            - LPDDR2 ou inferior       → NÃO RENTÁVEL
            - RAM < 1 GB               → NÃO RENTÁVEL
            - NAND < 8 GB              → NÃO RENTÁVEL
            - Todos os critérios OK    → RENTÁVEL

        eMMC standalone:
            - capacidade < 4 GB        → NÃO RENTÁVEL

        UFS standalone:
            - capacidade < 4 GB        → NÃO RENTÁVEL

        LPDDR standalone:
            - LPDDR2 ou inferior       → NÃO RENTÁVEL
            - LPDDR3: < 2 GB           → NÃO RENTÁVEL
            - LPDDR4+: < 1 GB          → NÃO RENTÁVEL

        DDR standalone (threshold em Gigabits por die):
            - DDR2 ou inferior         → NÃO RENTÁVEL
            - DDR3: < 2 Gb (= 256 MB)  → NÃO RENTÁVEL
            - DDR4+: < 1 Gb (= 128 MB)  → NÃO RENTÁVEL

        ePoP (Package on Package, ex.: Samsung KAT):
            → NÃO RENTÁVEL (memória empilhada em SoC — sem mercado B2B de reciclagem)

        NAND Flash raw / MCP legado:
            → NÃO RENTÁVEL (sucata por tipo, independente de capacidade)

        NOR Flash (dono 2026-12-19 — "rentável, de todas as capacidades"):
            → RENTÁVEL com capacidade conhecida, QUALQUER que seja (sem limiar:
              o preço é por faixa de capacidade no painel do comprador);
            → INDETERMINADO sem capacidade (padrão SSD — nunca chute: sem
              capacidade não há faixa de preço nem caixa).

        GDDR standalone (GPU memory):
            → NÃO RENTÁVEL (morto POR TIPO — fora do mercado; dono 2026-07-23)

        Outros tipos (SoC, SDRAM puro, etc.):
            → INDETERMINADO
    """
    cfg = ProfitabilityConfig.get_config()

    chip_type = (result.get("chip_type") or "").strip()
    subtype   = (result.get("subtype")   or "").strip()
    combined  = f"{chip_type} {subtype}".upper()

    # Despacho pela FONTE ÚNICA (chips/chip_types.py): resolve o token canônico do
    # tipo e a família de rentabilidade. Substitui a SELEÇÃO de branch por substring
    # — os INTERNOS de cada branch (extração de geração/capacidade via `combined`,
    # limiares de ProfitabilityConfig) seguem idênticos. Comportamento preservado,
    # provado pela rede de regressão (docs/PLANO_IMPLEMENTACAO_CONVENCAO.md §3/F3).
    _canon = canonical_chip_type(chip_type, subtype)
    _fam   = profit_family(_canon)

    # ── Tipos sempre NÃO RENTÁVEL (resíduo por tipo, não por capacidade) ─────
    # NAND Flash raw (MT29C, MT29F, K9*): sem controlador eMMC/UFS — resíduo industrial.
    # (NOR Flash SAIU desta lista em 2026-12-19 — ver o branch "nor" abaixo.)
    # MCP legado: NAND raw + mDDR1 pré-eMCP, sem liquidez B2B.
    # ePoP (ex.: Samsung KAT): memória empilhada em SoC (Package-on-Package ~2012-2015);
    #   is_emcp=True → sem este guard, entraria no bloco eMCP mas retornaria INDETERMINADO
    #   quando a gramática não decodifica capacidade (placeholder "tipo 'T' — consultar datasheet").
    # is_dead_by_generation() retorna True automaticamente para estes tipos.
    # ⚠ Tipos "dead" agora vêm da FONTE ÚNICA (chips/chip_types.py): nand flash,
    # mcp, epop, onenand + sdram/rdram/edo dram (anteriores ao DDR1 → sucata).
    # Adicionar um tipo dead = uma entrada no registro, não aqui.
    if _fam == "dead":
        return "NÃO RENTÁVEL"

    # ── NOR Flash (dono, 2026-12-19) ─────────────────────────────────────────
    # "NOR vai mudar para rentável, de todas as capacidades" — o comprador
    # define o preço POR CAPACIDADE no painel (kind 'nor', faixa em Mb). Não há
    # limiar: qualquer capacidade é rentável. Sem capacidade → INDETERMINADO,
    # igual ao SSD: sem ela não existe faixa de preço nem caixa, e "rentável
    # sem saber quanto vale" mandaria o chip para a prateleira sem categoria.
    # ⚠ is_dead_by_generation remove a capacidade e pergunta de novo — aqui
    #   dá INDETERMINADO, logo o NOR deixa de ir sozinho para o R-00 (é o
    #   objetivo da mudança: NOR não é mais sucata).
    if _fam == "nor":
        cap_gb = _extract_gib(result.get("capacity") or "")
        if cap_gb is None:
            return "INDETERMINADO"
        return "RENTÁVEL"

    # ── eMCP / uMCP ──────────────────────────────────────────────────────────
    # uMCP: mesmas regras do eMCP (NAND ≥ cfg.emcp_min_nand_gb, RAM ≥ cfg.emcp_min_ram_gb).
    # is_emcp cobre ambos via ChipFamily; a checagem explícita do chip_type
    # garante que chip_type="uMCP" (vindo do banco) também seja avaliado.
    if result.get("is_emcp") or _fam == "emcp":
        ram_str  = (result.get("emcp_ram")  or "").strip()
        nand_str = (result.get("emcp_nand") or "").strip()

        # ── FIX 2026-06-26: geração LPDDR no subtype — famílias sem decode map ──
        # Famílias "magras" (sem DecodeMap) têm ram_str="" mas o subtype da ChipFamily
        # pode declarar a geração LPDDR (ex.: subtype="eMCP Toshiba LPDDR2 (legado)").
        # Sem este bloco, o guard abaixo retornaria INDETERMINADO antes de checar a geração,
        # mesmo quando o subtype já é suficiente para decidir NÃO RENTÁVEL por tipo.
        # Chips afetados: TYC* (Toshiba eMCP LPDDR2, sem ChipFamily até 2026-06-26).
        if not ram_str:
            lpddr_gen_sub = _lpddr_generation(combined)
            if lpddr_gen_sub is not None and lpddr_gen_sub < cfg.emcp_min_lpddr_gen:
                return "NÃO RENTÁVEL"

        if not ram_str or not nand_str:
            return "INDETERMINADO"

        # ── FIX 2026-05-27: verificar geração LPDDR ANTES da extração de GB ──
        # LPDDR2 ou inferior → NÃO RENTÁVEL independente da capacidade numérica.
        # Caso típico: emcp_ram="LPDDR2" (sem GB) → _extract_gib retornaria None
        # e causaria retorno INDETERMINADO antes de checar a geração (bug original).
        # Chips afetados: KMN5X000ZM, KML7X000HM, KMK*, KMV* etc. (campos sem GB).
        lpddr_gen = _lpddr_generation(ram_str)

        # ── FIX 2026-08-28: a GERAÇÃO também conta quando vem do `subtype` ──
        # `emcp_ram` carrega hoje DUAS informações ("LPDDR3 2GB": geração + medida),
        # e a rentabilidade só sabia lê-la DALI. O fallback pelo `subtype` (FIX
        # 2026-06-26, logo acima) rodava SÓ com o campo vazio — então um `emcp_ram`
        # escrito na forma correta de campo de MEDIDA ("2GB", uma medida só) perdia
        # a geração e o chip caía em INDETERMINADO, mesmo com o `subtype` declarando
        # "LPDDR4X". Medido no banco (537 eMCP com RAM e NAND): 451 virariam
        # INDETERMINADO. A geração não é uma medida — pertence ao `subtype`
        # (convenção §6); aqui o motor passa a lê-la de lá TAMBÉM.
        #
        # ⚠ LÊ O `subtype` PELO VOCABULÁRIO, NUNCA POR `search` NA FRASE.
        # `is_ram_generation` (fonte única de `conventions.py`, a MESMA do portão do
        # `load_brands`) é `fullmatch` contra o vocabulário — nega por padrão. A 1ª
        # versão disto usava `_lpddr_generation(combined)`, que é `search`: o subtype
        # da família KM6E é a FRASE "embedded Multi-Chip Package (LPDDR + eMMC)", e o
        # `search` pescou o "LPDDR" solto de dentro dela → geração 1 → o chip virou
        # sucata por uma palavra numa descrição. Pego pelo golden (`KM6E3S4AM0`).
        # Duas coisas o portão exige, e as duas importam: o subtype tem que ser SÓ o
        # token (frase não conta) e o token tem que ter DÍGITO ("LPDDR" pelado não é
        # geração — é "tem LPDDR dentro", e chutar 1 aí é condenar por ignorância).
        # Só COMPLEMENTA: quando o `emcp_ram` traz a geração, ela vence (é o dado
        # mais específico do próprio registro). Sem isto, a limpeza dos campos de
        # medida seria uma mudança de VEREDITO — dado certo virando prateleira errada.
        if lpddr_gen is None and is_ram_generation(subtype):
            lpddr_gen = _lpddr_generation(subtype)

        if lpddr_gen is not None and lpddr_gen < cfg.emcp_min_lpddr_gen:
            return "NÃO RENTÁVEL"

        ram_gb  = _extract_gib(ram_str)
        nand_gb = _extract_gib(nand_str)

        if ram_gb is None or nand_gb is None:
            return "INDETERMINADO"

        # ── FIX 2026-07-09 (JW500 / MT29C "Mobile DDR"): capacidade reprova SEM
        # depender de geração. Antes, lpddr_gen=None retornava INDETERMINADO
        # AQUI e os limiares de RAM/NAND nunca rodavam — 4ª instância do padrão
        # recorrente do CLAUDE.md §7 ("Mobile DDR 512MB" não tem token LPDDR,
        # mas 0.5GB < 1GB já é NÃO RENTÁVEL sozinho). Geração desconhecida só
        # segura o veredito quando as capacidades PASSAM nos mínimos (aí sim
        # falta dado para APROVAR).
        if ram_gb < cfg.emcp_min_ram_gb - 0.01:
            return "NÃO RENTÁVEL"
        if nand_gb < cfg.emcp_min_nand_gb - 0.01:
            return "NÃO RENTÁVEL"

        if lpddr_gen is None:
            return "INDETERMINADO"
        if lpddr_gen < cfg.emcp_min_lpddr_gen:  # redundante pós-fix, mantido por segurança
            return "NÃO RENTÁVEL"
        return "RENTÁVEL"

    # ── eMMC standalone ──────────────────────────────────────────────────────
    if _fam == "emmc":
        cap_gb = _extract_gib(result.get("capacity") or "")
        if cap_gb is None:
            return "INDETERMINADO"
        return "RENTÁVEL" if cap_gb >= cfg.emmc_min_cap_gb - 0.01 else "NÃO RENTÁVEL"

    # ── UFS standalone ────────────────────────────────────────────────────────
    if _fam == "ufs":
        cap_gb = _extract_gib(result.get("capacity") or "")
        if cap_gb is None:
            return "INDETERMINADO"
        return "RENTÁVEL" if cap_gb >= cfg.ufs_min_cap_gb - 0.01 else "NÃO RENTÁVEL"

    # ── SSD (BGA/NVMe — Micron MTFD…) ────────────────────────────────────────
    # Dono, 2026-07-24: o comprador COMPRA SSD, precificado LINEAR por GB
    # ("512GB×0.1=51rmb"). Com capacidade conhecida → RENTÁVEL (não há limiar:
    # o ¥ escala com o GB); sem capacidade → INDETERMINADO (nunca chute).
    if _fam == "ssd":
        cap_gb = _extract_gib(result.get("capacity") or "")
        if cap_gb is None:
            return "INDETERMINADO"
        return "RENTÁVEL"

    # ── K9 (NAND cru TSOP — pseudo-código de tipo) ───────────────────────────
    # Dono, 2026-08-14 (HANDOFF_K9): preço FIXO por unidade (¥1 na tabela do
    # Wu Quan) — não varia por marca nem capacidade, logo NÃO há limiar nem
    # spec a checar: o tipo em si é o veredito. Sempre RENTÁVEL.
    if _fam == "k9":
        return "RENTÁVEL"

    # ── LPDDR standalone ─────────────────────────────────────────────────────
    if _fam == "lpddr":
        lpddr_gen = _lpddr_generation(combined)
        if lpddr_gen is None:
            return "INDETERMINADO"
        # ── FIX 2026-06-19: verificar geração ANTES da extração de GB ────────
        # Espelho do fix eMCP 2026-05-27. LPDDR2 ou inferior → NÃO RENTÁVEL
        # independente da capacidade numérica.
        # Caso típico: dram_density="8Gb = 1GB por die [~]" → _strip_capacity
        # remove "8Gb" e "1GB" (re.I) → cap_gb fica None → retornava INDETERMINADO
        # antes de checar geração → is_dead_by_generation=False → chip LPDDR2
        # caía na FILA (PendingEntry) em vez do descarte automático.
        # Chips afetados: K3PE, K4P, K4E8E e qualquer LPDDR2 com decode DRAM_MOBILE.
        if lpddr_gen < cfg.lpddr_min_gen:
            return "NÃO RENTÁVEL"
        cap_gb = _extract_gib(result.get("capacity") or result.get("dram_density") or "")
        if cap_gb is None:
            return "INDETERMINADO"
        # LPDDR4+ e LPDDR3 têm limiares separados
        threshold_gb = cfg.lpddr4plus_min_cap_gb if lpddr_gen >= 4 else cfg.lpddr3_min_cap_gb
        if cap_gb < threshold_gb - 0.01:
            return "NÃO RENTÁVEL"
        return "RENTÁVEL"

    # ── GDDR (memória de GPU) — SEMPRE NÃO RENTÁVEL (dono, 2026-07-23) ───────
    # Decisão de negócio: GDDR saiu do mercado (o comprador não compra memória
    # de GPU) — morto POR TIPO, independente de geração/densidade, igual ePoP.
    # Com isso `is_dead_by_generation` vira True → a triagem manda GDDR ao
    # DESCARTE mesmo sem confirmação no banco. (Até 2026-07-23 GDDR3+ era
    # avaliado por cfg.gddr_min_gen/gddr_min_gbit — campos removidos.)
    # ⚠ O bloco FICA NESTA POSIÇÃO (antes do DDR): "DDR" in combined é True
    # para "GDDR2" (substring) e _ddr_generation usa (?<![A-Z])DDR — sem a
    # interceptação aqui, GDDR cairia no bloco DDR como INDETERMINADO.
    if _fam == "gddr":
        return "NÃO RENTÁVEL"

    # ── DDR standalone ────────────────────────────────────────────────────────
    # Threshold em Gigabits (não Gigabytes): DDR3 ≥ cfg.ddr3_min_gbit; DDR4+ ≥ cfg.ddr4plus_min_gbit.
    #   2Gb = 256MB | 4Gb = 512MB | 8Gb = 1GB
    # Fonte primária: dram_density ("8Gb = 1GB por die [✓]") → extrai Gigabits.
    # Fallback: capacity em GB (KnownParts enriquecidos).
    if _fam == "ddr":
        ddr_gen = _ddr_generation(combined)
        if ddr_gen is None:
            return "INDETERMINADO"
        if ddr_gen < cfg.ddr_min_gen:
            return "NÃO RENTÁVEL"
        # DDR4+ e DDR3 têm limiares de densidade separados (em Gigabits)
        min_gbit   = cfg.ddr4plus_min_gbit if ddr_gen >= 4 else cfg.ddr3_min_gbit
        # Fallback em GB: 1 Gb = 0.125 GB
        min_cap_gb = min_gbit * 0.125
        gbit = _extract_gbit(result.get("dram_density") or "")
        if gbit is not None:
            return "RENTÁVEL" if gbit >= min_gbit - 0.01 else "NÃO RENTÁVEL"
        cap_gb = _extract_gib(result.get("capacity") or "")
        if cap_gb is None:
            return "INDETERMINADO"
        return "RENTÁVEL" if cap_gb >= min_cap_gb - 0.01 else "NÃO RENTÁVEL"

    # Tipo não coberto pelas regras (SoC, SDRAM puro, etc.)
    return "INDETERMINADO"


# Números de capacidade/densidade (ex.: "16GB", "1.5GB", "512MB", "8Gb", "1TB").
# TB adicionado 2026-06-26 para suportar UFS 1TB+ (Kioxia THGJF*).
_CAP_NUM_RE = re.compile(r"\d+(?:\.\d+)?\s*(?:TB|GB|MB)\b", re.I)


def _strip_capacity(result: dict) -> dict:
    """Cópia de `result` com os NÚMEROS de capacidade/densidade removidos,
    preservando tipo, geração e subtype. Ex.: "LPDDR3 1GB" → "LPDDR3"; "16GB" → "".
    Base para detectar não-rentabilidade que INDEPENDE da capacidade."""
    out = dict(result)
    for k in ("capacity", "dram_density", "emcp_ram", "emcp_nand"):
        v = out.get(k)
        if v:
            out[k] = _CAP_NUM_RE.sub("", str(v)).strip()
    return out


def is_dead_by_generation(result: dict) -> bool:
    """
    True quando o chip é NÃO RENTÁVEL por um motivo que **independe da capacidade**
    (geração / era de tecnologia) — em oposição a "não rentável por capacidade
    pequena".

    DERIVADO de assess_profitability (FONTE ÚNICA da verdade): removemos os números
    de capacidade do `result` e perguntamos se ele AINDA é NÃO RENTÁVEL. Se sim, a
    rejeição não dependia da capacidade → é por geração/era.

    Por que derivar (e não manter uma lista própria): fica SEMPRE em sincronia com
    as regras de rentabilidade. Qualquer regra capacity-independent nova lá
    (LPDDR2-, DDR2-, MCP legado, OneNAND, …) passa a valer aqui
    automaticamente — sem um segundo sistema para manter e sair de sincronia.

    Usado pelo gateway do estoque: chip morto por geração vai direto ao descarte
    mesmo SEM confirmação no banco e SEM capacidade mapeada (rótulo distinto +
    auditoria). Capacidade pequena NÃO entra aqui — essa exige confirmação.
    """
    return assess_profitability(_strip_capacity(result)) == "NÃO RENTÁVEL"


# ── F0 — Specs numéricas para máquina (PRECIFICACAO.md §8) ─────────────────────
# O resultado do classify() carrega STRINGS DE EXIBIÇÃO ("eMMC 5.1 64GB",
# "LPDDR3 1GB", "8Gb = 1GB por die [~]") — boas pro card, péssimas pra código.
# Este bloco anexa, no FIM do classify() (wrapper público), campos NUMÉRICOS
# derivados pelos MESMOS extratores da rentabilidade (fonte única). Consumidor
# alvo: pricing/engine.py (chave de preço).
#
# CONTRATO (aditivo — as strings continuam saindo byte a byte idênticas):
#   nand_gb          float|None ← emcp_nand    (GB de NAND do pacote eMCP/uMCP)
#   ram_gb           float|None ← emcp_ram     (GB de RAM — informativo: NÃO entra
#                                na chave de preço; regra do comprador é por faixa)
#   cap_gb           float|None ← capacity     (GB do pacote eMMC/UFS/LPDDR)
#   density_gbit_num float|None ← dram_density (Gb por die, DDR/GDDR)
#                                ⚠ sufixo _num de propósito: a chave "density_gbit"
#                                já é capturada pelo characterize_baseline (string
#                                vinda do KnownPart) — reusar o nome quebraria o
#                                contrato de diff=0 do baseline.
#   ram_gen          str        ← geração LPDDR canônica ("LPDDR4X") via
#                                canonical_gen(subtype), fallback no emcp_ram;
#                                "" quando não há (nunca adivinha).
#
# ⚠ NUNCA aplicar _extract_gib ao dram_density: o _CAP_RE é case-insensitive e
# leria "8Gb" (gigaBIT) como 8 GB. Densidade usa só _extract_gbit (case-sensitive).

def _attach_numeric_specs(r: dict) -> dict:
    """Anexa o bloco numérico ao resultado (aditivo; contrato no comentário acima).

    Placeholders da gramática ("⚠ cap. não mapeada"), strings 'None' e campos
    vazios viram None — nunca 0 (zero seria um valor FALSO de capacidade).
    """
    if not isinstance(r, dict):
        return r
    r["nand_gb"] = _extract_gib(str(r.get("emcp_nand") or ""))
    r["ram_gb"]  = _extract_gib(str(r.get("emcp_ram") or ""))
    r["cap_gb"]  = _extract_gib(str(r.get("capacity") or ""))
    r["density_gbit_num"] = _extract_gbit(str(r.get("dram_density") or ""))

    ram_gen = ""
    for src in (r.get("subtype"), r.get("emcp_ram")):
        tok = canonical_gen(str(src or ""))
        if tok.upper().startswith("LPDDR") and " " not in tok:
            ram_gen = tok
            break
    r["ram_gen"] = ram_gen
    return r


# ── Ponto de entrada público ───────────────────────────────────────────────────

def _pick_best_known(candidates: list):
    """Dentre KnownParts com o mesmo part_number_norm, escolhe o melhor: chip_type
    preenchido > escada de confiança (confirmed>manual>distributor>estimated) > mais
    recente. (Pós-dedupe da parte 2 há sempre ≤1; aqui resolve as colisões cruas
    restantes sem o antigo 'salta silencioso' do MultipleObjectsReturned.)"""
    _rank = {"confirmed": 3, "manual": 2, "distributor": 1, "estimated": 0}
    return max(candidates, key=lambda k: (
        bool(k.chip_type),
        _rank.get(k.confidence, -1),
        k.last_updated or k.added_at,
    ))


def _classify_impl(pn_raw: str) -> dict:
    """
    Classifica um Part Number (pipeline interno — o público é classify()).

    Fluxo:
      1. Banco exato (confirmados) → resultado completo e verificado
      2. Gramática da família      → decodificação posicional do PN
      3. Fuzzy matching            → sugestões de digitação (PN desconhecido)
    """
    pn = normalize_pn(pn_raw)

    if not pn:
        return {"pn": pn_raw, "known": False, "error": "PN inválido"}

    # ── 0. K9 — pseudo-código de TIPO (dono 2026-08-14, HANDOFF_K9) ─────────
    # "K9" não é um part number: é a CATEGORIA de mercado do NAND cru TSOP
    # (único não-BGA da operação), triada por FORMATO — o operador digita o
    # nome na bancada. A identidade vem do REGISTRO (chips/chip_types.py),
    # não do banco de KnownParts, por isso o curto-circuito roda ANTES de
    # família/banco/fuzzy (digitar "K9" jamais deve sugerir K9F…). Sem marca,
    # sem capacidade, sem specs — deliberado ("zero leitura de spec");
    # confidence='manual' + known_exact tornam o card elegível ao estoque
    # (gate _is_confirmed do estoque) sem inventar dado algum.
    if pn == "K9":
        result = {
            "pn":           pn,
            "known":        True,
            "known_exact":  True,
            "chip_type":    "K9",
            "subtype":      "",
            "brand":        "",
            "capacity":     "",
            "emcp_ram":     "",
            "emcp_nand":    "",
            "device":       "",
            "confidence":   "manual",
            "source_url":   "",
            "is_emcp":      False,
            "tip":          "",
            "reasoning":    [],
            "from_web":     False,
            "doc_url":      None,
            "fuzzy_suggestions": [],
            "interface":         "",
            "bus_width":         "",
            "bus_width_source":  "",
            "family_prefix":     "",
            "family_undocumented": False,
        }
        result["profitable"] = assess_profitability(result)
        _log_search(pn, found=True, source_used="k9_convention")
        return result

    # ── Detecta PN potencialmente truncado ──────────────────────────────────
    # Se a família tem pn_length definido e o PN digitado é mais curto, tratamos
    # como "possivelmente truncado": usado adiante para avisar o operador (campo
    # pn_incomplete) quando a gramática também não decodifica a capacidade.
    # Nota: pn_short != pn_incomplete. Um PN pode ser curto mas a gramática já
    # retornar resultado completo (ex: KLMCGUCTA/9 chars: capacidade em pn[3]).
    # O aviso visual só aparece quando o resultado da gramática também for parcial.
    fam_early = _match_family(pn)
    pn_short = bool(
        fam_early and fam_early.pn_length and len(pn) < fam_early.pn_length
    )

    # ── 1. Busca exata no banco (confirmados) ────────────────────────────────
    # Registros UTILIZÁVEIS (com specs reais OU confirmados) — gate fiel ao antigo
    # status="enriched". Distribuidor/estimado COM capacidade voltam a ser
    # reconhecidos aqui (known_exact=True); a precedência segue em _result_from_known
    # (só confirmed/manual vencem a gramática completa). Busca EXATA por part_number
    # (BUG-8: cobre PNs sem sufixo de package, ex: H9HP16AECMMD).
    _db_qs = (
        KnownPart.objects
        .filter(_USABLE)
        .select_related("family", "brand", "family__doc_page")
    )
    if pn_short:
        # PN truncado (operador ainda digitando / sufixo de lote): aceita só
        # confirmados (BUG-8) — evita casar registro de baixa confiança por
        # part_number exato enquanto a entrada está incompleta.
        _db_qs = _db_qs.filter(confidence__in=_CONFIRMED_CONFIDENCE)
    try:
        known = _db_qs.get(part_number=pn)
        # Preferir ChipFamily pelo prefixo — mais confiável que o chip_type
        # salvo no registro (que pode estar errado, ex: uMCP rotulado como eMCP).
        fam = _match_family(pn) or known.family
        if fam:
            result = _result_from_known(pn, known, fam)
        else:
            result = {
                "pn":           pn,
                "known":        True,
                "known_exact":  True,
                "chip_type":    known.chip_type,
                "subtype":      known.subtype,
                "brand":        known.brand.name,
                "capacity":     _clean(known.capacity),
                "emcp_ram":     _clean(known.emcp_ram),
                "emcp_nand":    _clean(known.emcp_nand),
                "device":       known.device,
                "confidence":   known.confidence,
                "source_url":   known.source_url,
                "is_emcp":      bool(known.emcp_ram),
                "tip":          known.notes or "",
                "reasoning":    [],
                "from_web":     False,
                "doc_url":      None,
                "fuzzy_suggestions": [],
                "interface":         known.interface,
                "bus_width":         known.bus_width,
                "bus_width_source":  "banco" if known.bus_width else "",
                "family_prefix":     "",
                # Sem família não há como saber se é não documentada — assume False.
                "family_undocumented": False,
            }
            _dd = _known_dram_density(known)
            if _dd:                      # só quando há valor (characterize limpo)
                result["dram_density"] = _dd
        result["profitable"] = assess_profitability(result)
        _log_search(pn, found=True, source_used="db_exact")
        return result
    except KnownPart.DoesNotExist:
        pass

    # ── 1a′. Fallback por part_number_norm (passo 1A) ───────────────────────
    # A busca exata por part_number falha para registros salvos COM separador
    # (`-`/espaço/`:`/`.`). A coluna `part_number_norm` (normalize_pn no write-time)
    # casa todos de uma vez, sem o Replace em runtime — e sem o bug dos `:`/`.` que
    # deixava ~1908 PNs em "tipo vazio" na bancada. Pode haver >1 candidato enquanto
    # as duplicatas não forem deduplicadas (parte 2): escolhe o melhor por
    # _pick_best_known (chip_type preenchido > confiança > mais recente).
    _norm_candidates = list(_db_qs.filter(part_number_norm=pn))
    if _norm_candidates:
        known = _pick_best_known(_norm_candidates)
        fam = _match_family(pn) or known.family
        if fam:
            result = _result_from_known(pn, known, fam)
        else:
            result = {
                "pn":           pn,
                "known":        True,
                "known_exact":  True,
                "chip_type":    known.chip_type,
                "subtype":      known.subtype,
                "brand":        known.brand.name,
                "capacity":     _clean(known.capacity),
                "emcp_ram":     _clean(known.emcp_ram),
                "emcp_nand":    _clean(known.emcp_nand),
                "device":       known.device,
                "confidence":   known.confidence,
                "source_url":   known.source_url,
                "is_emcp":      bool(known.emcp_ram),
                "tip":          known.notes or "",
                "reasoning":    [],
                "from_web":     False,
                "doc_url":      None,
                "fuzzy_suggestions": [],
                "interface":         known.interface,
                "bus_width":         known.bus_width,
                "bus_width_source":  "banco" if known.bus_width else "",
                "family_prefix":     "",
                "family_undocumented": False,
            }
            _dd = _known_dram_density(known)
            if _dd:                      # só quando há valor (characterize limpo)
                result["dram_density"] = _dd
        result["profitable"] = assess_profitability(result)
        _log_search(pn, found=True, source_used="db_exact")
        return result

    # ── 1b. FBGA lookup ─────────────────────────────────────────────────────
    # Código FBGA (ex: D9VFC) gravado a laser no chip pela Micron.
    # O operador na esteira digita o código de 5 chars que vê no chip —
    # não o PN completo. Padrão: [A-Z]\d[A-Z0-9]{3} (D9XXX, D8XXX, etc.).
    #
    # Se estiver cadastrado em KnownPart.fbga_code → retorna o resultado enriquecido.
    # Se não estiver → registra no UnknownChip com nota "FBGA desconhecido"
    # para o job noturno processar via micron.com/fbga-parts-decoder.
    #
    # Este bloco corre ANTES da gramática porque um FBGA code nunca vai bater
    # em nenhum prefixo de família (prefixos são MT53B, MTFC, etc.) — cair na
    # gramática seria apenas desperdício de CPU + risco de resultado incorreto.
    if _FBGA_RE.match(pn):
        try:
            known_fbga = KnownPart.objects.filter(
                _USABLE
            ).select_related(
                "family", "brand", "family__doc_page"
            ).get(fbga_code=pn)
            fam_fbga = _match_family(known_fbga.part_number) or known_fbga.family
            if fam_fbga:
                result = _result_from_known(known_fbga.part_number, known_fbga, fam_fbga)
            else:
                result = {
                    "pn":            known_fbga.part_number,
                    "known":         True,
                    "known_exact":   True,
                    "chip_type":     known_fbga.chip_type,
                    "subtype":       known_fbga.subtype,
                    "brand":         known_fbga.brand.name,
                    "capacity":      _clean(known_fbga.capacity),
                    "emcp_ram":      _clean(known_fbga.emcp_ram),
                    "emcp_nand":     _clean(known_fbga.emcp_nand),
                    "device":        known_fbga.device,
                    "confidence":    known_fbga.confidence,
                    "source_url":    known_fbga.source_url,
                    "is_emcp":       bool(known_fbga.emcp_ram),
                    "tip":           known_fbga.notes or "",
                    "reasoning":     [],
                    "from_web":      False,
                    "doc_url":       None,
                    "fuzzy_suggestions":  [],
                    "interface":          known_fbga.interface,
                    "bus_width":          known_fbga.bus_width,
                    "bus_width_source":   "banco" if known_fbga.bus_width else "",
                    "family_prefix":      "",
                    "family_undocumented": False,
                    # Lê density_gbit/density_gb do KnownPart — preenchidos pelo
                    # import_micron_catalog. Sem família não há decode posicional,
                    # então esses campos são a única fonte de densidade.
                    "dram_density":       (
                        f"{known_fbga.density_gbit} = {known_fbga.density_gb} por die [✓]"
                        if known_fbga.density_gbit and known_fbga.density_gb else
                        f"{known_fbga.density_gbit} por die [✓]"
                        if known_fbga.density_gbit else None
                    ),
                    "suffix_note":        None,
                }
            # Expõe o PN completo separado do código FBGA digitado
            result["fbga_input"]  = pn
            result["pn_full"]     = known_fbga.part_number
            result["profitable"]  = assess_profitability(result)
            _log_search(pn_raw, found=True, source_used="db_fbga")
            return result
        except KnownPart.MultipleObjectsReturned:
            # Múltiplos KnownParts com o mesmo fbga_code.
            # Situação anômala: pode ocorrer quando enrich_micron_fbga salva o PN
            # no formato raw da API (ex: "MT29C4G48MAZAPAKD-5 IT") e depois
            # fix_known_parts cria o PN normalizado (ex: "MT29C4G48MAZAPAKD5IT") —
            # dois registros, mesmo fbga_code.
            # Estratégia: preferir registros com chip_type preenchido (registros
            # normalizados pelo fix_known_parts); só usar o "vazio" se todos forem vazios.
            logger.warning("FBGA ambíguo: múltiplos KnownParts com fbga_code=%s — preferindo chip_type preenchido", pn)
            _fbga_qs = KnownPart.objects.filter(
                _USABLE, fbga_code=pn
            ).select_related("family", "brand", "family__doc_page")
            known_fbga = _fbga_qs.exclude(chip_type="").first() or _fbga_qs.first()
            if known_fbga:
                fam_fbga = _match_family(known_fbga.part_number) or known_fbga.family
                result = _result_from_known(known_fbga.part_number, known_fbga, fam_fbga) if fam_fbga else {
                    "pn": known_fbga.part_number, "known": True, "known_exact": True,
                    "chip_type": known_fbga.chip_type, "subtype": known_fbga.subtype,
                    "brand": known_fbga.brand.name, "capacity": _clean(known_fbga.capacity),
                    "emcp_ram": _clean(known_fbga.emcp_ram), "emcp_nand": _clean(known_fbga.emcp_nand),
                    "device": known_fbga.device, "confidence": known_fbga.confidence,
                    "source_url": known_fbga.source_url, "is_emcp": bool(known_fbga.emcp_ram),
                    "tip": known_fbga.notes or "", "reasoning": [], "from_web": False,
                    "doc_url": None, "fuzzy_suggestions": [],
                    "interface": known_fbga.interface, "family_prefix": "",
                    "bus_width": known_fbga.bus_width,
                    "bus_width_source": "banco" if known_fbga.bus_width else "",
                    "family_undocumented": False, "suffix_note": None,
                    "dram_density": (
                        f"{known_fbga.density_gbit} = {known_fbga.density_gb} por die [✓]"
                        if known_fbga.density_gbit and known_fbga.density_gb else
                        f"{known_fbga.density_gbit} por die [✓]"
                        if known_fbga.density_gbit else None
                    ),
                }
                result["fbga_input"] = pn
                result["pn_full"]    = known_fbga.part_number
                result["profitable"] = assess_profitability(result)
                _log_search(pn_raw, found=True, source_used="db_fbga")
                return result
            # Nenhum enriched encontrado — cai no fluxo de desconhecido abaixo
        except KnownPart.DoesNotExist:
            # FBGA não cadastrado → enfileira para enriquecimento noturno
            try:
                UnknownChip.objects.get_or_create(
                    part_number=pn,
                    defaults={"notes": "FBGA code — pendente resolução noturna via micron.com/fbga-parts-decoder",
                              "company_id": _scope_company_id()},
                )
            except Exception:
                logger.exception("Erro ao registrar FBGA desconhecido PN=%s", pn)
            _log_search(pn_raw, found=False, source_used="fbga_unknown")
            # Busca FBGAs próximos para ajudar o operador a corrigir o código.
            # Confusões visuais comuns: O/0, Q/0, B/8, M/W — distância ≤ 2 captura
            # praticamente todos os erros de 1 caractere nesse espaço de 5 chars.
            fbga_fuzzy = _fuzzy_fbga_candidates(pn)
            return {
                "pn":              pn,
                "known":           False,
                "fbga_input":      pn,
                "fbga_unknown":    True,
                "fuzzy_suggestions": fbga_fuzzy,
                "in_review_queue": True,
            }

    # ── 2. Gramática da família ──────────────────────────────────────────────
    fam = fam_early  # já resolvido acima, reutiliza sem novo SELECT
    if fam:
        grammar_result = _result_from_family(pn, fam)

        # Calcula completude real da gramática (independente de pn_short)
        _grammar_emcp_ok = fam.is_emcp and bool(
            _CAP_RE.search(str(grammar_result.get("emcp_ram")  or "")) and
            _CAP_RE.search(str(grammar_result.get("emcp_nand") or ""))
        )
        _grammar_cap_ok = (not fam.is_emcp) and bool(
            _CAP_RE.search(str(grammar_result.get("capacity") or grammar_result.get("dram_density") or ""))
        )
        grammar_complete = _grammar_emcp_ok or _grammar_cap_ok

        # pn_incomplete = PN está curto E gramática não conseguiu decodificar a
        # capacidade. Se a gramática retornou resultado completo mesmo com PN curto
        # (ex: KLM com capacidade em pn[3]), não há motivo para avisar o operador.
        pn_incomplete = pn_short and not grammar_complete
        if pn_incomplete:
            grammar_result["pn_incomplete"]       = True
            grammar_result["pn_length_expected"]  = fam.pn_length

        # Sem Gemini: a gramática é o resultado final da camada 2. PNs que a
        # gramática não decodifica por completo permanecem parciais — o operador
        # confirma manualmente, alimentando populate_*/import_*/fix_*.

        # Sem fila de revisão: o antigo KnownPart status="raw" (criado a cada busca
        # de PN não confirmado) foi removido junto com o campo status. PNs buscados
        # ficam rastreados em SearchLog; PNs que o operador tenta lançar e não são
        # confirmados vão para a fila de conferência do estoque (PendingEntry). O
        # banco confirmado cresce só via populate_*/import_*/fix_* + aprovação no admin.
        grammar_result["grammar_complete"]  = grammar_complete
        grammar_result["in_review_queue"]   = False
        grammar_result["profitable"] = assess_profitability(grammar_result)

        # Flag explícita de "não confirmado no banco" → aviso visual para o operador
        # conferir a digitação. Chegamos à camada 2, logo a busca exata de
        # confirmados (camada 1) falhou: este PN não está confirmado no banco.
        grammar_result["pn_not_in_db"] = True

        # ── Approach 2: sugestões em gramática sem match exato ───────────────
        # Combina prefixo (PN incompleto) + fuzzy visual (typo).
        # Ex: H5TQ2G83 → H5TQ2G83CFR (prefixo) ou KMQ3100068 → KMQ310006B (fuzzy).
        if grammar_result["pn_not_in_db"] or grammar_result.get("pn_incomplete"):
            suggs = _combined_suggestions(pn)
            if suggs:
                grammar_result["fuzzy_suggestions"] = suggs

        _log_search(pn, found=True, source_used="grammar")
        return grammar_result

    # ── 3. Prefixo desconhecido → sugestões (prefixo + fuzzy) ────────────────
    # Nenhuma família bateu o prefixo: fabricante não catalogado ou leitura
    # incorreta do PN. Loga em UnknownChip e oferece sugestões — prefixo (PN
    # incompleto) primeiro, fuzzy visual (typo) depois — para o operador corrigir.
    _log_unknown(pn)
    suggs = _combined_suggestions(pn)
    _log_search(pn, found=False, source_used="not_found")

    return {
        "pn":               pn,
        "known":            False,
        "fuzzy_suggestions": suggs,
        "in_review_queue":  True,   # UnknownChip já logado por _log_unknown()
    }


def classify(pn_raw: str) -> dict:
    """
    Ponto de entrada PÚBLICO da classificação.

    Delega o pipeline a _classify_impl e anexa as specs numéricas
    (_attach_numeric_specs, F0 — PRECIFICACAO.md §8) em UM ponto só, cobrindo
    todos os caminhos de retorno (db exato, norm, FBGA, gramática, desconhecido,
    PN inválido). Aditivo: nenhuma string de exibição muda.
    """
    return _attach_numeric_specs(_classify_impl(pn_raw))
