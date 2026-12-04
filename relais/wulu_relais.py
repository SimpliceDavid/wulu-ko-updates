"""Relais Internet de WULU KO (à installer sur un serveur en ligne, par exemple un VPS).

Le PC de la boutique ouvre lui-même une connexion permanente vers ce relais (tunnel WebSocket,
authentifié par une clé secrète) : aucun port n'est à ouvrir sur la box de la boutique, et
l'adresse IP de la boutique peut changer. Les téléphones, eux, se connectent au relais en HTTPS
(https://wulu.votre-domaine) ; chaque requête est transmise au PC par le tunnel, puis la réponse
revient par le même chemin. Les données restent sur le PC : le relais ne stocke rien.

Le HTTPS est assuré devant ce programme par Caddy (certificat Let's Encrypt automatique), qui
transmet en clair à 127.0.0.1:8765.

    WULU_RELAIS_CLE=...  python3 wulu_relais.py          (clé : 32 caractères ou plus)
"""
import asyncio
import base64
import html
import ipaddress
import itertools
import json
import logging
import os
import secrets
import time
from datetime import datetime, timezone

from aiohttp import WSMsgType, web

VERSION = "1.0.1"
logger = logging.getLogger("wulu_relais")

HOST = os.getenv("WULU_RELAIS_HOTE", "127.0.0.1")
# Serveurs web autorisés à transmettre l'adresse du téléphone (X-Forwarded-For) : la machine
# elle-même (Caddy) et, au besoin, un réseau Docker (nginx en conteneur : « 172.18.0.0/16 »).
PROXYS = [
    ipaddress.ip_network(n.strip(), strict=False)
    for n in ("127.0.0.0/8,::1," + os.getenv("WULU_RELAIS_PROXYS", "")).split(",")
    if n.strip()
]
PORT = int(os.getenv("WULU_RELAIS_PORT", "8765"))
MAX_BODY = 30 * 1024 * 1024          # requêtes et réponses (exports, sauvegardes) : 30 Mo au plus
REQUEST_TIMEOUT = 90                  # secondes pour que le PC réponde
MAX_PENDING = 200                     # requêtes en attente de réponse du PC
REQUESTS_PER_MINUTE = 600             # par adresse IP (un téléphone en fait quelques dizaines)
TUNNEL_FAILURES_PER_HOUR = 20         # mauvaises clés tolérées par adresse IP

# En-têtes propres à chaque saut de connexion : jamais retransmis
HOP_BY_HOP = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailer", "trailers",
    "transfer-encoding", "upgrade", "content-length", "host",
}


def load_key() -> str:
    key = os.getenv("WULU_RELAIS_CLE", "").strip()
    path = os.getenv("WULU_RELAIS_FICHIER_CLE")
    if not key and path and os.path.isfile(path):
        with open(path, encoding="utf-8") as f:
            key = f.read().strip()
    if len(key) < 32:
        raise SystemExit("Clé du relais absente ou trop courte (32 caractères au moins) : WULU_RELAIS_CLE ou WULU_RELAIS_FICHIER_CLE")
    return key


class Relay:
    def __init__(self, key: str):
        self.key = key
        self.tunnel = None                 # connexion WebSocket du PC
        self.tunnel_info = {}
        self.pending = {}                  # identifiant de requête -> Future de la réponse
        self.ids = itertools.count(1)
        self.hits = {}                     # adresse IP -> [début de la minute, nombre de requêtes]
        self.bad_keys = {}                 # adresse IP -> [début de l'heure, nombre d'échecs]

    # ---------- Adresse du client ----------
    @staticmethod
    def client_ip(request: web.Request) -> str:
        """Adresse du téléphone : celle transmise par le serveur web de confiance (Caddy, nginx)."""
        peer = request.remote or ""
        try:
            trusted = any(ipaddress.ip_address(peer) in net for net in PROXYS)
        except ValueError:
            trusted = False
        if trusted:
            forwarded = request.headers.get("X-Forwarded-For", "")
            if forwarded:
                return forwarded.split(",")[0].strip() or peer
        return peer or "inconnue"

    def _count(self, table: dict, ip: str, window: int) -> int:
        now = time.monotonic()
        if len(table) > 5000:
            for k in [k for k, (start, _) in table.items() if now - start > window]:
                table.pop(k, None)
        start, count = table.get(ip, (now, 0))
        if now - start > window:
            start, count = now, 0
        table[ip] = [start, count + 1]
        return count + 1

    # ---------- Tunnel du PC ----------
    async def tunnel_handler(self, request: web.Request) -> web.StreamResponse:
        ip = self.client_ip(request)
        failures = self.bad_keys.get(ip, [0, 0])[1] if time.monotonic() - self.bad_keys.get(ip, [0, 0])[0] < 3600 else 0
        if failures >= TUNNEL_FAILURES_PER_HOUR:
            return web.json_response({"detail": "Trop d'essais avec une mauvaise clé : réessayez plus tard"}, status=429)
        given = request.headers.get("Authorization", "").removeprefix("Bearer ").strip()
        if not secrets.compare_digest(given.encode(), self.key.encode()):
            self._count(self.bad_keys, ip, 3600)
            logger.warning("Tunnel refusé (mauvaise clé) depuis %s", ip)
            return web.json_response({"detail": "Clé du relais refusée"}, status=401)

        ws = web.WebSocketResponse(heartbeat=25, max_msg_size=MAX_BODY * 2)
        await ws.prepare(request)
        if self.tunnel is not None and not self.tunnel.closed:
            # Un seul PC à la fois : la nouvelle connexion (redémarrage du PC) remplace l'ancienne
            await self.tunnel.close(message=b"Remplace par une nouvelle connexion du PC")
        self.tunnel = ws
        self.tunnel_info = {
            "depuis": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "version": request.headers.get("X-Wulu-Version", ""),
            "serveur": request.headers.get("X-Wulu-Serveur", ""),
        }
        logger.info("PC connecté au relais (WULU KO %s) depuis %s", self.tunnel_info["version"], ip)
        try:
            async for msg in ws:
                if msg.type != WSMsgType.TEXT:
                    continue
                try:
                    data = json.loads(msg.data)
                except ValueError:
                    continue
                future = self.pending.pop(data.get("id"), None)
                if future is not None and not future.done():
                    future.set_result(data)
        finally:
            if self.tunnel is ws:
                self.tunnel = None
                self.tunnel_info = {}
                for future in self.pending.values():
                    if not future.done():
                        future.set_exception(ConnectionError("tunnel fermé"))
                self.pending.clear()
                logger.info("PC déconnecté du relais")
        return ws

    async def status(self, request: web.Request) -> web.Response:
        connected = self.tunnel is not None and not self.tunnel.closed
        return web.json_response({
            "relais": "WULU KO",
            "version": VERSION,
            "pc_connecte": connected,
            "depuis": self.tunnel_info.get("depuis") if connected else None,
            "version_pc": self.tunnel_info.get("version") if connected else None,
        })

    # ---------- Requêtes des téléphones ----------
    @staticmethod
    def offline(request: web.Request, title: str, text: str, status: int) -> web.Response:
        if "text/html" in request.headers.get("Accept", ""):
            page = f"""<!doctype html><html lang="fr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>WULU KO</title>
<style>body{{font:16px/1.5 system-ui,sans-serif;max-width:520px;margin:15vh auto;padding:0 20px;color:#1b1f1d}}
h1{{color:#1f6f5c;font-size:22px}}button{{font:inherit;padding:10px 18px;border-radius:10px;border:0;background:#1f6f5c;color:#fff}}</style>
</head><body><h1>{html.escape(title)}</h1><p>{html.escape(text)}</p>
<p><button onclick="location.reload()">Réessayer</button></p></body></html>"""
            return web.Response(text=page, status=status, content_type="text/html", headers={"Retry-After": "30"})
        return web.json_response({"detail": text}, status=status, headers={"Retry-After": "30"})

    async def forward(self, request: web.Request) -> web.StreamResponse:
        ip = self.client_ip(request)
        if self._count(self.hits, ip, 60) > REQUESTS_PER_MINUTE:
            return web.json_response({"detail": "Trop de requêtes : patientez une minute"}, status=429)
        tunnel = self.tunnel
        if tunnel is None or tunnel.closed:
            return self.offline(request, "Le PC de la boutique n'est pas connecté",
                                "Le PC WULU KO est éteint ou n'a pas accès à Internet pour le moment. "
                                "Les données restent sur le PC : réessayez dans quelques instants.", 503)
        if len(self.pending) >= MAX_PENDING:
            return web.json_response({"detail": "Relais surchargé : réessayez"}, status=503)
        body = await request.read()
        request_id = next(self.ids)
        headers = [[k, v] for k, v in request.headers.items()
                   if k.lower() not in HOP_BY_HOP and not k.lower().startswith(("x-forwarded-", "x-wulu-", "x-real-ip"))]
        future = asyncio.get_running_loop().create_future()
        self.pending[request_id] = future
        try:
            await tunnel.send_str(json.dumps({
                "t": "req", "id": request_id, "method": request.method, "path": request.raw_path,
                "headers": headers, "ip": ip, "body": base64.b64encode(body).decode("ascii"),
            }))
            data = await asyncio.wait_for(future, REQUEST_TIMEOUT)
        except asyncio.TimeoutError:
            return self.offline(request, "Le PC met trop de temps à répondre", "Réessayez dans un instant.", 504)
        except (ConnectionError, RuntimeError):
            return self.offline(request, "Connexion au PC interrompue", "Réessayez dans un instant.", 502)
        finally:
            self.pending.pop(request_id, None)
        response = web.Response(status=int(data.get("status", 502)), body=base64.b64decode(data.get("body", "")))
        for name, value in data.get("headers", []):
            if name.lower() not in HOP_BY_HOP:
                response.headers.add(name, value)
        return response

    def application(self) -> web.Application:
        app = web.Application(client_max_size=MAX_BODY)
        app.router.add_get("/_wulu/tunnel", self.tunnel_handler)
        app.router.add_get("/_wulu/etat", self.status)
        app.router.add_route("*", "/{tail:.*}", self.forward)
        return app


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    relay = Relay(load_key())
    logger.info("Relais WULU KO %s à l'écoute sur %s:%s", VERSION, HOST, PORT)
    web.run_app(relay.application(), host=HOST, port=PORT, print=None, access_log=None)


if __name__ == "__main__":
    main()
