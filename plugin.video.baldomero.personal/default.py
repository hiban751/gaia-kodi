# -*- coding: utf-8 -*-
"""Punto de entrada del addon Baldomero para Kodi 20/21 (Python 3).

Los vídeos se leen de AllDebrid y se enriquecen con metadatos de TMDB
guardados en una caché SQLite local. Todo funciona sin dependencias extra.
"""

import json
import os
import re
import sys
import threading
import time
from datetime import datetime
import urllib.error
import urllib.parse
import urllib.request

import xbmc
import xbmcaddon
import xbmcgui
import xbmcvfs
import xbmcplugin

from resources.lib import (alldebrid, cache as cache_lib, catalogo, favoritos,
                           parser, tmdb, trakt)

ADDON = xbmcaddon.Addon()
ADDON_ID = 'plugin.video.baldomero.personal'
TRAKT_API_BASE = 'https://api.trakt.tv'
TRAKT_URL_ACTIVACION = 'https://auth.trakt.tv/activate'
TRAKT_USER_AGENT = 'BaldomeroKodi/1.0'
COOLDOWN_ACTUALIZACION_AUTO = 45


def _handle_desde_argv():
    """Devuelve el handle de plugin; -1 cuando se ejecuta como script."""
    try:
        return int(sys.argv[1])
    except (IndexError, TypeError, ValueError):
        return -1


HANDLE = _handle_desde_argv()
ARGUMENTOS_CRUDOS = sys.argv[2] if len(sys.argv) > 2 else ''
ARGUMENTOS = dict(urllib.parse.parse_qsl(ARGUMENTOS_CRUDOS.lstrip('?')))
ACCION_SCRIPT = (sys.argv[1] if len(sys.argv) > 1 and
                 sys.argv[1] in ('trakt_auth', 'trakt_revoke',
                                 'alldebrid_pin', 'alldebrid_revoke',
                                 'refresh_catalog', 'refresh_catalog_bg')
                 else '')

CATEGORIAS = (
    ('peliculas', 'Películas', 'movies'),
    ('series', 'Series', 'tvshows'),
    ('anime', 'Anime', 'tvshows'),
    ('documentales', 'Documentales', 'movies'),
)

CACHE = None
TMDB = None
_METADATOS = {}
_TEMPORADAS = {}
_SERIES_ALIAS = {}
_TRAKT_VISTAS = None
_TRAKT_PROGRESOS = None
_TRAKT_PROGRESOS_PRECARGA = False
_MONITORES = []
_BIENVENIDA_MOSTRADA = False
_FAVORITOS = None


def url_interna(**parametros):
    """Construye la URL de un elemento del plugin."""
    return '%s?%s' % (sys.argv[0], urllib.parse.urlencode(parametros))


def ruta_perfil():
    """Devuelve la ruta real del perfil del addon (special:// -> sistema)."""
    perfil = ADDON.getAddonInfo('profile')
    if hasattr(xbmcvfs, 'translatePath'):
        return xbmcvfs.translatePath(perfil)
    return xbmc.translatePath(perfil)


def ruta_addon():
    """Devuelve la ruta real del addon (special:// -> sistema)."""
    try:
        base = ADDON.getAddonInfo('path')
    except (AttributeError, RuntimeError, TypeError, ValueError):
        return ''
    try:
        if hasattr(xbmcvfs, 'translatePath'):
            return xbmcvfs.translatePath(base)
        return xbmc.translatePath(base)
    except (AttributeError, OSError, TypeError, ValueError):
        return base


def ruta_recurso(relativa):
    """Resuelve un recurso local del addon con separadores del sistema."""
    base = ruta_addon()
    if not base:
        return ''
    return os.path.join(base, str(relativa).replace('/', os.sep))


def existe_recurso(ruta):
    """Comprueba un recurso usando Kodi y, si falla, el sistema de archivos."""
    if not ruta:
        return False
    try:
        if hasattr(xbmcvfs, 'exists') and xbmcvfs.exists(ruta):
            return True
    except (AttributeError, OSError, TypeError, ValueError):
        pass
    try:
        return os.path.isfile(ruta)
    except (OSError, TypeError, ValueError):
        return False


def arte_categoria(categoria):
    """Devuelve el arte local de una categoría con fallback seguro."""
    icono_local = ruta_recurso('resources/media/%s.png' % categoria)
    if not existe_recurso(icono_local):
        iconos = {'peliculas': 'DefaultMovies.png',
                  'series': 'DefaultTVShows.png',
                  'anime': 'DefaultTVShows.png',
                  'documentales': 'DefaultMovies.png'}
        icono_local = iconos.get(categoria, 'DefaultFolder.png')
    fanart = ruta_recurso('resources/fanart.jpg')
    if not existe_recurso(fanart):
        fanart = ''
    return {'icon': icono_local, 'thumb': icono_local, 'fanart': fanart}


def minutos_cache():
    """Lee los minutos de caché configurados en Baldomero."""
    try:
        return ADDON.getSettingInt('cache_minutes')
    except (TypeError, ValueError, AttributeError):
        try:
            return int(ADDON.getSetting('cache_minutes') or 15)
        except (TypeError, ValueError):
            return 15


def configuracion_booleana(clave):
    """Lee un ajuste booleano con compatibilidad con Kodi 19+."""
    try:
        return bool(ADDON.getSettingBool(clave))
    except (AttributeError, RuntimeError, TypeError, ValueError):
        return str(ADDON.getSetting(clave) or '').lower() in ('true', '1', 'yes')


def guardar_configuracion_booleana(clave, valor):
    """Guarda un ajuste booleano con compatibilidad con Kodi 19+."""
    try:
        ADDON.setSettingBool(clave, bool(valor))
    except (AttributeError, RuntimeError, TypeError, ValueError):
        ADDON.setSetting(clave, 'true' if valor else 'false')


def mensaje_trakt(identificador, defecto):
    """Devuelve un texto traducido del addon, con respaldo en español."""
    try:
        return ADDON.getLocalizedString(identificador) or defecto
    except (AttributeError, RuntimeError, TypeError, ValueError):
        return defecto


def obtener_favoritos():
    """Devuelve el gestor de favoritos guardados en el perfil de Kodi."""
    global _FAVORITOS
    if _FAVORITOS is None:
        _FAVORITOS = favoritos.Favoritos(ruta_perfil())
    return _FAVORITOS


def crear_cliente_trakt():
    """Crea el cliente de Trakt usando únicamente el Client ID configurado."""
    return trakt.TraktClient(
        client_id=str(ADDON.getSetting('trakt_client_id') or ''),
        profile=ruta_perfil(),
    )


def obtener_trakt():
    """Devuelve un cliente Trakt listo cuando está activado y autorizado."""
    if not configuracion_booleana('trakt_enabled'):
        return None
    cliente = crear_cliente_trakt()
    try:
        return cliente if cliente.esta_autorizado() else None
    except Exception as exc:
        xbmc.log('[Baldomero] Trakt no está disponible: %s' % exc, xbmc.LOGDEBUG)
        return None


def precargar_progresos_trakt():
    """Descarga el progreso de Trakt en segundo plano al abrir un listado."""
    global _TRAKT_PROGRESOS_PRECARGA
    if _TRAKT_PROGRESOS_PRECARGA:
        return
    _TRAKT_PROGRESOS_PRECARGA = True
    cliente = obtener_trakt()
    if cliente is None:
        return

    def tarea():
        global _TRAKT_PROGRESOS
        try:
            _TRAKT_PROGRESOS = cliente.progresos_peliculas(
                usar_cache=False, timeout=trakt.TIEMPO_ESPERA_PROGRESO)
        except Exception as exc:
            xbmc.log('[Baldomero] No se pudo precargar el progreso de Trakt: %s' % exc,
                     xbmc.LOGDEBUG)
            _TRAKT_PROGRESOS = None

    threading.Thread(target=tarea, name='BaldomeroTraktProgress', daemon=True).start()


def vistas_trakt():
    """Carga una sola vez por sesión el historial de películas de Trakt."""
    global _TRAKT_VISTAS
    cliente = obtener_trakt()
    if cliente is None:
        return set()
    precargar_progresos_trakt()
    if _TRAKT_VISTAS is None:
        try:
            _TRAKT_VISTAS = cliente.claves_peliculas_vistas()
        except Exception as exc:
            xbmc.log('[Baldomero] No se pudo leer el historial de Trakt: %s' % exc,
                     xbmc.LOGDEBUG)
            _TRAKT_VISTAS = set()
    return _TRAKT_VISTAS


def trakt_progresos(usar_cache=True, timeout=None):
    """Devuelve los progresos de Trakt cacheados por session."""
    global _TRAKT_PROGRESOS
    if usar_cache and _TRAKT_PROGRESOS is not None:
        return _TRAKT_PROGRESOS
    cliente = obtener_trakt()
    if cliente is None:
        return {}
    try:
        _TRAKT_PROGRESOS = cliente.progresos_peliculas(
            usar_cache=usar_cache, timeout=timeout or trakt.TIEMPO_ESPERA_PROGRESO)
    except Exception as exc:
        xbmc.log('[Baldomero] No se pudo leer el progreso de Trakt: %s' % exc,
                 xbmc.LOGDEBUG)
        _TRAKT_PROGRESOS = {}
    return _TRAKT_PROGRESOS


def progreso_trakt(ids):
    """Devuelve el progreso remoto de una película, o {} si no hay datos."""
    cliente = obtener_trakt()
    if cliente is None:
        return {}
    try:
        return cliente.progreso_de_pelicula(
            ids, progresos=trakt_progresos(usar_cache=True))
    except Exception as exc:
        xbmc.log('[Baldomero] No se pudo resolver el progreso de Trakt: %s' % exc,
                 xbmc.LOGDEBUG)
        return {}


def crear_cliente():
    """Crea el cliente de AllDebrid con los ajustes actuales de Baldomero."""
    return alldebrid.AllDebridClient(
        str(ADDON.getSetting('alldebrid_apikey') or ''),
        cache_minutes=minutos_cache(),
        profile=ruta_perfil(),
    )


def cache_local():
    """Caché SQLite disponible siempre, incluso sin API Key de TMDB."""
    global CACHE
    minutos = minutos_cache()
    if CACHE is None or getattr(CACHE, 'minutos', None) != minutos:
        CACHE = cache_lib.Cache(ruta_perfil(), minutos)
    return CACHE


def obtener_tmdb():
    """Inicializa TMDB con la clave local o la integrada por defecto."""
    global TMDB
    if TMDB is None:
        apikey = tmdb.resolver_apikey(ADDON.getSetting('tmdb_apikey'))
        TMDB = tmdb.TMDBClient(apikey, cache_local())
    return TMDB


def _entero(valor, defecto=0):
    try:
        return int(valor)
    except (TypeError, ValueError):
        return defecto


def _flotante(valor, defecto=0.0):
    try:
        return float(valor)
    except (TypeError, ValueError):
        return defecto


def clave_titulo_crudo(entrada):
    """Clave del título tal como lo entregó el parser, sin metadatos."""
    return parser.clave_agrupacion(
        entrada.get('title') or entrada.get('filename') or '')


def clave_serie_base(entrada):
    """Clave canónica de una serie, priorizando el ID de TMDB."""
    meta = entrada.get('metadata') or {}
    if meta.get('id'):
        return 'tmdb:%s' % meta['id']
    titulo = meta.get('titulo') or entrada.get('title') or entrada.get('filename') or ''
    return 'titulo:%s' % parser.clave_agrupacion(titulo)


def clave_serie(entrada):
    """Agrupa variantes del mismo título en una sola serie/anime."""
    return _SERIES_ALIAS.get(clave_titulo_crudo(entrada)) or clave_serie_base(entrada)


def id_tmdb_de_entrada(entrada):
    """Devuelve el ID de TMDB del catálogo o de los metadatos enriquecidos."""
    entrada = entrada or {}
    meta = entrada.get('metadata') or {}
    valor = entrada.get('id_tmdb') or meta.get('id')
    if valor in (None, ''):
        return ''
    return str(valor).strip()


def clave_favorito(entrada, incluir_episodio=False):
    """Clave estable de favorito, compartida por todas las calidades."""
    entrada = entrada or {}
    meta = entrada.get('metadata') or {}
    titulo = (meta.get('titulo') or entrada.get('title') or
              entrada.get('filename') or '')
    temporada = None
    episodio = None
    if incluir_episodio:
        temporada = max(1, _entero(entrada.get('season'), 1))
        episodio = _entero(entrada.get('episode'), 0)
    return favoritos.clave_elemento(
        entrada.get('category'), id_tmdb_de_entrada(entrada),
        parser.clave_agrupacion(titulo),
        temporada=temporada, episodio=episodio)


def datos_favorito(entrada, tipo='pelicula', titulo=None, serie=None):
    """Datos guardados para mostrar un favorito aunque cambie el catálogo."""
    entrada = entrada or {}
    meta = entrada.get('metadata') or {}
    return {
        'categoria': str(entrada.get('category') or ''),
        'tipo': tipo,
        'titulo': titulo or meta.get('titulo') or entrada.get('title') or '',
        'id_tmdb': id_tmdb_de_entrada(entrada),
        'anio': meta.get('anio') or entrada.get('anio') or None,
        'serie': str(serie or ''),
        'temporada': _entero(entrada.get('season'), 0) or None,
        'episodio': _entero(entrada.get('episode'), 0) or None,
    }


def menu_contexto_favorito(clave, datos, gestor=None):
    """Opción de menú contextual para añadir o quitar un favorito."""
    if not clave:
        return []
    es_favorito = (gestor or obtener_favoritos()).tiene(clave)
    etiqueta = mensaje_trakt(
        32030 if es_favorito else 32029,
        'Quitar de favoritos' if es_favorito else 'Añadir a favoritos')
    url = url_interna(action='favorito',
                      modo='quitar' if es_favorito else 'anadir',
                      clave=clave,
                      datos=json.dumps(datos or {}, ensure_ascii=False))
    return [(etiqueta, 'RunPlugin(%s)' % url)]


def aplicar_menu_favorito(item, clave, datos, gestor=None):
    """Añade al ListItem la opción contextual de favoritos."""
    try:
        item.addContextMenuItems(menu_contexto_favorito(clave, datos, gestor))
    except (AttributeError, TypeError, RuntimeError):
        pass


def clave_episodio(entrada):
    """Clave única de un episodio dentro de una serie."""
    temporada = max(1, _entero(entrada.get('season'), 1))
    numero = _entero(entrada.get('episode'), 0)
    if numero > 0:
        return ('episodio', temporada, numero)
    return ('archivo', temporada,
            str(entrada.get('filename') or entrada.get('link') or ''))


def entrada_con_temporada(entrada):
    """Indica si un elemento pertenece a una serie o docuserie con episodios."""
    return entrada.get('season') is not None or entrada.get('episode') is not None


def etiqueta_episodio(temporada, episodio):
    """Etiqueta S01E01 (o S01) con ceros a la izquierda."""
    numero_temporada = max(1, _entero(temporada, 1))
    numero_episodio = _entero(episodio, 0)
    if numero_episodio > 0:
        return 'S%02dE%02d' % (numero_temporada, numero_episodio)
    return 'S%02d' % numero_temporada


def clave_resume_episodio(serie, temporada, episodio, titulo=''):
    """Clave estable compartida por todas las calidades de un episodio."""
    numero = _entero(episodio, 0)
    if numero > 0:
        return 'episodio:%s:%s' % (serie, etiqueta_episodio(temporada, numero))
    return 'episodio:%s:%s' % (serie, parser.clave_agrupacion(titulo))


def temporada_del_nombre(nombre):
    """Detecta la temporada explícita en un magnet o carpeta de pack."""
    texto = str(nombre or '')
    for patron in (r'(?<![a-z0-9])[SsTt](\d{1,2})(?![0-9])',
                   r'\b(?:temporada|temp|season)\.?\s*(\d{1,2})\b'):
        encontrado = re.search(patron, texto, flags=re.I)
        if encontrado:
            return int(encontrado.group(1))
    return None


def temporada_explicita(nombre):
    """Comprueba si el propio archivo indica la temporada."""
    texto = str(nombre or '')
    return bool(re.search(
        r'(?<![a-z0-9])[SsTt]\d{1,2}\s*[- ._]*[Ee]\d{1,4}(?!\d)'
        r'|(?<!\d)\d{1,2}[xX]\d{1,4}(?!\d)'
        r'|\b(?:temporada|temp|season)\.?\s*\d{1,2}\b',
        texto, flags=re.I))


def titulo_busqueda(entrada):
    """Limpia restos técnicos del título antes de consultar TMDB."""
    original = str(entrada.get('title') or '').strip()
    texto = re.sub(
        r'\b(?:CR|AAC\d(?:[ ._-]*\d)*|H[ ._-]?26[45]|DDP?5[ ._-]?1)\b',
        ' ', original, flags=re.I)
    texto = re.sub(r'(?<!\d)(?!19\d{2}|20\d{2})\d{1,4}(?!\d)\s*$', ' ', texto)
    texto = re.sub(r'\s+', ' ', texto).strip(' .-[]()')
    return texto or original


def texto_nota(meta):
    """Devuelve la nota pública de TMDB redondeada a un decimal."""
    puntuacion = _flotante((meta or {}).get('puntuacion'))
    if puntuacion <= 0:
        return ''
    return u'★ %.1f' % puntuacion


def etiqueta_con_nota(titulo, meta=None, alterna=None):
    """Añade la nota de TMDB al título visible de un listado."""
    nota = texto_nota(meta) or texto_nota(alterna)
    return ('%s %s' % (titulo, nota)) if nota else str(titulo or '')


def formato_tamano(valor):
    """Humaniza un tamaño en bytes para mostrarlo en el selector."""
    try:
        numero = float(valor)
    except (TypeError, ValueError):
        return ''
    if numero <= 0:
        return ''
    unidades = ('B', 'KB', 'MB', 'GB', 'TB')
    indice = 0
    while numero >= 1024 and indice < len(unidades) - 1:
        numero /= 1024.0
        indice += 1
    if unidades[indice] == 'B':
        return '%d B' % int(numero)
    return '%.1f %s' % (numero, unidades[indice])


def nombre_corto(nombre, maximo=46):
    """Recorta un nombre de archivo largo sin perder el sufijo útil."""
    texto = str(nombre or '').strip()
    if len(texto) <= maximo:
        return texto
    return texto[:maximo - 3].rstrip() + '...'


def opcion_de_video(entrada):
    """Construye una opción de reproducción con calidad y tamaño visibles."""
    nombre = entrada.get('filename') or entrada.get('title') or ''
    calidad_explicita = str(entrada.get('calidad') or '').strip()
    calidad = (parser.extraer_calidad(calidad_explicita) if calidad_explicita else '')
    if not calidad:
        calidad = parser.extraer_calidad('%s %s' % (entrada.get('title') or '', nombre))
    size = entrada.get('size') or 0
    base = calidad or nombre or 'Predeterminada'
    etiqueta = base
    tamano = formato_tamano(size)
    if tamano:
        etiqueta = '%s (%s)' % (base, tamano)
    return {'enlace': entrada.get('link') or '', 'calidad': calidad,
            'etiqueta': etiqueta, 'nombre': nombre, 'archivo': nombre,
            'size': size}


def opciones_unicas(fuentes):
    """Distingue opciones que comparten resolución añadiendo nombre/tamaño."""
    conteo = {}
    for opcion in fuentes:
        base = opcion.get('calidad') or opcion.get('etiqueta') or 'Predeterminada'
        conteo[base] = conteo.get(base, 0) + 1

    vistos = {}
    for indice, opcion in enumerate(fuentes, 1):
        base = opcion.get('calidad') or opcion.get('etiqueta') or 'Predeterminada'
        etiqueta = opcion.get('etiqueta') or base
        if conteo[base] > 1:
            detalles = []
            if opcion.get('size'):
                detalles.append(formato_tamano(opcion['size']))
            if opcion.get('nombre'):
                detalles.append(nombre_corto(opcion['nombre']))
            etiqueta = ('%s (%s)' % (base, ' · '.join(detalles))) if detalles else (
                '%s #%d' % (base, indice))
        if etiqueta in vistos:
            vistos[etiqueta] += 1
            etiqueta = '%s #%d' % (etiqueta, vistos[etiqueta])
        else:
            vistos[etiqueta] = 1
        opcion['etiqueta'] = etiqueta
    return fuentes


def url_pelicula(fuentes, titulo, ids=None, clave=None):
    """Serializa las fuentes, la clave de resume y los ids de una película."""
    parametros = {'action': 'play', 'titulo': titulo,
                  'fuentes': json.dumps(fuentes, ensure_ascii=False)}
    clave = clave or clave_resume_de_ids(ids)
    if clave:
        parametros['resume'] = clave
    if ids:
        parametros['trakt'] = json.dumps(ids, ensure_ascii=False)
    return url_interna(**parametros)


def url_episodio(fuentes, titulo, clave):
    """Serializa las calidades de un episodio con una resume compartida."""
    parametros = {'action': 'play', 'titulo': titulo,
                  'fuentes': json.dumps(fuentes, ensure_ascii=False)}
    if clave:
        parametros['resume'] = clave
    return url_interna(**parametros)


def fuentes_de_argumentos(enlace='', crudas='', titulo=''):
    """Lee las fuentes serializadas; acepta también URLs de una sola fuente."""
    fuentes = []
    if crudas:
        try:
            datos = json.loads(crudas)
        except (TypeError, ValueError):
            datos = []
        if isinstance(datos, dict) and datos.get('enlace'):
            datos = [datos]
        if isinstance(datos, list):
            for dato in datos:
                if isinstance(dato, dict) and dato.get('enlace'):
                    fuentes.append(dict(dato))
    if not fuentes and enlace:
        calidad = parser.extraer_calidad(titulo or enlace)
        fuentes.append({'enlace': enlace, 'calidad': calidad,
                        'etiqueta': calidad or 'Predeterminada',
                        'nombre': titulo or '', 'size': 0})
    return fuentes


def ids_trakt_de_entrada(entrada):
    """Reúne título, año, TMDB e IMDb para identificar una película en Trakt."""
    meta = entrada.get('metadata') or {}
    titulo = meta.get('titulo') or entrada.get('title') or ''
    anio = meta.get('anio') or entrada.get('anio') or tmdb.extraer_anio(
        '%s %s' % (entrada.get('filename') or '', entrada.get('title') or ''))
    ids = {}
    if titulo:
        ids['titulo'] = titulo
    if anio:
        ids['anio'] = anio
    if meta.get('id'):
        ids['tmdb'] = meta['id']
    if meta.get('imdb'):
        ids['imdb'] = meta['imdb']
    return ids


def ids_trakt_de_argumentos(crudos=''):
    """Lee los identificadores de Trakt serializados en la URL de reproducción."""
    if not crudos:
        return {}
    try:
        datos = json.loads(crudos)
    except (TypeError, ValueError):
        return {}
    return dict(datos) if isinstance(datos, dict) else {}


def coincide_con_vistas(ids, vistas):
    """Comprueba si una película aparece en el historial de Trakt."""
    if not ids or not vistas:
        return False
    claves = trakt.claves_pelicula(titulo=ids.get('titulo'), anio=ids.get('anio'),
                                   tmdb=ids.get('tmdb'), imdb=ids.get('imdb'))
    return bool(claves & set(vistas))


def clave_resume_de_ids(ids):
    """Clave estable compartida por todas las calidades de una película."""
    ids = ids or {}
    if not any(ids.get(campo) for campo in ('tmdb', 'imdb', 'titulo')):
        return ''
    return parser.clave_pelicula(titulo=ids.get('titulo'), anio=ids.get('anio'),
                                 tmdb_id=ids.get('tmdb'), nombre='')


def leer_resume(clave):
    """Lee el punto guardado por Baldomero sin depender de Trakt."""
    if not clave:
        return {}
    try:
        return cache_local().get_resume(clave) or {}
    except Exception as exc:
        xbmc.log('[Baldomero] No se pudo leer el resume local: %s' % exc, xbmc.LOGDEBUG)
        return {}


def guardar_resume(clave, posicion, duracion):
    """Guarda posición y duración para la próxima sesión."""
    if not clave:
        return
    try:
        cache_local().set_resume(clave, posicion, duracion)
    except Exception as exc:
        xbmc.log('[Baldomero] No se pudo guardar el resume local: %s' % exc, xbmc.LOGDEBUG)


def borrar_resume(clave):
    """Limpia el punto guardado cuando termina la película."""
    if not clave:
        return
    try:
        cache_local().delete_resume(clave)
    except Exception as exc:
        xbmc.log('[Baldomero] No se pudo borrar el resume local: %s' % exc, xbmc.LOGDEBUG)


def punto_reanudacion(ids, clave):
    """Combina el resume local con el progreso remoto de Trakt."""
    local = leer_resume(clave)
    pos_local = max(0.0, _flotante(local.get('posicion')))
    dur_local = max(0.0, _flotante(local.get('duracion')))
    pct_local = (pos_local * 100.0 / dur_local) if dur_local > 0 else 0.0
    remoto = progreso_trakt(ids) if ids else {}
    pct_remoto = max(0.0, _flotante(remoto.get('progreso')))

    if pct_remoto > pct_local and pct_remoto > 0:
        return {'porcentaje': round(pct_remoto, 1), 'posicion': 0,
                'duracion': 0, 'origen': 'trakt'}
    if pos_local > 0:
        return {'porcentaje': round(pct_local, 1),
                'posicion': int(pos_local), 'duracion': int(dur_local),
                'origen': 'local'}
    return {}


def texto_reanudacion(punto):
    """Texto corto que se añade al selector de calidad."""
    if not punto:
        return ''
    segundos = _entero(punto.get('posicion'))
    if segundos > 0:
        return '%02d:%02d' % (segundos // 60, segundos % 60)
    porcentaje = _flotante(punto.get('porcentaje'))
    return ('%.0f%%' % porcentaje) if porcentaje > 0 else ''


def aplicar_reanudacion(item, punto):
    """Aplica ResumeTime/TotalTime para que Kodi arranque desde el punto guardado."""
    if not punto:
        return
    segundos = _entero(punto.get('posicion'))
    if segundos <= 0:
        return
    item.setProperty('ResumeTime', str(segundos))
    total = _entero(punto.get('duracion'))
    if total > 0:
        item.setProperty('TotalTime', str(total))


class MonitorReproduccion(threading.Thread):
    """Guarda el progreso local y avisa a Trakt mientras dura el vídeo."""
    INTERVALO = 15

    def __init__(self, clave, ids, titulo, punto=None):
        threading.Thread.__init__(self)
        self.name = 'BaldomeroResume'
        self.clave = clave
        self.ids = ids or {}
        self.titulo = titulo or ''
        self.punto = punto or {}
        self.daemon = False

    def _cliente_trakt(self):
        try:
            return obtener_trakt()
        except Exception:
            return None

    def _porcentaje(self, posicion, duracion):
        if duracion <= 0:
            return 0.0
        return round(min(100.0, max(0.0, posicion * 100.0 / duracion)), 1)

    def _guardar(self, posicion, duracion):
        if duracion <= 0:
            return
        if posicion >= duracion - 15:
            borrar_resume(self.clave)
        elif posicion >= 30:
            guardar_resume(self.clave, int(posicion), int(duracion))

    def _scrobble(self, cliente, accion, progreso):
        if cliente is None or not self.ids:
            return
        try:
            cliente.scrobble(accion, titulo=self.ids.get('titulo') or self.titulo,
                             anio=self.ids.get('anio'), tmdb=self.ids.get('tmdb'),
                             imdb=self.ids.get('imdb'), progreso=progreso)
        except Exception as exc:
            xbmc.log('[Baldomero] Trakt scrobble %s: %s' % (accion, exc), xbmc.LOGDEBUG)

    def run(self):
        try:
            self._seguir()
        except Exception as exc:
            xbmc.log('[Baldomero] Monitor de reproducción: %s' % exc, xbmc.LOGDEBUG)
        finally:
            try:
                _MONITORES.remove(self)
            except ValueError:
                pass

    def _seguir(self):
        cliente = self._cliente_trakt()
        reproductor = xbmc.Player()
        inicio = time.time()
        inicio_video = 0.0
        ultimo_guardado = 0.0
        pausado = False
        scrobble_iniciado = False
        remoto_aplicado = False
        max_posicion = 0.0
        duracion = 0.0

        while time.time() - inicio < 6 * 3600:
            try:
                reproduciendo = reproductor.isPlayingVideo()
            except RuntimeError:
                reproduciendo = False
            if not reproduciendo:
                if inicio_video:
                    self._guardar(max_posicion, duracion)
                    self._scrobble(cliente, 'stop',
                                   self._porcentaje(max_posicion, duracion))
                    break
                if time.time() - inicio > 30:
                    break
                xbmc.sleep(500)
                continue

            if not inicio_video:
                inicio_video = time.time()

            try:
                duracion = max(0.0, float(reproductor.getTotalTime()))
                posicion = max(0.0, float(reproductor.getTime()))
            except (RuntimeError, TypeError, ValueError):
                posicion = 0.0

            if not remoto_aplicado:
                objetivo = (duracion * _flotante(self.punto.get('porcentaje')) / 100.0
                            if duracion > 0 else 0.0)
                if objetivo > 60 and abs(posicion - objetivo) > 30:
                    try:
                        reproductor.seekTime(objetivo)
                        posicion = max(posicion, objetivo)
                    except Exception as exc:
                        xbmc.log('[Baldomero] No se pudo aplicar el progreso de Trakt: %s' % exc,
                                 xbmc.LOGDEBUG)
                remoto_aplicado = True

            max_posicion = max(max_posicion, posicion)
            if not scrobble_iniciado:
                self._scrobble(cliente, 'start', self._porcentaje(posicion, duracion))
                scrobble_iniciado = True

            try:
                esta_pausado = bool(reproductor.isPaused())
            except (AttributeError, RuntimeError):
                esta_pausado = False
            if esta_pausado and not pausado:
                self._guardar(posicion, duracion)
                self._scrobble(cliente, 'pause', self._porcentaje(posicion, duracion))
            elif not esta_pausado and pausado:
                self._scrobble(cliente, 'start', self._porcentaje(posicion, duracion))
            pausado = esta_pausado

            if duracion > 0 and posicion >= duracion - 5:
                borrar_resume(self.clave)
                self._scrobble(cliente, 'stop', 100.0)
                break

            if time.time() - ultimo_guardado >= self.INTERVALO:
                self._guardar(posicion, duracion)
                ultimo_guardado = time.time()

            xbmc.sleep(1000)


def _aplicar_info_tag(tag, datos):
    """Rellena el InfoTag moderno sin depender de que todos sus métodos existan."""
    def poner(metodo, valor):
        if valor in (None, '', 0) or not hasattr(tag, metodo):
            return
        try:
            getattr(tag, metodo)(valor)
        except (TypeError, ValueError, RuntimeError):
            pass

    poner('setTitle', datos.get('title'))
    poner('setPlot', datos.get('plot'))
    poner('setPlotOutline', datos.get('plotoutline'))
    poner('setOriginalTitle', datos.get('originaltitle'))
    poner('setYear', _entero(datos.get('year')) or None)
    poner('setRating', float(datos.get('rating') or 0))
    poner('setSeason', _entero(datos.get('season')) or None)
    poner('setEpisode', _entero(datos.get('episode')) or None)
    poner('setDuration', _entero(datos.get('duration')) or None)
    poner('setPlayCount', _entero(datos.get('playcount')) or None)
    poner('setMediaType', datos.get('mediatype'))
    poner('setTvShowTitle', datos.get('tvshowtitle'))
    poner('setTVShowTitle', datos.get('tvshowtitle'))

    generos = datos.get('genre') or []
    if generos and hasattr(tag, 'setGenres'):
        try:
            tag.setGenres(generos)
        except (TypeError, ValueError, RuntimeError):
            pass


def crear_item(titulo, carpeta=True, info=None, icono='DefaultFolder.png',
                meta=None, thumb=None, visto=False):

    """Crea un ListItem con metadatos, carátulas e InfoTag de Kodi 20/21."""
    texto = str(titulo or 'Sin título')
    datos = dict(info or {})
    datos.setdefault('title', texto)

    meta = meta or {}
    poster = meta.get('poster') or ''
    fanart = meta.get('fanart') or ''
    arte = {'icon': icono, 'thumb': thumb or poster or icono}
    if poster:
        arte['poster'] = poster
    if fanart:
        arte['fanart'] = fanart

    if meta.get('sinopsis'):
        datos.setdefault('plot', meta['sinopsis'])
    if meta.get('anio'):
        datos.setdefault('year', meta['anio'])
    if meta.get('puntuacion'):
        datos.setdefault('rating', round(_flotante(meta['puntuacion']), 1))
        nota = texto_nota(meta)
        if nota:
            datos.setdefault('plotoutline', '%s · TMDB' % nota)
    if meta.get('generos'):
        datos.setdefault('genre', meta['generos'])
    if meta.get('duracion'):
        datos.setdefault('duration', meta['duracion'])
    if visto:
        datos['playcount'] = 1

    datos = dict((clave, valor) for clave, valor in datos.items()
                 if clave == 'title' or valor not in (None, '', 0))

    item = xbmcgui.ListItem(texto)
    item.setArt(arte)
    item.setInfo('video', datos)

    tag = None
    if hasattr(item, 'getVideoInfoTag'):
        try:
            tag = item.getVideoInfoTag()
        except (AttributeError, RuntimeError):
            tag = None
    if tag is not None:
        _aplicar_info_tag(tag, datos)

    if not carpeta:
        item.setProperty('IsPlayable', 'true')
    return item


def metadata_de(entrada):
    """Busca en TMDB los metadatos de un vídeo; nunca interrumpe la navegación."""
    cliente = obtener_tmdb()
    if cliente is None:
        return None

    original = str(entrada.get('title') or '').strip()
    titulo = titulo_busqueda(entrada)
    clave = parser.clave_agrupacion(titulo)
    if not clave:
        return None

    anio = ((entrada.get('metadata') or {}).get('anio') or entrada.get('anio') or
            tmdb.extraer_anio('%s %s' % (entrada.get('filename', ''), original)))
    es_serie = (entrada.get('category') in ('series', 'anime') or
                entrada_con_temporada(entrada))
    tipos = (('tv', 'movie') if es_serie else ('movie', 'tv'))

    # El catálogo compartido puede indicar el ID exacto de TMDB: se usa para
    # evitar que un título genérico resuelva a una película distinta.
    id_explicito = _entero(entrada.get('id_tmdb'), None)
    if id_explicito:
        for tipo in tipos:
            clave_id = (tipo, 'id', id_explicito)
            if clave_id in _METADATOS:
                encontrado = _METADATOS[clave_id]
            else:
                try:
                    encontrado = cliente.detalle(tipo, id_explicito)
                except (tmdb.TMDBError, Exception) as exc:
                    xbmc.log('[Baldomero] TMDB ID %s (%s): %s' % (
                        id_explicito, tipo, exc), xbmc.LOGDEBUG)
                    encontrado = None
                _METADATOS[clave_id] = encontrado
            if encontrado:
                return encontrado

    for tipo in tipos:
        clave_meta = (tipo, clave, anio)
        if clave_meta in _METADATOS:
            encontrado = _METADATOS[clave_meta]
        else:
            encontrado = None
            try:
                encontrado = cliente.buscar(tipo, titulo, anio)
            except tmdb.TMDBError as exc:
                xbmc.log('[Baldomero] TMDB sin resultados para %s: %s' % (titulo, exc),
                         xbmc.LOGDEBUG)
            except Exception as exc:
                xbmc.log('[Baldomero] TMDB falló para %s: %s' % (titulo, exc), xbmc.LOGDEBUG)
            _METADATOS[clave_meta] = encontrado
        if encontrado:
            return encontrado
    return None


def metadata_temporada(serie_meta, numero):
    """Obtiene (y reutiliza en memoria) los episodios de una temporada."""
    if not serie_meta or not serie_meta.get('id'):
        return None
    clave = ('temporada', serie_meta['id'], numero)
    if clave in _TEMPORADAS:
        return _TEMPORADAS[clave]

    cliente = obtener_tmdb()
    encontrado = None
    if cliente is not None:
        try:
            encontrado = cliente.temporada(serie_meta['id'], numero)
        except Exception as exc:
            xbmc.log('[Baldomero] No se pudo leer la temporada %s: %s' % (numero, exc),
                     xbmc.LOGDEBUG)
    _TEMPORADAS[clave] = encontrado
    return encontrado


def enriquecer_catalogo(entradas):
    """Añade metadata de TMDB; la categoría la decide el JSON compartido."""
    global _SERIES_ALIAS
    _SERIES_ALIAS = {}
    enriquecidos = 0
    for entrada in entradas:
        meta_encontrada = metadata_de(entrada)
        if meta_encontrada:
            enriquecidos += 1
            entrada['metadata'] = meta_encontrada
        meta = entrada.get('metadata') or {}
        # El ID de TMDB es la clave más fiable cuando dos releases tienen
        # títulos distintos (por ejemplo, "La ciudad" y "The City").
        entrada['movie_key'] = parser.clave_pelicula(
            titulo=meta.get('titulo') or entrada.get('title'),
            anio=meta.get('anio') or entrada.get('anio'),
            tmdb_id=meta.get('id') or entrada.get('id_tmdb'),
            nombre=entrada.get('filename'))
        crudo = clave_titulo_crudo(entrada)
        canonico = clave_serie_base(entrada)
        if crudo and canonico:
            _SERIES_ALIAS[crudo] = canonico
    xbmc.log('[Baldomero] TMDB enriqueció %d de %d entradas' % (
        enriquecidos, len(entradas)), xbmc.LOGINFO)
    return entradas


def crear_catalogo(forzar=False, estado=None, progreso=None):
    """Lee los cuatro JSON compartidos y devuelve el catálogo normalizado.

    ``estado`` permite conocer qué categorías se descargaron correctamente y
    ``progreso`` actualiza, si existe, el diálogo de progreso de la interfaz.
    """
    entradas = []
    total_categorias = len(CATEGORIAS)
    for indice, (categoria, etiqueta, _contenido) in enumerate(CATEGORIAS):
        if progreso is not None:
            try:
                if progreso.iscanceled():
                    if estado is not None:
                        estado['cancelado'] = True
                    break
                progreso.update(
                    int(100 * indice / total_categorias),
                    'Descargando %s...' % etiqueta)
            except Exception:
                pass
        try:
            leidas, _desde_cache = catalogo.cargar(
                categoria, cache=cache_local(), minutos=minutos_cache(),
                forzar=forzar, usar_caducado=not forzar)
        except catalogo.CatalogoError as exc:
            xbmc.log('[Baldomero] Sección %s no disponible: %s' % (categoria, exc),
                     xbmc.LOGWARNING)
            if estado is not None:
                estado['fallos'].add(categoria)
            continue
        if estado is not None:
            estado['ok'].add(categoria)
        entradas.extend(leidas)

    visibles = [entrada for entrada in entradas if not entrada.get('ejemplo')]
    ocultas = len(entradas) - len(visibles)
    if ocultas:
        xbmc.log('[Baldomero] %d plantillas de ejemplo omitidas' % ocultas,
                 xbmc.LOGDEBUG)
    xbmc.log('[Baldomero] Catálogo compartido: %d entradas' % len(visibles),
             xbmc.LOGINFO)
    return enriquecer_catalogo(visibles)


def clave_unica_entrada(entrada):
    """Clave estable para comparar el catálogo entre sincronizaciones."""
    titulo = entrada.get('title') or entrada.get('filename') or ''
    temporada = max(0, _entero(entrada.get('season'), 0))
    episodio = max(0, _entero(entrada.get('episode'), 0))
    enlace = str(entrada.get('link') or entrada.get('magnet') or '')
    return '|'.join((str(entrada.get('category') or ''),
                     parser.clave_agrupacion(titulo),
                     str(temporada), str(episodio), enlace))


def refresh_catalog(manual=True):
    """Fuerza la descarga de los JSON compartidos y refresca Kodi.

    Solo notifica novedades reales comparando las claves únicas con las ya
    guardadas. Las actualizaciones automáticas no avisan si no hay cambios.
    """
    cache = cache_local()
    if manual:
        cache.invalidar_catalogo()
    _METADATOS.clear()
    _TEMPORADAS.clear()
    _SERIES_ALIAS.clear()

    estado = {'ok': set(), 'fallos': set(), 'cancelado': False}
    progreso = None
    if manual:
        try:
            progreso = xbmcgui.DialogProgress()
            progreso.create('Baldomero', 'Actualizando catálogo...')
        except Exception as exc:
            xbmc.log('[Baldomero] No se pudo abrir el progreso: %s' % exc,
                     xbmc.LOGDEBUG)
            progreso = None

    actualizado = []
    error = None
    try:
        actualizado = crear_catalogo(forzar=True, estado=estado, progreso=progreso)
        xbmc.log('[Baldomero] Catálogo regenerado: %d entradas' % len(actualizado),
                 xbmc.LOGINFO)
    except Exception as exc:
        error = exc
        xbmc.log('[Baldomero] No se pudo refrescar el catálogo: %s' % exc,
                 xbmc.LOGWARNING)
    finally:
        if progreso is not None:
            try:
                progreso.close()
            except Exception:
                pass

    claves_actuales = set(clave_unica_entrada(entrada) for entrada in actualizado)
    claves_previas = cache.obtener_claves_catalogo()
    primera_sincronizacion = claves_previas is None
    if primera_sincronizacion:
        claves_previas = set()
    fallo_total = bool(estado['fallos']) and not estado['ok']
    cancelado = estado.get('cancelado')

    conservar = {clave for clave in claves_previas
                 if clave.split('|', 1)[0] not in estado['ok']}
    if error is not None:
        claves_guardar = claves_previas
        nuevos = 0
    else:
        claves_guardar = claves_actuales | conservar
        nuevos = (0 if primera_sincronizacion
                  else len(claves_actuales - claves_previas))

    if error is None and not cancelado and not fallo_total:
        cache.guardar_claves_catalogo(claves_guardar)
        cache.guardar_ultima_sincronizacion()

    total = len(claves_guardar)
    if cancelado:
        xbmc.log('[Baldomero] Actualización del catálogo cancelada', xbmc.LOGINFO)
        mensaje = None
        icono = xbmcgui.NOTIFICATION_INFO
    elif error is not None or fallo_total:
        mensaje = 'No se pudo actualizar el catálogo.' if manual else None
        icono = xbmcgui.NOTIFICATION_WARNING
    elif nuevos > 0:
        mensaje = 'Baldomero actualizado: +%d nuevos (Total: %d)' % (nuevos, total)
        icono = xbmcgui.NOTIFICATION_INFO
    elif manual:
        mensaje = 'Baldomero al día (sin novedades)'
        icono = xbmcgui.NOTIFICATION_INFO
    else:
        mensaje = None
        icono = xbmcgui.NOTIFICATION_INFO

    if mensaje:
        xbmcgui.Dialog().notification('Baldomero', mensaje, icono, 2500)

    if manual and not cancelado:
        try:
            if _contenedor_en_ruta_refresco():
                xbmc.executebuiltin('Container.Update(%s)' % sys.argv[0])
            else:
                xbmc.executebuiltin('Container.Refresh')
        except Exception as exc:
            xbmc.log('[Baldomero] No se pudo refrescar el contenedor: %s' % exc,
                     xbmc.LOGDEBUG)
    if HANDLE >= 0:
        xbmcplugin.endOfDirectory(HANDLE, succeeded=True)


def _contenedor_en_ruta_refresco():
    """Comprueba si la ventana actual es la propia acción de refresco."""
    try:
        ruta = xbmc.getInfoLabel('Container.FolderPath') or ''
    except Exception:
        return False
    return 'action=refresh_catalog' in ruta


def _item_refresco_catalogo():
    """Devuelve el elemento visible de refresco para el menú principal."""
    return crear_item('Actualizar catálogo / Forzar refresco',
                      icono='DefaultAddonsUpdate.png')


def mostrar_bienvenida():
    """Muestra el saludo configurable solo al abrir la vista principal."""
    global _BIENVENIDA_MOSTRADA
    if _BIENVENIDA_MOSTRADA or not configuracion_booleana('show_welcome'):
        return
    _BIENVENIDA_MOSTRADA = True
    nombre = str(ADDON.getSetting('user_name') or '').strip()
    if not nombre and not configuracion_booleana('welcome_asked'):
        try:
            texto = xbmcgui.Dialog().input('¿Cómo te llamas?')
        except Exception:
            texto = ''
        texto = str(texto or '').strip()
        if texto:
            ADDON.setSetting('user_name', texto)
            nombre = texto
        guardar_configuracion_booleana('welcome_asked', True)
    hora = datetime.now().hour
    if 6 <= hora <= 13:
        saludo = 'Buenos días'
    elif 14 <= hora <= 20:
        saludo = 'Buenas tardes'
    else:
        saludo = 'Buenas noches'
    if nombre:
        mensaje = '%s, %s, ¿qué te apetece ver hoy?' % (saludo, nombre)
    else:
        mensaje = '%s, ¿qué te apetece ver hoy?' % saludo
    try:
        xbmcgui.Dialog().notification('Baldomero', mensaje,
                                      xbmcgui.NOTIFICATION_INFO, 4000)
    except Exception as exc:
        xbmc.log('[Baldomero] No se pudo mostrar el saludo: %s' % exc,
                 xbmc.LOGDEBUG)


def _programar_actualizacion_automatica():
    """Lanza en segundo plano la sincronización al abrir el menú principal.

    Usa un cooldown para no repetir la descarga cada vez que el usuario vuelve
    atrás al menú. La comprobación manual queda fuera de este control.
    """
    try:
        cache = cache_local()
        ahora = time.time()
        ultima = max(cache.obtener_ultima_comprobacion_auto(),
                     cache.obtener_ultima_sincronizacion())
        if ultima and (ahora - ultima) < COOLDOWN_ACTUALIZACION_AUTO:
            xbmc.log('[Baldomero] Actualización automática en espera (cooldown)',
                     xbmc.LOGDEBUG)
            return
        cache.guardar_ultima_comprobacion_auto(ahora)
    except Exception as exc:
        xbmc.log('[Baldomero] No se pudo preparar la actualización automática: %s' % exc,
                 xbmc.LOGDEBUG)
        return
    try:
        xbmc.executebuiltin('RunScript(%s, refresh_catalog_bg)' % ADDON_ID)
        xbmc.log('[Baldomero] Actualización automática lanzada en segundo plano',
                 xbmc.LOGDEBUG)
    except Exception as exc:
        xbmc.log('[Baldomero] No se pudo lanzar la actualización automática: %s' % exc,
                 xbmc.LOGDEBUG)


def menu_principal():
    """Muestra las cuatro categorías del catálogo compartido y los ajustes."""
    _programar_actualizacion_automatica()
    mostrar_bienvenida()
    iconos = {'peliculas': 'DefaultMovies.png', 'series': 'DefaultTVShows.png',
              'anime': 'DefaultTVShows.png', 'documentales': 'DefaultMovies.png'}
    favoritos_item = crear_item(mensaje_trakt(32028, 'Favoritos'),
                                icono='DefaultFavourites.png')
    xbmcplugin.addDirectoryItem(HANDLE, url_interna(action='favoritos'),
                                favoritos_item, True)
    for categoria, etiqueta, _contenido in CATEGORIAS:
        item = crear_item(etiqueta, icono=iconos.get(categoria, 'DefaultFolder.png'))
        item.setArt(arte_categoria(categoria))
        xbmcplugin.addDirectoryItem(HANDLE, url_interna(action='categoria', categoria=categoria),
                                    item, True)

    actualizar = _item_refresco_catalogo()
    xbmcplugin.addDirectoryItem(HANDLE, url_interna(action='refresh_catalog'),
                                actualizar, False)

    ajustes = crear_item('Ajustes de Baldomero', icono='DefaultSettings.png')
    xbmcplugin.addDirectoryItem(HANDLE, url_interna(action='ajustes'), ajustes, True)

    xbmcplugin.addSortMethod(HANDLE, xbmcplugin.SORT_METHOD_NONE)
    xbmcplugin.setPluginCategory(HANDLE, 'Baldomero')
    xbmcplugin.endOfDirectory(HANDLE)


def abrir_ajustes():
    ADDON.openSettings()
    xbmcplugin.endOfDirectory(HANDLE)


def _listar_grupos_series(categoria, elementos):
    """Añade las carpetas de series, anime o docuseries con episodios."""
    gestor = obtener_favoritos()
    grupos = {}
    for entrada in elementos:
        clave = clave_serie(entrada)
        meta = entrada.get('metadata') or {}
        titulo = meta.get('titulo') or entrada['title'] or 'Sin título'
        if clave not in grupos:
            grupos[clave] = {'titulo': titulo, 'episodios': set(), 'meta': None,
                             'representante': entrada}
        if grupos[clave]['meta'] is None and meta:
            grupos[clave]['meta'] = meta
            if meta.get('titulo'):
                grupos[clave]['titulo'] = meta['titulo']
        grupos[clave]['episodios'].add(clave_episodio(entrada))

    for clave in sorted(grupos, key=lambda valor: str(grupos[valor]['titulo'])):
        grupo = grupos[clave]
        total = len(grupo['episodios'])
        item = crear_item(
            etiqueta_con_nota('%s (%d)' % (grupo['titulo'], total),
                              grupo['meta']),
            info={'title': grupo['titulo'], 'tvshowtitle': grupo['titulo'],
                  'mediatype': 'tvshow'},
            icono='DefaultTVShows.png', meta=grupo['meta'])
        representante = grupo['representante']
        clave_fav = clave_favorito(representante)
        datos = datos_favorito(representante, tipo='serie',
                               titulo=grupo['titulo'], serie=clave)
        aplicar_menu_favorito(item, clave_fav, datos, gestor)
        xbmcplugin.addDirectoryItem(
            HANDLE,
            url_interna(action='serie', categoria=categoria, serie=clave),
            item, True)


def _listar_peliculas(categoria, elementos):
    """Añade películas o documentales sueltos agrupando sus fuentes."""
    vistas = vistas_trakt()
    gestor = obtener_favoritos()
    grupos = {}
    for entrada in elementos:
        clave = entrada.get('movie_key') or parser.clave_pelicula(
            titulo=entrada['title'], anio=entrada.get('anio'),
            nombre=entrada.get('filename'))
        meta = entrada.get('metadata') or {}
        titulo = meta.get('titulo') or entrada['title'] or 'Sin título'
        if clave not in grupos:
            grupos[clave] = {'titulo': titulo, 'meta': meta, 'fuentes': []}
        elif not grupos[clave]['meta'] and meta:
            grupos[clave]['meta'] = meta
        grupos[clave]['fuentes'].append(entrada)

    for clave in sorted(grupos, key=lambda valor: grupos[valor]['titulo']):
        grupo = grupos[clave]
        grupo['fuentes'].sort(key=lambda dato: (
            str(dato.get('title') or ''),
            _entero(dato.get('season'), 1),
            _entero(dato.get('episode'), 0),
            str(dato.get('filename') or '')))
        fuentes = opciones_unicas([opcion_de_video(entrada)
                                   for entrada in grupo['fuentes']])
        titulo = grupo['titulo']
        primera = grupo['fuentes'][0]
        ids = ids_trakt_de_entrada(primera)
        etiqueta = '%s (%d)' % (titulo, len(fuentes)) if len(fuentes) > 1 else titulo
        etiqueta = etiqueta_con_nota(etiqueta, grupo['meta'])
        item = crear_item(etiqueta, carpeta=False, icono='DefaultMovies.png',
                          info={'title': titulo, 'mediatype': 'movie'},
                          meta=grupo['meta'], visto=coincide_con_vistas(ids, vistas))
        aplicar_menu_favorito(item, clave_favorito(primera),
                              datos_favorito(primera, titulo=titulo), gestor)
        xbmcplugin.addDirectoryItem(
            HANDLE, url_pelicula(fuentes, titulo, ids, clave=clave), item, False)


def listar_categoria(categoria):
    """Lista una categoría: vídeos sueltos o carpetas de serie/anime."""
    catalogo_actual = crear_catalogo()
    elementos = [entrada for entrada in catalogo_actual
                 if entrada['category'] == categoria]
    xbmc.log('[Baldomero] Filtro %s: %d entradas de %d en el catálogo' % (
        categoria, len(elementos), len(catalogo_actual)), xbmc.LOGINFO)
    encabezado = dict((clave, etiqueta) for clave, etiqueta, _contenido in CATEGORIAS)
    contenido = dict((clave, valor) for clave, _etiqueta, valor in CATEGORIAS)

    if not elementos:
        vacio = crear_item('Sin elementos publicados en esta sección',
                           icono='DefaultFolder.png')
        xbmcplugin.addDirectoryItem(HANDLE, url_interna(action='refresh_catalog'),
                                    vacio, False)
        xbmcplugin.setPluginCategory(HANDLE, encabezado.get(categoria, 'Baldomero'))
        xbmcplugin.setContent(HANDLE, contenido.get(categoria, 'videos'))
        xbmcplugin.endOfDirectory(HANDLE)
        return

    if categoria in ('series', 'anime'):
        _listar_grupos_series(categoria, elementos)
    elif categoria == 'documentales':
        series = [entrada for entrada in elementos if entrada_con_temporada(entrada)]
        sueltos = [entrada for entrada in elementos
                   if not entrada_con_temporada(entrada)]
        if series:
            _listar_grupos_series(categoria, series)
        if sueltos:
            _listar_peliculas(categoria, sueltos)
    else:
        _listar_peliculas(categoria, elementos)

    xbmcplugin.setPluginCategory(HANDLE, encabezado.get(categoria, 'Baldomero'))
    xbmcplugin.setContent(HANDLE, contenido.get(categoria, 'videos'))
    xbmcplugin.endOfDirectory(HANDLE)


def listar_temporadas(categoria, serie):
    """Muestra las temporadas disponibles de una serie o anime."""
    temporadas = {}
    serie_meta = None
    representante = None
    for entrada in crear_catalogo():
        if entrada['category'] == categoria and clave_serie(entrada) == serie:
            if representante is None:
                representante = entrada
            if serie_meta is None:
                serie_meta = entrada.get('metadata')
            numero = max(1, _entero(entrada.get('season'), 1))
            temporadas.setdefault(numero, set()).add(clave_episodio(entrada))

    if len(temporadas) == 1:
        listar_episodios(categoria, serie, next(iter(temporadas)))
        return

    titulo_serie = (serie_meta or {}).get('titulo') or serie
    gestor = obtener_favoritos()
    datos_serie = (datos_favorito(representante, tipo='serie',
                                  titulo=titulo_serie, serie=serie)
                   if representante else None)
    clave_serie_fav = clave_favorito(representante) if representante else ''
    for numero in sorted(temporadas):
        temporada_meta = metadata_temporada(serie_meta, numero) or {}
        if serie_meta and not temporada_meta.get('puntuacion'):
            temporada_meta = dict(temporada_meta)
            temporada_meta['puntuacion'] = serie_meta.get('puntuacion')
        if temporada_meta and not temporada_meta.get('fanart') and serie_meta:
            temporada_meta = dict(temporada_meta)
            temporada_meta['fanart'] = serie_meta.get('fanart') or ''
        nombre = temporada_meta.get('nombre') or 'Temporada %d' % numero
        item = crear_item(
            etiqueta_con_nota('%s (%d)' % (nombre, len(temporadas[numero])),
                              temporada_meta, serie_meta),
            info={'title': nombre, 'tvshowtitle': titulo_serie, 'season': numero,
                  'mediatype': 'season'},
            icono='DefaultTVShows.png', meta=temporada_meta)
        aplicar_menu_favorito(item, clave_serie_fav, datos_serie, gestor)
        xbmcplugin.addDirectoryItem(
            HANDLE,
            url_interna(action='temporada', categoria=categoria, serie=serie,
                        temporada=numero),
            item, True)

    xbmcplugin.setPluginCategory(HANDLE, 'Temporadas de %s' % titulo_serie)
    xbmcplugin.setContent(HANDLE, 'seasons')
    xbmcplugin.endOfDirectory(HANDLE)


def listar_episodios(categoria, serie, temporada):
    """Muestra los episodios reproducibles de una temporada."""
    numero_temporada = _entero(temporada, 1) or 1
    catalogo = crear_catalogo()
    serie_meta = None
    grupos = {}
    for entrada in catalogo:
        if (entrada['category'] == categoria and
                clave_serie(entrada) == serie and
                max(1, _entero(entrada.get('season'), 1)) == numero_temporada):
            if serie_meta is None:
                serie_meta = entrada.get('metadata')
            numero = _entero(entrada.get('episode'), 0)
            if numero > 0:
                clave_grupo = ('episodio', numero_temporada, numero)
            else:
                clave_grupo = ('titulo', numero_temporada,
                               parser.clave_agrupacion(entrada['title']))
            if clave_grupo not in grupos:
                grupos[clave_grupo] = {'numero': numero,
                                       'titulo_crudo': entrada['title'],
                                       'fuentes': []}
            grupos[clave_grupo]['fuentes'].append(entrada)

    titulo_serie = (serie_meta or {}).get('titulo') or serie
    temporada_meta = metadata_temporada(serie_meta, numero_temporada) or {}
    episodios_tmdb = temporada_meta.get('episodios') or {}
    gestor = obtener_favoritos()

    orden = sorted(grupos, key=lambda clave: (
        grupos[clave]['numero'],
        parser.clave_agrupacion(grupos[clave]['titulo_crudo']),
        str(clave)))
    for clave_grupo in orden:
        grupo = grupos[clave_grupo]
        numero = grupo['numero']
        primera = grupo['fuentes'][0]
        episodio_meta = episodios_tmdb.get(numero) or {}
        nombre_tmdb = episodio_meta.get('titulo') or ''
        etiqueta_numero = etiqueta_episodio(numero_temporada, numero)
        titulo = ('%s - %s' % (etiqueta_numero, nombre_tmdb)) if nombre_tmdb else (
            etiqueta_numero if numero else primera['title'])
        fuentes = opciones_unicas([opcion_de_video(entrada)
                                   for entrada in grupo['fuentes']])
        etiqueta = ('%s (%d)' % (titulo, len(fuentes))) if len(fuentes) > 1 else titulo

        meta = None
        thumb = None
        if episodio_meta:
            meta = dict(episodio_meta)
            if not meta.get('puntuacion') and serie_meta:
                meta['puntuacion'] = serie_meta.get('puntuacion')
            meta['poster'] = temporada_meta.get('poster') or (serie_meta or {}).get('poster') or ''
            meta['fanart'] = (serie_meta or {}).get('fanart') or ''
            thumb = episodio_meta.get('still') or meta['poster'] or None

        info = {'title': nombre_tmdb or titulo, 'tvshowtitle': titulo_serie,
                'season': numero_temporada, 'episode': numero or 0,
                'mediatype': 'episode'}
        item = crear_item(etiqueta_con_nota(etiqueta, meta, serie_meta), carpeta=False,
                          info=info, icono='DefaultVideo.png',
                          meta=meta, thumb=thumb)
        clave_fav = clave_favorito(primera, incluir_episodio=True)
        datos_episodio = datos_favorito(
            primera, tipo='episodio',
            titulo='%s - %s' % (titulo_serie, titulo), serie=serie)
        aplicar_menu_favorito(item, clave_fav, datos_episodio, gestor)
        clave_resume = clave_resume_episodio(serie, numero_temporada, numero,
                                             primera['title'])
        xbmcplugin.addDirectoryItem(
            HANDLE, url_episodio(fuentes, titulo, clave_resume), item, False)

    xbmcplugin.setPluginCategory(HANDLE, '%s - Temporada %d' % (titulo_serie, numero_temporada))
    xbmcplugin.setContent(HANDLE, 'episodes')
    xbmcplugin.endOfDirectory(HANDLE)


def _favoritos_agrupados(catalogo):
    """Indexa las entradas del catálogo por clave de serie y de episodio."""
    agrupados = {}
    for entrada in catalogo:
        claves = [clave_favorito(entrada)]
        if entrada_con_temporada(entrada):
            claves.append(clave_favorito(entrada, incluir_episodio=True))
        for clave in claves:
            agrupados.setdefault(clave, []).append(entrada)
    return agrupados


def _item_favorito_serie(datos, entradas):
    """Muestra un favorito de serie/anime/docuseries como carpeta navegable."""
    primera = entradas[0]
    meta = primera.get('metadata') or {}
    titulo = datos.get('titulo') or meta.get('titulo') or primera.get('title') or ''
    item = crear_item(etiqueta_con_nota(titulo, meta),
                      info={'title': titulo, 'tvshowtitle': titulo,
                            'mediatype': 'tvshow'},
                      icono='DefaultTVShows.png', meta=meta)
    url = url_interna(action='serie',
                      categoria=datos.get('categoria') or primera.get('category', ''),
                      serie=clave_serie(primera) or datos.get('serie') or '')
    return item, url, True


def _item_favorito_episodio(datos, entradas):
    """Muestra un favorito de episodio con sus calidades disponibles."""
    primera = entradas[0]
    temporada = max(1, _entero(datos.get('temporada') or primera.get('season'), 1))
    episodio = _entero(datos.get('episodio') or primera.get('episode'), 0)
    coincidentes = [entrada for entrada in entradas
                    if max(1, _entero(entrada.get('season'), 1)) == temporada
                    and _entero(entrada.get('episode'), 0) == episodio] or entradas
    meta = coincidentes[0].get('metadata') or {}
    titulo_serie = meta.get('titulo') or str(datos.get('serie') or '').split(':', 1)[-1]
    titulo = datos.get('titulo') or ('%s - %s' % (
        titulo_serie, etiqueta_episodio(temporada, episodio)))
    fuentes = opciones_unicas([opcion_de_video(entrada)
                               for entrada in coincidentes])
    info = {'title': titulo, 'tvshowtitle': titulo_serie,
            'season': temporada, 'episode': episodio,
            'mediatype': 'episode'}
    item = crear_item(etiqueta_con_nota(titulo, meta), carpeta=False,
                      info=info, icono='DefaultVideo.png', meta=meta)
    serie = clave_serie(coincidentes[0])
    clave_resume = clave_resume_episodio(
        serie, temporada, episodio, coincidentes[0]['title'])
    return item, url_episodio(fuentes, titulo, clave_resume), False


def _item_favorito_pelicula(datos, entradas, vistas):
    """Muestra un favorito de película o documental suelto."""
    primera = entradas[0]
    meta = primera.get('metadata') or {}
    titulo = datos.get('titulo') or meta.get('titulo') or primera.get('title') or ''
    fuentes = opciones_unicas([opcion_de_video(entrada)
                               for entrada in entradas])
    ids = ids_trakt_de_entrada(primera)
    etiqueta = ('%s (%d)' % (titulo, len(fuentes))) if len(fuentes) > 1 else titulo
    etiqueta = etiqueta_con_nota(etiqueta, meta)
    item = crear_item(etiqueta, carpeta=False, icono='DefaultMovies.png',
                      info={'title': titulo, 'mediatype': 'movie'},
                      meta=meta, visto=coincide_con_vistas(ids, vistas))
    clave_resume = primera.get('movie_key') or clave_favorito(primera)
    return item, url_pelicula(fuentes, titulo, ids, clave=clave_resume), False


def listar_favoritos():
    """Lista los favoritos locales respetando la navegación de cada sección."""
    gestor = obtener_favoritos()
    guardados = gestor.todos()
    encabezado = mensaje_trakt(32028, 'Favoritos')
    if not guardados:
        vacio = crear_item(mensaje_trakt(32031, 'Sin favoritos guardados'),
                           icono='DefaultFavourites.png')
        xbmcplugin.addDirectoryItem(HANDLE, url_interna(action='main'), vacio, True)
        xbmcplugin.setPluginCategory(HANDLE, encabezado)
        xbmcplugin.setContent(HANDLE, 'videos')
        xbmcplugin.endOfDirectory(HANDLE)
        return

    agrupados = _favoritos_agrupados(crear_catalogo())
    vistas = vistas_trakt()
    for clave, datos in guardados:
        datos = dict(datos or {})
        entradas = agrupados.get(clave) or []
        tipo = datos.get('tipo') or 'pelicula'
        titulo = datos.get('titulo') or clave
        if entradas and tipo == 'serie':
            item, url, carpeta = _item_favorito_serie(datos, entradas)
        elif entradas and tipo == 'episodio':
            item, url, carpeta = _item_favorito_episodio(datos, entradas)
        elif entradas:
            item, url, carpeta = _item_favorito_pelicula(datos, entradas, vistas)
        else:
            item = crear_item('%s (No disponible)' % titulo,
                              icono='DefaultFolder.png')
            url = url_interna(action='favorito_no_disponible', titulo=titulo)
            carpeta = False
        datos['titulo'] = titulo
        datos.setdefault('categoria', '')
        aplicar_menu_favorito(item, clave, datos, gestor)
        xbmcplugin.addDirectoryItem(HANDLE, url, item, carpeta)

    xbmcplugin.setPluginCategory(HANDLE, encabezado)
    xbmcplugin.setContent(HANDLE, 'videos')
    xbmcplugin.addSortMethod(HANDLE, xbmcplugin.SORT_METHOD_NONE)
    xbmcplugin.endOfDirectory(HANDLE)


def actualizar_favorito(modo='', clave='', datos_crudos=''):
    """Añade o quita un favorito y refresca el listado sin salir de él."""
    if not clave:
        return
    gestor = obtener_favoritos()
    if modo == 'quitar':
        gestor.quitar(clave)
        mensaje = mensaje_trakt(32033, 'Quitado de favoritos')
    else:
        datos = {}
        if datos_crudos:
            try:
                leido = json.loads(datos_crudos)
                if isinstance(leido, dict):
                    datos = leido
            except (TypeError, ValueError):
                pass
        gestor.anadir(clave, datos)
        mensaje = mensaje_trakt(32032, 'Añadido a favoritos')
    try:
        xbmcgui.Dialog().notification('Baldomero', mensaje,
                                      xbmcgui.NOTIFICATION_INFO, 2000)
    except Exception as exc:
        xbmc.log('[Baldomero] No se pudo notificar el favorito: %s' % exc,
                 xbmc.LOGDEBUG)
    try:
        xbmc.executebuiltin('Container.Refresh')
    except Exception as exc:
        xbmc.log('[Baldomero] No se pudo refrescar el contenedor: %s' % exc,
                 xbmc.LOGDEBUG)


def favorito_no_disponible(titulo=''):
    """Avisa si un favorito ya no figura en el catálogo compartido."""
    try:
        xbmcgui.Dialog().notification(
            'Baldomero',
            'Ya no disponible en el catálogo: %s' % (titulo or 'Favorito'),
            xbmcgui.NOTIFICATION_WARNING, 4000)
    except Exception:
        pass
    xbmcplugin.setResolvedUrl(HANDLE, False, xbmcgui.ListItem())


def resolver_enlace(enlace, archivo=''):
    """Resuelve un magnet/enlace con la cuenta local de AllDebrid del usuario."""
    if not str(ADDON.getSetting('alldebrid_apikey') or '').strip():
        xbmcgui.Dialog().notification(
            'Baldomero',
            'Vincula AllDebrid con PIN en Ajustes antes de reproducir.',
            xbmcgui.NOTIFICATION_WARNING, 5000)
        return ''
    try:
        return crear_cliente().resolver(enlace, archivo=archivo)
    except alldebrid.AllDebridError as exc:
        xbmc.log('[Baldomero] No se pudo resolver el enlace: %s' % exc,
                 xbmc.LOGWARNING)
        return ''


def reproducir(enlace='', titulo='', fuentes_crudas='', trakt_crudo='',
               resume='', archivo=''):
    """Reproduce un elemento, permitiendo elegir entre varias calidades."""
    global _MONITORES
    fuentes = fuentes_de_argumentos(enlace, fuentes_crudas, titulo)
    item = crear_item(titulo, carpeta=False, icono='DefaultVideo.png',
                      info={'title': titulo})
    ids = ids_trakt_de_argumentos(trakt_crudo)
    clave = resume or clave_resume_de_ids(ids)

    if not fuentes:
        xbmcgui.Dialog().notification('Baldomero', 'Este vídeo no tiene enlace disponible.',
                                      xbmcgui.NOTIFICATION_ERROR, 5000)
        xbmcplugin.setResolvedUrl(HANDLE, False, item)
        return

    punto = punto_reanudacion(ids, clave)
    etiqueta_resume = texto_reanudacion(punto)
    fuente = fuentes[0]
    if len(fuentes) > 1:
        opciones = [str(opcion.get('etiqueta') or 'Opción %d' % (indice + 1))
                    for indice, opcion in enumerate(fuentes)]
        if etiqueta_resume:
            opciones = ['%s · Reanudar %s' % (opcion, etiqueta_resume)
                        for opcion in opciones]
        seleccion = xbmcgui.Dialog().select('Calidad de %s' % (titulo or 'vídeo'), opciones)
        if seleccion is None or seleccion < 0 or seleccion >= len(fuentes):
            xbmcplugin.setResolvedUrl(HANDLE, False, xbmcgui.ListItem())
            return
        fuente = fuentes[seleccion]

    enlace = fuente.get('enlace') or ''
    if not enlace:
        xbmcgui.Dialog().notification('Baldomero', 'Este vídeo no tiene enlace disponible.',
                                      xbmcgui.NOTIFICATION_ERROR, 5000)
        xbmcplugin.setResolvedUrl(HANDLE, False, item)
        return

    directo = resolver_enlace(enlace, archivo or fuente.get('archivo') or '')
    if not directo:
        xbmcplugin.setResolvedUrl(HANDLE, False, item)
        return

    aplicar_reanudacion(item, punto)
    item.setPath(directo)
    xbmcplugin.setResolvedUrl(HANDLE, True, item)
    if clave:
        monitor = MonitorReproduccion(clave, ids, titulo, punto)
        _MONITORES.append(monitor)
        monitor.start()


def _post_trakt(ruta, cuerpo, client_id):
    """POST JSON a Trakt con las cabeceras exigidas por el device flow."""
    url = '%s/%s' % (TRAKT_API_BASE, str(ruta).lstrip('/'))
    cabeceras = {
        'Content-Type': 'application/json',
        'trakt-api-version': '2',
        'trakt-api-key': client_id,
        'User-Agent': TRAKT_USER_AGENT,
    }
    datos = json.dumps(cuerpo).encode('utf-8')
    peticion = urllib.request.Request(url, data=datos, headers=cabeceras, method='POST')
    try:
        with urllib.request.urlopen(peticion, timeout=20) as respuesta:
            texto = respuesta.read().decode('utf-8', errors='ignore')
    except urllib.error.HTTPError as exc:
        try:
            cuerpo_error = exc.read().decode('utf-8', errors='ignore')
        except (OSError, ValueError, AttributeError):
            cuerpo_error = ''
        raise trakt.TraktError('HTTP %d en %s: %s' % (
            exc.code, ruta, cuerpo_error.strip() or str(exc)), exc.code, cuerpo_error)
    except (urllib.error.URLError, OSError, TypeError, ValueError, UnicodeError) as exc:
        raise trakt.TraktError('No se pudo conectar con Trakt (%s): %s' % (ruta, exc))
    try:
        return json.loads(texto) if texto.strip() else {}
    except ValueError as exc:
        raise trakt.TraktError('Respuesta no válida de Trakt (%s): %s' % (ruta, exc))


def autorizar_trakt():
    """Ejecuta el device flow de Trakt desde plugin o desde RunScript."""
    global _TRAKT_VISTAS, _TRAKT_PROGRESOS, _TRAKT_PROGRESOS_PRECARGA
    cliente = crear_cliente_trakt()
    cliente_id = cliente.client_id
    progreso = xbmcgui.DialogProgress()
    creado = False
    try:
        try:
            xbmc.executebuiltin('Dialog.Close(all,true)')
        except Exception:
            pass
        codigo = _post_trakt('/oauth/device/code', {'client_id': cliente_id}, cliente_id)
        dispositivo = str(codigo.get('device_code') or '').strip()
        usuario = str(codigo.get('user_code') or '').strip()
        if not dispositivo or not usuario:
            raise Exception('Trakt no devolvió device_code/user_code: %s' % codigo)

        url = str(codigo.get('verification_url') or
                  TRAKT_URL_ACTIVACION).strip() or TRAKT_URL_ACTIVACION
        intervalo = max(1, _entero(codigo.get('interval'), 5))
        duracion = max(intervalo, _entero(codigo.get('expires_in'), 600))
        fin = time.time() + duracion
        proximo = 0.0
        mensaje = ('Código Trakt: %s\nEntra en: %s\n'
                   'Esperando autorización...') % (usuario, url)
        try:
            xbmc.executebuiltin('Dialog.Close(all,true)')
        except Exception:
            pass
        progreso.create('Autorizar Trakt', mensaje)
        creado = True

        while time.time() < fin:
            if progreso.iscanceled():
                raise trakt.TraktError(
                    'Autorización de Trakt cancelada.', esperada=True)
            restante = max(0, int(fin - time.time()))
            porcentaje = min(99, int(100 * (1 - restante / float(duracion))))
            if creado:
                progreso.update(porcentaje, '%s (%ds)' % (mensaje, restante))

            if time.time() >= proximo:
                try:
                    token = _post_trakt(
                        '/oauth/device/token',
                        {'code': dispositivo, 'client_id': cliente_id},
                        cliente_id)
                    if str(token.get('access_token') or '').strip():
                        if not cliente.guardar_token(token):
                            raise trakt.TraktError(
                                'No se pudo guardar la sesión de Trakt en el perfil.')
                        _TRAKT_VISTAS = None
                        _TRAKT_PROGRESOS = None
                        _TRAKT_PROGRESOS_PRECARGA = False
                        if creado:
                            progreso.update(100, 'Cuenta vinculada.')
                        xbmcgui.Dialog().notification(
                            'Baldomero - Trakt',
                            mensaje_trakt(32019, 'Cuenta de Trakt vinculada.'),
                            xbmcgui.NOTIFICATION_INFO, 5000)
                        return True
                except trakt.TraktError as exc:
                    tipo = trakt.clasificar_error_autorizacion(exc.estado, exc.cuerpo)
                    if tipo == 'expirado':
                        raise trakt.TraktError(
                            'El código de Trakt ha caducado. Pulsa "Autorizar cuenta de '
                            'Trakt" para generar uno nuevo.', esperada=True)
                    if tipo == 'rechazado':
                        raise trakt.TraktError(
                            'La autorización de Trakt fue rechazada. Vuelve a intentarlo '
                            'y aprueba el código en %s.' % url, esperada=True)
                    if tipo == 'lento':
                        intervalo += 5
                    elif tipo != 'pendiente':
                        raise
                proximo = time.time() + intervalo

            xbmc.sleep(1000)

        raise trakt.TraktError(
            'Se agotó el tiempo para autorizar Trakt. Vuelve a pulsar "Autorizar '
            'cuenta de Trakt".', esperada=True)
    except Exception as exc:
        esperada = getattr(exc, 'esperada', False)
        try:
            progreso.close()
        except Exception:
            pass
        xbmc.log('[Baldomero] Trakt: %s' % exc,
                 xbmc.LOGDEBUG if esperada else xbmc.LOGWARNING)
        xbmcgui.Dialog().ok(
            'Autorizar Trakt' if esperada else 'Error Trakt', str(exc))
        return False
    finally:
        try:
            progreso.close()
        except Exception:
            pass



def revocar_trakt():
    """Elimina los tokens guardados y avisa del resultado."""
    global _TRAKT_VISTAS, _TRAKT_PROGRESOS, _TRAKT_PROGRESOS_PRECARGA
    try:
        crear_cliente_trakt().revocar()
        _TRAKT_VISTAS = None
        _TRAKT_PROGRESOS = None
        _TRAKT_PROGRESOS_PRECARGA = False
        xbmcgui.Dialog().notification(
            'Baldomero - Trakt', mensaje_trakt(32020, 'Cuenta de Trakt desvinculada.'),
            xbmcgui.NOTIFICATION_INFO, 5000)
    except Exception as exc:
        xbmc.log('[Baldomero] Error desvinculando Trakt: %s' % exc, xbmc.LOGWARNING)
        xbmcgui.Dialog().ok('Error Trakt', str(exc))


def autorizar_alldebrid():
    """Vincula AllDebrid por PIN desde plugin o desde RunScript."""
    try:
        alldebrid.vincular_pin(ADDON.setSetting)
    except alldebrid.AllDebridPinError as exc:
        esperada = getattr(exc, 'esperada', False)
        xbmc.log('[Baldomero] AllDebrid PIN: %s' % exc,
                 xbmc.LOGDEBUG if esperada else xbmc.LOGWARNING)
        xbmcgui.Dialog().ok(
            'Vincular AllDebrid' if esperada else 'Error AllDebrid', str(exc))
    except Exception as exc:
        xbmc.log('[Baldomero] Error inesperado vinculando AllDebrid: %s' % exc,
                 xbmc.LOGERROR)
        xbmcgui.Dialog().ok('Error AllDebrid', str(exc))


def revocar_alldebrid():
    """Borra la API Key guardada y notifica la desvinculación."""
    try:
        ADDON.setSetting('alldebrid_apikey', '')
        try:
            xbmcvfs.delete(os.path.join(ruta_perfil(), 'alldebrid_cache.json'))
        except Exception:
            pass
        xbmcgui.Dialog().notification(
            'Baldomero - AllDebrid', 'Cuenta de AllDebrid desvinculada.',
            xbmcgui.NOTIFICATION_INFO, 5000)
    except Exception as exc:
        xbmc.log('[Baldomero] Error desvinculando AllDebrid: %s' % exc, xbmc.LOGWARNING)
        xbmcgui.Dialog().ok('Error AllDebrid', str(exc))


def enrutar():
    if ACCION_SCRIPT == 'refresh_catalog':
        refresh_catalog(manual=True)
        return
    if ACCION_SCRIPT == 'refresh_catalog_bg':
        refresh_catalog(manual=False)
        return
    if ACCION_SCRIPT == 'trakt_auth':
        autorizar_trakt()
        return
    if ACCION_SCRIPT == 'trakt_revoke':
        revocar_trakt()
        return
    if ACCION_SCRIPT == 'alldebrid_pin':
        autorizar_alldebrid()
        return
    if ACCION_SCRIPT == 'alldebrid_revoke':
        revocar_alldebrid()
        return

    accion = ARGUMENTOS.get('action', 'main')
    if accion == 'ajustes':
        abrir_ajustes()
    elif accion == 'trakt_auth':
        autorizar_trakt()
    elif accion == 'trakt_revoke':
        revocar_trakt()
    elif accion == 'alldebrid_pin':
        autorizar_alldebrid()
    elif accion == 'alldebrid_revoke':
        revocar_alldebrid()
    elif accion == 'refresh_catalog':
        refresh_catalog()
    elif accion == 'favoritos':
        listar_favoritos()
    elif accion == 'favorito':
        actualizar_favorito(ARGUMENTOS.get('modo', ''),
                            ARGUMENTOS.get('clave', ''),
                            ARGUMENTOS.get('datos', ''))
    elif accion == 'favorito_no_disponible':
        favorito_no_disponible(ARGUMENTOS.get('titulo', ''))
    elif accion == 'categoria':
        listar_categoria(ARGUMENTOS.get('categoria', ''))
    elif accion == 'serie':
        listar_temporadas(ARGUMENTOS.get('categoria', ''), ARGUMENTOS.get('serie', ''))
    elif accion == 'temporada':
        listar_episodios(ARGUMENTOS.get('categoria', ''), ARGUMENTOS.get('serie', ''),
                         ARGUMENTOS.get('temporada', '1'))
    elif accion == 'play':
        reproducir(ARGUMENTOS.get('enlace', ''), ARGUMENTOS.get('titulo', ''),
                   ARGUMENTOS.get('fuentes', ''), ARGUMENTOS.get('trakt', ''),
                   ARGUMENTOS.get('resume', ''), ARGUMENTOS.get('archivo', ''))
    else:
        menu_principal()


try:
    enrutar()
except Exception as exc:  # Evita dejar al usuario sin feedback ante un fallo inesperado.
    xbmc.log('[Baldomero] Error inesperado: %s' % exc, xbmc.LOGERROR)
    if ACCION_SCRIPT:
        titulo = ('Error Trakt' if ACCION_SCRIPT in ('trakt_auth', 'trakt_revoke')
                  else 'Baldomero')
        xbmcgui.Dialog().ok(titulo, str(exc))
    else:
        xbmcgui.Dialog().notification('Baldomero', 'Se produjo un error inesperado.',
                                      xbmcgui.NOTIFICATION_ERROR, 5000)
    if HANDLE >= 0:
        xbmcplugin.endOfDirectory(HANDLE, succeeded=False)
