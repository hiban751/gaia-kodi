# -*- coding: utf-8 -*-
"""Servicio de Baldomero: refresca el catálogo respetando el intervalo."""

import xbmc
import xbmcaddon

ADDON_ID = 'plugin.video.baldomero.personal'
INTERVALO_MINIMO = 60


def minutos_refresco():
    """Devuelve el intervalo configurado, con un mínimo de un minuto."""
    try:
        valor = xbmcaddon.Addon(ADDON_ID).getSettingInt('cache_minutes')
    except (AttributeError, RuntimeError, TypeError, ValueError):
        try:
            valor = int(xbmcaddon.Addon(ADDON_ID).getSetting('cache_minutes') or 15)
        except (TypeError, ValueError):
            valor = 15
    try:
        return max(1, int(valor))
    except (TypeError, ValueError):
        return 15


def main():
    monitor = xbmc.Monitor()
    intervalo = minutos_refresco() * INTERVALO_MINIMO
    xbmc.log('[Baldomero] Servicio de actualización iniciado (cada %d s)' % intervalo,
             xbmc.LOGINFO)
    while not monitor.abortRequested():
        if monitor.waitForAbort(intervalo):
            break
        intervalo = minutos_refresco() * INTERVALO_MINIMO
        xbmc.executebuiltin('RunScript(%s, refresh_catalog_bg)' % ADDON_ID)
    xbmc.log('[Baldomero] Servicio de actualización detenido', xbmc.LOGINFO)


if __name__ == '__main__':
    main()
