# DR — Disaster Recovery

Directorio de diseño e implementación del sistema de DR end-to-end.

Estado actual: **Fase 1 — control plane no destructivo implementado.**
El diseño está aprobado. Las fases de stage/cutover/rollback todavía no están
implementadas.

## Contenido

| Ruta | Propósito |
|---|---|
| `nodes/node.example.yml` | Plantilla de perfil de nodo; las copias reales viven en `/opt/dr/nodes/`. |
| `config.example.yml` | Plantilla del inventario global N-nodos; la copia real vive en `/opt/dr/config.yml`. |
| `controller/` | `dr-controller`: API, SQLite, scheduler y tests de Fase 1. |
| `bot/` | `dr-bot`: bot unificado de infraestructura + DR, en el candidato de control activo. |
| `handover/` | `handover.py`: relevo del plano de control entre candidatos. |
| `../docs/dr-design.md` | Arquitectura, máquina de estados, flujos y decisiones. |
| `../docs/dr-coverage-matrix.md` | Matriz de cobertura por servicio/dato y gaps. |

## Fase 1

`dr-controller` implementa únicamente el plano de control:

- Cuenta atrás de 2 meses y recordatorios T-14/T-7/T-1 y cada 3 días vencido.
- Planes explícitos en `AWAITING_APPROVAL`; nada se ejecuta solo.
- Aprobación con usuario autorizado y confirmación tipada del nodo.
- `dr-bot` unificado: mantiene los comandos actuales y añade los de DR; reutiliza
  el mismo token/chat del bot existente.
- API autenticada, métricas `dr_*` y paneles en `Backup Verification`.
- Inventario N-nodos y handover: candidato activo y candidato pasivo, preparado
  para añadir witness/VPS.

No hay stage, cutover, cambios de DNS/router/NPM ni rollback. Ver
[`controller/README.md`](controller/README.md), [`bot/README.md`](bot/README.md)
y [`handover/README.md`](handover/README.md) para despliegue, migración del token
existente y relevo del plano de control.

## Principios

- El plano de control no vive en el nodo que se simula caer.
- Ningún drill se ejecuta automáticamente.
- Aprobación en dos pasos: plan + cutover.
- Backups siempre read-only, `--no-lock`.
- La VM se restaura aislada y sin efectos externos hasta el cutover.
- Rollback fail-safe: no se destruye la VM hasta que el origen esté sano.
- Los secretos nunca se guardan en Git.

## Convenciones de los perfiles

Los perfiles usan `apiVersion: dr.homelab/v1` y `kind: NodeProfile`.

Secciones principales:

- `source`: host que se congela.
- `target`: VM limpia seleccionable (`selectable: true`, `options`, `default_selector`).
- `backup`: repos, planes, snapshots y accesos read-only.
- `restore`: perfiles de datos, imports de DB, filtros de host config.
- `bootstrap`: paquetes, redes, volúmenes y pasos de preparación del target.
- `services`: orden de arranque/parada y dependencias.
- `ingress`: router, Cloudflare, NPM y DNS.
- `side_effects`: qué se desactiva en el target hasta el cutover.
- `validation`: smoke tests, checklist manual y timeouts.
- `schedule`, `approval`, `observability`, `reports`, `secrets`, `safety`.

Los valores con `${...}` son placeholders que el controlador resolverá en
runtime. No contienen secretos.

## Próximos pasos

1. Migrar el bot existente: parar el poller antiguo y arrancar `dr-bot` en un
   candidato de control (ver `bot/README.md`).
2. Validar la cuenta atrás y los comandos DR en Telegram.
3. No implementar acciones destructivas hasta validar la Fase 2.

## Fase 2

- `images/manifest.example.yml` y `images/README.md`: export cifrado de imágenes
  locales con `docker save`.
- Los stacks Files on Host `/opt/compose/fiscus-demo`, `/opt/compose/portfolio`
  y `/opt/compose/pseudorandomometricsequencesapi` permanecen fuera de Git;
  las imágenes locales se cargan desde `/opt/dr/images/cache`.
- `controller/drctl`: `images export/load` y `stage --dry-run/--keep/--cleanup`.
- El perfil real de nodo vive en `/opt/dr/nodes/<node>.yml`; no se commitea.

Notas operativas del staging:

- El target se aprovisiona con un seed NoCloud FAT16 (`CIDATA`) como disco
  virtio; el ISO de `cloud-localds` queda solo como artefacto.
- La red del target se configura con `match: en*` sin `set-name`, para evitar
  que `systemd-networkd-wait-online` bloquee el primer arranque.
- El caché de imágenes se exporta completo para `drill-core` y permite un
  restore sin pulls de registro.
- Los informes de `/opt/dr/reports/stage-*.json` incluyen tiempos por fase y
  por paso, además del resultado de los smoke tests.

## Fase 3

- `executor/`: `dr-executor` systemd en el plano de control, cola de jobs y
  ejecución asíncrona de `drctl`.
- `controller/`: estados de cutover/validación/rollback, checks por servicio,
  endpoints de ejecutor y comandos Telegram.
- `controller/dr_controller/adguard.py`: actualización atómica de la regla LAN
  con snapshot y restauración exacta.
- `controller/dr_controller/cutover.py`: planificador/ejecutor de freeze,
  activación, DNS, espera de router y rollback fail-safe.
- Los overrides `docker-compose.dr.yml` bloquean side effects en el target.
- Shadow DR (`shadow-start` / `shadow-cleanup`): validación en paralelo con
  aliases `dr-*`, DNS temporal y limpieza sin detener el origen.
- `--dry-run` está disponible para `cutover`, `rollback`, `start-source`,
  `verify-ingress`, `recover`, `shadow-start` y `shadow-cleanup`.
