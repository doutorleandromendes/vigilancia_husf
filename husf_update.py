#!/usr/bin/env python3
"""
HUSF — Vigilância Respiratória — Script de atualização automática
Fonte: SIVEP-Gripe (dados abertos MS), arquivos INFLUDaa-DD-MM-AAAA no S3 do DATASUS

Cada execução grava sivep_status.json, lido pela faixa "Atividades programadas"
do SURA. É ele que separa "a fonte está atrasada" de "o robô falhou":
  atualizado     havia arquivo novo e o site foi regenerado
  sem_novidade   o S3 respondeu, e não há arquivo mais novo que o do site
  falha          não deu para saber ou processar (motivo em "erro"); o site fica como estava
Agendado todo dia, mas só procura quando há arquivo a esperar: ver devido().

Arquitetura de três camadas:
  Nacional  → base estatística dos VPNs (maior poder)
  Regional  → RMC/Campinas (contexto epidemiológico da macrorregião)
  Local     → Bragança Paulista (notificações do município)
"""

import json, os, re, sys, time
import requests
import pyarrow.parquet as pq
import pandas as pd
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from datetime import date, datetime, timedelta, timezone

BRT = timezone(timedelta(hours=-3))


# ── Parâmetros clínicos ───────────────────────────────────────────────────────

SENSIBILIDADES = {
    "COVID19":     0.70,  # Arshadi et al. 2022 — 60 estudos
    "INFLUENZA_A": 0.62,  # Chartrand et al. 2012 — 159 estudos
    "INFLUENZA_B": 0.58,  # Chartrand et al. 2012 — 159 estudos
    "VSR":         0.75,  # literatura disponível
    "RINOVIRUS":   0.50,  # estimativa conservadora
    "OUTROS":      0.65,
}
ESPECIFICIDADE = 0.98
LIMIAR_LIBERAR = 0.95
LIMIAR_CAUTELA = 0.90
MIN_POSITIVOS  = 400   # mínimo para SE ser considerada estável

PATOGENOS_DISPLAY = [
    ("COVID19",     "COVID-19"),
    ("INFLUENZA_A", "Influenza A"),
    ("INFLUENZA_B", "Influenza B"),
    ("VSR",         "VSR"),
    ("RINOVIRUS",   "Rinovírus"),
    ("OUTROS",      "Outros vírus"),
]

COLUNAS = [
    "SEM_PRI", "DT_SIN_PRI", "CO_MUN_NOT",
    "PCR_SARS2", "POS_PCRFLU", "TP_FLU_PCR",
    "PCR_VSR", "PCR_RINO",
    "PCR_ADENO", "PCR_METAP", "PCR_BOCA",
    "PCR_PARA1", "PCR_PARA2", "PCR_PARA3", "PCR_PARA4",
    "PCR_RESUL",
]

# Bragança Paulista — IBGE 6 dígitos (CO_MUN_NOT)
COD_BP = "350760"

# Região Metropolitana de Campinas — municípios notificantes (CO_MUN_NOT)
# Códigos conferidos com a tabela do IBGE em 28/12/2026 (19 dos 21 estavam errados)
CODS_RMC = {
    "350760": "Bragança Paulista",
    "350950": "Campinas",
    "350410": "Atibaia",
    "351905": "Holambra",
    "351907": "Hortolândia",
    "352050": "Indaiatuba",
    "352340": "Itatiba",
    "352470": "Jaguariúna",
    "353180": "Monte Mor",
    "353340": "Nova Odessa",
    "353650": "Paulínia",
    "353710": "Pedreira",
    "354580": "Santa Bárbara d'Oeste",
    "354800": "Santo Antônio de Posse",
    "355240": "Sumaré",
    "355620": "Valinhos",
    "355670": "Vinhedo",
    "350160": "Americana",
    "353200": "Morungaba",
    "353240": "Nazaré Paulista",
    "352550": "Joanópolis",
}


# ── Semana epidemiológica ─────────────────────────────────────────────────────
# Domingo a sábado; a semana pertence ao ano em que caem pelo menos 4 dos seus
# dias (o ano da quarta-feira). Semana é sempre o par (ano, SE), nunca só o
# número: assim a SE 01/2027 vem depois da SE 52/2026.
#
# Não usar SEM_PRI: 2025 teve 53 semanas, e o arquivo do MS só numera até 52 (a
# 53 sai como "01"). Com isso, em 2026 inteiro o SEM_PRI está uma semana adiante
# do calendário oficial (conferido em 28/12/2026 nas 263.121 linhas: o "48" dele
# é 22 a 28/11, a SE 47). Serve só para conferir se a data foi lida direito.

def semana_epi(d):
    qua = d - timedelta(days=(d.weekday() + 1) % 7) + timedelta(days=3)
    return qua.year, (qua.timetuple().tm_yday - 1) // 7 + 1


def fim_da_semana(ano, se):
    """Sábado que encerra a SE."""
    j4 = date(ano, 1, 4)                       # 4/jan está sempre na SE 01
    dom = j4 - timedelta(days=(j4.weekday() + 1) % 7)
    return dom + timedelta(days=7 * se - 1)


def ler_datas(col):
    """DT_SIN_PRI como data, venha como data, AAAA-MM-DD ou DD/MM/AAAA."""
    if pd.api.types.is_datetime64_any_dtype(col):
        return pd.to_datetime(col).dt.tz_localize(None).dt.normalize()
    t = col.astype("string").str.strip().str.slice(0, 10)
    iso = pd.to_datetime(t, format="%Y-%m-%d", errors="coerce")
    return iso.fillna(pd.to_datetime(t, format="%d/%m/%Y", errors="coerce"))


def por_semana(df, nome):
    """Acrescenta SEMANA = (ano, SE), calculada da data dos primeiros sintomas."""
    d = ler_datas(df["DT_SIN_PRI"])
    if d.isna().mean() > 0.02:
        raise RuntimeError(f"{nome}: DT_SIN_PRI ilegível em {d.isna().mean():.0%} das linhas (o formato mudou?)")
    mapa = {x: semana_epi(x.date()) for x in d.dropna().unique()}
    df = df.assign(SEMANA=d.map(mapa))
    # conferência com a semana do MS, que pode estar uma adiante ou atrás (ver acima)
    calc = pd.to_numeric(df["SEMANA"].str[1], errors="coerce")
    dif = (pd.to_numeric(df["SEM_PRI"], errors="coerce") - calc).dropna()
    bate = ((dif.abs() <= 1) | (dif.abs() >= 51)).mean() if len(dif) else 0
    print(f"  semana calculada × SEM_PRI: {bate:.1%} coerentes; diferença mais comum {dif.mode().iloc[0] if len(dif) else '?'}")
    if bate < 0.95:
        raise RuntimeError(f"{nome}: a semana calculada só é coerente com SEM_PRI em {bate:.0%} das linhas")
    return df[df["SEMANA"].notna()]


# ── Descoberta do arquivo ─────────────────────────────────────────────────────
# O portal dadosabertos.saude.gov.br não responde ao GitHub; o S3 responde. O
# nome traz a data, então perguntamos ao S3 dia a dia. Arquivo que não existe
# dá 403 (o bucket não é listável) ou 404. Qualquer outra resposta não prova
# nada, e nesse caso a execução falha em vez de dizer "fonte atrasada".

BASE = "https://s3.sa-east-1.amazonaws.com/ckan.saude.gov.br/SRAG"
JANELA_DIAS = 60


class FonteIndefinida(RuntimeError):
    pass


def existe(url):
    ult = None
    for espera in (0, 2, 6):
        time.sleep(espera)
        try:
            st = requests.head(url, timeout=15).status_code
        except requests.RequestException as e:
            ult = type(e).__name__
            continue
        if st == 200:
            return True
        if st in (403, 404):
            return False
        ult = f"HTTP {st}"
    raise FonteIndefinida(f"o S3 do DATASUS não respondeu direito ({ult})")


def url_de(ano, dia, ext):
    return f"{BASE}/{ano}/INFLUD{ano % 100:02d}-{dia:%d-%m-%Y}.{ext}"


def mais_recente(ano, hoje, dias=JANELA_DIAS):
    """(data, url) do arquivo mais novo daquele ano epidemiológico, ou None."""
    cands = [(hoje - timedelta(days=k), ext) for k in range(dias) for ext in ("parquet", "csv")]
    with ThreadPoolExecutor(8) as ex:
        ha = list(ex.map(lambda c: existe(url_de(ano, *c)), cands))
    for (dia, ext), ok in zip(cands, ha):
        if ok:
            return dia, url_de(ano, dia, ext)
    return None


def descobrir(hoje, conhecido=None):
    """[(data, url)], o ano mais novo primeiro. Na virada, o arquivo do ano novo só
    aparece depois de alguns dias; até lá vale o do ano anterior."""
    achados = [a for a in (mais_recente(y, hoje) for y in (hoje.year, hoje.year - 1)) if a]
    if not achados:
        # Sem nenhum arquivo, só é atraso se o que já usamos ainda está lá: com o
        # S3 negando tudo, "não existe" e "sem acesso" são a mesma resposta (403).
        if conhecido and existe(conhecido):
            return []
        raise FonteIndefinida(f"nenhum arquivo INFLUD nos últimos {JANELA_DIAS} dias, e o do site também não abre (o MS mudou o endereço?)")
    return achados


# ── Download ──────────────────────────────────────────────────────────────────

def baixar(url):
    nome = url.split("/")[-1]
    print(f"Baixando {nome}...")
    r = requests.get(url, timeout=180)
    r.raise_for_status()
    print(f"  {len(r.content)/1e6:.1f} MB")

    if url.endswith(".parquet"):
        df = pq.read_table(BytesIO(r.content), columns=COLUNAS).to_pandas()
    else:
        df = pd.read_csv(
            BytesIO(r.content), sep=";",
            usecols=COLUNAS, encoding="latin-1", dtype=str, low_memory=False,
        )
    print(f"  {len(df):,} linhas")
    return por_semana(df, nome)


# ── Funções epidemiológicas ───────────────────────────────────────────────────

def contagem_patogenos(d):
    """Conta positivos por patógeno num DataFrame filtrado."""
    flu   = d["POS_PCRFLU"] == "1"
    flu_b = flu & (d["TP_FLU_PCR"] == "2")
    def pos(col): return int((d[col] == "1").sum())
    return {
        "COVID19":     pos("PCR_SARS2"),
        "INFLUENZA_A": int(flu.sum()) - int(flu_b.sum()),
        "INFLUENZA_B": int(flu_b.sum()),
        "VSR":         pos("PCR_VSR"),
        "RINOVIRUS":   pos("PCR_RINO"),
        "OUTROS":      sum(pos(c) for c in [
                           "PCR_ADENO", "PCR_METAP", "PCR_BOCA",
                           "PCR_PARA1", "PCR_PARA2", "PCR_PARA3", "PCR_PARA4"]),
    }


def ses_estaveis(df):
    """4 SEs nacionais mais recentes com >= MIN_POSITIVOS positivos: [(ano, se)]."""
    n = df[df["PCR_RESUL"] == "1"].groupby("SEMANA").size()
    return sorted(n[n >= MIN_POSITIVOS].index)[-4:]


def rotulo_ses(ses):
    """SE 45–48/2026 · SE 51/2026–02/2027 · SE 44, 46, 47, 48/2026 (com semana pulada)."""
    fins = [fim_da_semana(*x) for x in ses]
    if any((b - a).days != 7 for a, b in zip(fins, fins[1:])):
        if len({a for a, _ in ses}) == 1:
            return "SE " + ", ".join(f"{x:02d}" for _, x in ses) + f"/{ses[0][0]}"
        return "SE " + ", ".join(f"{x:02d}/{a}" for a, x in ses)
    (a0, s0), (a1, s1) = ses[0], ses[-1]
    return f"SE {s0:02d}–{s1:02d}/{a1}" if a0 == a1 else f"SE {s0:02d}/{a0}–{s1:02d}/{a1}"


def calcular_vpn(prev, patogeno):
    s = SENSIBILIDADES.get(patogeno, 0.65)
    n = ESPECIFICIDADE * (1 - prev)
    d = (1 - s) * prev + ESPECIFICIDADE * (1 - prev)
    return n / d if d > 0 else 0


def camada_stats(df_subset, ses4, ano):
    """Retorna dict com cumulativo do ano epidemiológico e últimas 4 SEs."""
    sub4 = df_subset[df_subset["SEMANA"].isin(ses4)]
    df_subset = df_subset[df_subset["SEMANA"].str[0] == ano]
    # Cumulativo
    c_all = contagem_patogenos(df_subset)
    cum = {
        "total":      len(df_subset),
        "positivos":  int((df_subset["PCR_RESUL"] == "1").sum()),
        "aguardando": int((df_subset["PCR_RESUL"] == "5").sum()),
        "patogenos":  {k: v for k, v in c_all.items() if v > 0},
    }
    # Últimas 4 SEs
    c4   = contagem_patogenos(sub4)
    total4 = sum(c4.values()) or 1
    sem4 = {
        "total":      len(sub4),
        "positivos":  int((sub4["PCR_RESUL"] == "1").sum()),
        "aguardando": int((sub4["PCR_RESUL"] == "5").sum()),
        "patogenos":  {k: v for k, v in c4.items() if v > 0},
        "prevalencias": {k: v / total4 for k, v in c4.items()},
    }
    return {"cumulativo": cum, "ultimas4": sem4, "ano": ano}


# ── Geração do HTML ───────────────────────────────────────────────────────────

CSS = """
*{box-sizing:border-box}
body{font-family:system-ui,-apple-system,sans-serif;
     background:linear-gradient(135deg,#667eea,#764ba2);
     margin:0;padding:10px;min-height:100vh}
.wrap{max-width:600px;margin:0 auto}
.header{background:linear-gradient(135deg,#2c3e50,#34495e);color:#fff;
        padding:18px;border-radius:14px;text-align:center;
        margin-bottom:12px;box-shadow:0 4px 20px rgba(0,0,0,.3)}
.header h1{margin:0;font-size:1.25rem;font-weight:700}
.header p{margin:4px 0 0;font-size:.82rem;opacity:.85}
.info-bar{background:#fff;border-radius:10px;padding:10px 14px;
          font-size:.8rem;margin-bottom:10px;color:#495057}
.criterio-box{background:#fff;border-radius:10px;padding:12px 14px;
              margin-bottom:10px;font-size:.8rem}
.criterio-row{display:flex;align-items:center;margin:4px 0}
.dot{width:11px;height:11px;border-radius:50%;margin-right:8px;flex-shrink:0}
.card-vpn{background:#fff;margin:8px 0;border-radius:12px;padding:14px;
          box-shadow:0 3px 12px rgba(0,0,0,.18);border-left:5px solid #ddd}
.liberar{border-left-color:#28a745}
.cautela{border-left-color:#ffc107}
.rtpcr  {border-left-color:#dc3545}
.pat-header{display:flex;justify-content:space-between;align-items:center;margin-bottom:8px}
.pat-nome{font-weight:700;font-size:1.05rem;color:#2c3e50}
.vpn-badge{padding:5px 11px;border-radius:20px;font-weight:700;color:#fff;font-size:.88rem}
.vpn-verde   {background:#28a745}
.vpn-amarelo {background:#ffc107;color:#000}
.vpn-vermelho{background:#dc3545}
.orientacao{font-weight:600;font-size:.84rem;margin-bottom:3px}
.ori-verde   {color:#28a745}
.ori-amarelo {color:#d39e00}
.ori-vermelho{color:#dc3545}
.prev-row{display:flex;gap:8px;flex-wrap:wrap;margin-top:4px}
.prev-chip{font-size:.72rem;padding:2px 7px;border-radius:8px;
           background:#f0f0f0;color:#555}
.collapsible{background:#fff;border-radius:10px;margin:10px 0;overflow:hidden}
.coll-btn{padding:11px 14px;cursor:pointer;width:100%;text-align:left;border:none;
          background:#f8f9fa;display:flex;justify-content:space-between;
          align-items:center;font-weight:600;font-size:.83rem;color:#2c3e50}
.coll-btn i.fa-chevron-down{transition:transform .25s}
.coll-content{display:none;padding:12px 14px;font-size:.79rem}
.coll-content.open{display:block}
.escala-tabs{display:flex;gap:6px;margin-bottom:10px;flex-wrap:wrap}
.tab{padding:4px 10px;border-radius:8px;font-size:.76rem;font-weight:600;
     background:#e9ecef;color:#495057;cursor:pointer;border:none}
.tab.ativo{background:#2c3e50;color:#fff}
.escala-panel{display:none}.escala-panel.ativo{display:block}
.stat-grid{display:grid;grid-template-columns:repeat(3,1fr);gap:6px;margin-bottom:8px}
.stat-box{background:#f8f9fa;border-radius:8px;padding:8px 10px;text-align:center}
.stat-num{font-size:1.1rem;font-weight:700;color:#2c3e50}
.stat-lbl{font-size:.68rem;color:#6c757d;margin-top:1px}
.badge-p{display:inline-block;padding:2px 7px;border-radius:8px;
         margin:2px;font-size:.73rem;background:#dee2e6;color:#495057}
.sem4-title{font-weight:700;font-size:.78rem;color:#2c3e50;
            margin:8px 0 4px;padding-top:8px;border-top:1px solid #eee}
.aviso{font-size:.72rem;color:#888;margin-top:8px;padding-top:6px;
       border-top:1px solid #eee;line-height:1.4}
h6.st{color:#fff;margin:14px 0 6px;font-weight:700;font-size:.9rem}
.footer{text-align:center;color:rgba(255,255,255,.65);
        font-size:.68rem;margin:14px 0 20px;line-height:1.6}
"""


def card_vpn(patogeno, nome, vpn, prev_nac, prev_reg):
    if vpn >= LIMIAR_LIBERAR:
        cc, vc, oc = "liberar", "vpn-verde", "ori-verde"
        ic, tx = "fas fa-check-circle", "LIBERAR ISOLAMENTO COM ANTÍGENO NEGATIVO"
    elif vpn >= LIMIAR_CAUTELA:
        cc, vc, oc = "cautela", "vpn-amarelo", "ori-amarelo"
        ic, tx = "fas fa-exclamation-triangle", "LIBERAR SOMENTE COM AVAL DA INFECTOLOGIA"
    else:
        cc, vc, oc = "rtpcr", "vpn-vermelho", "ori-vermelho"
        ic, tx = "fas fa-times-circle", "RT-PCR RECOMENDADO"

    chip_reg = (
        f'<span class="prev-chip">Regional {prev_reg:.1%}</span>'
        if prev_reg is not None else ""
    )

    return f"""
<div class="card-vpn {cc}">
  <div class="pat-header">
    <div class="pat-nome">{nome}</div>
    <div class="vpn-badge {vc}">VPN {vpn:.0%}</div>
  </div>
  <div class="orientacao {oc}"><i class="{ic}"></i> {tx}</div>
  <div class="prev-row">
    <span class="prev-chip">Nacional {prev_nac:.1%}</span>
    {chip_reg}
  </div>
</div>"""


def painel_escala(stats, label_ses4, escala_id, nome_escala, aviso_txt=None):
    """Gera o HTML de um painel de escala (local/regional/nacional)."""
    cum  = stats["cumulativo"]
    sem4 = stats["ultimas4"]

    def badges(dct):
        if not dct:
            return '<span style="color:#aaa;font-size:.74rem">sem positivos identificados</span>'
        return "".join(
            f'<span class="badge-p">{k}: {v}</span>'
            for k, v in sorted(dct.items(), key=lambda x: -x[1])
        )

    # Positividade das últimas 4 SEs
    prev4 = sem4.get("prevalencias", {})
    badges4 = "".join(
        f'<span class="badge-p">{k}: {v:.1%}</span>'
        for k, v in sorted(prev4.items(), key=lambda x: -x[1])
        if v > 0
    ) or '<span style="color:#aaa;font-size:.74rem">sem positivos identificados</span>'

    aviso_html = (
        f'<div class="aviso"><i class="fas fa-info-circle"></i> {aviso_txt}</div>'
        if aviso_txt else ""
    )

    return f"""
<div class="escala-panel" id="panel-{escala_id}">
  <div class="stat-grid">
    <div class="stat-box">
      <div class="stat-num">{cum['total']}</div>
      <div class="stat-lbl">Notificações {stats["ano"]}</div>
    </div>
    <div class="stat-box">
      <div class="stat-num">{cum['positivos']}</div>
      <div class="stat-lbl">Positivos {stats["ano"]}</div>
    </div>
    <div class="stat-box">
      <div class="stat-num">{cum['aguardando']}</div>
      <div class="stat-lbl">Aguardando</div>
    </div>
  </div>
  <div style="font-size:.76rem;font-weight:600;color:#495057;margin-bottom:4px">
    Patógenos identificados (cumulativo {stats["ano"]}):
  </div>
  {badges(cum['patogenos'])}

  <div class="sem4-title">
    <i class="fas fa-clock" style="margin-right:4px"></i>
    Últimas 4 SEs ({label_ses4}) — {sem4['total']} notificações,
    {sem4['positivos']} positivos
  </div>
  {badges4}
  {aviso_html}
</div>"""


def gerar_html(ses, prev_nac, vpns, stats_nac, stats_reg, stats_loc, timestamp, dia_arquivo):
    se_label  = rotulo_ses(ses)
    ses_label = se_label.removeprefix("SE ")
    fim       = fim_da_semana(*ses[-1])

    cards_vpn = "".join(
        card_vpn(
            p, n, vpns[p],
            prev_nac.get(p, 0),
            stats_reg["ultimas4"]["prevalencias"].get(p),
        )
        for p, n in PATOGENOS_DISPLAY if p in vpns
    )

    painel_loc = painel_escala(
        stats_loc, ses_label, "local", "Local",
        aviso_txt=(
            "Casos notificados em Bragança Paulista (SIVEP-Gripe/MS). "
            "O SIVEP-Gripe registra internações por SRAG; volume pequeno "
            "para municípios de médio porte é esperado."
        ),
    )
    painel_reg = painel_escala(
        stats_reg, ses_label, "regional", "Regional",
        aviso_txt=(
            "Região de Campinas e Bragança Paulista — referência do HUSF. "
            "21 municípios, incluindo Bragança Paulista."
        ),
    )
    painel_nac = painel_escala(
        stats_nac, ses_label, "nacional", "Nacional",
        aviso_txt="Base nacional — usada para o cálculo dos VPNs por maior poder estatístico.",
    )

    total_nac = stats_nac["cumulativo"]["positivos"]

    return f"""<!DOCTYPE html>
<html lang="pt-BR">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1.0">
<title>HUSF — Vigilância Respiratória {se_label}</title>
<link href="https://cdn.jsdelivr.net/npm/bootstrap@5.1.3/dist/css/bootstrap.min.css" rel="stylesheet">
<link href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.0.0/css/all.min.css" rel="stylesheet">
<style>{CSS}</style>
</head>
<body>
<div class="wrap">

<div class="header">
  <h1>Hospital Universitário São Francisco</h1>
  <p>Vigilância de SG/SRAG — Bragança Paulista, SP</p>
  <p>Dr. Leandro Mendes — Médico Infectologista e Epidemiologista — SCIH</p>
</div>

<div class="info-bar">
  <strong>Fonte:</strong> SIVEP-Gripe (dados abertos/MS) &nbsp;·&nbsp;
  <strong>Período:</strong> {se_label} &nbsp;·&nbsp;
  <strong>Positivos nacionais:</strong> {total_nac:,} &nbsp;·&nbsp;
  <strong>Dados:</strong> arquivo do MS de {dia_arquivo:%d/%m/%Y}, casos até {fim:%d/%m/%Y} &nbsp;·&nbsp;
  <strong>Página gerada:</strong> {timestamp}
  <span id="verif"></span>
</div>

<div class="criterio-box">
  <strong style="font-size:.84rem">Critério — VPN do teste de antígeno:</strong>
  <div class="criterio-row" style="margin-top:6px">
    <div class="dot" style="background:#28a745"></div>
    <span><strong>&ge; 95%</strong> &rarr; Liberar isolamento com antígeno negativo</span>
  </div>
  <div class="criterio-row">
    <div class="dot" style="background:#ffc107"></div>
    <span><strong>90–95%</strong> &rarr; Liberar somente com aval da Infectologia</span>
  </div>
  <div class="criterio-row">
    <div class="dot" style="background:#dc3545"></div>
    <span><strong>&lt; 90%</strong> &rarr; RT-PCR recomendado</span>
  </div>
</div>

<h6 class="st">Orientações de Liberação de Isolamento</h6>
{cards_vpn}

<div class="collapsible">
  <button class="coll-btn" onclick="tog('ctx')">
    <span><i class="fas fa-chart-bar" style="margin-right:6px"></i>
      Contexto Epidemiológico ({se_label})</span>
    <i class="fas fa-chevron-down" id="icon-ctx"></i>
  </button>
  <div class="coll-content" id="ctx">
    <div class="escala-tabs">
      <button class="tab ativo" onclick="tab('local')">
        <i class="fas fa-hospital" style="margin-right:4px"></i>Local
      </button>
      <button class="tab" onclick="tab('regional')">
        <i class="fas fa-map-marker-alt" style="margin-right:4px"></i>Regional
      </button>
      <button class="tab" onclick="tab('nacional')">
        <i class="fas fa-globe-americas" style="margin-right:4px"></i>Nacional
      </button>
    </div>
    {painel_loc}
    {painel_reg}
    {painel_nac}
  </div>
</div>

<div class="collapsible">
  <button class="coll-btn" onclick="tog('base')">
    <span><i class="fas fa-flask" style="margin-right:6px"></i>
      Base Científica e Parâmetros</span>
    <i class="fas fa-chevron-down" id="icon-base"></i>
  </button>
  <div class="coll-content" id="base">
    <strong>Sensibilidades dos testes (meta-análises):</strong>
    <ul style="margin:6px 0 10px;padding-left:20px">
      <li>COVID-19: 70% — Arshadi et al., 2022 (60 estudos)</li>
      <li>Influenza A: 62% — Chartrand et al., 2012 (159 estudos)</li>
      <li>Influenza B: 58% — Chartrand et al., 2012 (159 estudos)</li>
      <li>VSR: 75% — literatura disponível</li>
      <li>Rinovírus: 50% — estimativa conservadora</li>
      <li>Outros vírus: 65% — estimativa</li>
    </ul>
    <strong>Parâmetros do sistema HUSF:</strong>
    <ul style="margin:6px 0 0;padding-left:20px">
      <li>Especificidade: 98% (todos os testes)</li>
      <li>Critério de liberação: VPN &ge; 95%</li>
      <li>VPN calculado com dados nacionais (maior poder estatístico)</li>
      <li>Fonte: SIVEP-Gripe dados abertos — publicação semanal pelo MS, com atrasos eventuais</li>
      <li>Verificação automática via GitHub Actions (diária, a partir de 7 dias do último arquivo)</li>
    </ul>
  </div>
</div>

<div class="footer">
  Sistema automático de vigilância epidemiológica<br>
  HUSF — Bragança Paulista &nbsp;|&nbsp; {se_label}
</div>

</div>
<script>
function tog(id){{
  var c=document.getElementById(id);
  var i=document.getElementById("icon-"+id);
  c.classList.toggle("open");
  i.style.transform=c.classList.contains("open")?"rotate(180deg)":"";
}}
var _tab="local";
function tab(id){{
  document.getElementById("panel-"+_tab).classList.remove("ativo");
  document.querySelectorAll(".tab").forEach(function(t){{t.classList.remove("ativo");}});
  document.getElementById("panel-"+id).classList.add("ativo");
  event.target.closest(".tab").classList.add("ativo");
  _tab=id;
}}
document.getElementById("panel-local").classList.add("ativo");
fetch("sivep_status.json",{{cache:"no-store"}}).then(function(r){{return r.json();}}).then(function(s){{
  if(s.resultado==="falha"||!s.verificado_em)return;
  var d=new Date(s.verificado_em).toLocaleDateString("pt-BR",{{timeZone:"America/Sao_Paulo"}});
  document.getElementById("verif").textContent=" · Última verificação: "+d+(s.resultado==="sem_novidade"?" (o MS não publicou arquivo mais novo)":"");
}}).catch(function(){{}});
</script>
</body>
</html>"""


# ── Status (lido pelo SURA) ───────────────────────────────────────────────────

STATUS = "sivep_status.json"


def ler_status():
    try:
        with open(STATUS, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def gravar_status(anterior, resultado, **campos):
    # falha preserva o que o site mostra: arquivo, SE e data em que foi gerado
    s = {**anterior, "verificado_em": datetime.now(timezone.utc).isoformat(timespec="seconds"),
         "resultado": resultado, "erro": None, **campos}
    with open(STATUS, "w", encoding="utf-8") as f:
        json.dump(s, f, ensure_ascii=False, indent=1)
        f.write("\n")


# ── Main ──────────────────────────────────────────────────────────────────────

def devido(status, hoje):
    """O MS data um arquivo por semana. Com um de menos de 7 dias no site não há o
    que procurar; a partir daí, procura todo dia até sair o próximo. Idem após falha."""
    if status.get("resultado") == "falha" or not status.get("arquivo_data"):
        return True
    return (hoje - date.fromisoformat(status["arquivo_data"])).days >= 7


def atualizar(status, forcar=False):
    hoje = datetime.now(BRT).date()
    achados = descobrir(hoje, status.get("url"))
    for dia, url in achados:
        print(f"  {url.split('/')[-1]}")
    novo = max(achados, key=lambda a: a[0], default=None)

    # Compara o ARQUIVO, não a SE: arquivo novo com a mesma última semana ainda
    # traz casos digitados com atraso. Nunca volta para um mais antigo.
    if not novo or (not forcar and status.get("arquivo_data", "") >= novo[0].isoformat()):
        print(f"Sem arquivo mais novo que o do site ({status.get('arquivo')}).")
        gravar_status(status, "sem_novidade")
        return

    # O ano mais novo basta, salvo no começo do ano, quando as 4 SEs cruzam a virada
    df, ses = None, []
    for _, url in achados:
        parte = baixar(url)
        df = parte if df is None else pd.concat([df, parte], ignore_index=True)
        ses = ses_estaveis(df)
        if len(ses) == 4 and ses[0][0] == ses[-1][0] and (ses[0][1] > 1 or len(achados) == 1):
            break
    if len(ses) < 4:
        raise RuntimeError(f"só {len(ses)} SEs com {MIN_POSITIVOS}+ positivos; preciso de 4 para o VPN")
    ano = ses[-1][0]
    print(f"SEs usadas: {rotulo_ses(ses)}")

    # ── Camada nacional (base dos VPNs)
    c_nac     = contagem_patogenos(df[df["SEMANA"].isin(ses)])
    total_nac = sum(c_nac.values()) or 1
    prev_nac  = {k: v / total_nac for k, v in c_nac.items()}
    vpns      = {p: calcular_vpn(prev_nac[p], p) for p in prev_nac}
    stats_nac = camada_stats(df, ses, ano)

    print(f"\nNacional — {total_nac:,} positivos nas 4 SEs")
    for p, n in PATOGENOS_DISPLAY:
        st = ("LIBERAR" if vpns[p] >= LIMIAR_LIBERAR
              else "CAUTELA" if vpns[p] >= LIMIAR_CAUTELA else "RTPCR")
        print(f"  [{st}] {n}: {vpns[p]:.0%} VPN (prev {prev_nac[p]:.1%})")

    # ── Camadas regional e local (Bragança Paulista)
    mun       = df["CO_MUN_NOT"].astype("string").str.slice(0, 6)
    stats_reg = camada_stats(df[mun.isin(list(CODS_RMC))], ses, ano)
    stats_loc = camada_stats(df[mun == COD_BP], ses, ano)
    for nome, st in (("Regional", stats_reg), ("Local (BP)", stats_loc)):
        print(f"{nome} — {st['cumulativo']['positivos']:,} positivos em {ano}, {st['ultimas4']['positivos']} nas 4 SEs")

    timestamp = datetime.now(BRT).strftime("%d/%m/%Y %H:%M")
    html = gerar_html(ses, prev_nac, vpns, stats_nac, stats_reg, stats_loc, timestamp, novo[0])
    with open("index.html", "w", encoding="utf-8") as f:
        f.write(html)
    gravar_status(status, "atualizado", arquivo=novo[1].split("/")[-1], arquivo_data=novo[0].isoformat(), url=novo[1],
                  semanas=rotulo_ses(ses), dados_ate=fim_da_semana(*ses[-1]).isoformat(),
                  gerado_em=datetime.now(timezone.utc).isoformat(timespec="seconds"))
    print(f"\nindex.html gerado: {len(html):,} bytes")


def main():
    print("HUSF — Vigilância Respiratória — SIVEP-Gripe")
    status = ler_status()
    # à mão (Run workflow) sempre verifica
    if os.environ.get("GITHUB_EVENT_NAME") == "schedule" and not devido(status, datetime.now(BRT).date()):
        print(f"{status['arquivo']} tem menos de 7 dias; nada a procurar hoje.")
        return
    try:
        atualizar(status, forcar="--forcar" in sys.argv)
    except Exception as e:
        print(f"ERRO: {e}", file=sys.stderr)
        gravar_status(status, "falha", erro=f"{e}"[:300] or type(e).__name__)
        sys.exit(1)


if __name__ == "__main__":
    main()
