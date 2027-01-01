#!/usr/bin/env python3
"""
backfill_hd_setor.py — preenche em data_iras.json as séries informadas pela Hemodiálise
(hd.hosp, hd.cvc3m, hd.soro, hd.obito) a partir da planilha do CVE de diálise.
Só toca nessas quatro séries; meses em branco na planilha são pulados.

Com --completar, também inclui nas taxas por acesso e na vancomicina os meses que faltam no
painel (ex.: jan/26), sem alterar nenhum ponto existente. Usar só com o MESTRE, que tem os
numeradores finais do SURA: o arquivo do setor traz a classificação preliminar.

Uso: python3 backfill_hd_setor.py data_iras.json '/caminho/PLANILHA CVE Dialise mestre2026.xlsx' 26 --completar
"""
import json, os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from husf_pipeline.parsers._util import XlsxProvider, MESES_PT_ABBR as ABBR
from husf_pipeline.parsers import dialise


def chave(p):
    m, a = p['p'].split('/')
    return int(a), ABBR.index(m)


def main():
    data_path, planilha, yy = sys.argv[1], sys.argv[2], sys.argv[3]
    d = json.load(open(data_path, encoding='utf-8'))
    prov = XlsxProvider(planilha)
    hd = d.setdefault('hd', {})
    for mi in range(12):
        lab = f'{ABBR[mi]}/{yy}'
        for campo, pt in dialise.parse(prov, mi, 2000 + int(yy))['hd_setor'].items():
            hd[campo] = [p for p in hd.get(campo, []) if p['p'] != lab] + [{'p': lab, **pt}]
    if '--completar' in sys.argv:
        for mi in range(12):
            lab = f'{ABBR[mi]}/{yy}'
            r = dialise.parse(prov, mi, 2000 + int(yy))
            if not r['hd_setor']:      # mês não preenchido
                continue
            for campo in dialise._COLS:
                v, serie = r['hd'].get(campo), hd.get(campo, [])
                if v is None or any(p['p'] == lab for p in serie):
                    continue
                # entra antes do primeiro mês posterior; barras anuais e a marca `c` ficam como estão
                pos = next((i for i, p in enumerate(serie) if '/' in p['p'] and chave(p) > (int(yy), mi)), len(serie))
                hd[campo] = serie[:pos] + [{'p': lab, 'v': v}] + serie[pos:]
                print(f'hd.{campo}: + {lab} = {v}')
    for campo in dialise.SETOR_COLS:
        serie = sorted(hd.get(campo, []), key=chave)
        for p in serie:
            p.pop('c', None)
        if serie:
            serie[-1]['c'] = 1
            hd[campo] = serie
            print(f"hd.{campo}: {len(serie)} meses, de {serie[0]['p']} a {serie[-1]['p']}")
    with open(data_path, 'w', encoding='utf-8') as f:
        json.dump(d, f, ensure_ascii=False, indent=2)
    print('OK')


if __name__ == '__main__':
    main()
