# Disaster Recovery (DR) — Diseño definitivo

Status: **Fase 0 aprobada; Fase 1 — control plane no destructivo implementado.**
Last updated: 2026-12-03
Alcance actual: documentación, perfiles y plano de control de Fase 1. **No se ha
desplegado ni modificado infraestructura en vivo.** Las fases de stage, cutover,
rollback y recover todavía no están implementadas.
Documentos relacionados:

- [`backup-verification.md`](./backup-verification.md) — verificación mensual de restauración.
- [`disaster-recovery.md`](./disaster-recovery.md) — runbook manual de reconstrucción.
- [`dr-coverage-matrix.md`](./dr-coverage-matrix.md) — matriz de cobertura por servicio/dato.
- [`../dr/nodes/node-primary.yml`](../dr/nodes/node-primary.yml) — perfil del nodo primario.
- [`../dr/nodes/node-secondary.yml`](../dr/nodes/node-secondary.yml) — perfil del nodo edge (Fase 5).

---

## 1. Resumen ejecutivo

El sistema de DR se compone de un **plano de control independiente** en
`edge-node`, un **CLI de orquestación** (`drctl`), el **bot de
infraestructura existente** reutilizado como `dr-bot` (mismo token y chat),
perfiles declarativos por nodo y una **VM limpia seleccionable por SSH**.

El objetivo de las Fases 1–4 es demostrar que `primary-node` se puede reconstruir
completamente en una VM limpia, validar los servicios manualmente y volver al
estado original sin pérdida de datos. El DR de `edge-node` se aborda en la
Fase 5.

Decisiones principales:

- El controlador **no vive en el nodo que se simula caer**.
- El drill **nunca se ejecuta automáticamente**; el scheduler solo notifica.
- Hay **dos llaves**: aprobar el plan y autorizar el cutover.
- La VM se restaura **aislada** y no produce efectos externos hasta el cutover.
- El rollback **no destruye la VM hasta que el origen esté sano**.
- El repositorio autoritativo por defecto es **`remote-primary`**.
- El perfil por defecto es **`drill-core`**: Core sin HeavyData ni regenerables.
- AdGuard se queda **fuera del nodo bajo prueba**, en `edge-node`.
- El cambio de DNAT del router es un **paso manual guiado y confirmado por
  Telegram**.

---

## 2. Decisiones cerradas

| ID | Decisión | Estado |
|---|---|---|
| DR-001 | `dr-controller`, `dr-bot` y AdGuard estable viven en `edge-node`. | Aprobado |
| DR-002 | La VM target es seleccionable en el perfil o en runtime; por defecto `crimson-kvm`, SSH a `10.0.0.50`. La provisión automática con OpenTofu/libvirt queda para Fase 6. | Aprobado |
| DR-003 | El cutover de ingress usa un paso manual guiado para el DNAT 80/443 del router H3600P, confirmado por Telegram. | Aprobado |
| DR-004 | AdGuard estable en `edge-node` (`10.0.0.11`), reglas CIDR, `nameservers.global` de Headscale a `100.64.0.11`, PC con DNS `.156` + `1.1.1.1`. | Aprobado |
| DR-005 | Repositorio autoritativo por defecto: `remote-primary`; snapshot más reciente con edad < 36 h; backup fresco solo manual. | Aprobado |
| DR-006 | Perfiles `drill-core` (por defecto), `standard`, `full` y `recover`. `drill-core` excluye HeavyData y regenerables. | Aprobado |
| DR-007 | Imágenes locales `:local` se exportan cifradas en el backup; `fiscus-demo`, `portfolio` y `pseudorandomometricsequencesapi` permanecen en `/opt/compose` como stacks Files on Host; `compose/fiscus` queda en Git sin registrar en Komodo hasta estar terminado. | Aprobado |
| DR-008 | Bot existente unificado como `dr-bot`: mismo token/chat, comandos actuales + DR; usuario autorizado `123456789`; aprobación de una persona con confirmación tipada. | Aprobado |
| DR-009 | Cadencia de 2 meses; recordatorios T-14, T-7, T-1 y cada 3 días si está vencido; ventana de validación 72 h. | Aprobado |
| DR-010 | Grafana muestra cuenta atrás y enlaces al bot/API; no se incrustan tokens de larga duración en paneles. | Aprobado |
| DR-011 | Secretos cifrados en `edge-node` con `age` o `systemd-creds`; nunca en Git. | Aprobado |
| DR-012 | Fases 1–4: solo `primary-node`. `edge-node` y su witness/DNS secundario: Fase 5. | Aprobado |
| DR-013 | Prioridad a servicios Docker; servicios de host (Samba, MariaDB, PM2, rclone) se documentan y se deciden en fases posteriores. | Aprobado |
| DR-014 | Aprobación en dos pasos: plan + cutover. Una persona, confirmación tipada del nombre del nodo. | Aprobado |
| DR-015 | Informes Markdown + JSON, auditoría persistente, historial y actualización del RTO log. | Aprobado |
| DR-016 | Ningún drill se inicia automáticamente. El scheduler solo avisa. | Aprobado |
| DR-017 | Plano de control móvil N-nodos con `/opt/dr/config.yml`, prioridad, endpoints por nodo y handover automático cuando el control está en el nodo objetivo. | Aprobado |

---

## 3. Objetivos y no objetivos

### Objetivos

1. Reconstruir `primary-node` desde Backrest/Restic en una VM limpia con un
   comando orquestado.
2. Permitir omitir datos pesados y regenerables durante el drill.
3. Demostrar el ciclo completo: aviso → aprobación → restore → cutover →
   validación manual → rollback → informe.
4. Mantener el estado original intacto y sin pérdida de datos.
5. Integrar cuenta atrás y enlaces de control en el dashboard de Grafana.
6. Documentar el procedimiento automático y el manual de emergencia real.

### No objetivos de las Fases 1–4

- DR de `edge-node` (Fase 5).
- Provisión automática de la VM con OpenTofu/libvirt (Fase 6).
- Alta disponibilidad activa-activa de DNS o ingress.
- Sustituir Komodo como orquestador de operación normal.
- Restaurar datos explícitamente excluidos (media, ROMs, torrents,
  metadatos regenerables, Prometheus/Loki históricos).
- Automatizar el router H3600P más allá del paso manual guiado.

---

## 4. Línea base actual

| Elemento | Estado |
|---|---|
| `primary-node` | Debian 12, Docker Compose, 4 vCPU, 15 GiB RAM, 476 GB SSD + 1.8 TB USB en `/srv`, LAN `10.0.0.10`, Tailscale `100.64.0.10`. |
| `edge-node` | Debian 13, 8 vCPU, 15 GiB RAM, 441 GB, LAN `10.0.0.11`, Tailscale `100.64.0.11`; Jellyfin, rclone-media, agentes. |
| Ingress | Cloudflare DNS-only; apex `A` a `203.0.113.10` (TTL 120), subdominios CNAME al apex; router H3600P con DNAT 80/443 a `.182`; NPM termina TLS. |
| DNS | AdGuard en `primary-node`; no es DNS global por DHCP. PC principal `.146`; Tailscale usa `100.64.0.10` vía Headscale MagicDNS. |
| Backups | Backrest/Restic: `remote-primary`, `remote-secondary`, `local-repo`. Core diario ~733 MiB; Heavy ~9.4 GiB. |
| Verificación | `backrest-verify` mensual día 16 04:00; restaura a scratch, no arranca contenedores. |
| Observabilidad | Prometheus/Grafana/Loki/Alertmanager y bot de Telegram en `primary-node`. |
| Edge | Jellyfin en `edge-node`; copia de configuración de 3.4 GB en `/srv/jellyfin-backup/current` del primario. |

---

## 5. Arquitectura

### 5.1 Componentes

| Componente | Dónde | Responsabilidad |
|---|---|---|
| `dr-controller` | Candidato activo (hoy `edge-node`, priority 1) | API, scheduler, máquina de estados, SQLite, métricas, auditoría, web UI mínima. |
| `dr-bot` | Candidato activo (hoy `edge-node`) | Bot de infraestructura unificado; conserva los comandos actuales y añade DR; único proceso con `getUpdates`. |
| `drctl` | Candidato activo | CLI idempotente para plan, preflight, stage, cutover, validate, rollback y recover. |
| `handover.py` | Candidato activo | Mueve DB, secretos y polling entre candidatos. |
| AdGuard estable | `edge-node` | DNS interno de la LAN; reglas split-horizon; API local para `drctl`. |
| Target VM | `edge-node` (KVM), SSH `10.0.0.50` | VM limpia donde se restaura `primary-node`; seleccionable por perfil/runtime. |
| Perfiles | `dr/nodes/*.yml` | Fuente declarativa de host, target, backups, servicios, ingress, validación y side effects. |
| Config global | `/opt/dr/config.yml` | Inventario N-nodos, prioridades, endpoints y reglas de handover. |
| Secrets | Candidatos | `age`/`systemd-creds`; Restic, rclone, Telegram, AdGuard, Cloudflare, SSH. |
| Observabilidad | Candidato activo + Prometheus/Grafana | Métricas `dr_*`, paneles y alertas; Grafana existente para cuenta atrás. |

### 5.2 Diagrama

```text
                    ┌─────────────────────────────────────┐
                    │ Telegram / Web UI / Grafana links    │
                    └──────────────────┬──────────────────┘
                                       │ HTTPS / long polling
┌──────────────────────────────────────▼──────────────────────────────────┐
│ edge-node (plano de control independiente)                          │
│                                                                         │
│  dr-controller  ── SQLite, scheduler, API :8787, /metrics               │
│  dr-bot         ── Telegram, user 123456789                            │
│  AdGuard        ── DNS LAN .156 / Tailscale 100.64.0.11, API :8053       │
│  drctl          ── orquestación idempotente                             │
│                                                                         │
│  secrets: age/systemd-creds                                             │
└───────────────┬───────────────────────────────────────┬─────────────────┘
                │ SSH + Docker Compose                  │ API / DNS / SSH
                ▼                                       ▼
     ┌─────────────────────────┐            ┌──────────────────────────┐
     │ VM limpia (target)      │            │ primary-node (source)       │
     │ 10.0.0.50           │            │ 10.0.0.10            │
     │ restore + start + smoke │            │ freeze/stop + rollback   │
     └───────────┬─────────────┘            └────────────┬─────────────┘
                 │                                       │
                 └──────────────┬────────────────────────┘
                                ▼
                 Backrest repos (read-only)
                 remote-primary / remote-secondary / local
```

### 5.3 Ubicación del plano de control

El plano de control es móvil: no está acoplado a `edge-node`. El inventario
global example [`../dr/config.example.yml`](../dr/config.example.yml) define una lista ordenada de
candidatos `control_plane.candidates`:

1. `node-secondary` (priority 1, activo inicial).
2. `node-primary` (priority 2, pasivo preparado).
3. Cualquier `witness`/`vps` futuro (priority 3+).

Regla por defecto: corre en el candidato sano de menor `priority`.
`edge-node` sigue siendo el activo inicial porque:

- Sigue vivo cuando `primary-node` se apaga.
- Ya está siempre encendido, tiene Docker, Tailscale y capacidad.
- Permite co-locar AdGuard y `dr-controller`, de modo que la API de AdGuard se
  usa por `127.0.0.1:8053` sin exponerla.
- Evita que el bot de Telegram dependa del nodo bajo prueba.

La regla anti-colisión y el handover se describen en §5.11. Todos los candidatos
tienen el repo, compose y secretos cifrados; los pasivos mantienen los
contenedores detenidos.

### 5.4 Target VM seleccionable

El target se declara en el perfil y se puede sobrescribir al lanzar el plan:

- `crimson-kvm`: VM precreada en `edge-node`, SSH a `10.0.0.50`
  (opción por defecto en Fases 1–4).
- `external-ssh`: cualquier VM limpia accesible por SSH; el operador pasa host,
  usuario, puerto e IP LAN.
- `node-primary-kvm`: reservado para Fase 5/6; no usar para el drill de primary-node
  por conflicto de identidad y capacidad.

El contrato mínimo del target:

- SSH con usuario `deploy` y sudo.
- Docker Engine + Compose.
- `restic`, `rclone`, `rsync`, `sqlite3`, `jq`, `postgresql-client`.
- Disco raíz suficiente y disco de datos para `/srv` cuando el perfil lo pida.
- IP distinta del origen y sin conflicto de MAC/IP en la LAN.
- Sin Tailscale/DDNS/Backrest activos hasta el cutover.

La provisión automática (crear la VM, cloud-init, discos, red) queda para Fase 6
con OpenTofu + libvirt/Proxmox. En Fases 1–4 la VM se prepara manualmente y
`drctl` la bootstrapea.

### 5.5 Plan de red e IPs

| Rol | LAN | Tailscale | Notas |
|---|---|---|---|
| `primary-node` (origen) | `10.0.0.10` | `100.64.0.10` | Nodo bajo prueba en Fases 1–4. |
| `edge-node` (control) | `10.0.0.11` | `100.64.0.11` | Controlador, AdGuard estable, hipervisor KVM. |
| VM de `primary-node` (target) | `10.0.0.50` | `100.64.0.10` tras cutover | Durante staging: Tailscale deshabilitado o identidad `node-primary-dr`; no duplicar `100.64.0.10`. |
| Router | `10.0.0.1` | — | DNAT 80/443 manual; gateway de la VM. |
| IP pública | `203.0.113.10` | — | Cloudflare apex `A`, TTL 120. |

Reglas de seguridad de red:

- La VM no recibe tráfico público hasta el cutover.
- La VM solo acepta SSH desde el controlador (y la LAN de gestión si se decide).
- No se permite que origen y target tengan la misma IP/MAC al mismo tiempo.
- La VM no actualiza Cloudflare DDNS ni arranca Tailscale con la identidad del
  origen hasta que el origen esté parado.

### 5.6 DNS: AdGuard estable en edge-node

AdGuard se despliega en `edge-node` y pasa a ser el resolver interno estable
de la LAN. El PC cambia una sola vez a `10.0.0.11`, con `1.1.1.1` como
secundario.

Reglas gestionadas por `drctl`:

```text
! drctl-managed: Tailscale clients -> IP Tailscale del nodo activo
||example.com^$client=100.64.0.0/10,dnsrewrite=100.64.0.10

! drctl-managed: Docker clients -> IP Tailscale del nodo activo
||example.com^$client=172.16.0.0/12,dnsrewrite=100.64.0.10

! drctl-managed: LAN clients -> IP LAN del nodo activo
||example.com^$client=10.0.0.0/24,dnsrewrite=10.0.0.10
```

Solo cambia la tercera regla:

- Estado normal: `10.0.0.10`.
- Cutover: `10.0.0.50`.
- Rollback: `10.0.0.10`.

`drctl` usa la API local de AdGuard (`http://127.0.0.1:8053`) con Basic Auth:

1. `GET /control/filtering/status`.
2. Guardar copia exacta de `user_rules` en el estado del drill.
3. Modificar solo la regla marcada como `drctl-managed`.
4. `POST /control/filtering/set_rules` con la lista completa.
5. Verificar con `GET`; si falla, restaurar la copia.
6. En rollback, restaurar la copia pre-cutover.

Headscale se actualiza para que `nameservers.global` apunte a `100.64.0.11`
(edge-node), no a `100.64.0.10`.

El AdGuard que se restaure dentro de la VM es un **servicio bajo prueba**, no el
resolver de la LAN. Se configura con las mismas reglas para validación local,
pero el PC y los clientes usan el AdGuard estable de control-node.

Fallback de emergencia: `dns_mode: public-hairpin`. El PC usa `1.1.1.1`/`8.8.8.8`
durante el drill; el DNS público resuelve los CNAME al apex y el router hace
hairpin hacia la VM. Verificado para `vault.example.com`; antes de usarlo como
fallback hay que revisar los `404` de `monitoring` y `dns`.

### 5.7 Ingress: router manual guiado

El router H3600P no ofrece una API fiable. El cutover incluye un paso humano:

1. `drctl` muestra los valores actuales: `80/443 -> 10.0.0.10`.
2. Telegram envía una tarjeta con el cambio requerido: `80/443 -> 10.0.0.50`.
3. El operador cambia el DNAT en el router.
4. Pulsa “Router actualizado” en Telegram.
5. `drctl` verifica conectividad externa y continúa.

El estado `WAITING_ROUTER_CONFIRMATION` no avanza solo. Si el operador no
confirma, el drill se queda en espera o se aborta según la política.

Cloudflare no se toca si la VM está en el mismo WAN y IP pública. Si el target es
externo y cambia la IP pública, `drctl` actualiza el apex vía API de Cloudflare y
espera el TTL de 120 s.

### 5.8 Backups y repositorios

Repositorio autoritativo por defecto: **`remote-primary`**
(`rclone:remote-primary:backups/node-primary`).

| Repo | Contenido | Uso |
|---|---|---|
| `remote-primary` | Core + HeavyData | DR real y drill por defecto. |
| `remote-secondary` | Core + HeavyData | Alternativa si remote-primary falla. |
| `local-repo` | Core | Drill rápido si se puede acceder al USB; no sirve para DR real si el primario ha caído. |

Política de snapshot:

- Último snapshot disponible.
- Edad máxima: 36 h.
- Sin backup fresco por defecto.
- `--fresh-backup` opcional: lanza el plan Core y espera; solo si el origen está
  sano y Backrest está disponible.
- Restore siempre read-only, `--no-lock`, con `rclone.conf` inyectado desde el
  almacén de secretos y eliminado después.

Preflight mínimo:

- Repo accesible y snapshot Core presente.
- Edad < 36 h.
- Dumps de DB presentes y legibles.
- Espacio libre suficiente en el target.
- Último `backrest-verify` reciente (si falló, se avisa; no bloquea por defecto).
- Ningún otro drill activo.

### 5.9 Perfiles de restauración

| Perfil | Core | HeavyData | Regenerables | Uso |
|---|---|---|---|---|
| `drill-core` | Sí | No | No | Drill de 2 meses; rápido; servicios operativos. |
| `standard` | Sí | Nextcloud files | No | Drill más realista; más tiempo. |
| `full` | Sí | Nextcloud, Minecraft, AppFlowy MinIO | Romm/Jellyfin/Nextcloud scan | Drill trimestral. |
| `recover` | Según incidente | Según RPO | Según servicio | Catástrofe real; sin rollback. |

`drill-core` restaura configuración, volúmenes pequeños, dumps de DB y arranca
todos los stacks representados en Git. Los stacks Files on Host de
`/opt/compose` (`fiscus-demo`, `portfolio` y `pseudorandomometricsequencesapi`)
quedan fuera del perfil hasta que se exporten sus imágenes; la matriz de
cobertura los marca como gap. También omite:

- `/srv/nextcloud_data`.
- `/opt/minecraft_servers`.
- `appflowy_minio_data`.
- Carátulas y `resources` de Romm.
- Metadata/caché de Jellyfin (Fase 5).
- Prometheus/Loki históricos (excluidos por diseño).

Los servicios deben quedar operativos: login, UI, DB y healthchecks. La
validación de bibliotecas completas corresponde a `standard`/`full`.

### 5.10 Aislamiento de efectos secundarios

Durante `STAGING`, el target arranca en modo aislado. Se desactivan o silencian:

- Backrest schedules, `backrest-exporter` y `backrest-verify`.
- `cloudflare-ddns`.
- `tailscale-client` (o identidad de staging separada).
- `komodo-periphery`.
- Alertmanager y el bot de alertas existente.
- `rclone-media` y tareas de host que escriban fuera del target.
- Cualquier cron/systemd que haga backups, DDNS o sincronización.

Se permite arrancar NPM, AdGuard, Headscale, Grafana/Prometheus/Loki y las
aplicaciones para smoke tests, siempre que no envíen notificaciones ni escriban
en repositorios. El target no escribe en el repo de Backrest.

En el cutover se activan solo los efectos necesarios para que el target sea
producción: Tailscale con la identidad correcta, NPM/AdGuard/Headscale, y
opcionalmente DDNS si el target tiene una IP pública distinta. Backrest puede
quedar con schedules desactivados hasta el rollback.

### 5.11 Plano de control móvil (N nodos)

`/opt/dr/config.yml` es la fuente de verdad para:

- Candidatos de control (`control_plane.candidates`) con prioridad, SSH,
  `compose_dir`, volumen de estado, secretos, `api_url` y `health_url`.
- Endpoints de solo lectura por nodo (`nodes.<id>.endpoints`):
  `alertmanager`, `prometheus`, `backrest_status`, `backrest_verify`,
  `dr_controller` y `grafana`.
- Nodo del que el bot toma sus endpoints (`bot.endpoints_node`).
- Parámetros de handover (`control_plane.handover`).

Regla anti-colisión:

- Si el control **no** está en el nodo objetivo del drill, se queda donde está.
- Si el control **sí** está en el nodo objetivo, `dr/handover/handover.py`
  selecciona el siguiente candidato sano por prioridad y hace handover.
- Al finalizar el rollback, `return-to-primary` devuelve el control al candidato
  de máxima prioridad si está disponible.

Secuencia de handover:

1. Parada preventiva de cualquier poller en el receptor (anti-colisión).
2. Snapshot consistente de SQLite (`sqlite3.backup`) en el nodo activo.
3. Copia del snapshot y de los secretos cifrados al receptor.
4. `docker compose stop dr-bot dr-controller` en el origen.
5. Instalación del snapshot en el volumen `dr_state` del receptor.
6. `docker compose up -d dr-controller dr-bot` en el receptor.
7. Verificación de `/healthz`; si falla, se para el receptor y se rearranca el
   origen.

Estados del plano de control:

```text
ACTIVE -> HANDOVER_SNAPSHOT -> HANDOVER_SYNC -> HANDOVER_STOP_SOURCE
       -> HANDOVER_INSTALL -> HANDOVER_START_TARGET -> HANDOVER_VERIFY
       -> ACTIVE (target) | ROLLBACK (source)
```

El bot lee los endpoints de `/opt/dr/config.yml`; para añadir un nodo con
observabilidad/backups basta con añadir su entrada y cambiar
`bot.endpoints_node`, sin tocar el código.

---

## 6. Máquina de estados

```mermaid
stateDiagram-v2
    [*] --> IDLE
    IDLE --> DUE: 2 meses sin éxito
    DUE --> AWAITING_APPROVAL: operador abre plan
    AWAITING_APPROVAL --> PREFLIGHT: aprueba plan
    PREFLIGHT --> STAGING: preflight OK
    STAGING --> STAGED: restore + smoke OK
    STAGED --> CUTTING_OVER: confirma cutover
    CUTTING_OVER --> AWAITING_VALIDATION: target live
    AWAITING_VALIDATION --> ROLLING_BACK: pass / fail / timeout
    ROLLING_BACK --> VERIFYING_SOURCE
    VERIFYING_SOURCE --> COMPLETED: origen sano
    VERIFYING_SOURCE --> FAILED: origen no sano
    PREFLIGHT --> FAILED: error
    STAGING --> FAILED: restore falla
    CUTTING_OVER --> ROLLING_BACK: cutover falla
    COMPLETED --> IDLE: resetea contador
    FAILED --> IDLE: operador reconoce
```

| Estado | Entrada | Acciones | Salida |
|---|---|---|---|
| `IDLE` | Inicio / cierre | Calcula `next_due`; programa recordatorios. | `DUE` al vencer. |
| `DUE` | 2 meses sin éxito | Notifica; no ejecuta nada. | `AWAITING_APPROVAL` si el operador planifica. |
| `AWAITING_APPROVAL` | Plan creado | Muestra snapshot, target, perfil, datos omitidos, duración estimada. | `PREFLIGHT` con aprobación tipada. |
| `PREFLIGHT` | Aprobación | Valida repo, snapshot, target, espacio, secretos, conflictos y estado del origen. | `STAGING` o `FAILED`. |
| `STAGING` | Preflight OK | Bootstrap del target, restore, imports DB, arranque aislado, smoke tests. | `STAGED` o `FAILED`. |
| `STAGED` | Smoke OK | El origen sigue arriba; se muestra checklist y botón de cutover. | `CUTTING_OVER` con segunda confirmación. |
| `CUTTING_OVER` | Confirmación | Congela origen, DNAT manual, DNS, activa target, verifica. | `AWAITING_VALIDATION` o `ROLLING_BACK`. |
| `AWAITING_VALIDATION` | Target live | Ventana humana de 72 h; recordatorios; pass/fail/extend/abort. | `ROLLING_BACK`. |
| `ROLLING_BACK` | Pass/fail/timeout | Para target, revierte DNS/router, arranca origen. | `VERIFYING_SOURCE`. |
| `VERIFYING_SOURCE` | Origen arrancado | Smoke tests del origen; solo destruye VM si está sano. | `COMPLETED` o `FAILED`. |
| `COMPLETED` | Origen sano | Destruye VM, registra informe, resetea contador. | `IDLE`. |
| `FAILED` | Error | Conserva VM/estado para diagnóstico; alerta. | `IDLE` tras reconocimiento. |
| `RECOVERING` | Modo real | Promueve el target; no rollback; actualiza DNS/router permanente. | `COMPLETED`/`FAILED`. |

---

## 7. Flujos

### 7.1 Recordatorios

- `interval: 2 months`, zona `Europe/Madrid`.
- Avisos T-14, T-7, T-1.
- Si vencido: cada 3 días.
- Si hay un drill en curso, no se envían avisos de vencimiento.
- Solo un drill exitoso (pass + rollback + origen sano) resetea el contador.
- Si no se conoce el último drill, el estado inicial es `DUE`/vencido y se pide
  al operador que fije la fecha.

### 7.2 Aprobación

1. El operador pulsa “Plan drill” en Telegram o web.
2. `drctl plan` calcula:
   - nodo, perfil, target, repo;
   - snapshot Core/Heavy y edad;
   - datos que se omiten;
   - duración estimada y ventana;
   - riesgos y preflight pendiente.
3. El operador confirma escribiendo el nombre del nodo (`node-primary`).
4. Se crea `drill_id` y se pasa a `PREFLIGHT`.
5. El cutover requiere una segunda confirmación independiente.

### 7.3 Preflight

Comprobaciones bloqueantes:

- Otro drill activo.
- Target SSH accesible; sudo; Docker; restic/rclone; disco.
- Target y origen con IP/MAC distintas.
- Repo accesible; snapshot Core presente; edad < 36 h.
- Dumps de DB presentes.
- Secretos disponibles.
- Espacio libre suficiente.
- Origen sano.
- No hay operación de Backrest en curso.

Advertencias:

- Último `backrest-verify` fallido o ausente.
- Imágenes locales no exportadas.
- `fiscus-demo`/stacks fuera de Git.
- Capacidad de edge-node justa.
- Router/DNS sin verificar.

### 7.4 Stage

1. Bootstrap del target (Docker, clientes, timezone, hostname, SSH).
2. Crear redes externas y volúmenes externos en el orden correcto.
3. Restaurar Core a staging; validar.
4. Restaurar volúmenes `_data` (sin `metadata.db`), `/opt`, `/home`, `/etc`
   selectivo, `.env` y config de host.
5. Importar DBs.
6. Arrancar servicios en orden; modo aislado.
7. Smoke tests; informe parcial.
8. Notificar “target listo para cutover”.

### 7.5 Cutover

1. Segunda confirmación.
1b. Handover preventivo: si el plano de control corre en el nodo objetivo,
    `handover.py ensure --target-node <node>` lo mueve al siguiente candidato
    sano antes de tocar el origen.
2. Congelar origen:
   - desactivar side effects;
   - parar aplicaciones en orden inverso;
   - parar core;
   - parar Docker;
   - parar servicios de host incluidos;
   - conservar SSH.
3. Confirmar que el origen no escribe.
4. Router manual: DNAT 80/443 `.182` → `.183`; confirmar por Telegram.
5. Actualizar AdGuard LAN `.182` → `.183` vía API.
6. Activar Tailscale en el target y verificar que solo hay una identidad.
7. Activar NPM/TLS; verificar URLs externas.
8. Ejecutar smoke tests externos.
9. Pasar a `AWAITING_VALIDATION`.

### 7.6 Validación manual

- Ventana por defecto: 72 h.
- Recordatorios a las 24 h y 6 h del vencimiento.
- Botones: `✅ Pass`, `❌ Fail`, `⏰ Extender 24h`, `🛑 Abort`.
- `Pass` implica rollback inmediato según el requisito.
- `Fail` implica rollback y registro de causa.
- Timeout: rollback automático si está configurado; si no, alerta y espera.
- Validación read-only por defecto; las escrituras de prueba se descartan.

Checklist manual mínima:

- `docker ps` sin contenedores en restart.
- NPM, Grafana, Prometheus, Loki y Alertmanager.
- Vaultwarden login + descifrado.
- Nextcloud login + descarga (si el perfil incluye datos).
- Romm, AppFlowy, Homarr, Bookshelf, *arr.
- Komodo UI y despliegue de un stack de prueba.
- AdGuard resuelve nombres internos.
- Headscale/Headplane muestra el nodo esperado.
- Backrest UI muestra repos y planes.
- No hay alertas duplicadas ni tormenta de Telegram.

### 7.7 Rollback

1. Parar side effects del target.
2. Parar target.
3. Revertir AdGuard LAN `.183` → `.182` (restaurar copia).
4. Router manual: DNAT `.183` → `.182`; confirmar.
5. Arrancar servicios de host del origen.
6. Arrancar Docker y stacks en orden.
7. Smoke tests del origen.
8. Solo si el origen está sano: destruir VM y limpiar secretos temporales.
9. Ejecutar `handover.py return-to-primary` para devolver el control al
   candidato de máxima prioridad disponible.
10. Generar informe y resetear contador si el drill fue exitoso.

Si el origen no arranca, **no se destruye la VM**; se mantiene el target para
diagnóstico y se alerta.

### 7.8 Recover (catástrofe real)

- No hay rollback.
- El target se promueve a producción.
- Se actualizan DNS/router de forma permanente.
- Se registra el incidente y el RTO/RPO real.
- La reconstrucción del origen se planifica después.
- El contador de drills se resetea solo si se considera una recuperación
  válida.

---

## 8. Seguridad y secretos

- Secretos en `edge-node` con `age` o `systemd-creds`, permisos `0600`.
- Nunca en Git, perfiles, informes ni Telegram.
- Credenciales necesarias:
  - Restic repository password(s).
  - `rclone.conf`.
  - Token/chat del bot de Telegram existente, reutilizados por `dr-bot`.
  - AdGuard API user/password.
  - Cloudflare API token (solo DNS edit si se usa).
  - SSH key del controlador a origen/target.
  - Credenciales del router solo si se automatiza en el futuro.
- El recovery kit VeraCrypt sigue siendo el fallback último.
- El target usa una clave SSH efímera o dedicada; se revoca al destruir la VM.
- La API del controlador escucha solo en LAN/Tailscale; no se expone a Internet.
- Las acciones destructivas requieren token one-time y user ID autorizado.
- Auditoría de cada transición con operador, timestamp y `drill_id`.

---

## 9. Observabilidad

Métricas expuestas por `dr-controller`:

| Métrica | Significado |
|---|---|
| `dr_last_successful_drill_timestamp_seconds` | Último drill pasado y verificado |
| `dr_next_due_timestamp_seconds` | Próximo drill obligatorio |
| `dr_days_remaining` | Días restantes (negativo = vencido) |
| `dr_state` | Estado de la máquina |
| `dr_phase_duration_seconds` | Duración por fase |
| `dr_last_rto_seconds` | RTO medido |
| `dr_last_rpo_seconds` | RPO medido |
| `dr_target_healthy` | Smoke tests del target |
| `dr_source_healthy` | Smoke tests del origen |
| `dr_restore_bytes` | Bytes restaurados |
| `dr_snapshot_age_seconds{repo,kind}` | Edad del snapshot |
| `dr_controller_up` | Salud del controlador |

Grafana:

- Añadir fila “DR Drill” al dashboard `backup-verification.json`.
- Paneles: cuenta atrás, estado, último éxito, RTO/RPO, target, fase.
- Enlaces al bot/API, sin tokens de larga duración.
- Si el primario está apagado, Grafana no está disponible; Telegram/CLI es el
  canal primario durante el drill. Un Grafana mínimo en control-node queda para una
  fase posterior.

Alertas:

- `DRDrillOverdue`.
- `DRControllerDown`.
- `DRDrillStuck`.
- `DRTargetUnhealthy`.
- `DRSourceUnhealthy`.
- `DRValidationExpiring`.

Prometheus scrapea todos los candidatos (`100.64.0.11:8787` y
`100.64.0.10:8787`); solo el activo responde con métricas `dr_*`. La alerta
`DRControllerDown` usa `max(up{job="dr-controller"})` para no dispararse por el
candidato pasivo.

---

## 10. Telegram

- Bot de infraestructura existente unificado como `dr-bot`, long polling, sin
  puerto público. Se ejecuta en `edge-node`.
- Usuario autorizado: `123456789`.
- Endpoints de solo lectura (`Alertmanager`, `Prometheus`, Backrest) se leen de
  `/opt/dr/config.yml` en `bot.endpoints_node`; no están codificados a dos nodos.
- Conserva los comandos actuales: `/alerts`, `/containers`, `/backups`,
  `/verify`, `/silences`, `/status`, `/help`, `/id`.
- Comandos DR:
  - `/dr_status`, `/dr_plan`, `/dr_approve`, `/dr_cutover`
  - `/dr_pass`, `/dr_fail`, `/dr_rollback`, `/dr_abort`
  - `/dr_snooze`, `/dr_history`
- En Fase 1 solo están implementados los comandos no destructivos de estado,
  plan, aprobación manual, cancelación, snooze, historial y registro de
  resultado.
- Callbacks con IDs de drill y tokens one-time; nunca comandos arbitrarios.
- Confirmación tipada del nodo antes de cutover.
- Mensajes: aviso, plan, preflight, target listo, router pendiente, validación,
  rollback, éxito/fallo.
- Solo `dr-bot` hace long polling. El antiguo servicio
  `alertmanager-telegram-bot` de primary-node se elimina del compose; Alertmanager
  sigue enviando alertas con el mismo token.

---

## 11. Informes y auditoría

Cada drill genera:

- `report-YYYY-MM-DD-<node>.json`
- `report-YYYY-MM-DD-<node>.md`

Contenido:

- `drill_id`, nodo, perfil, target, repo.
- Snapshot IDs y timestamps.
- Inicio/fin de cada fase; RTO.
- RPO (última escritura estimada vs snapshot).
- Checks automáticos y validación manual.
- Cambios de router/DNS/NPM.
- Incidencias y gaps.
- Operador y timestamps de aprobación.
- Commit SHA del repo de homelab.

Los informes viven en `edge-node` (`/var/lib/dr/reports`), no se commitean
por defecto. Se puede publicar un resumen redactado en Git.

---

## 12. Fallos y recuperación

| Fallo | Comportamiento |
|---|---|
| Preflight falla | No se toca nada; se notifica. |
| Stage falla | Se destruye el target; el origen sigue intacto. |
| Cutover falla | Rollback al origen; se conserva target para diagnóstico. |
| Validación falla | Rollback; se registra causa. |
| Timeout de validación | Rollback automático si está configurado; si no, alerta. |
| Rollback falla | Se mantiene el target vivo; se alerta; no se destruye la VM. |
| Origen no arranca tras rollback | Se mantiene el target; intervención manual. |
| Controlador cae | Estado persistido; se reanuda con confirmación; runbook manual. |
| Router no se cambia | El drill queda en espera; no se valida como exitoso. |
| Tailscale duplicado | Se para el target; se reautentica con preauth; se reintenta. |
| Repo no accesible | Se intenta el repo alternativo; si no, aborta. |
| Snapshots viejos | Se bloquea o se pide `--fresh-backup`. |

---

## 13. Fases y criterios de aceptación

| Fase | Objetivo | Criterio de aceptación |
|---|---|---|
| **0. Diseño** | Documento, perfiles, matriz | Revisión y aprobación de este documento y los YAML. |
| **1. Control plane** | Scheduler, API, bot, métricas, Grafana, inventario N-nodos y handover | Cuenta atrás correcta; recordatorios de prueba; aprobación manual; ningún auto-start; handover entre candidatos verificado. |
| **2. Restore engine** | `drctl stage` en VM limpia | Core restaurado; servicios sanos; sin side effects; informe parcial. |
| **3. Cutover/rollback** | Router manual, AdGuard, NPM, rollback | URLs externas al target; rollback deja el origen sano; sin pérdida de datos. |
| **4. State machine** | Aprobaciones, timeout, auditoría | Drill completo simulado; abort/timeout; informes. |
| **5. edge-node** | Perfil edge, Jellyfin, witness DNS | Drill de control-node con Jellyfin; limitaciones documentadas. |
| **6. Hardening** | OpenTofu/libvirt, imágenes, VIP/HAProxy opcional | Provisión automática y game day. |
| **7. Primer drill real** | Drill `drill-core` de primary-node | RTO/RPO medidos; rollback verificado; docs actualizadas. |

Estado de implementación: la Fase 1 está implementada en
[`../dr/controller/`](../dr/controller/) (API, SQLite, scheduler, métricas y
tests), [`../dr/bot/`](../dr/bot/) (bot existente unificado con DR) y
[`../dr/handover/`](../dr/handover/) (inventario N-nodos y handover). No está
desplegada todavía y no incluye acciones destructivas de restore/cutover.

---

## 14. Riesgos y decisiones abiertas

| Riesgo | Impacto | Mitigación |
|---|---|---|
| Capacidad de `edge-node` | 15 GiB totales; Jellyfin usa ~7.3 GiB; una VM de 10–12 GiB puede no caber. | Medir memoria real de `drill-core`; parar Jellyfin durante el drill o usar target externo; preflight bloquea si falta memoria. |
| Router manual | El drill no es 100% desatendido. | Confirmación Telegram; estado `WAITING_ROUTER_CONFIRMATION`; runbook. |
| AdGuard en control-node es dependencia | Si control-node cae, la LAN pierde DNS. | `1.1.1.1` secundario en el PC; Fase 5 witness/DNS secundario. |
| Imágenes locales | Un host limpio no puede pullear `fiscus-demo`, `pseudorandom-api`, `kitsunarr`, `backrest-verify`, `portfolio`. | `docker save` cifrado o registry; manifiesto de imágenes. |
| Stacks fuera de Git | `fiscus-demo`, `portfolio` y `pseudorandomometricsequencesapi` viven en `/opt/compose` como Files on Host. | Se mantienen fuera de Git por decisión explícita; respaldar `/opt/compose` y validar en preflight. |
| Cobertura de control-node | Solo Jellyfin config 3.4 GB; no hay backup completo del nodo. | Fase 5: backup de `/opt/core`, `/opt/compose`, systemd y agentes. |
| Servicios de host | Samba, MariaDB, PM2, rclone, cron no están en el foco Docker. | Matriz de cobertura; decidir Fase 6. |
| Drift de imágenes | `latest` puede cambiar entre backups. | Pinning/digests y manifiesto. |
| `metadata.db` de Docker | Restaurarlo puede romper Docker. | Crear volúmenes y restaurar solo `_data`. |
| `fstab`/red del host | Restaurar configuración física en una VM puede romper el arranque. | Filtro VM-safe: no restaurar `fstab`, `network/interfaces`, `hostname`, `machine-id`, host keys. |
| Hairpin para fallback DNS | `monitoring`/`dns` devuelven 404; no validado para todo. | Probar en Fase 2; preferir AdGuard estable. |
| Tailscale duplicado | Dos nodos con `100.64.0.10`. | Side effects off; una sola identidad online; preflight. |
| RTO desconocido | No hay drill real medido. | Fase 7 mide y actualiza el RTO log. |

---

## 15. Anexos

### 15.1 Puertos y endpoints

| Servicio | Puerto/endpoint | Notas |
|---|---|---|
| NPM | 80/443 público; 81 admin | TLS; proxy hosts restaurados. |
| AdGuard | 53/tcp+udp; API `127.0.0.1:8053` | Estable en control-node; API local. |
| Backrest | 9898 | UI/API; schedules off en target. |
| `backrest-verify` | 9798 | Métricas/status. |
| `dr-controller` | 8787 | API/metrics; LAN/Tailscale. |
| Prometheus | 9090 | Scrape local/edge. |
| Grafana | 3000 | Dashboard. |
| Headscale | 8080 | `vpn.example.com`. |
| Vaultwarden | 80 | vía NPM. |
| Nextcloud | 80 | vía NPM. |
| Romm | 8080 | vía NPM. |
| Jellyfin | 8096 | control-node; vía NPM. |

### 15.2 Orden de arranque de primary-node

1. Redes/volúmenes externos (`proxy_net`, `monitoring`, volúmenes de monitoring).
2. `proxy-stack`.
3. `monitoring-stack-gpnc`.
4. `adguard`.
5. `headscale` + `headplane`.
6. `komodo` + `komodo-mongo`; restaurar Mongo antes de arrancar Komodo.
7. `vaultwarden`.
8. `backrest` (schedules off).
9. `nextcloud` (DB primero, luego app).
10. `romm` (DB primero, luego app).
11. `appflowy` (Postgres primero, luego app).
12. `arr-stack`, `bookshelf`, `homarr`, `portfolio`, `pseudorandomometricsequencesapi`, `fiscus-demo`.
13. `tailscale-client` solo en cutover.

Orden inverso para parar.

### 15.3 Referencias

- [`../dr/config.example.yml`](../dr/config.example.yml)
- [`../dr/nodes/node-primary.yml`](../dr/nodes/node-primary.yml)
- [`../dr/nodes/node-secondary.yml`](../dr/nodes/node-secondary.yml)
- [`../dr/handover/README.md`](../dr/handover/README.md)
- [`../dr/bot/README.md`](../dr/bot/README.md)
- [`../dr/controller/README.md`](../dr/controller/README.md)
- [`dr-coverage-matrix.md`](./dr-coverage-matrix.md)
- [`backup-verification.md`](./backup-verification.md)
- [`disaster-recovery.md`](./disaster-recovery.md)
