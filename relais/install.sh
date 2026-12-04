#!/bin/sh
# Installation du relais Internet de WULU KO sur un serveur Debian ou Ubuntu (VPS), en root :
#
#   curl -fsSL https://simplicedavid.github.io/wulu-ko-updates/relais/install.sh | sudo sh -s wulu.mondomaine.com
#
# Ce que fait le script (il peut être relancé sans risque, par exemple pour une mise à jour) :
#   1. installe le programme du relais dans /opt/wulu-relais (service systemd « wulu-relais ») ;
#   2. crée la clé secrète du relais (/etc/wulu-relais/cle), à saisir ensuite sur le PC ;
#   3. installe Caddy, qui obtient tout seul le certificat HTTPS (Let's Encrypt) pour le domaine,
#      sauf si un autre serveur web occupe déjà les ports 80/443 (instructions affichées) ;
#   4. ouvre les ports 80 et 443 si le pare-feu ufw est actif.
# Prérequis : l'enregistrement DNS du domaine (type A) pointe vers l'adresse IP de ce serveur.
set -eu

DOMAINE="${1:-}"
SOURCE="${WULU_RELAIS_SOURCE:-https://simplicedavid.github.io/wulu-ko-updates/relais}"
PORT_INTERNE=8765
DOSSIER=/opt/wulu-relais
CLE=/etc/wulu-relais/cle

erreur() { echo "ERREUR : $*" >&2; exit 1; }
etape() { echo; echo "### $*"; }

[ "$(id -u)" = 0 ] || erreur "lancez ce script en root (sudo)."
[ -n "$DOMAINE" ] || erreur "indiquez le domaine du relais, par exemple : sudo sh install.sh wulu.mondomaine.com"
echo "$DOMAINE" | grep -Eq '^[A-Za-z0-9.-]+\.[A-Za-z]{2,}$' || erreur "domaine invalide : $DOMAINE"
command -v apt-get >/dev/null || erreur "ce script est prévu pour Debian ou Ubuntu (apt-get introuvable)."

etape "Paquets système"
export DEBIAN_FRONTEND=noninteractive
apt-get update -q
apt-get install -y -q python3 python3-venv curl ca-certificates gnupg debian-keyring debian-archive-keyring apt-transport-https iproute2

etape "Programme du relais"
id wulu-relais >/dev/null 2>&1 || useradd --system --home-dir "$DOSSIER" --shell /usr/sbin/nologin wulu-relais
mkdir -p "$DOSSIER" /etc/wulu-relais
ICI="$(cd "$(dirname "$0")" 2>/dev/null && pwd || echo /nonexistent)"
if [ -f "$ICI/wulu_relais.py" ]; then
    cp "$ICI/wulu_relais.py" "$DOSSIER/wulu_relais.py"
else
    curl -fsSL "$SOURCE/wulu_relais.py" -o "$DOSSIER/wulu_relais.py.tmp"
    mv "$DOSSIER/wulu_relais.py.tmp" "$DOSSIER/wulu_relais.py"
fi
[ -x "$DOSSIER/venv/bin/python" ] || python3 -m venv "$DOSSIER/venv"
"$DOSSIER/venv/bin/pip" install -q --upgrade "aiohttp>=3.9,<4"
chown -R root:root "$DOSSIER"
chmod 755 "$DOSSIER"

if [ ! -s "$CLE" ]; then
    python3 -c 'import secrets; print(secrets.token_urlsafe(32))' > "$CLE"
fi
chown root:wulu-relais "$CLE"
chmod 640 "$CLE"

cat > /etc/systemd/system/wulu-relais.service <<EOF
[Unit]
Description=Relais Internet de WULU KO
After=network-online.target
Wants=network-online.target

[Service]
User=wulu-relais
Group=wulu-relais
Environment=WULU_RELAIS_FICHIER_CLE=$CLE
Environment=WULU_RELAIS_PORT=$PORT_INTERNE
ExecStart=$DOSSIER/venv/bin/python $DOSSIER/wulu_relais.py
Restart=always
RestartSec=3
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
PrivateDevices=yes

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable wulu-relais >/dev/null
systemctl restart wulu-relais
sleep 2
systemctl is-active --quiet wulu-relais || { journalctl -u wulu-relais -n 20 --no-pager; erreur "le service wulu-relais ne démarre pas."; }
# Adresse d'écoute : 127.0.0.1, sauf réglage local (nginx en conteneur : réseau Docker, voir README)
HOTE="$(systemctl show wulu-relais -p Environment | grep -o 'WULU_RELAIS_HOTE=[^ ]*' | cut -d= -f2)"
curl -fsS "http://${HOTE:-127.0.0.1}:$PORT_INTERNE/_wulu/etat" >/dev/null || erreur "le relais ne répond pas sur le port $PORT_INTERNE."

etape "HTTPS (certificat Let's Encrypt)"
# Ports 80/443 déjà pris par un autre serveur web (Apache, Nginx, Plesk...) ?
OCCUPE="$(ss -ltnpH '( sport = :80 or sport = :443 )' 2>/dev/null | grep -v caddy || true)"
HTTPS_PRET=non
if [ -n "$OCCUPE" ]; then
    echo "Un autre serveur web utilise déjà les ports 80/443 :"
    echo "$OCCUPE"
    echo
    echo "Caddy n'est pas installé. Dans ce serveur web, créez le site $DOMAINE en HTTPS"
    echo "et transmettez tout (WebSocket compris) à http://127.0.0.1:$PORT_INTERNE. Exemple Nginx :"
    echo "    location / { proxy_pass http://127.0.0.1:$PORT_INTERNE; proxy_http_version 1.1;"
    echo "      proxy_set_header Upgrade \$http_upgrade; proxy_set_header Connection \"upgrade\";"
    echo "      proxy_set_header X-Forwarded-For \$remote_addr; proxy_read_timeout 3600s; client_max_body_size 30m; }"
else
    if ! command -v caddy >/dev/null; then
        curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' | gpg --dearmor --yes -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
        curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' > /etc/apt/sources.list.d/caddy-stable.list
        chmod o+r /usr/share/keyrings/caddy-stable-archive-keyring.gpg /etc/apt/sources.list.d/caddy-stable.list
        apt-get update -q
        apt-get install -y -q caddy
    fi
    FICHIER=/etc/caddy/Caddyfile
    BLOC="$DOMAINE {
	encode gzip
	reverse_proxy 127.0.0.1:$PORT_INTERNE
}"
    if [ ! -s "$FICHIER" ] || grep -q '/usr/share/caddy' "$FICHIER"; then
        # Fichier d'exemple livré avec Caddy : remplacé
        printf '%s\n' "$BLOC" > "$FICHIER"
    elif ! grep -q "^$DOMAINE " "$FICHIER"; then
        printf '\n%s\n' "$BLOC" >> "$FICHIER"
    fi
    caddy validate --config "$FICHIER" --adapter caddyfile >/dev/null
    systemctl enable caddy >/dev/null
    systemctl reload caddy 2>/dev/null || systemctl restart caddy
    HTTPS_PRET=oui
fi

if command -v ufw >/dev/null && ufw status | grep -q "Status: active"; then
    etape "Pare-feu"
    ufw allow 80/tcp >/dev/null
    ufw allow 443/tcp >/dev/null
    echo "Ports 80 et 443 ouverts dans ufw."
fi

etape "Vérification du domaine"
IP_DOMAINE="$(getent ahostsv4 "$DOMAINE" | awk 'NR==1 {print $1}' || true)"
IP_SERVEUR="$(curl -fsS -4 --max-time 10 https://api.ipify.org 2>/dev/null || true)"
if [ -z "$IP_DOMAINE" ]; then
    echo "ATTENTION : $DOMAINE ne pointe vers aucune adresse. Créez l'enregistrement DNS de type A"
    CIBLE="$IP_SERVEUR"
    [ -n "$CIBLE" ] || CIBLE="l'adresse IP de ce serveur"
    echo "vers $CIBLE, puis attendez quelques minutes."
elif [ -n "$IP_SERVEUR" ] && [ "$IP_DOMAINE" != "$IP_SERVEUR" ]; then
    echo "ATTENTION : $DOMAINE pointe vers $IP_DOMAINE, mais ce serveur a l'adresse $IP_SERVEUR."
else
    echo "$DOMAINE pointe bien vers ce serveur ($IP_DOMAINE)."
fi
if [ "$HTTPS_PRET" = oui ]; then
    sleep 3
    if curl -fsS --max-time 20 "https://$DOMAINE/_wulu/etat" >/dev/null 2>&1; then
        echo "HTTPS opérationnel : https://$DOMAINE"
    else
        echo "Le certificat HTTPS n'est pas encore prêt (DNS en cours de propagation ?)."
        echo "Caddy réessaiera tout seul ; suivi : journalctl -u caddy -f"
    fi
fi

echo
echo "=================================================================="
echo " Relais WULU KO installé."
echo
echo " Sur le PC de la boutique, dans WULU KO › Réglages › Accès à distance :"
echo "   Adresse du relais : https://$DOMAINE"
echo "   Clé du relais     : $(cat "$CLE")"
echo
echo " Gardez cette clé secrète. Pour la revoir : sudo cat $CLE"
echo " État du relais : https://$DOMAINE/_wulu/etat"
echo "=================================================================="
