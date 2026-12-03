# dr-executor — ejecutor local de Fase 3

`dr-executor` corre en el host del plano de control activo (CrimsonServer en el
despliegue real), como usuario `deployer` y bajo systemd. Es el único proceso
con permisos para ejecutar `drctl stage/cutover/rollback` y tocar Docker,
libvirt y SSH. El contenedor `dr-controller` nunca monta `docker.sock`.

## Flujo

1. El controlador crea un job en SQLite al aprobar/cutover/rollback.
2. El ejecutor reclama el job por la API local `127.0.0.1:8788`.
3. Ejecuta `drctl` con el repo real y escribe logs en
   `/opt/dr/reports/executor/`.
4. Devuelve resultado/errores al controlador, que aplica la transición.
5. Si el ejecutor no está online, el controlador no permite avanzar.

## Instalación (plantilla)

```bash
install -m 600 dr/executor/dr-executor.env.example /opt/dr/executor.env
install -m 644 dr/executor/dr-executor.service.example \
  /etc/systemd/system/dr-executor.service
systemctl daemon-reload
systemctl enable --now dr-executor
```

Variables principales:

```text
DR_REPO_DIR=/home/deployer/homelab
DR_CONTROLLER_URL=http://127.0.0.1:8788
DR_API_TOKEN_FILE=/opt/dr/secrets/dr-api.token.age
DR_AGE_IDENTITY_FILE=/opt/dr/secrets/age.key
DR_EXECUTOR_ID=<host>-executor
DR_EXECUTOR_LOG_DIR=/opt/dr/reports/executor
DR_EXECUTOR_LOCK=/opt/dr/state/executor.lock
```

El token se descifra con `age`; si el host no tiene el binario, se usa el
contenedor `dr-controller` (que sí lo incluye) para descifrarlo.
