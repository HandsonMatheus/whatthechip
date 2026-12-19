"""NOR entra na torneira origem × tipo (dono, 2026-12-19: NOR passou a ser
RENTÁVEL, com preço por capacidade).

O `bloqueio_de_origem` é FAIL-CLOSED: `kind` de mercado sem linha BARRA o tipo
inteiro naquela origem. No momento em que 'nor' entrou nos KINDS do pricing,
todo lote sem esta linha passaria a recusar NOR na bancada — o oposto da
decisão. Daí esta migração no MESMO commit do kind.

⚠ ABERTO EM TODA ORIGEM, e é a régua escrita na 0025 que manda isto, não
pressa: "feche o que foi VERIFICADO, deixe aberto o resto". Bloqueio errado
joga fora o material que o sistema já avaliou como RENTÁVEL; liberação errada
só precifica conservador. Ninguém verificou ainda em que placa o NOR NUNCA
aparece — ele vive em roteador, TV e set-top (PCB), e já viveu em celular. Se
um dia o dono fechar uma célula, é no admin, sem migração.

`update_or_create` (e não `get_or_create`) porque num banco NOVO a 0025 lê os
KINDS vivos e já semeia 'nor' — FECHADO fora de ram/legadas, porque a semente
de julho não conhecia o tipo. Aqui ele é aberto de propósito.

Tabela GLOBAL sem `company` (igual ProfitabilityConfig) → sem RLS; este
RunPython não precisa do `SET LOCAL app.platform`.
"""
from django.db import migrations

NOR = 'nor'
#: As origens que a 0025 semeou + qualquer outra que já exista na tabela
#: (origem nova sem esta linha deixaria o NOR barrado ali).
ORIGENS_DA_SEMENTE = ('phone', 'pcb', 'ram', 'mixed', 'k9')
NOTA = ('NOR rentável (dono, 2026-12-19). Aberto em toda origem pela régua '
        'da 0025: feche só o que foi VERIFICADO.')


def abrir_nor(apps, schema_editor):
    Politica = apps.get_model('estoque', 'PoliticaOrigemTipo')
    origens = set(ORIGENS_DA_SEMENTE) | set(
        Politica.objects.values_list('origin', flat=True).distinct())
    for origem in sorted(origens):
        Politica.objects.update_or_create(
            origin=origem, kind=NOR,
            defaults={'permitido': True, 'notes': NOTA})


def remover_nor(apps, schema_editor):
    apps.get_model('estoque', 'PoliticaOrigemTipo').objects.filter(
        kind=NOR).delete()


class Migration(migrations.Migration):
    dependencies = [('estoque', '0026_inventoryentry_bus_width_and_more')]
    operations = [migrations.RunPython(abrir_nor, remover_nor)]
