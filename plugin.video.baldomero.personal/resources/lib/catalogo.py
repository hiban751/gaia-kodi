# -*- coding: utf-8 -*-
"""Catálogo compartido de Baldomero publicado en GitHub Pages.

Cada categoría se lee de un JSON público independiente. El módulo no consulta
la cuenta de AllDebrid de nadie: solo descarga la lista y la normaliza para
que el addon pueda mostrarla. La reproducción se resuelve después con la
cuenta vinculada localmente por cada usuario.
"""

import json
import urllib.error
import urllib.request

import xbmc

BASE_URL = 'https://hiban751.github.io/gaia-kodi/'
ARCHIVOS = {
    'peliculas': 'peliculas.json',
    'series': 'series.json',
    'documentales': 'documentales.json',
    'anime': 'anime.json',
}
SECCION_CACHE = 'catalogo'
TIEMPO_ESPERA = 20
TTL_RESPALDO = 7 * 24 * 60
AGENTE = 'baldomero_kodi/1.0'
HEX_BTIH = set('0123456789abcdefABCDEF')


class CatalogoError(Exception):
    """Error al descargar o interpretar un JSON del catálogo compartido."""


def url_de(categoria):
    """Devuelve la URL pública del JSON de una categoría."""
    archivo = ARCHIVOS.get(categoria)
    if not archivo:
        raise CatalogoError('Categoría desconocida: %s' % categoria)
    return BASE_URL + archivo


def _descargar(url):
    """Descarga y parsea un JSON con la biblioteca estándar."""
    peticion = urllib.request.Request(
        url, headers={'User-Agent': AGENTE, 'Accept': 'application/json'},
        method='GET')
    try:
        with urllib.request.urlopen(peticion, timeout=TIEMPO_ESPERA) as respuesta:
            texto = respuesta.read().decode('utf-8-sig', errors='replace')
        datos = json.loads(texto)
    except urllib.error.HTTPError as exc:
        raise CatalogoError('HTTP %d al descargar %s' % (exc.code, url))
    except (urllib.error.URLError, OSError, TypeError, ValueError, UnicodeError) as exc:
        raise CatalogoError('No se pudo descargar %s: %s' % (url, exc))
    if not isinstance(datos, (dict, list)):
        raise CatalogoError('El catálogo %s no es un JSON válido.' % url)
    return datos


def _elementos(datos):
    """Acepta tanto una lista directa como un objeto con 'items'."""
    if isinstance(datos, list):
        return datos
    for clave in ('items', 'elementos', 'catalogo'):
        valor = datos.get(clave)
        if isinstance(valor, list):
            return valor
    return []


def _texto(valor):
    return str(valor or '').strip()


def _entero(valor, defecto=None):
    try:
        return int(valor)
    except (TypeError, ValueError):
        return defecto


def _enlace(valor):
    """Normaliza URLs y hashes BTIH sueltos."""
    texto = _texto(valor)
    if not texto:
        return ''
    if texto.startswith(('http://', 'https://', 'magnet:?')):
        return texto
    if len(texto) in (32, 40) and all(caracter in HEX_BTIH for caracter in texto):
        return 'magnet:?xt=urn:btih:%s' % texto
    return ''


def _fuentes(bruto):
    """Devuelve la lista de fuentes reproducibles de un elemento."""
    fuentes = []

    def añadir(url, archivo='', tamano=0, calidad=''):
        url = _enlace(url)
        if not url:
            return
        fuentes.append({'url': url, 'archivo': _texto(archivo),
                        'tamano': _entero(tamano, 0), 'calidad': _texto(calidad)})

    añadir(bruto.get('magnet') or bruto.get('magnet_uri'),
           bruto.get('archivo') or bruto.get('filename'),
           bruto.get('tamano') or bruto.get('size'), bruto.get('calidad'))
    añadir(bruto.get('enlace') or bruto.get('link'),
           bruto.get('archivo') or bruto.get('filename'),
           bruto.get('tamano') or bruto.get('size'), bruto.get('calidad'))

    extras = bruto.get('enlaces') or []
    if isinstance(extras, (str, dict)):
        extras = [extras]
    for extra in extras:
        if isinstance(extra, str):
            añadir(extra)
        elif isinstance(extra, dict):
            añadir(extra.get('url') or extra.get('enlace') or extra.get('magnet'),
                   extra.get('archivo') or extra.get('filename'),
                   extra.get('tamano') or extra.get('size'),
                   extra.get('calidad'))

    unicas = []
    vistas = set()
    for fuente in fuentes:
        if fuente['url'] in vistas:
            continue
        vistas.add(fuente['url'])
        unicas.append(fuente)
    return unicas


def normalizar(datos, categoria):
    """Convierte el JSON compartido al formato interno del addon."""
    entradas = []
    for bruto in _elementos(datos):
        if not isinstance(bruto, dict):
            continue
        if bruto.get('visible') is False or bruto.get('oculto') is True:
            continue
        titulo = _texto(bruto.get('titulo') or bruto.get('title'))
        if not titulo:
            continue

        meta = {}
        for clave, destino in (('sinopsis', 'sinopsis'), ('poster', 'poster'),
                               ('fanart', 'fanart'), ('puntuacion', 'puntuacion')):
            if bruto.get(clave) not in (None, ''):
                meta[destino] = bruto[clave]
        if bruto.get('anio') not in (None, ''):
            meta['anio'] = _entero(bruto.get('anio'))
        if bruto.get('id_tmdb') not in (None, ''):
            meta['id'] = _entero(bruto.get('id_tmdb'))
        if bruto.get('imdb'):
            meta['imdb'] = _texto(bruto.get('imdb'))

        comun = {
            'title': titulo,
            'category': categoria,
            'season': _entero(bruto.get('temporada'), None),
            'episode': _entero(bruto.get('episodio'), None),
            'filename': _texto(bruto.get('archivo') or bruto.get('filename')) or titulo,
            'anio': _entero(bruto.get('anio'), None),
            'id_tmdb': _texto(bruto.get('id_tmdb')),
            'imdb': _texto(bruto.get('imdb')),
            'ejemplo': bruto.get('ejemplo') is True,
        }
        if meta:
            comun['metadata'] = meta

        for fuente in _fuentes(bruto):
            entrada = dict(comun)
            entrada['link'] = fuente['url']
            if fuente['archivo']:
                entrada['filename'] = fuente['archivo']
            if fuente['tamano']:
                entrada['size'] = fuente['tamano']
            if fuente['calidad']:
                entrada['calidad'] = fuente['calidad']
            entradas.append(entrada)
    return entradas


def cargar(categoria, cache=None, minutos=15, forzar=False, usar_caducado=False):
    """Descarga (o lee de caché) una categoría ya normalizada.

    Devuelve (entradas, desde_cache). Con ``usar_caducado`` se reutiliza
    cualquier copia guardada en SQLite antes de descargar, de modo que listar
    una categoría nunca bloquea la interfaz si ya hay datos locales. Si falla
    la red se reutiliza la última copia guardada para no dejar la sección vacía.
    """
    url = url_de(categoria)
    if not forzar and cache is not None:
        guardado = cache.get(SECCION_CACHE, url, minutos)
        if isinstance(guardado, list):
            xbmc.log('[Baldomero] Catálogo %s desde caché' % categoria, xbmc.LOGDEBUG)
            return guardado, True
        if usar_caducado:
            respaldo = cache.get_sin_caducidad(SECCION_CACHE, url)
            if isinstance(respaldo, list):
                xbmc.log('[Baldomero] Catálogo %s desde caché local' % categoria,
                         xbmc.LOGDEBUG)
                return respaldo, True

    try:
        datos = _descargar(url)
    except CatalogoError as exc:
        xbmc.log('[Baldomero] %s' % exc, xbmc.LOGWARNING)
        if cache is not None:
            respaldo = cache.get(SECCION_CACHE, url, TTL_RESPALDO)
            if isinstance(respaldo, list):
                xbmc.log('[Baldomero] Usando copia local de %s' % categoria,
                         xbmc.LOGWARNING)
                return respaldo, True
        raise

    entradas = normalizar(datos, categoria)
    if cache is not None:
        cache.reemplazar(SECCION_CACHE, url, entradas, minutos)
    xbmc.log('[Baldomero] Catálogo %s: %d entradas' % (categoria, len(entradas)),
             xbmc.LOGINFO)
    return entradas, False
