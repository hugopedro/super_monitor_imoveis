#!/usr/bin/env python3
"""Coleta de apartamentos em Praia Grande (bairros nobres/médio-alto) até R$ 420 mil."""
from __future__ import annotations

import concurrent.futures
import json
import re
import sys
import time
import unicodedata
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

import cloudscraper
import requests
from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parent
OUT_DIR = ROOT / 'relatorio_coletado_pg'
OUT_DIR.mkdir(exist_ok=True)

MAX_PRICE = 420_000
MIN_PRICE = 1
MIN_AREA = 70
ROOMS = 2
MAX_CONDO = 1_000

TARGET_NEIGHBORHOODS = {
    'canto do forte': 'Canto do Forte',
    'forte': 'Canto do Forte',
    'boqueirao': 'Boqueirão',
    'guilhermina': 'Guilhermina',
    'vila guilhermina': 'Guilhermina',
    'aviacao': 'Aviação',
    'vila aviacao': 'Aviação',
    'tupi': 'Tupi',
    'vila tupi': 'Tupi',
}

SITE_LABELS = {
    'vivareal': 'Viva Real',
    'zap': 'Zap Imóveis',
    'chaves': 'Chaves na Mão',
    'proprietario': 'Proprietário Direto',
    'nova_casarao': 'Nova Casarão Imóveis',
    'agencia_da_praia': 'Agência da Praia Imóveis',
    'plaza': 'Plaza Imóveis',
    'casa_paris': 'Casa Paris Imóveis',
    'imigrantes': 'Imigrantes Imóveis',
    'praialar': 'Praialar Imóveis',
    'nova_kennedy': 'Imobiliária Nova Kennedy',
}

KENLO_SITES = {
    'nova_casarao': 'https://www.novacasarao.com.br/',
    'agencia_da_praia': 'https://www.agenciadapraia.com.br/',
    'plaza': 'https://www.litoralplazaimoveis.com.br/',
}

PRAEDIUM_SITES = {
    'imigrantes': 'https://imigrantesimoveis.com.br/',
    'nova_kennedy': 'https://novakennedy.com.br/',
}

USER_AGENT = (
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
    'AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36'
)


def make_session() -> requests.Session:
    session = requests.Session()
    session.headers.update({'User-Agent': USER_AGENT})
    return session


def norm(value: Any) -> str:
    text = unicodedata.normalize('NFKD', str(value or '').lower())
    text = ''.join(ch for ch in text if not unicodedata.combining(ch))
    return ' '.join(re.sub(r'[^a-z0-9]+', ' ', text).split())


def canonical_neighborhood(raw: Any) -> str | None:
    cleaned = norm(raw)
    if cleaned in TARGET_NEIGHBORHOODS:
        return TARGET_NEIGHBORHOODS[cleaned]
    for prefix in ('jardim ', 'bairro ', 'balneario ', 'cidade '):
        if cleaned.startswith(prefix):
            stripped = cleaned[len(prefix):]
            if stripped in TARGET_NEIGHBORHOODS:
                return TARGET_NEIGHBORHOODS[stripped]
    return None


def number(value: Any) -> float | None:
    if isinstance(value, list):
        value = value[0] if value else None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if value is None:
        return None
    raw = str(value).strip().replace('R$', '').replace('m²', '').replace('m2', '').strip()
    match = re.search(r'-?\d[\d.,]*', raw)
    if not match:
        return None
    token = match.group(0)
    if ',' in token:
        token = token.replace('.', '').replace(',', '.')
    elif re.fullmatch(r'\d{1,3}(?:\.\d{3})+', token):
        token = token.replace('.', '')
    try:
        return float(token)
    except ValueError:
        return None


def clean_condo(value: Any) -> float | None:
    amount = number(value)
    if amount is None or amount <= 0:
        return None
    return amount


def parse_elevator_status(
    text: str,
    amenities: list[str] | None = None,
    elevator_count: float | None = None,
) -> tuple[bool, str]:
    """Retorna se o elevador está confirmado e o rótulo a exibir no relatório."""
    normalized = norm(text)
    amenity_norm = norm(' '.join(str(a) for a in (amenities or [])))

    explicit_no = bool(re.search(
        r'\b(?:sem|nao possui|nao tem|nao conta com|nao ha|dispensa)\s+(?:\w+\s+)?elevador(?:es)?\b'
        r'|\bpredio\s+de\s+escada\b|\bedificio\s+de\s+escada\b|\bsomente\s+escada\b|\bapenas\s+escada\b',
        normalized,
    ))
    if explicit_no:
        return False, 'Confirmado sem elevador'

    if elevator_count is not None and elevator_count > 0:
        return True, 'Confirmado com elevador'

    if re.search(r'\belevator\b|\belevador(?:es)?\b', amenity_norm):
        return True, 'Confirmado com elevador'

    # Remove negations just in case, then check positive mentions in text
    if re.search(r'\belevador(?:es)?\b|\belevator\b|\belev\s+social\b', normalized):
        return True, 'Menciona elevador'

    return False, 'Não menciona elevador'


def parse_floor_and_rejection(
    text: str,
    title: str = '',
    subtypes: list[str] | None = None,
    unit_floor: float | None = None,
    total_floors: float | None = None,
    zero_means_ground: bool = True,
) -> tuple[str | None, str | None]:
    """Retorna (floor_label, reject_reason).

    reject_reason é None se o imóvel NÃO for térreo nem último andar/cobertura.
    """
    norm_text = norm(text)
    norm_title = norm(title)
    norm_sub = norm(' '.join(str(s) for s in (subtypes or [])))
    combined = f'{norm_title} {norm_text}'.strip()

    # 1. Cobertura / Penthouse / Garden em subtipo ou título
    if re.search(r'\bpenthouse\b|\bcobertura\b', norm_sub):
        return None, 'cobertura'
    if re.search(r'\bgarden\b|\bterreo\b|\bquintal\b', norm_sub):
        return None, 'terreo_ou_garden'
    if re.search(r'\bcobertura\b|\bpenthouse\b', norm_title):
        return None, 'cobertura'
    if re.search(r'\bterreo\b|\bterrea\b|\bgarden\b|\bquintal\b', norm_title):
        return None, 'terreo_ou_garden'

    # 2. Menções explícitas de térreo / garden na descrição (evitando falso positivo de "lazer no térreo")
    ground_facility = (
        r'(?:garagem|estacionamento|vaga|vagas|lazer|salao|portaria|hall|recepcao|comercio|'
        r'loja|lojas|churrasqueira|piscina|academia|playground|bicicletario|zeladoria|'
        r'area\s+comum|espaco|mercadi\w*|mercado|lavanderia|banheiro|wc|acesso)\s+(?:no\s+|fica\s+no\s+|ao\s+|pelo\s+)?terreo'
    )
    cleaned_for_ground = re.sub(ground_facility, ' ', norm_text)
    cleaned_for_ground = re.sub(r'\bterreo\s+(?:com\s+)?(?:garagem|lazer|portaria|comercio|lojas?|salao)\b', ' ', cleaned_for_ground)
    if re.search(
        r'\b(?:apartamento|apto|ap|unidade|imovel|andar|pavimento|localizado\s+no|fica\s+no|no)\s+terreo\b'
        r'|\bterreo\b'
        r'|\b(?:apartamento|apto|ap|unidade)\s+garden\b'
        r'|\bquintal\s+privativo\b|\barea\s+privativa\s+terrea\b',
        cleaned_for_ground,
    ):
        return 'Térreo', 'terreo'

    # 3. Menções explícitas de último andar ou cobertura (evitando "lazer/piscina/salão na cobertura")
    rooftop_facility = (
        r'(?:lazer|piscina|salao|saloes|churrasqueira|espaco\s+gourmet|area\s+gourmet|'
        r'solarium|solario|deck|academia|playground|terra[cç]o\s+coletivo|area\s+de\s+lazer|'
        r'area\s+comum|vista|mirante|sauna|spa|ofuro|jacuzzi|quadra)\s+(?:na\s+|em\s+|da\s+)?cobertura'
        r'|\bcobertura\s+(?:com\s+)?(?:piscina|lazer|salao|churrasqueira|solarium|gourmet|area\s+de\s+lazer)\b'
        r'|\barea\s+de\s+lazer\s+no\s+ultimo\s+andar\b'
    )
    cleaned_for_roof = re.sub(rooftop_facility, ' ', norm_text)
    if re.search(r'\bultimo\s+andar\b|\bultimo\s+pavimento\b|\bultima\s+laje\b|\bpenthouse\b', cleaned_for_roof):
        return 'Último andar', 'ultimo_andar'
    if re.search(r'\b(?:apartamento|apto|ap|unidade|imovel|tipo)\s+(?:de\s+)?cobertura\b|\bcobertura\s+(?:duplex|linear|triplex|a\s+venda)\b', cleaned_for_roof):
        return 'Cobertura', 'cobertura'

    # 4. Extrair andar e total de andares do prédio (numérico ou textual)
    detected_floor: int | None = None
    if unit_floor is not None:
        floor_int = int(unit_floor)
        if floor_int == 0 and zero_means_ground:
            return 'Térreo', 'terreo'
        if floor_int > 0:
            detected_floor = floor_int

    detected_total: int | None = int(total_floors) if (total_floors is not None and total_floors > 0) else None

    if detected_total is None:
        m_tot = re.search(
            r'\b(?:predio|edificio|torre|bloco|condominio)\s+(?:de|com)\s+(\d{1,2})\s+andares\b'
            r'|\b(\d{1,2})\s+andares\s+(?:sem\s+elevador|de\s+escada)\b',
            combined,
        )
        if m_tot:
            detected_total = int(m_tot.group(1) or m_tot.group(2))

    if detected_floor is None:
        m_fl = re.search(
            r'\b(\d{1,2})\s*(?:o|a)?\s*andar\b'
            r'|\bandar\s*[:\-]?\s*(\d{1,2})\b'
            r'|\b(primeiro|segundo|terceiro|quarto)\s+andar\b',
            combined,
        )
        if m_fl:
            word_map = {'primeiro': 1, 'segundo': 2, 'terceiro': 3, 'quarto': 4}
            raw_fl = m_fl.group(1) or m_fl.group(2) or m_fl.group(3)
            # Evitar falsos positivos como "3 andares" ou "100m do 1o andar" ou "a partir do 1o andar"
            detected_floor = word_map[raw_fl] if raw_fl in word_map else int(raw_fl)

    # Checar se explicitamente "3 lances de escada" -> 3º andar
    if detected_floor is None and re.search(r'\b(?:3|tres)\s+lances?\s+de\s+escada\b', combined):
        detected_floor = 3

    if detected_floor == 0:
        return 'Térreo', 'terreo'

    if detected_floor is not None and detected_total is not None:
        if detected_floor >= detected_total:
            return f'{detected_floor}º andar (último de {detected_total})', 'ultimo_andar'
        # Em prédios baixos de 4 pavimentos (térreo + 3 andares), 3º andar também é o último
        if detected_floor == 3 and detected_total == 3:
            return '3º andar (último)', 'ultimo_andar'

    # Em prédios baixos de Praia Grande, o 3º andar costuma ser o último pavimento.
    if detected_floor is not None and detected_floor == 3 and (detected_total is None or detected_total <= 3):
        if not re.search(r'\b(?:4|quatro|5|cinco)\s+andares\b', combined):
            return '3º andar (último em prédio baixo)', 'ultimo_andar_predio_baixo'

    # Andares altos e prédios altos são permitidos; elevador não é mais motivo de exclusão.
    if detected_floor is not None and detected_floor >= 5:
        return f'{detected_floor}º andar', None
    if detected_total is not None and detected_total >= 5:
        floor_lbl = f'{detected_floor}º andar (prédio {detected_total} andares)' if detected_floor else f'Prédio {detected_total} andares'
        return floor_lbl, None

    if detected_floor is not None:
        if detected_total:
            return f'{detected_floor}º andar (de {detected_total})', None
        return f'{detected_floor}º andar', None

    return None, None


def evaluate_candidate(candidate: dict[str, Any]) -> tuple[bool, str | None, dict[str, Any]]:
    """Valida um candidato já enriquecido com ficha completa contra todas as regras de PG."""
    city = norm(candidate.get('cidade'))
    if city and 'praia grande' not in city:
        return False, 'outra_cidade', candidate

    nb = canonical_neighborhood(candidate.get('bairro'))
    if not nb:
        return False, 'bairro_fora', candidate

    kind = norm(candidate.get('tipo') or 'apartamento')
    if kind and not any(k in kind for k in ('apartamento', 'apto', 'padrao')):
        return False, 'tipo_nao_apartamento', candidate
    if any(bad in kind for bad in ('cobertura', 'garden', 'terreo', 'kitnet', 'studio', 'flat', 'casa', 'sobrado', 'terreno', 'comercial')):
        return False, 'tipo_excluido', candidate

    title = str(candidate.get('titulo') or '')
    title_norm = norm(title)
    if re.search(r'\b(?:para\s+locacao|para\s+alugar|aluguel|temporada|kitnet|kitnete|quitinete|sobrado|casa\s+a\s+venda)\b', title_norm) and not re.search(r'\bvenda\b', title_norm):
        return False, 'aluguel_ou_outro_tipo', candidate
    if re.search(r'\b(?:kitnet|kitnete|quitinete|sobreposta|casa\s+isolada|casa\s+geminada|sobrado)\b', title_norm):
        return False, 'tipo_titulo_excluido', candidate

    price = number(candidate.get('preco'))
    if price is None or price < MIN_PRICE or price > MAX_PRICE:
        return False, 'preco_fora', candidate

    area = number(candidate.get('area'))
    if area is None or area < MIN_AREA:
        return False, 'area_menor_70', candidate

    rooms = number(candidate.get('quartos'))
    if rooms is None or int(rooms) != ROOMS:
        return False, 'quartos_diferente_2', candidate

    condo = clean_condo(candidate.get('condominio'))
    if condo is not None and condo > MAX_CONDO:
        return False, 'condominio_acima_1000', candidate

    detail_text = str(candidate.get('descricao') or '')
    combined_text = f"{title} {detail_text}"
    combined_norm = norm(combined_text)

    spots = number(candidate.get('vagas'))
    collective = bool(re.search(
        r'\b(?:vaga|garagem)\s+(?:coletiv\w*|rotativ\w*|indeterminad\w*|suficiente)\b'
        r'|\bcoletiv[ao]\b.*\bgaragem\b|\bgaragem\s+coletiva\b',
        combined_norm,
    )) or ('coletiv' in norm(candidate.get('tipovagas')))
    no_parking = bool(re.search(r'\bsem\s+vaga\b|\bsem\s+garagem\b|\bnao\s+possui\s+vaga\b', combined_norm)) and not collective
    if no_parking or ((spots is None or spots < 1) and not collective):
        return False, 'sem_vaga', candidate

    has_elev, elev_label = parse_elevator_status(
        combined_text,
        amenities=candidate.get('amenities'),
        elevator_count=number(candidate.get('numeroelevador')),
    )
    floor_label, floor_reject = parse_floor_and_rejection(
        detail_text,
        title=title,
        subtypes=candidate.get('unitSubTypes'),
        unit_floor=number(candidate.get('andar')),
        total_floors=number(candidate.get('total_andares')),
        zero_means_ground=bool(candidate.get('zero_means_ground', True)),
    )
    if floor_reject:
        return False, floor_reject, candidate

    vagas_display = candidate.get('vagas_display')
    if not vagas_display:
        if spots is not None and spots >= 1:
            vagas_display = f"{int(spots)} coletiva" if collective else str(int(spots))
        elif collective:
            vagas_display = '1 coletiva'
        else:
            vagas_display = '1'

    result = {
        'site': candidate['site'],
        'id': str(candidate['id']),
        'url': candidate['url'],
        'bairro': nb,
        'endereco': candidate.get('endereco') or None,
        'preco': price,
        'condominio': condo,
        'iptu': clean_condo(candidate.get('iptu')),
        'area': area,
        'quartos': int(rooms),
        'suites': int(number(candidate.get('suites')) or 0),
        'banheiros': int(number(candidate.get('banheiros')) or 0),
        'vagas': vagas_display,
        'elevador': elev_label,
        'andar': floor_label or 'Não informado',
        'titulo': title[:250],
        'descricao_resumo': ' '.join(detail_text.split())[:600],
        'data_publicacao': candidate.get('data_publicacao'),
        'fotos': list(dict.fromkeys(candidate.get('fotos') or []))[:8],
    }
    return True, None, result


def extract_jsonld_date(soup: BeautifulSoup, url: str = '', item_id: str = '') -> str | None:
    for tag in soup.select('meta[property="article:published_time"], meta[itemprop="datePublished"], meta[name="datePublished"]'):
        if tag.get('content'):
            return tag['content']
    listing_types = {'RealEstateListing', 'Offer', 'Product', 'Residence', 'Apartment', 'SingleFamilyResidence'}
    fallback = None
    for tag in soup.select('script[type="application/ld+json"]'):
        try:
            data = json.loads(tag.string or tag.get_text())
        except (ValueError, TypeError):
            continue
        stack = [data]
        while stack:
            obj = stack.pop()
            if isinstance(obj, list):
                stack.extend(obj)
            elif isinstance(obj, dict):
                raw_type = obj.get('@type')
                types = set(raw_type) if isinstance(raw_type, list) else ({raw_type} if raw_type else set())
                stamp = obj.get('datePublished') or obj.get('datePosted')
                if stamp and (types & listing_types):
                    return stamp
                if obj.get('datePublished') and 'WebPage' in types:
                    obj_url = str(obj.get('url') or '')
                    if (item_id and f'/id-{item_id}/' in obj_url) or (url and obj_url.rstrip('/') == url.rstrip('/')):
                        fallback = obj['datePublished']
                stack.extend(obj.values())
    return fallback


def save_site(site: str, rows: list[dict], errors: list[str], total: int, rejected_stats: dict[str, int]) -> None:
    path = OUT_DIR / f'{site}.json'
    payload = {
        'site': site,
        'label': SITE_LABELS.get(site, site),
        'total': total,
        'rows': rows,
        'errors': errors,
        'rejected_stats': rejected_stats,
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding='utf-8')
    print(f'[{site}] total={total} aceitos={len(rows)} erros={len(errors)} descartes={rejected_stats}', flush=True)


# ==============================================================================
# 1 & 2. VIVAREAL & ZAP IMÓVEIS
# ==============================================================================

VR_ZAP_LOCATIONS = [
    ('Canto do Forte', 'BR>Sao Paulo>NULL>Praia Grande>Barrios>Canto do Forte'),
    ('Boqueirão', 'BR>Sao Paulo>NULL>Praia Grande>Barrios>Boqueirao'),
    ('Guilhermina', 'BR>Sao Paulo>NULL>Praia Grande>Barrios>Vila Guilhermina'),
    ('Aviação', 'BR>Sao Paulo>NULL>Praia Grande>Barrios>Aviacao'),
    ('Tupi', 'BR>Sao Paulo>NULL>Praia Grande>Barrios>Vila Tupi'),
]


def collect_portal(site: str) -> None:
    is_vr = site == 'vivareal'
    base_api = 'https://glue-api.vivareal.com/v2/listings' if is_vr else 'https://glue-api.zapimoveis.com.br/v2/listings'
    web_base = 'https://www.vivareal.com.br' if is_vr else 'https://www.zapimoveis.com.br'
    scraper = cloudscraper.create_scraper(browser={'browser': 'chrome', 'platform': 'windows', 'desktop': True})
    scraper.headers.update({
        'x-domain' if is_vr else 'X-Domain': '.vivareal.com.br' if is_vr else 'www.zapimoveis.com.br',
        'Referer': web_base + '/',
        'Origin': web_base,
        'Accept': 'application/json, text/plain, */*',
    })
    try:
        scraper.get(web_base + '/', timeout=12)
    except Exception:
        pass

    rows: list[dict] = []
    errors: list[str] = []
    rejected: dict[str, int] = {}
    seen_ids: set[str] = set()
    total = 0

    include_fields = (
        'search(result(listings(listing(id,title,description,pricingInfos,address,bedrooms,'
        'bathrooms,suites,parkingSpaces,usableAreas,totalAreas,floors,unitFloor,amenities,'
        'unitTypes,unitSubTypes,createdAt,updatedAt,portal),medias)),totalCount)'
    )

    for nb_name, loc_id in VR_ZAP_LOCATIONS:
        page = 1
        page_size = 20
        while True:
            params = {
                'business': 'SALE',
                'listingType': 'USED',
                'unitTypes': 'APARTMENT',
                'unitTypesV3': 'APARTMENT',
                'usageTypes': 'RESIDENTIAL',
                'bedrooms': '2',
                'parkingSpaces': '1',
                'usableAreasMin': str(MIN_AREA),
                'priceMax': str(MAX_PRICE),
                'addressCity': 'Praia Grande',
                'addressState': 'São Paulo',
                'addressLocationId': loc_id,
                'addressNeighborhood': nb_name,
                'addressType': 'neighborhood',
                'size': str(page_size),
                'from': str((page - 1) * page_size),
                'images': 'webp',
                'includeFields': include_fields,
                'filter': (
                    f'address.locationId:"{loc_id}" AND pricingInfos.price<={MAX_PRICE} '
                    f'AND bedrooms>=2 AND bedrooms<=2 AND (parkingSpaces>=1 OR parkingSpaces="1") '
                    f'AND usableAreas>={MIN_AREA}'
                ),
            }
            data = None
            for attempt in range(3):
                try:
                    resp = scraper.get(base_api, params=params, timeout=25)
                    if resp.status_code == 429:
                        time.sleep(2 + attempt * 2)
                        continue
                    resp.raise_for_status()
                    data = resp.json()
                    break
                except Exception as exc:
                    if attempt == 2:
                        errors.append(f'{nb_name} p.{page}: {type(exc).__name__}')
                    else:
                        time.sleep(1.5 + attempt)
            if not data or 'search' not in data:
                break
            result = data['search'].get('result', {})
            listings = result.get('listings', [])
            if not listings:
                break

            for raw in listings:
                d = raw.get('listing') or {}
                lid = str(d.get('id') or '')
                if not lid or lid in seen_ids:
                    continue
                seen_ids.add(lid)
                total += 1
                pricing_list = d.get('pricingInfos') or []
                sale_pricing = next(
                    (p for p in pricing_list if p.get('businessType') == 'SALE'),
                    next((p for p in pricing_list if not p.get('businessType')), {}),
                )
                addr = d.get('address') or {}
                street = addr.get('street') or ''
                street_num = addr.get('streetNumber') or ''
                full_addr = f'{street}, {street_num}'.strip(', ') if street else None

                medias = raw.get('medias') or []
                fotos = []
                for m in medias:
                    if m.get('type') == 'IMAGE' and m.get('url'):
                        u = (
                            m['url']
                            .replace('{action}', 'fit-in')
                            .replace('{width}', '800')
                            .replace('{height}', '600')
                            .replace('{description}', 'foto')
                        )
                        fotos.append(u)

                cand = {
                    'site': site,
                    'id': lid,
                    'url': f'{web_base}/imovel/{lid}/',
                    'cidade': addr.get('city') or 'Praia Grande',
                    'bairro': addr.get('neighborhood') or nb_name,
                    'endereco': full_addr,
                    'tipo': 'Apartamento',
                    'preco': sale_pricing.get('price'),
                    'condominio': sale_pricing.get('monthlyCondoFee'),
                    'iptu': sale_pricing.get('yearlyIptu'),
                    'area': d.get('usableAreas'),
                    'quartos': d.get('bedrooms'),
                    'suites': d.get('suites'),
                    'banheiros': d.get('bathrooms'),
                    'vagas': d.get('parkingSpaces'),
                    'amenities': d.get('amenities') or [],
                    'unitSubTypes': d.get('unitSubTypes') or [],
                    'andar': d.get('unitFloor'),
                    'total_andares': d.get('floors'),
                    'zero_means_ground': False,  # VivaReal/Zap usam unitFloor=0 para "não informado"
                    'titulo': d.get('title') or '',
                    'descricao': re.sub(r'<[^>]+>', ' ', str(d.get('description') or '')),
                    'data_publicacao': d.get('createdAt'),
                    'fotos': fotos[:6],
                }
                ok, reason, evaluated = evaluate_candidate(cand)
                if ok:
                    rows.append(evaluated)
                else:
                    rejected[reason or 'outro'] = rejected.get(reason or 'outro', 0) + 1

            count = data.get('totalCount') or data['search'].get('totalCount') or result.get('totalCount')
            if page * page_size >= 1000 or (count is not None and page * page_size >= int(count)) or len(listings) < page_size:
                break
            page += 1
            time.sleep(0.35)

    save_site(site, rows, errors, total, rejected)


# ==============================================================================
# 3. CHAVES NA MÃO
# ==============================================================================

def _chaves_next_data(soup: BeautifulSoup) -> str:
    parts = []
    for sc in soup.find_all('script'):
        txt = sc.string or sc.get_text() or ''
        if 'self.__next_f.push' in txt:
            for chunk in re.findall(r'self\.__next_f\.push\(\[1,"((?:\\.|[^"\\])*)"\]\)', txt):
                try:
                    parts.append(json.loads('"' + chunk + '"'))
                except Exception:
                    parts.append(chunk)
    return ''.join(parts)


def collect_chaves() -> None:
    base = 'https://www.chavesnamao.com.br/'
    session = make_session()
    slugs = [
        ('Canto do Forte', 'canto-do-forte'),
        ('Boqueirão', 'boqueirao'),
        ('Guilhermina', 'guilhermina'),
        ('Aviação', 'aviacao'),
        ('Tupi', 'tupi'),
    ]
    pre_cands: dict[str, dict] = {}
    errors: list[str] = []
    total = 0

    for nb_name, slug in slugs:
        url = f'{base}apartamentos-a-venda/sp-praia-grande/{slug}/2-quartos/'
        page = 1
        total_pages: int | None = None
        while total_pages is None or page <= total_pages:
            try:
                resp = session.get(url, params={'filtro': f'pmax:{MAX_PRICE},amin:{MIN_AREA}', 'pg': str(page)}, timeout=35)
                resp.raise_for_status()
            except Exception as exc:
                errors.append(f'{slug} p.{page}: {type(exc).__name__}')
                break
            soup = BeautifulSoup(resp.text, 'html.parser')
            data = _chaves_next_data(soup)
            paging = re.search(r'"pagination":(\d+),"totalPages":(\d+)', data)
            if paging:
                total_pages = min(int(paging.group(2)), 30)
            else:
                total_pages = page

            offers = []
            for sc in soup.select('script[type="application/ld+json"]'):
                try:
                    schema = json.loads(sc.string or sc.get_text())
                    if isinstance(schema, dict) and schema.get('@type') == 'RealEstateListing':
                        offers = (schema.get('offers') or {}).get('itemListElement') or []
                        break
                except Exception:
                    continue
            cards = {
                str(card.get('id', '')).removeprefix('rc-'): card
                for card in soup.find_all('div', class_=re.compile(r'card_card__'))
                if str(card.get('id', '')).startswith('rc-')
            }
            for offer in offers:
                href = offer.get('url') or ''
                match = re.search(r'/id-(\d+)', href)
                if not match or '/imovel/' not in href:
                    continue
                code = match.group(1)
                if code in pre_cands:
                    continue
                total += 1
                price = number(offer.get('price'))
                if price is None or price < MIN_PRICE or price > MAX_PRICE:
                    continue
                details = offer.get('itemOffered') or {}
                location = details.get('address') or {}
                nb_raw = location.get('addressLocality') or nb_name
                if not canonical_neighborhood(nb_raw):
                    continue
                card = cards.get(code)
                area = number((details.get('floorSize') or {}).get('unitText'))
                rooms = number(details.get('numberOfBedrooms'))
                spots = condo = None
                street = location.get('streetAddress')
                if card:
                    for node in card.select('p[aria-label]'):
                        lbl = node.get('aria-label', '')
                        n_lbl = norm(lbl)
                        if 'area util' in n_lbl:
                            area = number(lbl)
                        elif re.match(r'^\d+\s+quarto', n_lbl):
                            rooms = number(lbl)
                        elif re.match(r'^\d+\s+vaga', n_lbl):
                            spots = number(lbl)
                    condo_node = card.find(attrs={'aria-label': re.compile('^Condom', re.I)})
                    if condo_node:
                        condo = number(condo_node.get_text(' ', strip=True))
                    street_node = card.find('p', class_=re.compile('addressStreet'))
                    if street_node:
                        street = street_node.get_text(' ', strip=True)
                if (area is not None and area < MIN_AREA) or (rooms is not None and int(rooms) != ROOMS):
                    continue
                if condo is not None and condo > MAX_CONDO:
                    continue
                pre_cands[code] = {
                    'id': code,
                    'url': href,
                    'bairro': nb_raw,
                    'preco': price,
                    'area': area,
                    'quartos': rooms,
                    'vagas': spots,
                    'condominio': condo,
                    'endereco': street,
                    'titulo': offer.get('name') or '',
                }
            page += 1
            time.sleep(0.2)

    def fetch_detail(item: dict) -> tuple[bool, str | None, dict | None]:
        s = make_session()
        try:
            r = s.get(item['url'], timeout=30)
            if r.status_code in (404, 410):
                return False, 'indisponivel', None
            r.raise_for_status()
            soup = BeautifulSoup(r.text, 'html.parser')
            pub_date = extract_jsonld_date(soup, item['url'], item['id'])
            heading = soup.find('h1')
            if heading is None:
                return False, 'parse_error', None
            main = heading.find_parent('div')
            desc = main.get_text(' ', strip=True) if main else heading.get_text(' ', strip=True)
            feature_parts = []
            for label in soup.find_all(string=re.compile(r'^Área (?:privativa|comum)$', re.I)):
                grp = label.find_parent('span') or label.find_parent('div')
                if grp:
                    feature_parts.append(grp.get_text(' ', strip=True))
            features = ' '.join(feature_parts)

            area_node = soup.select_one('p[aria-label="area-util"]')
            rooms_node = soup.select_one('p[aria-label="Quartos"]')
            spots_node = soup.select_one('p[aria-label="Garagens"]')
            suites_node = soup.select_one('p[aria-label="Suítes"], p[aria-label="Suites"]')
            bath_node = soup.select_one('p[aria-label="Banheiros"]')
            addr_node = soup.select_one('h2.column')
            street = addr_node.get_text(' ', strip=True) if addr_node else item.get('endereco')
            if street and any(w in norm(street) for w in ('indisponivel', 'aproximada')):
                street = None

            data = _chaves_next_data(soup)
            code_esc = re.escape(str(item['id']))
            prices_match = re.search(r'"url":"[^"]*id-' + code_esc + r'/?",\s*"prices":(\{[^{}]+\})', data)
            price = item['preco']
            condo = item['condominio']
            iptu = None
            if prices_match:
                p_obj = json.loads(prices_match.group(1))
                price = number(p_obj.get('rawPrice')) or price
                condo = number(p_obj.get('condominiumFee'))
                iptu = number(p_obj.get('iptu'))

            fotos = []
            for img in soup.select('img[src*="chavesnamao"], img[src*="imoveis"]'):
                src = img.get('src') or ''
                if any(k in src for k in ('logo', 'icon', 'avatar', 'whatsapp')):
                    continue
                if src.startswith('http') and src not in fotos:
                    fotos.append(src)

            cand = {
                'site': 'chaves',
                'id': item['id'],
                'url': item['url'],
                'cidade': 'Praia Grande',
                'bairro': item['bairro'],
                'endereco': street,
                'tipo': 'Apartamento',
                'preco': price,
                'condominio': condo,
                'iptu': iptu,
                'area': number(area_node.get_text(' ', strip=True)) if area_node else item['area'],
                'quartos': number(rooms_node.get_text(' ', strip=True)) if rooms_node else item['quartos'],
                'suites': number(suites_node.get_text(' ', strip=True)) if suites_node else 0,
                'banheiros': number(bath_node.get_text(' ', strip=True)) if bath_node else 0,
                'vagas': number(spots_node.get_text(' ', strip=True)) if spots_node else item['vagas'],
                'titulo': heading.get_text(' ', strip=True) or item['titulo'],
                'descricao': desc + ' ' + features,
                'data_publicacao': pub_date,
                'fotos': fotos[:6],
            }
            ok, reason, res = evaluate_candidate(cand)
            return ok, reason, res if ok else None
        except Exception as exc:
            return False, f'err_{type(exc).__name__}', None

    rows: list[dict] = []
    rejected: dict[str, int] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        for ok, reason, res in pool.map(fetch_detail, pre_cands.values()):
            if ok and res:
                rows.append(res)
            else:
                rejected[reason or 'outro'] = rejected.get(reason or 'outro', 0) + 1

    save_site('chaves', rows, errors, total, rejected)


# ==============================================================================
# 4. PROPRIETÁRIO DIRETO
# ==============================================================================

def collect_proprietario() -> None:
    base = 'https://www.proprietariodireto.com.br/'
    session = make_session()
    slugs = [
        ('Canto do Forte', 'canto-do-forte'),
        ('Boqueirão', 'boqueirao'),
        ('Guilhermina', 'guilhermina'),
        ('Aviação', 'aviacao'),
        ('Tupi', 'tupi'),
        ('Tupi', 'vila-tupi'),
    ]
    pre_cands: dict[str, dict] = {}
    errors: list[str] = []
    total = 0

    for nb_name, slug in slugs:
        url: str | None = f'{base}venda/apartamento/sp/praia-grande/{slug}/direto-com-proprietario'
        visited: set[str] = set()
        while url and url not in visited and len(visited) < 40:
            visited.add(url)
            try:
                r = session.get(url, timeout=30)
                if r.status_code == 404:
                    break
                r.raise_for_status()
            except Exception as exc:
                errors.append(f'{slug}: {type(exc).__name__}')
                break
            soup = BeautifulSoup(r.text, 'html.parser')
            container = soup.select_one('.pd-search-cards')
            if not container:
                break
            for link in container.select('a[href*="/comprar-apartamento-"]'):
                card = link.find_parent('div', class_=re.compile(r'^style_card-property--(?:row|grid)__'))
                href = urljoin(base, link.get('href', ''))
                m_code = re.search(r'/(\d+)/?$', urlparse(href).path)
                if not card or not m_code:
                    continue
                code = m_code.group(1)
                if code in pre_cands:
                    continue
                total += 1
                text = card.get_text(' ', strip=True)
                clean = norm(text)
                m_price = re.search(r'\bvenda\s*R\$\s*([\d.,]+)', text, re.I)
                m_area = re.search(r'([\d.,]+)\s*m²', text, re.I)
                m_rooms = re.search(r'\b(\d+)\s+dormitorio', clean)
                m_spots = re.search(r'\b(\d+)\s+vaga', clean)
                price = number(m_price.group(1)) if m_price else None
                # Proprietário Direto abbreviates thousands in cards and titles (e.g. "R$ 260" = R$ 260 mil).
                if price is not None and 0 < price < 1_000:
                    price *= 1_000
                area = number(m_area.group(1)) if m_area else None
                rooms = number(m_rooms.group(1)) if m_rooms else None
                if (price is None or price < MIN_PRICE or price > MAX_PRICE
                        or area is None or area < MIN_AREA or rooms != ROOMS):
                    continue
                addr_node = card.find('div', class_=re.compile(r'^style_card-property__addr__'))
                pre_cands[code] = {
                    'id': code,
                    'url': href,
                    'bairro': nb_name,
                    'preco': price,
                    'area': area,
                    'quartos': rooms,
                    'vagas': number(m_spots.group(1)) if m_spots else None,
                    'endereco': addr_node.get_text(' ', strip=True) if addr_node else None,
                    'titulo': text[:250],
                }
            next_link = soup.select_one('a[rel="next"][href]')
            url = urljoin(base, next_link['href']) if next_link else None
            time.sleep(0.2)

    def fetch_detail(item: dict) -> tuple[bool, str | None, dict | None]:
        s = make_session()
        try:
            r = s.get(item['url'], timeout=30)
            if r.status_code in (404, 410):
                return False, 'indisponivel', None
            r.raise_for_status()
            soup = BeautifulSoup(r.text, 'html.parser')
            root = soup.select_one('.pd-property-show-root')
            if not root:
                return False, 'parse_error', None
            content = root.get_text(' ', strip=True)
            condo = iptu = None
            for row in root.select('.pd-cost-row'):
                rt = row.get_text(' ', strip=True)
                if norm(rt).startswith('condominio'):
                    condo = number(rt)
                elif norm(rt).startswith('iptu'):
                    iptu = number(rt)
            fotos = [
                img.get('src') for img in root.select('img[src]')
                if img.get('src', '').startswith('http') and 'logo' not in img.get('src', '').lower()
            ]
            cand = {
                'site': 'proprietario',
                'id': item['id'],
                'url': item['url'],
                'cidade': 'Praia Grande',
                'bairro': item['bairro'],
                'endereco': item['endereco'],
                'tipo': 'Apartamento',
                'preco': item['preco'],
                'condominio': condo,
                'iptu': iptu,
                'area': item['area'],
                'quartos': item['quartos'],
                'vagas': item['vagas'],
                'titulo': item['titulo'],
                'descricao': content,
                'data_publicacao': extract_jsonld_date(soup, item['url'], item['id']),
                'fotos': fotos[:6],
            }
            ok, reason, res = evaluate_candidate(cand)
            return ok, reason, res if ok else None
        except Exception as exc:
            return False, f'err_{type(exc).__name__}', None

    rows: list[dict] = []
    rejected: dict[str, int] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        for ok, reason, res in pool.map(fetch_detail, pre_cands.values()):
            if ok and res:
                rows.append(res)
            else:
                rejected[reason or 'outro'] = rejected.get(reason or 'outro', 0) + 1

    save_site('proprietario', rows, errors, total, rejected)


# ==============================================================================
# 5, 6, 7. KENLO AGENCIES (Nova Casarão, Agência da Praia, Plaza)
# ==============================================================================

def collect_kenlo(site: str) -> None:
    base = KENLO_SITES[site]
    session = make_session()
    pre_cands: dict[str, dict] = {}
    errors: list[str] = []
    seen_codes: set[str] = set()
    nb_slugs = [
        'canto-do-forte', 'boqueirao', 'guilhermina', 'vila-guilhermina',
        'aviacao', 'tupi', 'vila-tupi',
    ]

    for slug in nb_slugs:
        for page in range(1, 30):
            try:
                resp = session.get(
                    f'{base}imoveis/a-venda/apartamento/praia-grande/{slug}',
                    params={'preco-de-venda': f'~{MAX_PRICE}', 'dormitorios': '2', 'pagina': page},
                    timeout=35,
                )
                if resp.status_code == 404:
                    break
                resp.raise_for_status()
            except Exception as exc:
                errors.append(f'{slug} p.{page}: {type(exc).__name__}')
                break

            soup = BeautifulSoup(resp.content, 'html.parser')
            cards = soup.select('a.card-with-buttons[href*="/imovel/"]')
            if not cards:
                break
            added_this_page = 0
            for card in cards:
                href = urljoin(base, card.get('href', ''))
                code = urlparse(href).path.rstrip('/').split('/')[-1]
                if not code or code in seen_codes:
                    continue
                seen_codes.add(code)
                added_this_page += 1
                text = card.get_text(' ', strip=True)
                m_dist = re.search(r'\bApartamento\s+(.+?)\s+-\s+Praia\s+Grande\s+-\s+SP\b', text, re.I)
                nb_raw = m_dist.group(1) if m_dist else slug.replace('-', ' ')
                if not canonical_neighborhood(nb_raw):
                    continue
                m_price = re.search(r'\bVenda\s+R\$\s*([\d.,]+)', text, re.I)
                m_area = re.search(r'(\d+(?:[.,]\d+)?)\s*m²', text, re.I)
                m_rooms = re.search(r'\b(\d+)\s+Quartos?\b', text, re.I)
                m_suites = re.search(r'\b(\d+)\s+Su[ií]tes?\b', text, re.I)
                m_bath = re.search(r'\b(\d+)\s+Banheiros?\b', text, re.I)
                m_spots = re.search(r'\b(\d+)\s+Vagas?\b', text, re.I)
                price = number(m_price.group(1)) if m_price else None
                area = number(m_area.group(1)) if m_area else None
                rooms = number(m_rooms.group(1)) if m_rooms else None
                if (price is None or price < MIN_PRICE or price > MAX_PRICE
                        or (area is not None and area < MIN_AREA)
                        or (rooms is not None and int(rooms) != ROOMS)):
                    continue
                pre_cands[code] = {
                    'id': code,
                    'url': href,
                    'bairro': nb_raw,
                    'preco': price,
                    'area': area,
                    'quartos': rooms,
                    'suites': number(m_suites.group(1)) if m_suites else 0,
                    'banheiros': number(m_bath.group(1)) if m_bath else 0,
                    'vagas': number(m_spots.group(1)) if m_spots else None,
                    'titulo': text[:250],
                }
            if added_this_page == 0 or len(cards) < 12:
                break
            time.sleep(0.15)

    def fetch_detail(item: dict) -> tuple[bool, str | None, dict | None]:
        s = make_session()
        try:
            r = s.get(item['url'], timeout=30)
            if r.status_code in (404, 410):
                return False, 'indisponivel', None
            r.raise_for_status()
            soup = BeautifulSoup(r.content, 'html.parser')
            desc_node = soup.select_one('.box-description')
            if not desc_node:
                return False, 'parse_error', None
            caract_parts = []
            for sec in soup.select('section.box-detail'):
                h = sec.find(['h2', 'h3'])
                if h and any(w in norm(h.get_text(' ', strip=True)) for w in ('caracteristicas', 'lazer', 'condominio', 'detalhes')):
                    caract_parts.append(sec.get_text(' ', strip=True))
            desc_text = ' '.join([desc_node.get_text(' ', strip=True), *caract_parts])

            condo = iptu = None
            for tax in soup.select('.taxes .tax'):
                lbl = tax.get_text(' ', strip=True)
                nlbl = norm(lbl)
                if nlbl.startswith('condominio'):
                    condo = number(lbl)
                elif nlbl.startswith('iptu'):
                    iptu = number(lbl)
            addr_node = soup.select_one('address.address-card__content__address')
            addr = addr_node.get_text(' ', strip=True) if addr_node else None

            fotos = []
            for img in soup.select('img[src*="kenlo"], img[data-src*="kenlo"], img[src*="ingaia"], img[data-src*="ingaia"], img[src*="valuegaia"]'):
                src = img.get('data-src') or img.get('src') or ''
                if src.startswith('//'):
                    src = 'https:' + src
                if src.startswith('http') and not any(b in src.lower() for b in ('logo', 'icon', 'avatar')) and src not in fotos:
                    fotos.append(src)

            cand = {
                'site': site,
                'id': item['id'],
                'url': item['url'],
                'cidade': 'Praia Grande',
                'bairro': item['bairro'],
                'endereco': addr,
                'tipo': 'Apartamento',
                'preco': item['preco'],
                'condominio': condo,
                'iptu': iptu,
                'area': item['area'],
                'quartos': item['quartos'],
                'suites': item['suites'],
                'banheiros': item['banheiros'],
                'vagas': item['vagas'],
                'titulo': item['titulo'],
                'descricao': desc_text,
                'data_publicacao': extract_jsonld_date(soup, item['url'], item['id']),
                'fotos': fotos[:6],
            }
            ok, reason, res = evaluate_candidate(cand)
            return ok, reason, res if ok else None
        except Exception as exc:
            return False, f'err_{type(exc).__name__}', None

    rows: list[dict] = []
    rejected: dict[str, int] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        for ok, reason, res in pool.map(fetch_detail, pre_cands.values()):
            if ok and res:
                rows.append(res)
            else:
                rejected[reason or 'outro'] = rejected.get(reason or 'outro', 0) + 1

    save_site(site, rows, errors, len(seen_codes), rejected)


# ==============================================================================
# 8. CASA PARIS IMÓVEIS (/dados/indice.json)
# ==============================================================================

def collect_casa_paris() -> None:
    base = 'https://www.casaparisimoveis.com.br'
    session = make_session()
    errors: list[str] = []
    try:
        resp = session.get(base + '/dados/indice.json', timeout=30)
        resp.raise_for_status()
        index_items = resp.json()
    except Exception as exc:
        save_site('casa_paris', [], [f'indice.json: {type(exc).__name__}'], 0, {})
        return

    pre_cands = []
    for x in index_items:
        if norm(x.get('t')) != 'apartamento':
            continue
        if not canonical_neighborhood(x.get('bn') or x.get('b')):
            continue
        price = number(x.get('p'))
        area = number(x.get('a'))
        rooms = number(x.get('q'))
        if (price is None or price < MIN_PRICE or price > MAX_PRICE
                or area is None or area < MIN_AREA or rooms != ROOMS):
            continue
        pre_cands.append(x)

    def fetch_detail(x: dict) -> tuple[bool, str | None, dict | None]:
        s = make_session()
        url = base + x['u']
        try:
            r = s.get(url, timeout=30)
            if r.status_code in (404, 410):
                return False, 'indisponivel', None
            r.raise_for_status()
            soup = BeautifulSoup(r.text, 'html.parser')
            main = soup.select_one('main') or soup.body
            # Remove related/similar property sections to avoid keyword leakage (e.g. "elevador" in another listing)
            if main:
                for rel in main.select('[class*="simil"], [class*="relac"], [class*="outros"], section.grid'):
                    if any(k in norm(rel.get_text(' ', strip=True)[:80]) for k in ('similares', 'relacionados', 'veja tambem', 'outros imoveis')):
                        rel.decompose()
            text = main.get_text(' ', strip=True) if main else ''

            m_condo = re.search(r'Condom[ií]nio\s*:?\s*R\$\s*([\d.,]+)', text, re.I)
            m_iptu = re.search(r'IPTU\s*:?\s*R\$\s*([\d.,]+)', text, re.I)
            fotos = []
            if x.get('f'):
                fotos.append(x['f'])
            for img in (main.select('img[src*="imoview"]') if main else []):
                src = img.get('src') or ''
                if src.startswith('http') and src not in fotos:
                    fotos.append(src)

            cand = {
                'site': 'casa_paris',
                'id': str(x.get('c')),
                'url': url,
                'cidade': 'Praia Grande',
                'bairro': x.get('bn') or x.get('b'),
                'endereco': None,
                'tipo': 'Apartamento',
                'preco': x.get('p'),
                'condominio': m_condo.group(1) if m_condo else None,
                'iptu': m_iptu.group(1) if m_iptu else None,
                'area': x.get('a'),
                'quartos': x.get('q'),
                'suites': x.get('s') or 0,
                'vagas': x.get('v'),
                'titulo': x.get('h') or f"Apartamento em {x.get('bn')}",
                'descricao': text,
                'data_publicacao': extract_jsonld_date(soup, url, str(x.get('c'))),
                'fotos': fotos[:6],
            }
            ok, reason, res = evaluate_candidate(cand)
            return ok, reason, res if ok else None
        except Exception as exc:
            return False, f'err_{type(exc).__name__}', None

    rows: list[dict] = []
    rejected: dict[str, int] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        for ok, reason, res in pool.map(fetch_detail, pre_cands):
            if ok and res:
                rows.append(res)
            else:
                rejected[reason or 'outro'] = rejected.get(reason or 'outro', 0) + 1

    save_site('casa_paris', rows, errors, len(index_items), rejected)


# ==============================================================================
# 9 & 10. PRAEDIUM AGENCIES (Imigrantes Imóveis, Imobiliária Nova Kennedy)
# ==============================================================================

def collect_praedium(site: str) -> None:
    base = PRAEDIUM_SITES[site]
    session = make_session()
    pre_cands: dict[str, dict] = {}
    seen_codes: set[str] = set()
    errors: list[str] = []

    for page in range(1, 40):
        try:
            resp = session.get(
                base + 'apartamento/a-venda/praia-grande-sp',
                params={'preco-maximo': str(MAX_PRICE), 'pagina': page},
                timeout=35,
            )
            resp.raise_for_status()
            resp.encoding = 'utf-8'
        except Exception as exc:
            errors.append(f'p.{page}: {type(exc).__name__}')
            break

        soup = BeautifulSoup(resp.text, 'html.parser')
        links = soup.select('a.property-card-link.d-block:not(.image_area)')
        if not links:
            break
        added = 0
        for link in links:
            href = urljoin(base, link.get('href', ''))
            m_id = re.search(r'id-(\d+)', href)
            if not m_id:
                continue
            code = m_id.group(1)
            if code in seen_codes:
                continue
            seen_codes.add(code)
            added += 1
            card = link.find_parent('div', class_='thumbnail_one')
            card_text = card.get_text(' ', strip=True) if card else link.get_text(' ', strip=True)
            link_text = link.get_text(' ', strip=True)

            # Extract neighborhood from text or URL
            m_place = re.search(r'(?:m²|quartos?|quarto)\s+([^,]+),\s*Praia\s+Grande', link_text, re.I)
            if not m_place:
                m_place = re.search(r'\b([^,\-–]+),\s*Praia\s+Grande', card_text, re.I)
            nb_raw = m_place.group(1).strip() if m_place else ''
            if not canonical_neighborhood(nb_raw):
                # Fallback to URL slug
                for slug_k, nb_v in [
                    ('canto-do-forte', 'Canto do Forte'), ('boqueirao', 'Boqueirão'),
                    ('guilhermina', 'Guilhermina'), ('aviacao', 'Aviação'), ('tupi', 'Tupi'),
                ]:
                    if f'-{slug_k}-praia-grande' in href.lower():
                        nb_raw = nb_v
                        break
            if not canonical_neighborhood(nb_raw):
                continue

            m_price = re.search(r'R\$\s*([\d.,]+)', card_text)
            m_area = re.search(r'(\d+(?:[.,]\d+)?)\s*m²', card_text, re.I)
            m_rooms = re.search(r'\b(\d+)\s+Quartos?\b', card_text, re.I)
            m_spots = re.search(r'\b(\d+)\s+Vagas?\b', card_text, re.I)
            price = number(m_price.group(1)) if m_price else None
            area = number(m_area.group(1)) if m_area else None
            rooms = number(m_rooms.group(1)) if m_rooms else None
            if (price is None or price < MIN_PRICE or price > MAX_PRICE
                    or (area is not None and area < MIN_AREA)
                    or (rooms is not None and int(rooms) != ROOMS)):
                continue
            pre_cands[code] = {
                'id': code,
                'url': href,
                'bairro': nb_raw,
                'preco': price,
                'area': area,
                'quartos': rooms,
                'vagas': number(m_spots.group(1)) if m_spots else None,
                'titulo': link_text[:250],
            }
        if added == 0:
            break
        time.sleep(0.15)

    def fetch_detail(item: dict) -> tuple[bool, str | None, dict | None]:
        s = make_session()
        try:
            r = s.get(item['url'], timeout=30)
            if r.status_code in (404, 410):
                return False, 'indisponivel', None
            r.raise_for_status()
            r.encoding = 'utf-8'
            soup = BeautifulSoup(r.text, 'html.parser')
            # Remove header, footer, and similar listings blocks so we only inspect THIS property
            for bad in soup.select('header, footer, nav, .similar-properties, .related-properties, #imoveis-semelhantes'):
                bad.decompose()
            for heading in soup.find_all(['h2', 'h3', 'h4']):
                if any(w in norm(heading.get_text(' ', strip=True)) for w in ('semelhantes', 'similares', 'outros imoveis', 'veja tambem')):
                    parent = heading.find_parent('section') or heading.find_parent('div', class_=re.compile(r'row|section|container'))
                    if parent:
                        parent.decompose()
            text = soup.get_text(' ', strip=True)

            m_condo = re.search(r'Condom[ií]nio\s*R\$\s*([\d.,]+)', text, re.I)
            m_iptu = re.search(r'IPTU\s*R\$\s*([\d.,]+)', text, re.I)
            m_area = re.search(r'([\d.,]+)\s*m²\s*(?:área\s*útil|area\s*util|privativa)', text, re.I)
            m_suites = re.search(r'\b(\d+)\s+su[ií]tes?\b', text, re.I)
            m_bath = re.search(r'\b(\d+)\s+banheiros?\b', text, re.I)
            m_spots = re.search(r'\b(\d+)\s+vagas?\b', text, re.I)

            fotos = []
            for img in soup.select('img[src*="praedium"], img[data-src*="praedium"]'):
                src = img.get('data-src') or img.get('src') or ''
                if src.startswith('//'):
                    src = 'https:' + src
                if any(b in src.lower() for b in ('logo', 'icon', 'avatar', 'whatsapp', 'a-n-1', 'banner')):
                    continue
                if src.startswith('http') and src not in fotos:
                    # Prefer larger version when _sm.jpg
                    fotos.append(src.replace('_sm.', '_lg.'))

            cand = {
                'site': site,
                'id': item['id'],
                'url': item['url'],
                'cidade': 'Praia Grande',
                'bairro': item['bairro'],
                'endereco': None,
                'tipo': 'Apartamento',
                'preco': item['preco'],
                'condominio': m_condo.group(1) if m_condo else None,
                'iptu': m_iptu.group(1) if m_iptu else None,
                'area': number(m_area.group(1)) if m_area else item['area'],
                'quartos': item['quartos'],
                'suites': number(m_suites.group(1)) if m_suites else 0,
                'banheiros': number(m_bath.group(1)) if m_bath else 0,
                'vagas': item['vagas'] if item['vagas'] is not None else (number(m_spots.group(1)) if m_spots else None),
                'titulo': item['titulo'],
                'descricao': text,
                'data_publicacao': extract_jsonld_date(soup, item['url'], item['id']),
                'fotos': fotos[:6],
            }
            ok, reason, res = evaluate_candidate(cand)
            return ok, reason, res if ok else None
        except Exception as exc:
            return False, f'err_{type(exc).__name__}', None

    rows: list[dict] = []
    rejected: dict[str, int] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        for ok, reason, res in pool.map(fetch_detail, pre_cands.values()):
            if ok and res:
                rows.append(res)
            else:
                rejected[reason or 'outro'] = rejected.get(reason or 'outro', 0) + 1

    save_site(site, rows, errors, len(seen_codes), rejected)


# ==============================================================================
# 11. PRAIALAR IMÓVEIS (Next.js RSC)
# ==============================================================================

def collect_praialar() -> None:
    base = 'https://www.praialarimoveis.com.br'
    session = make_session()
    try:
        r = session.get(base + '/imoveis?modo=venda', timeout=35)
        r.raise_for_status()
        chunks = re.findall(r'self\.__next_f\.push\(\[1,"((?:\\.|[^"\\])*)"\]\)', r.text)
        decoded = ''.join(json.loads('"' + c + '"') for c in chunks)
        start = decoded.find('"buildings":[') + len('"buildings":')
        depth, in_str, esc, end = 0, False, False, start
        for i, ch in enumerate(decoded[start:], start):
            if in_str:
                if esc:
                    esc = False
                elif ch == '\\':
                    esc = True
                elif ch == '"':
                    in_str = False
            else:
                if ch == '"':
                    in_str = True
                elif ch == '[':
                    depth += 1
                elif ch == ']':
                    depth -= 1
                    if depth == 0:
                        end = i + 1
                        break
        buildings = json.loads(decoded[start:end])
    except Exception as exc:
        save_site('praialar', [], [f'rsc: {type(exc).__name__}'], 0, {})
        return

    pre_cands = []
    for b in buildings:
        if b.get('category') != 'APARTMENT' or not b.get('forSale') or b.get('status') != 'AVAILABLE':
            continue
        if not canonical_neighborhood(b.get('neighborhood')):
            continue
        price = number(b.get('value'))
        area = number(b.get('privateArea')) or number(b.get('builtArea'))
        rooms = number(b.get('bedrooms'))
        if (price is None or price < MIN_PRICE or price > MAX_PRICE
                or area is None or area < MIN_AREA or rooms != ROOMS):
            continue
        pre_cands.append(b)

    def fetch_detail(b: dict) -> tuple[bool, str | None, dict | None]:
        s = make_session()
        url = f"{base}/imoveis/{b['id']}"
        try:
            r = s.get(url, timeout=30, allow_redirects=True)
            if r.status_code in (404, 410):
                return False, 'indisponivel', None
            r.raise_for_status()
            final_url = r.url
            soup = BeautifulSoup(r.text, 'html.parser')
            main = soup.select_one('main') or soup.body
            text = main.get_text(' ', strip=True) if main else ''

            m_condo = re.search(r'Condom[ií]nio\s*R\$\s*([\d.,]+)', text, re.I)
            m_iptu = re.search(r'IPTU\s*R\$\s*([\d.,]+)', text, re.I)

            fotos = []
            if b.get('mainPhoto'):
                fotos.append(b['mainPhoto'])
            for img in (main.select('img[src*="imobeal"]') if main else []):
                src = img.get('src') or ''
                if src.startswith('http') and src not in fotos:
                    fotos.append(src)

            cand = {
                'site': 'praialar',
                'id': str(b.get('code') or b.get('id')),
                'url': final_url,
                'cidade': b.get('city') or 'Praia Grande',
                'bairro': b.get('neighborhood'),
                'endereco': b.get('address') or None,
                'tipo': 'Apartamento',
                'preco': b.get('value'),
                'condominio': m_condo.group(1) if m_condo else None,
                'iptu': m_iptu.group(1) if m_iptu else None,
                'area': number(b.get('privateArea')) or number(b.get('builtArea')),
                'quartos': b.get('bedrooms'),
                'suites': b.get('suites') or 0,
                'banheiros': b.get('bathrooms') or 0,
                'vagas': b.get('parkingSpaces'),
                'andar': b.get('floor'),
                'zero_means_ground': False,
                'titulo': b.get('propertyName') or f"Apartamento em {b.get('neighborhood')}",
                'descricao': text,
                'data_publicacao': b.get('createdAt'),
                'fotos': fotos[:6],
            }
            ok, reason, res = evaluate_candidate(cand)
            return ok, reason, res if ok else None
        except Exception as exc:
            return False, f'err_{type(exc).__name__}', None

    rows: list[dict] = []
    rejected: dict[str, int] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        for ok, reason, res in pool.map(fetch_detail, pre_cands):
            if ok and res:
                rows.append(res)
            else:
                rejected[reason or 'outro'] = rejected.get(reason or 'outro', 0) + 1

    save_site('praialar', rows, [], len(buildings), rejected)


ALL_SITES = [
    'vivareal', 'zap', 'chaves', 'proprietario',
    'nova_casarao', 'agencia_da_praia', 'plaza',
    'casa_paris', 'imigrantes', 'praialar', 'nova_kennedy',
]


def run_site(site: str) -> None:
    if site in ('vivareal', 'zap'):
        collect_portal(site)
    elif site == 'chaves':
        collect_chaves()
    elif site == 'proprietario':
        collect_proprietario()
    elif site in KENLO_SITES:
        collect_kenlo(site)
    elif site == 'casa_paris':
        collect_casa_paris()
    elif site in PRAEDIUM_SITES:
        collect_praedium(site)
    elif site == 'praialar':
        collect_praialar()
    else:
        raise ValueError(f'Fonte desconhecida: {site}')


if __name__ == '__main__':
    targets = ALL_SITES if len(sys.argv) < 2 or sys.argv[1] == 'all' else sys.argv[1:]
    for s_name in targets:
        try:
            run_site(s_name)
        except Exception as exc:
            save_site(s_name, [], [f'{type(exc).__name__}: {str(exc)[:200]}'], 0, {})
