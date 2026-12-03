# Handover del plano de control

Mueve `dr-controller` + `dr-bot` entre los candidatos de
[`../config.example.yml`](../config.example.yml) sin que dos procesos hagan `getUpdates` con el
mismo token.

## Regla anti-colisión

- El plano de control corre en el candidato sano de **menor `priority`**.
- Antes de un drill, `ensure --target-node <nodo>` comprueba si el control está
  en el nodo objetivo:
  - si **no** está, no hace nada; si detecta un poller huérfano en el objetivo,
    lo para como guardia anti-colisión;
  - si **sí** está, elige el siguiente candidato sano y hace handover.
- Después del rollback, `return-to-primary` devuelve el control al candidato de
  máxima prioridad si está disponible.

## Secuencia de handover

1. Detiene preventivamente cualquier `dr-bot`/`dr-controller` que pudiera estar
   corriendo en el receptor (anti-colisión).
2. Snapshot consistente de SQLite en el nodo activo (`sqlite3.backup`).
3. Copia del snapshot y de los secretos cifrados al receptor.
4. `docker compose --env-file /opt/dr/controller.env stop dr-bot dr-controller` en el origen.
5. Instala la DB en el volumen `dr_state` del receptor.
6. `docker compose up -d dr-controller dr-bot` en el receptor.
7. Verifica `/healthz`; si falla, para el receptor y vuelve a arrancar el origen.

## Uso

En un candidato con el repo y PyYAML:

```bash
sudo apt-get install -y python3-yaml
# o: python3 -m pip install -r dr/handover/requirements.txt
# Si no hay pip/sudo, el script también carga PyYAML desde /opt/dr/pylib.

cd /path/to/homelab

# Estado actual
python3 dr/handover/handover.py status

# Antes de simular un drill de node-secondary:
python3 dr/handover/handover.py ensure --target-node node-secondary

# Después del rollback del drill:
python3 dr/handover/handover.py return-to-primary

# Handover explícito
python3 dr/handover/handover.py handover --from node-secondary --to node-primary

# Simulación sin comandos remotos
python3 dr/handover/handover.py --dry-run ensure --target-node node-secondary
```

## Preparar un candidato pasivo

Para el despliegue inicial se puede usar **una identidad age compartida** entre
los candidatos (más simple). Cada nodo debe tener:

```bash
sudo install -d -m 700 /opt/dr/secrets
# Copia /opt/dr/secrets/age.key desde el nodo activo (0600) o usa una identidad
# age propia y re-cifra los secretos para ambos destinatarios.
```

Además:

- Repo actualizado en `/path/to/homelab`.
- `/opt/dr/controller.env` con `DR_BIND_IP` de ese nodo y las mismas rutas de secretos/config global.
- Imágenes construidas:

  ```bash
  cd /path/to/homelab/dr/controller
  docker compose --env-file /opt/dr/controller.env build
  ```

- Contenedores preparados pero detenidos:

  ```bash
  docker compose up -d
  docker compose --env-file /opt/dr/controller.env stop dr-bot dr-controller
  docker compose --env-file /opt/dr/controller.env ps
  ```

Con `restart: unless-stopped`, un contenedor detenido manualmente no vuelve a
arrancar tras reiniciar Docker. Verifica que `dr-bot` no está activo antes de
seguir.

## Requisitos

- SSH sin contraseña entre candidatos con las claves de
  `control_plane.candidates[*].ssh.identity_file`.
- Docker y Docker Compose en ambos.
- Imagen `dr-controller:local` construida en ambos.
- Compose y secretos cifrados preparados en ambos.
- `/opt/dr/config.yml` con la lista de candidatos y sus `health_url`.
- `PyYAML` en el host que ejecuta el script.

## Integración con el plan de drill

El orquestador de Fase 2/3 debe llamar a `ensure --target-node <nodo>` **antes**
de congelar el origen. Después del rollback debe llamar a `return-to-primary`.
Hasta que esa integración exista, el handover es un paso explícito del runbook.

## Limitaciones

- El handover no crea nodos ni provisiona secretos; asume que cada candidato
  tiene el repo, compose, imágenes y secretos cifrados.
- No sincroniza informes o logs; solo la DB de estado y los secretos indicados.
- Si el origen está caído, el handover solo puede mover el control si hay un
  candidato con una DB válida; no recupera un estado perdido.
- Si dos controladores llegan a estar activos, Telegram devolverá `409`.
  `status` avisa cuando detecta más de un `/healthz` activo.
