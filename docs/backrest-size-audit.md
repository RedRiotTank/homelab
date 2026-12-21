# Auditoría de tamaño de Backrest — CoreConfigs e ImageCache

Estado: **diagnóstico de solo lectura; sin cambios aplicados**
Fecha: 2026-12-21

Este documento recoge la revisión del tamaño real de los planes de Backrest
tras detectar que los planes CoreConfigs ocupaban más de lo esperado. Las
medidas se tomaron desde el contenedor `backrest` y su base de operaciones
(`/data/oplog.sqlite`), sin modificar configuración ni repositorios.

## 1. Resumen

- Los tres planes CoreConfigs procesan aproximadamente **5,5 GB / ~8.850
  archivos** por ejecución. El snapshot diario añade entre ~0,2 y ~3,3 GB
  nuevos según el día.
- El principal responsable es Jellyfin:
  `/backup/srv/jellyfin-backup/current/data/data/jellyfin.db` ocupa
  **3,25 GiB** por sí solo.
- El plan ImageCache ocupa **15,33 GB**, pero es una copia semanal de caches
  regenerables (imágenes Docker para DR + caché de carátulas de Yamtrack), no
  forma parte de CoreConfigs.
- Las exclusiones grandes de CoreConfigs sí están funcionando (cache de
  Calibre-Web, imágenes DR, recursos/covers de Romm, Minecraft, etc.).
- No se ha cambiado la configuración de Backrest. Las recomendaciones de §4
  quedan pendientes de decisión.

## 2. CoreConfigs

Planes afectados (mismas rutas y excludes en los tres repos):

- `RedServer_cloud_CoreConfigs`
- `RedServer_local_CoreConfigs`
- `RedServer_miixzify_CoreConfigs`

Últimas ejecuciones registradas:

| Plan | Archivos | Procesado | Añadido al repo | Duración |
| --- | ---: | ---: | ---: | ---: |
| `RedServer_cloud_CoreConfigs` (2026-12-21 02:30) | 8.850 | 5,51 GB | 3,24 GB | 167 s |
| `RedServer_local_CoreConfigs` (2026-12-21 02:00) | 8.848 | 5,20 GB | 0,22 GB | 11 s |
| `RedServer_miixzify_CoreConfigs` (2026-12-21 03:00) | 8.850 | 5,51 GB | 3,34 GB | 128 s |

### 2.1 Desglose de lo que más pesa

| Ruta incluida | Tamaño |
| --- | ---: |
| `/backup/srv/jellyfin-backup/current/data/data/jellyfin.db` | **3,25 GiB** (3,49 GB) |
| Resto de `/backup/srv/jellyfin-backup/current` | ~0,5 GB |
| `/backup/opt/compose/nextcloud/app_config/custom_apps` | 361 MB |
| `/backup/docker_volumes/yamtrack-uv-cache` | 360 MB |
| `/backup/opt/compose/yamtrack/backups` | 274 MB |
| `/data/dbdumps` | 216 MB |
| `/backup/opt/compose/yamtrack/db` | 125 MB |
| `/backup/opt/compose/arr-stack` (Sonarr, Prowlarr, etc.) | ~150 MB |
| Otros (volúmenes Docker, homelab, scripts, etc.) | ~200 MB |

### 2.2 Jellyfin

`jellyfin.db` es un SQLite de 3.488.526.336 bytes:

- `page_size`: 4096
- `page_count`: 851.691
- `freelist_count`: 0

No es espacio libre recuperable con `VACUUM`; el tamaño corresponde a datos
reales de la base de datos. El resto de la copia de Jellyfin suma unos 0,5 GB
(`collections` 345 MB, `subtitles` 86 MB, plugins ~48 MB, `users` 13 MB,
`customcoverart` 24 MB, etc.).

### 2.3 Exclusiones que ya funcionan

Estos directorios existen en disco pero **no** están entrando en CoreConfigs:

- `/backup/opt/compose/bookshelf/config/calibre-web/cache`: 8,1 GB (excluido por `**/cache`)
- `/backup/opt/dr/images/cache`: 14,3 GB (excluido por `**/cache`; va en ImageCache)
- `/backup/opt/compose/romm/resources`: 5,5 GB (excluido)
- `/backup/opt/compose/romm/library/*/covers`: ~4,6 GB (excluido)
- `/backup/opt/minecraft_servers`: 5,8 GB (excluido; va en HeavyData)
- `/backup/opt/stacks`: 26 MB (excluido; los `.env` se staged en `/data/stack-envs`)
- Volúmenes Docker grandes excluidos: Prometheus, MinIO, Komodo MongoDB,
  `backrest_data`/`cache`/`tmp`, AppFlowy Postgres, AdGuard work, etc.

## 3. ImageCache

Plan `RedServer_cloud_ImageCache`:

| Ruta | Tamaño | Contenido |
| --- | ---: | --- |
| `/backup/opt/dr/images/cache` | 14,3 GB | 44 `.tar` de imágenes Docker para recuperación ante desastres |
| `/backup/srv/appdata/yamtrack/image-cache` | 796 MB | Caché de carátulas/arte de Yamtrack/Floppy |
| **Total** | **15,33 GB** | |

- Horario: domingos a las 04:00.
- Retención: 3 diarios, 4 semanales y 2 mensuales.
- Propósito: sacar de CoreConfigs caches grandes y regenerables, copiándolas
  con menor frecuencia.
- La primera copia (2026-12-04) añadió 13,10 GB; las copias posteriores
  (2026-12-06, 2026-12-13 y 2026-12-20) añadieron 0 GB porque los archivos no
  cambiaron.

## 4. Recomendaciones (pendientes de aplicar)

1. **Jellyfin DB**
   - Decidir si `jellyfin.db` debe seguir en CoreConfigs, sacarlo a un plan
     aparte o moverlo a HeavyData.
   - Si se mantiene, sustituir la copia del fichero SQLite vivo por un dump
     consistente con `sqlite3 .backup` en un hook y respaldar el dump.
   - El tamaño no bajará con `VACUUM` mientras no haya páginas libres; para
     reducirlo habría que revisar/limpiar datos de Jellyfin.
2. **Excludes adicionales para los tres planes CoreConfigs** (ahorro estimado
   ~1 GB por pasada):
   - `/backup/docker_volumes/yamtrack-uv-cache` (360 MB; no coincide con
     `**/cache` porque la carpeta se llama `yamtrack-uv-cache`)
   - `/backup/opt/compose/yamtrack/backups` (274 MB; backups manuales antiguos)
   - `/backup/opt/compose/nextcloud/app_config/custom_apps` (361 MB; apps
     descargables, incluyendo `richdocumentscode` de 274 MB)
   - opcional: `**/*.log.*` para logs rotados
3. **Limpieza opcional en disco**: la cache de Calibre-Web ocupa 8,1 GB y no se
   respalda en ningún plan; se puede borrar si se quiere liberar disco.

## 5. Nota sobre documentación existente

`docs/backup-verification.md` todavía describe el estado posterior al cambio
del 2026-11-24 (Core ~733 MiB y HeavyData ~9,4 GiB). A fecha de esta auditoría
el payload medido de CoreConfigs es ~5,5 GB y HeavyData ~10,09 GB, por lo que
esas cifras deben considerarse históricas hasta que se apliquen cambios en los
planes.
