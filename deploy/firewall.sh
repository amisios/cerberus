#!/bin/sh
# Outgoing traffic of Cerberus's containers (DOCKER-USER chain):
#   web    (WEB_SUBNET, default 172.16.250.0/24): no NEW outgoing connections at all; replies still work.
#   worker (WORKER_SUBNET, default 172.16.251.0/24): only to mail-archiver, the message archiver and llama.cpp (addresses
#                             from .env), nothing else.
#   bot    (BOT_SUBNET, default 172.16.252.0/24): only HTTPS to Telegram's servers. (bot ↔ web runs on bot-internal, a Docker
#                             network without any way out; name lookups go through Docker's own DNS.)
# Run as root in the deploy folder after `docker compose up -d`:  sudo sh firewall.sh
# Running it again replaces Cerberus's rules (e.g. after changing an address in .env); other rules stay.
# Rules don't survive a reboot: add this to your firewall setup (or a systemd unit) once it works.
# Services in Docker on THIS host (mail-archiver, the message archiver with published ports): Docker rewrites the
# destination to the service's container before DOCKER-USER sees the packet, so the worker's rules match the
# ORIGINAL destination (conntrack --ctorigdst), the address and port written in .env. That works for services on
# other machines too. A service running directly on this host (not in Docker) is reached through INPUT instead and
# isn't limited here.
set -eu
# Telegram's servers, IPv4, from https://core.telegram.org/resources/cidr.txt (checked 2026-11-29).
# If the bot stops reaching Telegram one day, compare with that list.
TELEGRAM_NETS="91.108.56.0/22 91.108.4.0/22 91.108.8.0/22 91.108.16.0/22 91.108.12.0/22 149.154.160.0/20
91.105.192.0/23 91.108.20.0/22 185.76.151.0/24"

# host:port from the URLs in .env (read without sourcing the file)
env_val() { grep -E "^$1=" .env | tail -1 | cut -d= -f2- | sed -E "s/[[:space:]]+#.*\$//; s/^[\"']//; s/[\"']\$//"; }

# the containers' subnets, as compose.yaml makes them (same defaults)
WEB_NET=$(env_val WEB_SUBNET); WEB_NET=${WEB_NET:-172.16.250.0/24}
WORKER_NET=$(env_val WORKER_SUBNET); WORKER_NET=${WORKER_NET:-172.16.251.0/24}
BOT_NET=$(env_val BOT_SUBNET); BOT_NET=${BOT_NET:-172.16.252.0/24}
url_hostport() { printf '%s\n' "$1" | sed -E 's#^[a-z]+://##; s#/.*$##'; }
MA=$(url_hostport "$(env_val MAIL_ARCHIVER_URL)"); LL=$(url_hostport "$(env_val LLAMA_CPP_URL)")
[ -n "$MA" ] && [ -n "$LL" ] || { echo "MAIL_ARCHIVER_URL and LLAMA_CPP_URL must be in .env" >&2; exit 1; }
MA_HOST=${MA%:*}; MA_PORT=${MA##*:}; LL_HOST=${LL%:*}; LL_PORT=${LL##*:}
[ "$MA_PORT" = "$MA_HOST" ] && MA_PORT=80
[ "$LL_PORT" = "$LL_HOST" ] && LL_PORT=80
MSG=$(url_hostport "$(env_val MESSAGE_ARCHIVER_URL)")      # optional (M5)
MSG_HOST=${MSG%:*}; MSG_PORT=${MSG##*:}
[ -n "$MSG" ] && [ "$MSG_PORT" = "$MSG_HOST" ] && MSG_PORT=80

add() { iptables -C DOCKER-USER "$@" 2>/dev/null || iptables -I DOCKER-USER 1 "$@"; }

# remove Cerberus's earlier rules (any rule from one of its three subnets), so a second run starts clean
old=$(iptables -S DOCKER-USER)
printf '%s\n' "$old" | while read -r rule; do
  case "$rule" in
    "-A DOCKER-USER -s $WEB_NET "*|"-A DOCKER-USER -s $WORKER_NET "*|"-A DOCKER-USER -s $BOT_NET "*)
      iptables -D ${rule#-A } ;;     # unquoted on purpose: the rule's words become iptables' arguments
  esac
done

# the worker's way out: the original destination (see the top), so services in Docker on this host work too
to() { add -s "$WORKER_NET" -p tcp -m conntrack --ctorigdst "$1" --ctorigdstport "$2" -j RETURN; }

# inserted in reverse order: each -I 1 goes to the top
add -s "$WEB_NET" -j DROP
add -s "$WORKER_NET" -j DROP
add -s "$BOT_NET" -j DROP
for net in $TELEGRAM_NETS; do add -s "$BOT_NET" -d "$net" -p tcp --dport 443 -j RETURN; done
to "$LL_HOST" "$LL_PORT"
to "$MA_HOST" "$MA_PORT"
[ -n "$MSG" ] && to "$MSG_HOST" "$MSG_PORT"
add -s "$WEB_NET" -m conntrack --ctstate ESTABLISHED,RELATED -j RETURN
add -s "$WORKER_NET" -m conntrack --ctstate ESTABLISHED,RELATED -j RETURN
add -s "$BOT_NET" -m conntrack --ctstate ESTABLISHED,RELATED -j RETURN

iptables -L DOCKER-USER -n --line-numbers | sed -n '1,24p'
