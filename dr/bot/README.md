# dr-bot — bot unificado de infraestructura + DR

Bot de Telegram que sustituye al antiguo
`core/monitoring-stack-gpnc/bot/telegram-bot.py`. Se ejecuta en
`edge-node` para sobrevivir a un drill de `primary-node` y reutiliza **el mismo
token y el mismo chat** que ya usa el bot actual. No hay que crear un bot nuevo
en BotFather.

## Comandos

Mantiene los comandos actuales:

- `/alerts`, `/containers`, `/backups`, `/verify`, `/silences`, `/status`,
  `/help`, `/id`.

Añade los comandos de DR unificados bajo `/dr`:

- `/dr` — ayuda y botones
- `/dr status`
- `/dr plan [node] [profile] [target]`
- `/dr approve <id> <node>`
- `/dr logs <id>`
- `/dr check <id> <service> [pass|fail] [nota]`
- `/dr pass <id> PASS`
- `/dr fail <id> FAIL`
- `/dr shadow <id> SHADOW` — validación Shadow DR sin parar RedServer
- `/dr cutover <id> CUTOVER` — corte completo
- `/dr router <id> TARGET|SOURCE`
- `/dr abort <id>`
- `/dr recover <id> RECOVER [motivo]`
- `/dr complete <id> <node> pass|fail`
- `/dr cancel <id>`, `/dr snooze [days]`, `/dr history`

Los alias antiguos `/dr_*` siguen aceptándose por compatibilidad. Los comandos
de DR llaman a `dr-controller` en `http://dr-controller:8787` (red Docker
`dr_internal`) y requieren que el `user_id` esté en `DR_ALLOWED_USER_IDS`.
Shadow DR nunca para el origen, no arranca Tailscale en el target y no toca el
router; el cutover completo y `recover` exigen confirmación tipada.

## Dependencias de lectura

El bot ya no asume una topología fija. Lee `/opt/dr/config.yml` mediante
`DR_GLOBAL_CONFIG` y resuelve los endpoints del nodo indicado en
`bot.endpoints_node` (hoy `node-primary`). Las variables de entorno quedan como
fallback:

```dotenv
DR_GLOBAL_CONFIG=/opt/dr/config.yml
ALERTMANAGER_URL=http://100.64.0.10:9093
PROMETHEUS_URL=http://100.64.0.10:9090
BACKREST_STATUS_URL=http://100.64.0.10:9797/status
BACKREST_VERIFY_STATUS_URL=http://100.64.0.10:9798/status
DR_CONTROLLER_URL=http://dr-controller:8787
```

Para añadir un tercer nodo con observabilidad/backups, añade su entrada en
`nodes` y cambia `bot.endpoints_node`; no hay que tocar el código del bot. Si
primary-node está apagado durante el drill, los comandos de lectura fallan de forma
controlada; los comandos DR siguen funcionando porque viven en edge-node.

## Reutilizar el token actual con age

El token ya existe en
`~/alertmanager-telegram.local.yml` de primary-node. No hace falta
pasarlo por BotFather. Desde `edge-node`:

```bash
# Crea la identidad age si aún no existe.
sudo apt-get install -y age
sudo install -d -m 700 /opt/dr/secrets
sudo age-keygen -o /opt/dr/secrets/age.key
sudo chmod 600 /opt/dr/secrets/age.key
AGE_RECIPIENT="$(sudo age-keygen -y /opt/dr/secrets/age.key)"

# Lee el YAML desde primary-node y guárdalo cifrado en control-node.
# No se escribe el fichero en claro en control-node.
ssh deploy@10.0.0.10 \
  'cat ~/alertmanager-telegram.local.yml' \
  | age -r "$AGE_RECIPIENT" -o /tmp/telegram-config.yml.age
sudo mv /tmp/telegram-config.yml.age /opt/dr/secrets/telegram-config.yml.age
sudo chmod 600 /opt/dr/secrets/telegram-config.yml.age
```

El bot y `dr-controller` leen ese mismo fichero cifrado:

```dotenv
DR_AGE_IDENTITY_FILE=/opt/dr/secrets/age.key
TELEGRAM_CONFIG_FILE=/opt/dr/secrets/telegram-config.yml.age
DR_TELEGRAM_CONFIG_FILE=/opt/dr/secrets/telegram-config.yml.age
```

El token y el `chat_id` se extraen del YAML en memoria; no se escriben en disco
dentro del contenedor.

Si prefieres separar token y chat:

```dotenv
TELEGRAM_BOT_TOKEN_FILE=/opt/dr/secrets/telegram-token.age
TELEGRAM_CHAT_ID=-100...
```

Pero la opción recomendada es reutilizar el YAML existente, porque conserva
exactamente el mismo bot y chat.

## Migración sin dos pollers

Telegram solo permite **un** proceso llamando a `getUpdates` por token. Si dos
procesos lo hacen, uno recibe `409 Conflict` y los comandos se reparten de forma
impredecible.

Orden obligatorio:

1. **Parar el bot antiguo en primary-node**:

   ```bash
   cd /opt/stacks/monitoring-stack-gpnc/core/monitoring-stack-gpnc
   docker compose --env-file /opt/dr/controller.env stop alertmanager-telegram-bot
   ```

   Comprueba que no queda ningún proceso:

   ```bash
   docker ps --filter name=alertmanager-telegram-bot
   ```

2. **Desplegar el stack de monitoring actualizado** sin el servicio antiguo:

   ```bash
   docker compose up -d --remove-orphans
   ```

   Esto elimina `alertmanager-telegram-bot` de primary-node. Alertmanager sigue
   enviando alertas con el mismo `ALERTMANAGER_CONFIG_FILE`; solo desaparece el
   poller.

3. **Desplegar el bot nuevo en edge-node**:

   ```bash
   cd /path/to/homelab/dr/controller
   sudo install -d -m 700 /opt/dr
   sudo cp .env.example /opt/dr/controller.env
   # edita /opt/dr/controller.env con TELEGRAM_CONFIG_FILE y DR_*_FILE
   docker compose --env-file /opt/dr/controller.env up -d --build
   docker compose --env-file /opt/dr/controller.env logs -f dr-bot
   ```

4. **Verificar que solo hay un poller**:

   ```bash
   docker logs dr-bot --tail=50
   docker ps --filter name=alertmanager-telegram-bot
   ```

   Si aparece `409 Conflict`, queda una instancia antigua o un `getUpdates`
   manual. Para el proceso duplicado antes de continuar.

5. En Telegram, envía `/start` y `/dr status`. El menú de comandos se actualiza
   desde `dr-bot` con `setMyCommands`.

## Variables principales

| Variable | Propósito |
|---|---|
| `TELEGRAM_CONFIG_FILE` | YAML de Alertmanager cifrado con age; contiene token y chat ID. |
| `TELEGRAM_BOT_TOKEN_FILE` / `TELEGRAM_CHAT_ID` | Alternativa a `TELEGRAM_CONFIG_FILE`. |
| `TELEGRAM_ALLOWED_CHAT_IDS` | Chats extra autorizados; por defecto el chat del YAML. |
| `DR_AGE_IDENTITY_FILE` | Identidad age para descifrar secretos. |
| `DR_API_TOKEN_FILE` | Token de la API de `dr-controller` (cifrado). |
| `DR_ALLOWED_USER_IDS` | Usuarios autorizados para comandos DR. |
| `ALERTMANAGER_URL` | Alertmanager de primary-node por Tailscale. |
| `PROMETHEUS_URL` | Prometheus de primary-node por Tailscale. |
| `BACKREST_STATUS_URL` | Backrest exporter por Tailscale. |
| `BACKREST_VERIFY_STATUS_URL` | `backrest-verify` por Tailscale. |
| `DR_CONTROLLER_URL` | API local de `dr-controller`. |

## Tests

```bash
cd /path/to/homelab/dr/bot
make test
```

Los tests verifican el parser `/dr` (y alias legacy), que `/dr plan` solo crea
un plan, que las acciones destructivas no se ejecutan en el bot y que un usuario
no autorizado no llega a la API.

## Notas de seguridad

- No hay token en Git; el YAML se guarda cifrado con age.
- El bot solo hace `getUpdates` en edge-node.
- `dr-bot` no monta el socket de Docker.
- El bot no puede crear/borrar silences; sigue siendo de solo lectura para
  Alertmanager.
- Los comandos DR están limitados por `DR_ALLOWED_USER_IDS`.
