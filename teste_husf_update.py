"""python3 teste_husf_update.py — regras do husf_update com arquivos sintéticos, sem rede."""
import json, os, tempfile, random
from datetime import date, datetime, timedelta
import pandas as pd
import husf_update as h

# semanas: calendário oficial
for d, e in [(date(2025, 12, 28), (2025, 53)), (date(2026, 1, 3), (2025, 53)), (date(2026, 1, 4), (2026, 1)),
             (date(2026, 12, 5), (2026, 48)), (date(2027, 1, 2), (2026, 52)), (date(2027, 1, 3), (2027, 1))]:
    assert h.semana_epi(d) == e, (d, h.semana_epi(d))
assert h.fim_da_semana(2026, 48) == date(2026, 12, 5) and h.fim_da_semana(2026, 52) == date(2027, 1, 2)
d = date(2019, 1, 1)
while d < date(2032, 1, 1):
    a, s = h.semana_epi(d); assert 0 <= (h.fim_da_semana(a, s) - d).days <= 6, d; d += timedelta(1)
assert h.rotulo_ses([(2026, 45), (2026, 46), (2026, 47), (2026, 48)]) == "SE 45–48/2026"
assert h.rotulo_ses([(2026, 51), (2026, 52), (2027, 1), (2027, 2)]) == "SE 51/2026–02/2027"
assert h.rotulo_ses([(2025, 52), (2025, 53), (2026, 1), (2026, 2)]) == "SE 52/2025–02/2026"
assert h.rotulo_ses([(2026, 44), (2026, 46), (2026, 47), (2026, 48)]) == "SE 44, 46, 47, 48/2026"
for col in (["2026-12-01", None], ["01/12/2026", ""], [pd.Timestamp("2026-12-01"), None], [date(2026, 12, 1), None], ["2026-12-01T00:00:00.000Z", None]):
    x = h.ler_datas(pd.Series(col)); assert x[0] == pd.Timestamp("2026-12-01") and pd.isna(x[1]), col


def linhas(ano, ate, formato="%Y-%m-%d", por_sem=500, zero=True):
    random.seed(ano); out = []; s = 1
    while h.fim_da_semana(ano, s) <= ate and h.semana_epi(h.fim_da_semana(ano, s))[0] == ano:
        for k in range(por_sem):
            r = {c: None for c in h.COLUNAS}
            r.update(SEM_PRI=f"{s:02d}" if zero else str(s), DT_SIN_PRI=(h.fim_da_semana(ano, s) - timedelta(k % 7)).strftime(formato),
                     CO_MUN_NOT=["350760", "352340", "352590", "355030"][k % 4], PCR_RESUL="1")
            r[["PCR_SARS2", "PCR_VSR", "PCR_RINO"][k % 3]] = "1"; out.append(r)
        s += 1
    return pd.DataFrame(out)


# como o MS numera de fato: a SE 53/2025 vem "01" e 2026 inteiro vem com +1
ms = linhas(2026, date(2026, 11, 28)).assign(SEM_PRI=lambda x: (x.SEM_PRI.astype(int) + 1).map("{:02d}".format))
assert h.ses_estaveis(h.por_semana(ms, "ms"))[-1] == (2026, 47)
m25 = linhas(2025, date(2026, 1, 3)); m25.loc[m25.SEM_PRI == "53", "SEM_PRI"] = "01"
assert h.ses_estaveis(pd.concat([h.por_semana(ms[ms.SEM_PRI <= "03"], "a"), h.por_semana(m25, "b")])) == [(2025, 52), (2025, 53), (2026, 1), (2026, 2)]
try: h.por_semana(ms.assign(DT_SIN_PRI="2026-06-15"), "x"); raise SystemExit("devia falhar")
except RuntimeError as e: assert "coerente" in str(e)


class Fonte:
    """S3 de mentira: {url: DataFrame}; quebrado = nem o que existe responde."""
    def __init__(s, arqs, hoje, quebrado=None): s.arqs, s.hoje, s.quebrado, s.baixou = arqs, hoje, quebrado, []
    def __enter__(s):
        s.o = (h.requests.head, h.baixar, h.datetime, h.time.sleep)
        def head(u, timeout=0):
            if s.quebrado == "rede": raise h.requests.ConnectionError("x")
            st = s.quebrado or (200 if u in s.arqs else 403)
            return type("R", (), {"status_code": st})
        def baixar(u): s.baixou.append(u.split("/")[-1]); return h.por_semana(s.arqs[u], u)
        class D(datetime):
            @classmethod
            def now(c, tz=None): return datetime(s.hoje.year, s.hoje.month, s.hoje.day, 9, tzinfo=tz)
        h.requests.head, h.baixar, h.datetime, h.time.sleep = head, baixar, D, lambda _: None
        return s
    def __exit__(s, *a): h.requests.head, h.baixar, h.datetime, h.time.sleep = s.o


def roda(f, *arg):
    h.sys.argv = ["x", *arg]
    with f:
        try: h.main(); cod = 0
        except SystemExit as e: cod = e.code
    return cod, json.load(open(h.STATUS)), (open("index.html").read() if os.path.exists("index.html") else "")


os.chdir(tempfile.mkdtemp())
U = lambda a, d: h.url_de(a, d, "parquet")
d26 = linhas(2026, date(2026, 12, 5)); A = {U(2026, date(2026, 12, 7)): d26, U(2026, date(2026, 11, 30)): d26}
# 1ª execução, sem status: gera; 30/11 não ganha de 07/12 (o erro da ordem alfabética)
c, s, html = roda(Fonte(A, date(2026, 12, 28)))
assert (c, s["resultado"], s["arquivo"], s["semanas"], s["dados_ate"]) == (0, "atualizado", "INFLUD26-07-12-2026.parquet", "SE 45–48/2026", "2026-12-05"), s
assert "arquivo do MS de 07/12/2026, casos até 05/12/2026" in html and "Notificações 2026" in html
# regional: BP + Itatiba, sem Jundiaí nem São Paulo
assert ">12000<" in html[html.index('id="panel-regional"'):html.index('id="panel-nacional"')]
# hoje: fonte atrasada, nada é baixado nem regerado
f = Fonte(A, date(2026, 12, 28)); c, s, h2 = roda(f)
assert (c, s["resultado"], f.baixou, h2) == (0, "sem_novidade", [], html)
f = Fonte(A, date(2026, 12, 28)); c, s, _ = roda(f, "--forcar"); assert s["resultado"] == "atualizado" and f.baixou
# atraso maior que a janela: ainda é atraso, porque o arquivo conhecido abre
c, s, _ = roda(Fonte(A, date(2027, 2, 20))); assert (c, s["resultado"]) == (0, "sem_novidade")
# fonte fora do ar, negando tudo, ou com erro: falha, nunca "atrasada"; o site fica
for q in ("rede", 403, 500, 503):
    c, s, h2 = roda(Fonte(A, date(2026, 12, 28), q)); assert (c, s["resultado"]) == (1, "falha") and s["erro"] and h2 == html and s["arquivo_data"] == "2026-12-07", (q, s)
# arquivo novo com a mesma última SE também entra
A[U(2026, date(2026, 12, 14))] = d26
c, s, _ = roda(Fonte(A, date(2026, 12, 28))); assert (s["resultado"], s["arquivo_data"], s["erro"]) == ("atualizado", "2026-12-14", None)
# virada: em janeiro ainda só existe o arquivo de 2026
cheio = linhas(2026, date(2027, 1, 2)); A[U(2026, date(2027, 1, 4))] = cheio
c, s, _ = roda(Fonte(A, date(2027, 1, 7))); assert s["semanas"] == "SE 49–52/2026", s
# depois surge o de 2027 e as 4 SEs cruzam a virada (com SEM_PRI sem zero à esquerda e data DD/MM)
j = date(2027, 1, 18); A[U(2026, j)] = cheio; A[U(2027, j)] = linhas(2027, date(2027, 1, 16), "%d/%m/%Y", zero=False)
f = Fonte(A, j); c, s, html = roda(f)
assert s["semanas"] == "SE 51/2026–02/2027" and len(f.baixou) == 2 and "Notificações 2027" in html and "2026)" not in html, s
# fevereiro: 4 SEs dentro de 2027, basta um arquivo
j = date(2027, 2, 15); A[U(2027, j)] = linhas(2027, date(2027, 2, 13)); f = Fonte(A, j); c, s, _ = roda(f)
assert s["semanas"] == "SE 03–06/2027" and len(f.baixou) == 1, (s, f.baixou)
# agenda diária: espera 7 dias do arquivo, depois procura todo dia; à mão, sempre
os.environ["GITHUB_EVENT_NAME"] = "schedule"
antes = open(h.STATUS).read()
roda(Fonte(A, date(2027, 2, 21))); assert open(h.STATUS).read() == antes                  # 6 dias: nem toca no status
for d in (22, 23, 24): c, s, _ = roda(Fonte(A, date(2027, 2, d))); assert s["resultado"] == "sem_novidade"
c, s, _ = roda(Fonte(A, date(2027, 2, 24), 503)); assert s["resultado"] == "falha"
assert h.devido(s, date(2027, 2, 16)) and h.devido({}, date(2027, 2, 16))                 # após falha, já no dia seguinte
os.environ["GITHUB_EVENT_NAME"] = "workflow_dispatch"
open(h.STATUS, "w").write(antes); c, s, _ = roda(Fonte(A, date(2027, 2, 16))); assert s["resultado"] == "sem_novidade"
# formato mudou: falha com motivo
A[U(2027, date(2027, 2, 22))] = A[U(2027, j)].assign(DT_SIN_PRI="13.02.27"); c, s, _ = roda(Fonte(A, date(2027, 2, 22)))
assert c == 1 and "DT_SIN_PRI" in s["erro"], s
print("tudo ok")
