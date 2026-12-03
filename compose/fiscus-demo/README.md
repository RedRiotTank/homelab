# Fiscus demo

Compose-only stack for the demo image. The source project and the compiled
image are intentionally outside this repository; the image is managed by
`drctl images export` and documented in the local `/opt/dr/images/manifest.yml`.

Nginx Proxy Manager reaches the container over the external `proxy_net`
network. No host port is published.
