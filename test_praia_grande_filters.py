"""Testes unitários das regras de filtro de Praia Grande."""
import coleta_praia_grande as pg


def base_item(**overrides):
    item = {
        'site': 'vivareal',
        'id': '1',
        'url': 'https://www.vivareal.com.br/imovel/1/',
        'cidade': 'Praia Grande',
        'bairro': 'Canto do Forte',
        'tipo': 'Apartamento',
        'preco': 390000,
        'condominio': 650,
        'area': 75,
        'quartos': 2,
        'vagas': 1,
        'amenities': ['BARBECUE_GRILL', 'GARDEN'],  # Jardim no condomínio != apto garden
        'unitSubTypes': ['UnitSubType_NONE'],
        'andar': 2,
        'total_andares': 3,
        'zero_means_ground': False,
        'titulo': 'Apartamento amplo 2 dormitórios no Canto do Forte',
        'descricao': 'Excelente apartamento de 75 m² no 2º andar de escada, prédio sem elevador, 1 vaga coletiva.',
    }
    item.update(overrides)
    return item


def run_tests():
    # 1. Caso válido padrão (2º andar de 3, sem elevador)
    ok, reason, res = pg.evaluate_candidate(base_item())
    assert ok and reason is None, f'Deveria aceitar: {reason}'
    assert res['bairro'] == 'Canto do Forte'
    assert res['elevador'] == 'Confirmado sem elevador'
    assert res['andar'] == '2º andar (de 3)'

    # 2. Variantes de nomes de bairros (Vila Guilhermina -> Guilhermina, Vila Tupi -> Tupi)
    for raw, expected in [
        ('Vila Guilhermina', 'Guilhermina'),
        ('Vila Tupi', 'Tupi'),
        ('Aviação', 'Aviação'),
        ('Boqueirão', 'Boqueirão'),
    ]:
        ok, _, res = pg.evaluate_candidate(base_item(bairro=raw))
        assert ok and res['bairro'] == expected

    # Bairro fora da lista
    ok, reason, _ = pg.evaluate_candidate(base_item(bairro='Cidade Ocian'))
    assert not ok and reason == 'bairro_fora'

    # 3. Elevador confirmado / mencionado -> REJEITAR
    ok, reason, _ = pg.evaluate_candidate(base_item(
        amenities=['ELEVATOR'],
        descricao='Apartamento amplo 2 quartos com elevador social.',
    ))
    assert not ok and reason == 'possui_elevador'

    # Sem menção a elevador -> ACEITAR
    ok, reason, res = pg.evaluate_candidate(base_item(
        amenities=[],
        descricao='Apartamento amplo 2 quartos, 2º andar, 1 vaga de garagem.',
    ))
    assert ok and res['elevador'] == 'Não menciona elevador'

    # 4. Térreo -> REJEITAR (mas "garagem no térreo" -> ACEITAR)
    ok, reason, _ = pg.evaluate_candidate(base_item(descricao='Apartamento térreo com quintal.'))
    assert not ok and reason == 'terreo'

    ok, reason, _ = pg.evaluate_candidate(base_item(
        andar=1,
        descricao='1º andar, prédio sem elevador, garagem no térreo e salão no térreo.',
    ))
    assert ok, f'Não deveria rejeitar garagem no térreo: {reason}'

    # unitFloor=0 no VivaReal significa "não informado", não térreo
    ok, reason, res = pg.evaluate_candidate(base_item(
        andar=0, total_andares=0, zero_means_ground=False,
        descricao='Apartamento amplo 2 quartos, sem elevador, 1 vaga.',
    ))
    assert ok and res['andar'] == 'Não informado'

    # 5. Último andar & Cobertura -> REJEITAR (mas "lazer na cobertura" -> ACEITAR)
    ok, reason, _ = pg.evaluate_candidate(base_item(andar=3, total_andares=3))
    assert not ok and reason == 'ultimo_andar'

    ok, reason, _ = pg.evaluate_candidate(base_item(
        andar=None, total_andares=None,
        descricao='Apartamento no 3º andar, prédio sem elevador.',
    ))
    assert not ok and reason == 'ultimo_andar_predio_baixo'

    ok, reason, _ = pg.evaluate_candidate(base_item(
        andar=None, total_andares=None,
        descricao='Apartamento no último andar com vista livre.',
    ))
    assert not ok and reason == 'ultimo_andar'

    ok, reason, _ = pg.evaluate_candidate(base_item(
        andar=2, total_andares=4,
        descricao='2º andar, prédio sem elevador com área de lazer na cobertura.',
    ))
    assert ok, f'Não deveria rejeitar lazer na cobertura: {reason}'

    # 6. Preço, Área, Quartos, Condomínio, Vagas
    assert not pg.evaluate_candidate(base_item(preco=420001))[0]
    assert pg.evaluate_candidate(base_item(preco=420000))[0]
    assert not pg.evaluate_candidate(base_item(area=69.9))[0]
    assert pg.evaluate_candidate(base_item(area=70))[0]
    assert not pg.evaluate_candidate(base_item(quartos=3))[0]
    assert not pg.evaluate_candidate(base_item(condominio=1001))[0]
    ok, _, res = pg.evaluate_candidate(base_item(condominio=0))
    assert ok and res['condominio'] is None
    assert not pg.evaluate_candidate(base_item(vagas=0, descricao='Sem vaga de garagem'))[0]
    assert pg.evaluate_candidate(base_item(vagas=None, descricao='2º andar, prédio sem elevador, vaga coletiva'))[0]

    print('ALL PRAIA GRANDE FILTER TESTS PASSED!')


if __name__ == '__main__':
    run_tests()
