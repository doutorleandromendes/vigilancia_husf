"""
Parser: CVE Diálise (arquivo .xlsx local).

Porta `parseCVEDialise`. Aba 'Hemodiálise', linhas 31..42 (0-idx) = Jan..Dez.
Taxas por acesso (cols 14..31):
  col 16 -> ILAV temp /1000 cat-dia      -> ilavTemp
  col 19 -> ILAV perm /1000 cat-dia      -> ilavPerm
  col 21 -> ILAV fístula /100 pac-mês    -> ilavFist
  col 24 -> Bacteremia temp /1000 cat-dia-> bactTemp
  col 27 -> Bacteremia perm /1000 cat-dia-> bactPerm
  col 29 -> Bacteremia fístula /100 pac-mês -> bactFist
  col 31 -> Vancomicina %                -> vanco

Totais combinando TODOS os acessos (temp+perm+fístula) — único denominador comum
é pac-mês (a fístula não tem cat-dia), portanto /100 pac-mês:
  ilav = (Nº temp+perm+fist) / (Nº pacientes total) * 100   [casos: cols 14,17,20; E: col 4]
  bact = (Nº temp+perm+fist) / (Nº pacientes total) * 100   [casos: cols 22,25,28]
Células de erro (#DIV/0!) -> None.

Indicadores informados pelo setor (Nota Técnica GVIMS/GGTES/DIRE3/ANVISA 04/2024), em %:
  hosp   = internações / pacientes em HD                       [F / (B+C+D)]
  cvc3m  = pacientes com cateter não tunelizado > 3 meses / pacientes em HD  [H / (B+C+D)]
  soro   = soroconversões para hepatite C / pacientes anti-HCV negativos     [J / K]
  obito  = óbitos / pacientes em HD                            [M / (B+C+D)]
Saem em `hd_setor` como {v, n, d}, calculados dos números digitados (não do cache das fórmulas).
Célula do numerador em branco -> indicador ausente (não vira zero).

Saída -> {hd: {ilav, bact, ilavTemp, ilavPerm, ilavFist, bactTemp, bactPerm, bactFist, vanco},
          hd_setor: {hosp, cvc3m, soro, obito}}.
"""

from ._util import num, r2

_BASE = 31  # linha 0-idx de Janeiro
_COLS = {'ilavTemp': 16, 'ilavPerm': 19, 'ilavFist': 21,
         'bactTemp': 24, 'bactPerm': 27, 'bactFist': 29, 'vanco': 31}
# numeradores (Nº) por acesso e total de pacientes (E), p/ os totais combinados
_ILAV_N = (14, 17, 20)   # O, R, U
_BACT_N = (22, 25, 28)   # W, Z, AC
_TOTAL_PAC = 4           # E (= B+C+D)
_PAC = (1, 2, 3)         # B, C, D
# campo -> (col. numerador, col. denominador | None = total de pacientes)
SETOR_COLS = {'hosp': (5, None), 'cvc3m': (7, None), 'soro': (9, 10), 'obito': (12, None)}


def _rows(provider):
    for n in ('Hemodiálise', 'Hemodialise'):
        if n in provider.tabs():
            return provider.values(n)
    raise ValueError("Aba 'Hemodiálise' não encontrada")


def indicadores_setor(row):
    """{campo: {v, n, d}} da linha do mês; só os que têm numerador digitado e denominador > 0."""
    def cel(i):
        return num(row[i], on_error=None) if row and i < len(row) else None
    pac = sum(cel(i) or 0 for i in _PAC)
    out = {}
    for campo, (cn, cd) in SETOR_COLS.items():
        n, den = cel(cn), (pac if cd is None else cel(cd))
        if n is None or not den:
            continue
        out[campo] = {'v': r2(n / den * 100), 'n': int(n), 'd': int(den)}
    return out


def parse(provider, mes_idx, ano):
    rows = _rows(provider)
    ridx = _BASE + mes_idx
    row = rows[ridx] if ridx < len(rows) else []
    hd = {}
    for field, col in _COLS.items():
        v = num(row[col], on_error=None) if row and col < len(row) else None
        hd[field] = r2(v)

    # totais combinados (todos os acessos) por 100 pac-mês
    def _cell(i):
        return num(row[i], on_error=0) if row and i < len(row) else 0
    pac = num(row[_TOTAL_PAC], on_error=None) if row and _TOTAL_PAC < len(row) else None
    if pac:
        hd['ilav'] = r2(sum(_cell(i) for i in _ILAV_N) / pac * 100)
        hd['bact'] = r2(sum(_cell(i) for i in _BACT_N) / pac * 100)
    else:
        hd['ilav'] = None
        hd['bact'] = None

    return {'fonte': 'cve_dialise', 'mes': None, 'hd': hd, 'hd_setor': indicadores_setor(row)}
