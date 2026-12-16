#!/bin/sh
# Optional: let only the reverse proxy and the intake container open connections to Homebox, so the LAN
# can't reach :7745 around the proxy.
# Idempotent: rebuilds its own chain each run. Run at boot after docker (homebox-firewall.service).
set -eu
PROXY_IP="${PROXY_IP:-192.0.2.30}"   # the reverse proxy
BR=br-homebox
INTAKE=br-intake

ipt() { iptables -w "$@"; }

ipt -N HOMEBOX-FWD 2>/dev/null || ipt -F HOMEBOX-FWD
ipt -N DOCKER-USER 2>/dev/null || true

ipt -A HOMEBOX-FWD -m conntrack --ctstate ESTABLISHED,RELATED -j RETURN
ipt -A HOMEBOX-FWD -o "$BR" -s "$PROXY_IP" -j RETURN
ipt -A HOMEBOX-FWD -o "$BR" -i "$INTAKE" -j RETURN
ipt -A HOMEBOX-FWD -o "$BR" -m conntrack --ctstate NEW -j DROP
ipt -A HOMEBOX-FWD -j RETURN

ipt -C DOCKER-USER -j HOMEBOX-FWD 2>/dev/null || ipt -I DOCKER-USER 1 -j HOMEBOX-FWD
echo "homebox firewall applied"
