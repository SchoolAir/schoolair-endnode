#!/bin/bash
# Join the staff test flowers to the team's Tailscale network by hand.
# They use the older registration and never call unit-check-in, so they can't
# fetch a one-off key themselves. Run in your own Terminal (the key is asked
# for without echo and goes to each flower on stdin, never on a command line):
#
#   bash ~/Websites/schoolair-endnode/scripts/join_test_flowers.sh
#
# Key: Tailscale admin → Settings → Keys → Generate auth key:
#      reusable ON, pre-approved ON, tags: tag:flower, expiry 1 day.
set -u
FLOWERS="192.168.6.242:26917 192.168.6.69:26A14 192.168.6.24:26429"

read -r -s -p "Paste the Tailscale auth key (hidden), then Enter: " KEY; echo
case "$KEY" in tskey-auth-*) ;; *) echo "That doesn't look like an auth key (tskey-auth-…)."; exit 1;; esac

for f in $FLOWERS; do
    ip="${f%%:*}"; unit="${f##*:}"
    printf '%s\n' "$KEY" | ssh -o ConnectTimeout=10 "admin@${ip}" "sudo -n /usr/local/bin/schoolair-remote join ${unit}" \
        && echo "✓ ${unit} joined" || echo "✗ ${unit} did not join (see above)"
done
unset KEY
