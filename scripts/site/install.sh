#!/usr/bin/env bash
set -euo pipefail
domain=$1
case "$domain" in www.robo1.app|dev.robo1.app) ;; *) exit 2 ;; esac
# Caddy already has /var/lib/caddy mounted at /data. Expose only the site subtree.
root=/var/lib/caddy/robo1-dashboard
install -d -m 755 "$root"
# Publish hashed assets before atomically replacing the entry point. Existing tabs
# can still fetch their old asset names across a deployment.
exec 9>/run/lock/robo1-dashboard.lock
flock 9
cp -R "$2/assets" "$root/"
install -m 644 "$2/booking.html" "$root/booking.html.next"
mv -f "$root/booking.html.next" "$root/booking.html"
install -m 644 "$2/index.html" "$root/index.html.next"
mv -f "$root/index.html.next" "$root/index.html"
# Reuse the API site's ACME contact so Caddy can register with its fallback issuer.
tls_contact=$(awk '$1 == "tls" && NF == 2 && $2 ~ /@/ { print "tls " $2; exit }' /etc/caddy/Caddyfile)
if [[ "$domain" == dev.robo1.app ]]; then
  printf '%s\n' 'tls {' '    ca https://dv.acme-v02.api.pki.goog/directory' '}' >/var/lib/caddy/dev-public-ca.caddy
  tls_contact='import /data/dev-public-ca.caddy'
fi
cat >/var/lib/caddy/robo1-dashboard.caddy <<CADDY
$domain {
    $tls_contact
    @api path /api /api/*
    handle @api {
        reverse_proxy 127.0.0.1:8080
    }
    handle {
        root * /data/robo1-dashboard
        @entry path / /index.html /booking.html
        header @entry Cache-Control "no-cache"
        file_server
    }
}
CADDY
# The VM's startup script rewrites its original Caddyfile on boot. Reapply
# this import after startup without restarting the API or its WebSockets.
cat >/usr/local/bin/robo1-load-site <<'SCRIPT'
#!/usr/bin/env bash
set -euo pipefail
config=/etc/caddy/Caddyfile
line='import /data/robo1-dashboard.caddy'
grep -Fxq "$line" "$config" || printf '\n%s\n' "$line" >> "$config"
docker exec caddy caddy validate --config /etc/caddy/Caddyfile
docker exec caddy caddy reload --config /etc/caddy/Caddyfile
SCRIPT
chmod 755 /usr/local/bin/robo1-load-site
cat >/etc/systemd/system/robo1-dashboard.service <<'UNIT'
[Unit]
Description=Load the Robo1 dashboard hostname
After=docker.service google-startup-scripts.service
Requires=docker.service
[Service]
Type=oneshot
ExecStart=/usr/local/bin/robo1-load-site
[Install]
WantedBy=multi-user.target
UNIT
if [[ "$domain" == dev.robo1.app ]]; then
  cat >/etc/systemd/system/robo1-dev-tls-backup.service <<'SERVICE'
[Unit]
Description=Back up renewed dev TLS material
After=network-online.target
[Service]
Type=oneshot
ExecStart=/usr/local/sbin/robo1-dev-caddy-state backup
SERVICE
  cat >/etc/systemd/system/robo1-dev-tls-backup.timer <<'TIMER'
[Unit]
Description=Check dev TLS backup every six hours
[Timer]
OnCalendar=*-*-* 00,06,12,18:00:00
Persistent=true
[Install]
WantedBy=timers.target
TIMER
fi
systemctl daemon-reload
if [[ "$domain" == dev.robo1.app ]]; then
  systemctl enable --now robo1-dev-tls-backup.timer
fi
systemctl enable robo1-dashboard.service
systemctl start robo1-dashboard.service
