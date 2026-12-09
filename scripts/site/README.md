# Public dashboard URLs

Production uses https://www.robo1.app and development uses https://dev.robo1.app. The A records in the `robo1-app` Cloud DNS zone point to the corresponding reserved gateway IPs. Caddy serves the dashboard and proxies `/api` (including WebSockets) to the local gateway. The deployment workflows publish the dashboard assets to the VM and install a systemd service that reloads the site configuration after VM startup. The original gateway hostnames also serve existing clients and registered provider callbacks.
