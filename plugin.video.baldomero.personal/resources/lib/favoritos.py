# -*- coding: utf-8 -*-
"""Favoritos locales por usuario, guardados en el perfil del addon.

Cada elemento se identifica por categoría + ID de TMDB (o título normalizado)
y, en el caso de episodios, por temporada/episodio, de modo que las distintas
calidades de un mismo vídeo comparten una sola entrada.
"""

import json
import os
import re
import time
import unicodedata

ARCHIVO = 'favoritos.json'
VERSION = 1


def normalizar_texto(texto):
    """Convierte un título a minúsculas sin acentos ni signos."""
    ascii_texto = unicodedata.normalize('NFKD', str(texto or ''))
    ascii_texto = ascii_texto.encode('ascii', 'ignore').decode('ascii')
    return re.sub(r'[^a-z0-9]+', ' ', ascii_texto.lower()).strip()


def clave_elemento(categoria, id_tmdb=None, titulo='', temporada=None,
                   episodio=None):
    """Clave estable de un favorito, independiente de la calidad del release."""
    categoria = str(categoria or '').strip().lower()
    if id_tmdb not in (None, ''):
        identidad = 'tmdb:%s' % str(id_tmdb).strip()
    else:
        normalizado = normalizar_texto(titulo)
        identidad = 'titulo:%s' % (normalizado or 'sin-titulo')
    clave = '%s|%s' % (categoria, identidad)
    if temporada is not None or episodio is not None:
        try:
            temp = max(1, int(temporada))
        except (TypeError, ValueError):
            temp = 1
        try:
            ep = int(episodio)
        except (TypeError, ValueError):
            ep = 0
        sufijo = 'S%02dE%02d' % (temp, ep) if ep > 0 else 'S%02d' % temp
        clave = '%s|%s' % (clave, sufijo)
    return clave


class Favoritos(object):
    """Lee y escribe el archivo JSON de favoritos del perfil local."""

    def __init__(self, carpeta_perfil):
        self.carpeta = str(carpeta_perfil or '')
        self.ruta = os.path.join(self.carpeta, ARCHIVO) if self.carpeta else ''
        self._datos = None

    def _vacios(self):
        return {'version': VERSION, 'items': {}}

    def cargar(self, forzar=False):
        """Devuelve el diccionario de favoritos, tolerando archivos dañados."""
        if self._datos is not None and not forzar:
            return self._datos
        datos = self._vacios()
        if self.ruta:
            try:
                with open(self.ruta, 'r', encoding='utf-8') as handle:
                    leido = json.load(handle)
                if isinstance(leido, dict) and isinstance(leido.get('items'), dict):
                    datos['items'] = dict(leido['items'])
            except (OSError, IOError, ValueError, TypeError):
                datos = self._vacios()
        self._datos = datos
        return self._datos

    def _guardar(self):
        if not self.ruta:
            return False
        datos = self.cargar()
        try:
            if self.carpeta and not os.path.isdir(self.carpeta):
                os.makedirs(self.carpeta)
        except OSError:
            pass
        temporal = self.ruta + '.tmp'
        try:
            with open(temporal, 'w', encoding='utf-8') as handle:
                json.dump(datos, handle, ensure_ascii=False, indent=2, sort_keys=True)
            os.replace(temporal, self.ruta)
            return True
        except (OSError, IOError, TypeError, ValueError):
            try:
                if os.path.exists(temporal):
                    os.remove(temporal)
            except OSError:
                pass
            return False

    def tiene(self, clave):
        return str(clave or '') in self.cargar()['items']

    def anadir(self, clave, datos=None):
        clave = str(clave or '')
        if not clave:
            return False
        entrada = dict(datos or {})
        entrada.setdefault('fecha', int(time.time()))
        items = self.cargar()['items']
        items[clave] = entrada
        return self._guardar()

    def quitar(self, clave):
        clave = str(clave or '')
        items = self.cargar()['items']
        if clave not in items:
            return False
        del items[clave]
        return self._guardar()

    def todos(self):
        """Devuelve [(clave, datos)] ordenados por categoría y título."""
        items = self.cargar()['items']
        return sorted(items.items(), key=lambda par: (
            str((par[1] or {}).get('categoria') or ''),
            str((par[1] or {}).get('titulo') or '').lower(),
            str(par[0])))
