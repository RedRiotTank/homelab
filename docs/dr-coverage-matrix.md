# Matriz de cobertura DR — plantilla

Status: **Fase 1 — plantilla genérica**
Last updated: 2026-12-03
Alcance: plantilla reutilizable. La matriz con los servicios, rutas y volúmenes
reales de una instalación concreta vive fuera de Git, por ejemplo en
`/opt/dr/coverage-matrix.local.md`.

Documentos relacionados:

- [`dr-design.md`](./dr-design.md)
- [`../dr/config.example.yml`](../dr/config.example.yml)
- [`../dr/nodes/node.example.yml`](../dr/nodes/node.example.yml)

## Leyenda

| Símbolo | Significado |
|---|---|
| ✅ | Cubierto por backup y con procedimiento de restore definido. |
| ⚠️ | Cobertura parcial, manual o condicionada. |
| ❌ | Excluido por diseño. |
| 🔄 | Regenerable; no se restaura en el perfil mínimo. |
| 🚫 | No aplica o no está desplegado. |
| 🧪 | Incluido en el perfil `drill-core`. |

## 1. Capas de cobertura

| Capa | Ejemplo de dato | Estrategia | Cobertura esperada |
|---|---|---|---|
| Configuración pequeña | `.env`, compose, systemd, cron | Backrest Core | ✅ |
| Volúmenes pequeños | estado de aplicaciones | Backrest Core | ✅ |
| Bases de datos | dumps lógicos o SQLite consistente | Hook de pre-backup | ✅ |
| Datos de usuario pesados | ficheros, bibliotecas, media | Plan HeavyData / fuera de backup | ⚠️/❌ |
| Secretos | tokens, claves SSH, rclone | Kit de recuperación + age | ✅ fuera de Git |
| Configuración de host | red, discos, firewall | Whitelist VM-safe | ⚠️ |
| Ingress/DNS/router | DNS público, NAT, certificados | Restore + pasos manuales | ⚠️ |
| Imágenes locales | builds sin registry | export cifrado o registry | ⚠️ |

## 2. Checklist por componente

Rellena una fila por componente real en
`/opt/dr/coverage-matrix.local.md`.

| Componente | Fuente | Backup | Restore | Perfil mínimo | Cobertura | Notas |
|---|---|---|---|---|---|---|
| `core-config` | `/opt/<stack>` | Core | `rsync` | 🧪 | ✅ | Configuración pequeña |
| `app-state` | volumen `app_data` | Core | volumen `_data` | 🧪 | ✅ | No restaurar `metadata.db` |
| `database-a` | dump lógico | Core | import antes de app | 🧪 | ✅ | Validar integridad |
| `database-b` | SQLite dump | Core | copia consistente | 🧪 | ✅ | `PRAGMA integrity_check` |
| `user-files` | `/srv/<data>` | HeavyData | `rsync` |  | ⚠️ | Solo `standard`/`full` |
| `media-library` | `/mnt/<media>` | Excluido | remount/regenerar |  | ❌ | No es estado irremplazable |
| `cover-art` | `/opt/<app>/covers` | Excluido | regenerar | 🧪 | 🔄 | Reindexable |
| `host-network` | `/etc/network` | No restaurar | configurar target | 🧪 | ⚠️ | No copiar a una VM |
| `host-keys` | `/etc/ssh/ssh_host_*` | Excluido | regenerar | 🧪 | ❌ | Identidad nueva |
| `local-images` | `docker save` | Export cifrado | `docker load` | 🧪 | ⚠️ | Mantener manifiesto |
| `ingress-router` | NAT externo | No | paso manual |  | ⚠️ | Confirmación Telegram |
| `dns-api` | proveedor DNS | No | API/acceso externo |  | ⚠️ | Token en secrets |

## 3. Perfiles

| Perfil | Core | HeavyData | Regenerables | Uso |
|---|---|---|---|---|
| `drill-core` | Sí | No | No | Drill periódico rápido |
| `standard` | Sí | Datos seleccionados | No | Drill más realista |
| `full` | Sí | Todo | Bajo demanda | Drill profundo |
| `recover` | Sí | Según incidente | Según servicio | Catástrofe real |

## 4. Reglas de cobertura

- Un backup no está cubierto hasta que se ha restaurado y validado.
- Los dumps de bases de datos deben ser consistentes y tener una edad máxima
  documentada.
- Los secretos nunca se guardan en Git; van en el kit de recuperación o en el
  almacén `age` del control-plane.
- Las imágenes sin registry deben exportarse o publicarse en un registry.
- La configuración de host que dependa de discos o interfaces físicas no se
  restaura tal cual en una VM.
- Los datos regenerables se excluyen del perfil mínimo y se documentan como
  `🔄`.

## 5. Criterio de cierre

Un drill `drill-core` se considera válido si:

- Core restaurado y servicios Docker en marcha.
- DBs importadas y validadas.
- Ingress/DNS/NPM/Headscale restaurados.
- Validación manual completada.
- Rollback deja el origen sano.
- No hay pérdida de datos del origen.
- Informe con RTO/RPO, snapshots y gaps.
