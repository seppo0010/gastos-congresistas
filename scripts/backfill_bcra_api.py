#!/usr/bin/env python3
"""
Agrega los meses faltantes a web/public/*_full.json usando la API pública
centraldedeudores del BCRA (24 meses por CUIT), sin los extractos masivos.

Actualiza historial, situacion_bcra, cambios_nivel (con sus hitos), IPC y MEP.
No actualiza hipoteca_bcra: las garantías preferidas sólo están en deudores.txt.

Los familiares están publicados sin CUIT, en el orden en que los escribe merge.py
(por CUIT). Se cruzan en ese orden con los declarados en familiares.json y sólo se
actualizan si el historial ya publicado coincide con el que informa la API.

Uso (desde la raíz del repo):
  python scripts/backfill_bcra_api.py --cache-dir out/bcra_api --hasta 2026-10
"""

import argparse
import csv
import json
import os
import subprocess
import time
from collections import Counter

import pandas as pd

from clean import clean_entity_name
from merge import analizar_cambio_nivel

API = 'https://api.bcra.gob.ar/centraldedeudores/v1.0/Deudas/Historicas/'
MEP_URL = 'https://api.argentinadatos.com/v1/cotizaciones/dolares/bolsa'
IPC_URL = 'https://www.indec.gob.ar/ftp/cuadros/economia/serie_ipc_divisiones.csv'
GRUPOS = ['legisladores', 'politicos', 'judicial', 'jgm']
TEXTO_NIVEL = 'Cambio nivel deuda'


def curl(url, destino):
    """Descarga url en destino y devuelve el código HTTP."""
    r = subprocess.run(['curl', '-sS', '-m', '60', '-o', destino, '-w', '%{http_code}', url],
                       capture_output=True, text=True)
    return r.stdout.strip()


def descargar(cuits, cache_dir, pausa=0.3):
    """Baja de a un CUIT por vez; la API responde 429 ante ráfagas."""
    for cuit in cuits:
        destino = os.path.join(cache_dir, f'{cuit}.json')
        if os.path.exists(destino):
            continue
        for intento in range(1, 6):
            codigo = curl(API + cuit, destino + '.tmp')
            if codigo in ('200', '404'):
                os.replace(destino + '.tmp', destino)
                break
            time.sleep(60 if codigo == '429' else 5 * intento)
        else:
            raise SystemExit(f'No se pudo descargar {cuit} (HTTP {codigo})')
        time.sleep(pausa)


def leer_api(cuit, cache_dir, hasta):
    """Retorna {(entidad, fecha): (monto, situacion)} hasta ese mes, sin deudas en cero."""
    with open(os.path.join(cache_dir, f'{cuit}.json'), encoding='utf-8') as f:
        respuesta = json.load(f)
    registros = {}
    for periodo in (respuesta.get('results') or {}).get('periodos', []):
        fecha = f"{periodo['periodo'][:4]}-{periodo['periodo'][4:]}"
        if fecha > hasta:
            continue
        for ent in periodo['entidades']:
            if int(ent['monto']):
                registros[clean_entity_name(ent['entidad']), fecha] = (int(ent['monto']), ent['situacion'])
    return registros


def unificar_entidades(persona):
    """Normaliza los nombres de entidad ya publicados y elimina los duplicados resultantes."""
    historial = {}
    for h in persona['historial']:
        h['entidad'] = clean_entity_name(h['entidad'])
        historial[h['entidad'], h['fecha']] = h
    persona['historial'] = list(historial.values())


def actualizar(persona, registros, meta, cargo):
    historial = {(h['entidad'], h['fecha']): h for h in persona['historial']}
    for (entidad, fecha), (monto, situacion) in registros.items():
        historial[entidad, fecha] = {
            'entidad': entidad, 'fecha': fecha, 'monto': monto, 'situacion': situacion}
    persona['historial'] = sorted(historial.values(), key=lambda h: h['fecha'])
    if not persona['historial']:
        return

    deudas = (pd.DataFrame(persona['historial']).groupby('fecha')['monto'].sum() * 1000)
    deudas = [d for d in deudas.reset_index().to_dict(orient='records')
              if d['fecha'] in meta['mep'] and d['fecha'] in meta['ipc']]
    nivel = analizar_cambio_nivel(deudas, meta['mep'], meta['ipc'])
    persona['cambios_nivel'] = bool(nivel)
    hitos = [h for h in persona['hitos_personales'] if h['texto'] != TEXTO_NIVEL]
    persona['hitos_personales'] = sorted(
        hitos + [{**h, 'cargo': cargo} for h in nivel], key=lambda h: h['fecha'])


def coincide(familiar, registros, ultimo_mes):
    """True si lo publicado es la misma historia que informa la API para esos meses.

    Tolera hasta 20% de diferencias porque los bancos rectifican meses anteriores.
    """
    desde = min((fecha for _, fecha in registros), default=ultimo_mes)
    publicado = {(h['entidad'], h['fecha'], h['monto'])
                 for h in familiar['historial'] if h['fecha'] >= desde}
    previo = {(*k, monto) for k, (monto, _) in registros.items() if k[1] <= ultimo_mes}
    return len(publicado & previo) >= 0.8 * len(publicado | previo)


def avisar_faltantes(api, hasta):
    """Avisa si una entidad dejó de informar: el mes estaría incompleto en el BCRA."""
    meses = sorted({fecha for r in api.values() for _, fecha in r})
    if hasta not in meses:
        raise SystemExit(f'La API no tiene datos de {hasta}')
    previo, ultimo = (Counter(ent for r in api.values() for ent, fecha in r if fecha == mes)
                      for mes in meses[-2:])
    for entidad, cantidad in previo.items():
        if cantidad >= 5 and not ultimo[entidad]:
            print(f'AVISO: {entidad} no informó {hasta} ({cantidad} deudores el mes anterior)')


def cargar_indices(cache_dir):
    mep_path, ipc_path = (os.path.join(cache_dir, n) for n in ('_mep.json', '_ipc.csv'))
    for url, path in ((MEP_URL, mep_path), (IPC_URL, ipc_path)):
        if curl(url, path) != '200':
            raise SystemExit(f'No se pudo descargar {url}')
    with open(mep_path, encoding='utf-8') as f:
        mep = {d['fecha'][:7]: (d['compra'] + d['venta']) / 2 for d in json.load(f)
               if d['fecha'] >= '2023' and d['fecha'].endswith('-14')}
    with open(ipc_path, encoding='latin-1') as f:
        ipc = {f'{r[3][:4]}-{r[3][4:]}': round(float(r[4].replace(',', '.')), 1)
               for r in csv.reader(f, delimiter=';')
               if r[0] == '0' and r[7] == 'Nacional' and r[3] >= '202301'}
    return mep, ipc


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cache-dir', required=True, help='Directorio para las respuestas de la API')
    parser.add_argument('--hasta', required=True, help='Último mes a publicar (YYYY-MM)')
    args = parser.parse_args()
    os.makedirs(args.cache_dir, exist_ok=True)

    grupos = {}
    for g in GRUPOS:
        with open(f'web/public/{g}_full.json', encoding='utf-8') as f:
            grupos[g] = json.load(f)
    with open('web/public/familiares.json', encoding='utf-8') as f:
        declarados = {titular: [fam['cuit'] for fam in v['familiares'] if fam.get('cuit')]
                      for titular, v in json.load(f).items()}

    personas = [p for g in grupos.values() for p in g['data']]
    cuits = [p['cuit'] for p in personas]
    for p in personas:
        if p.get('familiares'):
            cuits += declarados.get(p['cuit'], [])
    cuits = list(dict.fromkeys(cuits))
    print(f'Descargando {len(cuits)} CUITs...')
    descargar(cuits, args.cache_dir)
    api = {c: leer_api(c, args.cache_dir, args.hasta) for c in cuits}
    avisar_faltantes(api, args.hasta)
    mep, ipc = cargar_indices(args.cache_dir)

    for nombre, grupo in grupos.items():
        meta = grupo['meta']
        meta['mep'].update(mep)
        meta['ipc'].update(ipc)
        ultimo_publicado = max(h['fecha'] for p in grupo['data'] for h in p['historial'])
        familiares = actualizados = 0

        for persona in grupo['data']:
            for p in [persona, *persona.get('familiares', [])]:
                unificar_entidades(p)
            registros = api[persona['cuit']]
            actualizar(persona, registros, meta, persona.get('cargo', 'Legislador'))
            persona['situacion_bcra'] = max(
                (s for (_, fecha), (_, s) in registros.items() if fecha == args.hasta and s <= 5), default=0)

            publicados = persona.get('familiares', [])
            familiares += len(publicados)
            cuits_familiares = sorted(declarados.get(persona['cuit'], []))
            if len(cuits_familiares) != len(publicados):
                cuits_familiares = [None] * len(publicados)
            for familiar, cuit in zip(publicados, cuits_familiares):
                registros = api.get(cuit)
                if registros is None or not coincide(familiar, registros, ultimo_publicado):
                    registros = {}
                else:
                    actualizados += 1
                actualizar(familiar, registros, meta, familiar['parentesco'])

        with open(f'web/public/{nombre}_full.json', 'w', encoding='utf-8') as f:
            json.dump(grupo, f, indent=2, ensure_ascii=False, sort_keys=True)
            f.write('\n')
        print(f"{nombre}: {ultimo_publicado} → {args.hasta}, {len(grupo['data'])} personas, "
              f'{actualizados}/{familiares} familiares actualizados')


if __name__ == '__main__':
    main()
