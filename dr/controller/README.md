# DR controller — Fase 1

Plano de control no destructivo para el sistema de Disaster Recovery. Incluye
dos servicios en el mismo compose:

- `dr-controller`: API, SQLite, scheduler y métricas.
- `dr-bot`: **el bot de infraestructura existente**, movido desde primary-node, con
  todos los comandos actuales más los comandos DR.

El bot es el único proceso que hace long polling con el token de Telegram.
`dr-controller` solo envía recordatorios; no hace `getUpdates`.

**No implementa** stage, cutover, parada de servicios, cambios de DNS, router,
NPM ni rollback. Esas acciones pertenecen a fases posteriores.

## Arquitectura

```text
edge-node
├── dr-controller :8787
│   ├── API /metrics
│   ├── SQLite /var/lib/dr/dr.db
│   ├── scheduler de 2 meses
│   └── notifier (solo envía recordatorios)
│
└── dr-bot
    ├── mismo token/chat que el bot actual
    ├── comandos existentes (/alerts, /containers, ...)
    ├── comandos DR (/dr status, /dr plan, ...)
    └── único proceso con getUpdates
```

El bot apunta a primary-node por Tailscale para los comandos de solo lectura. Si
primary-node está apagado durante el drill, esos comandos fallan de forma
controlada; los comandos DR siguen funcionando porque viven en edge-node.

## Plano de control N-nodos

`/opt/dr/config.yml` define los candidatos y sus prioridades. `dr-controller` +
`dr-bot` solo deben correr en uno. Antes de un drill:

```bash
cd /path/to/homelab
python3 dr/handover/handover.py ensure --target-node <nodo>
```

Si el control está en el nodo objetivo, el script mueve la DB SQLite, para el
poller antiguo, arranca el receptor y verifica `/healthz`. Después del rollback:

```bash
python3 dr/handover/handover.py return-to-primary
```

`edge-node` es prioridad 1 y `primary-node` prioridad 2. Los pasivos tienen el
compose y los secretos preparados, pero los contenedores detenidos. Ver
[`../handover/README.md`](../handover/README.md).

## 1. Reutilizar el bot actual (sin BotFather)

No se crea un bot nuevo. El token y el `chat_id` ya están en
`~/alertmanager-telegram.local.yml` de primary-node. Se copian a
edge-node cifrados con `age`:

```bash
sudo apt-get update
sudo apt-get install -y age
sudo install -d -m 700 /opt/dr/secrets
sudo age-keygen -o /opt/dr/secrets/age.key
sudo chmod 600 /opt/dr/secrets/age.key
AGE_RECIPIENT="$(sudo age-keygen -y /opt/dr/secrets/age.key)"

# Lee el YAML desde primary-node y guárdalo cifrado en control-node.
ssh deploy@10.0.0.10 \
  'cat ~/alertmanager-telegram.local.yml' \
  | age -r "$AGE_RECIPIENT" -o /tmp/telegram-config.yml.age
sudo mv /tmp/telegram-config.yml.age /opt/dr/secrets/telegram-config.yml.age
sudo chmod 600 /opt/dr/secrets/telegram-config.yml.age

# Token de API para el bot y para drctl/curl.
openssl rand -hex 32 | age -r "$AGE_RECIPIENT" -o /tmp/dr-api.token.age
sudo mv /tmp/dr-api.token.age /opt/dr/secrets/dr-api.token.age
sudo chmod 600 /opt/dr/secrets/dr-api.token.age
```

El YAML cifrado contiene `bot_token` y `chat_id`. Lo leen `dr-controller` (para
recordatorios) y `dr-bot` (para polling), descifrándolo en memoria.

## 2. Parar el bot antiguo antes de arrancar el nuevo

Telegram solo permite un `getUpdates` por token. Si arrancas `dr-bot` con el
antiguo `alertmanager-telegram-bot` todavía activo, uno de los dos recibirá
`409 Conflict`.

```bash
# En primary-node, desde el stack de monitoring desplegado.
cd /opt/stacks/monitoring-stack-gpnc/core/monitoring-stack-gpnc
docker compose stop alertmanager-telegram-bot
docker ps --filter name=alertmanager-telegram-bot
```

Después despliega el monitoring actualizado (sin ese servicio) para eliminarlo:

```bash
docker compose up -d --remove-orphans
```

Alertmanager sigue enviando alertas con el mismo `ALERTMANAGER_CONFIG_FILE`; lo
único que desaparece es el poller.

## 3. Configurar y arrancar en edge-node

```bash
cd /path/to/homelab/dr/controller
sudo install -d -m 700 /opt/dr
sudo cp .env.example /opt/dr/controller.env
sudo chown deploy:deploy /opt/dr/controller.env
$EDITOR /opt/dr/controller.env
```

Valores importantes:

```dotenv
DR_BIND_IP=100.64.0.11
DR_SECRETS_DIR=/opt/dr/secrets
DR_AGE_IDENTITY_FILE=/opt/dr/secrets/age.key
DR_GLOBAL_CONFIG=/opt/dr/config.yml
DR_TELEGRAM_CONFIG_FILE=/opt/dr/secrets/telegram-config.yml.age
TELEGRAM_CONFIG_FILE=/opt/dr/secrets/telegram-config.yml.age
DR_API_TOKEN_FILE=/opt/dr/secrets/dr-api.token.age
DR_ALLOWED_USER_IDS=123456789
DR_DEFAULT_NODE=node-primary
DR_DEFAULT_TARGET=crimson-kvm
```

El compose arranca `dr-controller` y `dr-bot`, ambos en la red `dr_internal`.
Solo `dr-controller` publica `100.64.0.11:8787`; `dr-bot` no publica puertos.

```bash
docker compose --env-file /opt/dr/controller.env up -d --build
docker compose --env-file /opt/dr/controller.env ps
docker compose --env-file /opt/dr/controller.env logs -f --tail=100
```

### Nodo pasivo (primary-node)

En el candidato pasivo se usa el mismo repo y compose, cambiando
`DR_BIND_IP=100.64.0.10`. Se construyen las imágenes y se dejan los contenedores
detenidos:

```bash
cd /path/to/homelab/dr/controller
# /opt/dr/controller.env con DR_BIND_IP=100.64.0.10
docker compose --env-file /opt/dr/controller.env up -d --build
docker compose --env-file /opt/dr/controller.env stop dr-bot dr-controller
docker compose --env-file /opt/dr/controller.env ps
```

Los secretos cifrados y la identidad age deben estar también en el pasivo. Ver
[`../handover/README.md`](../handover/README.md).

Comprueba:

```bash
curl http://100.64.0.11:8787/healthz
curl http://100.64.0.11:8787/metrics | head
docker logs dr-bot --tail=50
```

## 4. Comandos del bot unificado

Comandos existentes:

```text
/start
/help
/alerts
/containers
/backups
/verify
/silences
/status
/id
```

Comandos DR:

```text
/dr
/dr status
/dr plan [node] [profile] [target]
/dr approve <id> <node>
/dr_complete <id> <node> pass|fail
/dr_cancel <id>
/dr_snooze [days]
/dr_history
```

Notas:

- `/dr plan` solo crea un plan en `AWAITING_APPROVAL`; no ejecuta nada.
- `/dr approve` exige el nombre exacto del nodo y solo cambia el estado a
  `APPROVED`.
- `/dr_complete ... pass` es un registro manual para probar el contador; no
  ejecuta una recuperación.
- Si no hay fecha de último drill (`DR_LAST_SUCCESSFUL_DRILL_AT` vacío), el
  controlador arranca en estado vencido (`overdue`) para probar las alertas.
- El botón `🗓 Plan DR` de Telegram crea un plan; no lo aprueba.

## 5. Probar la API

```bash
API_TOKEN="$(sudo age -d -i /opt/dr/secrets/age.key /opt/dr/secrets/dr-api.token.age)"

curl -H "Authorization: Bearer $API_TOKEN" \
  http://100.64.0.11:8787/api/v1/status

curl -X POST \
  -H "Authorization: Bearer $API_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"node":"node-primary","profile":"drill-core","target":"crimson-kvm","requested_by":123456789}' \
  http://100.64.0.11:8787/api/v1/drills
```

La aprobación siempre requiere `confirm` igual al nodo:

```bash
curl -X POST \
  -H "Authorization: Bearer $API_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"user_id":123456789,"confirm":"node-primary"}' \
  http://100.64.0.11:8787/api/v1/drills/<id>/approve
```

## 6. Dependencias de lectura en primary-node

El bot unificado necesita que estos servicios sean accesibles desde
edge-node por Tailscale:

| Servicio | URL para el bot | Cómo exponerlo |
|---|---|---|
| Alertmanager | `http://100.64.0.10:9093` | `ALERTMANAGER_PORT=100.64.0.10:9093` en monitoring. |
| Prometheus | `http://100.64.0.10:9090` | `PROMETHEUS_PORT=100.64.0.10:9090` en monitoring. |
| Backrest exporter | `http://100.64.0.10:9797/status` | Publicar `9797` en `100.64.0.10` en el stack de backrest. |
| Backrest verify | `http://100.64.0.10:9798/status` | Publicar `9798` en `100.64.0.10` en el stack de backrest. |

Si no quieres exponer esos puertos en Tailscale, puedes usar un proxy equivalente
o un túnel SSH; el bot solo necesita HTTP de lectura. Durante el drill de
primary-node esos endpoints no estarán disponibles, y es esperado.

## 7. Prometheus y Grafana

Prometheus en primary-node scrapea ambos candidatos (`100.64.0.11:8787` y
`100.64.0.10:8787`); solo el activo responde. El job está en
`core/monitoring-stack-gpnc/configs/prometheus/prometheus.yml` y el dashboard
`backup-verification.json` incluye la sección **Disaster Recovery (DR)**.

Métricas principales:

- `dr_next_due_timestamp_seconds`
- `dr_days_remaining`
- `dr_state{state="..."}`
- `dr_last_successful_drill_timestamp_seconds`
- `dr_reminders_sent_total`
- `dr_controller_up`

El panel de enlaces usa `REPLACE_DR_BOT` como placeholder; cámbialo por el
username real del bot existente en el dashboard.

## 8. Tests

```bash
cd /path/to/homelab/dr/controller
make test

cd /path/to/homelab/dr/bot
make test

cd /path/to/homelab/dr/handover
make test
```

Los tests verifican, entre otras cosas:

- El scheduler nunca crea un drill.
- Un plan solo nace de una llamada explícita.
- La aprobación exige usuario autorizado y confirmación tipada.
- La aprobación no avanza a `STAGING`, `CUTTING_OVER` ni `AWAITING_VALIDATION`.
- Un `pass` manual resetea el contador; un `fail` no.
- La API exige Bearer token y responde `401` sin él.

## 9. Limitaciones de Fase 1

- No hay ejecución de DR.
- No hay target provisioning ni restore.
- No hay cambios de router/DNS/NPM.
- No hay rollback real.
- La fecha de último drill se puede fijar con
  `DR_LAST_SUCCESSFUL_DRILL_AT` o mediante un `/dr_complete ... pass` manual.

## 10. Solución de problemas

| Síntoma | Causa probable | Acción |
|---|---|---|
| `409 Conflict` en `dr-bot` | El bot antiguo sigue haciendo polling | Parar `alertmanager-telegram-bot` y redesplegar monitoring. |
| `bot disabled` | Sin token/chat en el YAML cifrado | Revisar `TELEGRAM_CONFIG_FILE` y `DR_AGE_IDENTITY_FILE`. |
| `401` en API | Falta Bearer token | Usar `Authorization: Bearer $API_TOKEN`. |
| `age could not decrypt` | Identidad age incorrecta | Verificar `/opt/dr/secrets/age.key`. |
| No hay recordatorios | Estado `idle` o `snoozed` | `/dr status`; revisar fechas. |
| Prometheus no scrapea | `DR_BIND_IP` no es `100.64.0.11` | Revisar `/opt/dr/controller.env` y `docker compose --env-file /opt/dr/controller.env ps`. |
| Comandos `/alerts` fallan | primary-node o Tailscale caídos | Es esperado durante el drill; los comandos DR siguen. |

## Fase 2 — `drctl`

El CLI vive en este directorio:

```bash
python3 dr/controller/drctl images export \
  --manifest /opt/dr/images/manifest.yml \
  --cache /opt/dr/images/cache \
  --profile drill-core

python3 dr/controller/drctl stage \
  --node redserver \
  --profile drill-core \
  --target crimson-kvm \
  --repo remote-primary \
  --dry-run --cleanup
```

- `images export` guarda `docker save` en `/opt/dr/images/cache` y actualiza el
  manifiesto local con SHA-256.
- `stage --dry-run` genera el plan completo sin tocar origen, hipervisor ni VM.
- `--cleanup` destruye la VM y restaura Jellyfin al terminar.
- `--keep` deja la VM para encadenar el cutover de Fase 3.
- `stage` real no se ejecuta desde el scheduler ni desde el bot; es explícito.

### Detalles del primer staging real

- El seed de cloud-init es una imagen FAT16 con etiqueta `CIDATA` montada como
  disco virtio (`seed.img`). En este hipervisor, `ds-identify` no detectó el ISO
  de `cloud-localds` montado como CD-ROM y cloud-init quedaba deshabilitado.
  El ISO se sigue generando como artefacto de auditoría, pero no se usa para
  arrancar.
- La configuración de red del target no usa `set-name`; se hace `match` sobre
  `en*` para que `systemd-networkd` aplique la IP estática en el primer arranque.
- El montaje de un volumen Docker ya termina en `/_data`; el restaurador copia
  el contenido directamente ahí (no añadir otro `/_data`).
- El caché de imágenes incluye todas las imágenes de los stacks de
  `drill-core` para que el staging funcione sin depender de Docker Hub/quay.
- El informe incluye `phase_durations`, estado y duración de cada paso,
  resultado de los smoke tests y el paso fallido si lo hubo.

## Fase 3 — cutover, validación y rollback

Estados nuevos: `STAGING`, `STAGED`, `SHADOW_STARTING`,
`AWAITING_SHADOW_VALIDATION`, `SHADOW_CLEANING`, `CUTTING_OVER`,
`AWAITING_ROUTER`, `VERIFYING_INGRESS`, `AWAITING_VALIDATION`, `ROLLING_BACK`,
`AWAITING_ROUTER_BACK`, `VERIFYING_SOURCE`, `FAILED_SAFE`, `RECOVERING`,
`RECOVERED`.

Flujo Telegram unificado:

```text
/dr                              # ayuda + botones
/dr status
/dr plan [node] [profile] [target]
/dr approve <id> <node>          # ejecuta stage --keep de verdad
/dr shadow <id> SHADOW           # Shadow DR: validación en paralelo
/dr cutover <id> CUTOVER         # corte completo (segunda confirmación)
/dr router <id> TARGET|SOURCE    # confirmación manual del DNAT
/dr check <id> <servicio> [pass|fail] [nota]
/dr pass <id> PASS
/dr fail <id> FAIL [motivo]
/dr abort <id>
/dr recover <id> RECOVER [motivo]
/dr logs <id>
```

Los alias legacy `/dr_*` siguen disponibles.

### Shadow DR

`stage` (`STAGED`) puede seguir dos caminos independientes:

- **Shadow DR** (`/dr shadow <id> SHADOW`): publica aliases
  `dr-<service>.<zone>` en el NPM del target, regenera sus `.conf` de Nginx y
  recarga OpenResty, añade rewrites DNS temporales en el AdGuard estable con
  reglas de excepción para que `dr-*` resuelva solo a la IP del target, ajusta
  solo URLs públicas `dr-*` en `.env` del target si el perfil lo indica y
  ejecuta un smoke check de DNS exacto y `curl -kI https://...` antes de abrir
  la validación humana. **No para RedServer, no arranca Tailscale en el target
  y no toca router/DNAT.** Al hacer pass, fail, abort o expirar la ventana se
  ejecuta `shadow_cleanup`: retira los rewrites y excepciones DNS, elimina los
  aliases y `.conf` NPM, restaura los `.env`, destruye la VM y restaura los
  servicios del hipervisor. RedServer permanece online.
- **Cutover completo** (`/dr cutover <id> CUTOVER`): flujo existente con
  freeze del origen, DNAT manual y rollback fail-safe.

`drctl` añade `shadow-start` y `shadow-cleanup` con `--dry-run`.

Endpoints internos del ejecutor:

```text
POST /api/v1/executor/claim
POST /api/v1/executor/heartbeat
POST /api/v1/executor/jobs/<id>/event
POST /api/v1/executor/jobs/<id>/finish
```

`drctl` añade:

```bash
drctl cutover|rollback|start-source|verify-ingress|recover \
  --node <node> --profile drill-core --target crimson-kvm \
  --drill-id <id> --dry-run
```

Salvaguardas:

- El rollback no destruye la VM ni arranca Jellyfin hasta `source_healthy`.
- Si el origen no vuelve sano, se mantiene el target y se entra en
  `FAILED_SAFE`.
- El DNAT se confirma con comando tipado; timeout de 15 min → rollback.
- AdGuard se actualiza con snapshot exacto y restauración atómica.
- El target arranca con side effects bloqueados: sin schedules de Backrest,
  sin Alertmanager ni DDNS hasta la secuencia de identidad.
