"""The page and its questions, over HTTP, for this computer only.

Any web site open in the same browser can send requests to this address. Two things
keep them out: a key only our own page is given, sent in a header other sites may
not set, and the refusal of any other name than this computer's own, so that a
site can't pass for it by pointing its name here (DNS rebinding).
"""
from __future__ import annotations

import logging
import secrets
from collections.abc import Awaitable, Callable
from importlib import resources
from typing import Any

import orjson
from aiohttp import web

from snipe_rugg.app import views
from snipe_rugg.app.control import Control
from snipe_rugg.app.french import french
from snipe_rugg.doctor import examine
from snipe_rugg.radar.answers import REFUSALS, Refused, explain
from snipe_rugg.radar.store import clean_address
from snipe_rugg.radar.webhook import WebhookError

logger = logging.getLogger(__name__)

HOST = "127.0.0.1"
KEY_HEADER = "X-Snipe-Rugg-Key"
_NAMES = {HOST, "localhost"}
_FILES = {
    "app.js": "text/javascript", "words.js": "text/javascript", "chart.js": "text/javascript",
    "app.css": "text/css", "archivo.woff2": "font/woff2", "icon.svg": "image/svg+xml",
}
_PROTECTION = {
    "Content-Security-Policy": "default-src 'self'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}
_CHECKS = {
    "memory": "Mémoire", "chains": "Chaînes", "Discord webhook": "Webhook Discord", "Discord bot": "Bot Discord", "Solana": "Solana",
}

Answer = Callable[[web.Request], Awaitable[Any]]


def _json(value: Any, status: int = 200) -> web.Response:
    return web.Response(body=orjson.dumps(value), status=status, content_type="application/json")


@web.middleware
async def _doorkeeper(request: web.Request, handler: Callable[[web.Request], Awaitable[web.StreamResponse]]) -> web.StreamResponse:
    control = request.app[_CONTROL]
    ours = request.host.rsplit(":", 1)[0] in _NAMES
    if ours and request.path.startswith("/api/"):
        ours = secrets.compare_digest(request.headers.get(KEY_HEADER, "").encode(), control.key.encode())
    response: web.StreamResponse
    if not ours:
        response = _json({"error": "Accès refusé : recharge la page."}, 403)
    else:
        try:
            response = await handler(request)
        except web.HTTPException as exc:
            response = _json({"error": "Introuvable."}, exc.status)
        except (*REFUSALS, WebhookError) as exc:
            response = _json({"error": french(explain(exc))}, 400)
        except Exception as exc:
            logger.exception("window_request_failed", extra={"fields": {"path": request.path}})
            response = _json({"error": f"Erreur inattendue ({type(exc).__name__}), détails dans snipe_rugg.log."}, 500)
    response.headers.update(_PROTECTION)
    return response


_CONTROL: web.AppKey[Control] = web.AppKey("control", Control)


def build(control: Control) -> web.Application:
    app = web.Application(middlewares=[_doorkeeper], client_max_size=64 * 1024)
    app[_CONTROL] = control
    questions = _Questions(control)
    app.router.add_get("/", _page)
    app.router.add_get("/static/{name}", _file)
    for path, answer in questions.get().items():
        app.router.add_get(path, _answering(answer))
    for path, answer in questions.post().items():
        app.router.add_post(path, _answering(answer))
    return app


def _answering(answer: Answer) -> Callable[[web.Request], Awaitable[web.Response]]:
    async def handler(request: web.Request) -> web.Response:
        return _json(await answer(request))

    return handler


async def _page(request: web.Request) -> web.Response:
    page = _read("index.html").decode().replace("{{key}}", request.app[_CONTROL].key)
    return web.Response(text=page, content_type="text/html")


async def _file(request: web.Request) -> web.Response:
    name = request.match_info["name"]
    if name not in _FILES:
        raise web.HTTPNotFound
    return web.Response(body=_read(name), content_type=_FILES[name])


def _read(name: str) -> bytes:
    return resources.files("snipe_rugg.app").joinpath("static", name).read_bytes()


async def _body(request: web.Request) -> dict[str, Any]:
    try:
        body = orjson.loads(await request.read())
    except orjson.JSONDecodeError:
        body = None
    if not isinstance(body, dict):
        raise Refused("Demande illisible.")
    return body


def _text(body: dict[str, Any], name: str) -> str:
    value = body.get(name)
    return value.strip() if isinstance(value, str) else ""


def _number(body: dict[str, Any], name: str, default: float, low: float, high: float) -> float:
    value = body.get(name, default)
    if isinstance(value, bool) or not isinstance(value, int | float) or not low <= value <= high:
        raise Refused(f"Choisis un nombre entre {low:g} et {high:g}.")
    return value


class _Questions:
    def __init__(self, control: Control) -> None:
        self._control = control
        self._radar = control.radar

    def get(self) -> dict[str, Answer]:
        return {
            "/api/ping": self._ping, "/api/state": self._state, "/api/runners": self._runners, "/api/runner": self._runner,
            "/api/wallets": self._wallets, "/api/wallet/{address}": self._wallet, "/api/wallet/{address}/places": self._places,
            "/api/followed": self._followed, "/api/outcomes": self._outcomes, "/api/chains": self._chains,
            "/api/settings": self._settings, "/api/doctor": self._doctor,
        }

    def post(self) -> dict[str, Answer]:
        return {
            "/api/radar": self._switch, "/api/job": self._ask, "/api/job/cancel": self._cancel, "/api/follow": self._follow,
            "/api/unfollow": self._unfollow, "/api/token": self._token, "/api/settings": self._change,
            "/api/webhook/test": self._try_webhook, "/api/quit": self._quit,
        }

    async def _ping(self, _request: web.Request) -> Any:
        return {"program": "snipe-rugg"}

    async def _state(self, request: web.Request) -> Any:
        after = request.query.get("after", "0")
        return await self._control.state(int(after) if after.isdigit() else 0)

    async def _chain_id(self, request: web.Request) -> int | None:
        name = request.query.get("chain")
        return self._radar.registry.find(name).chain_id if name else None

    async def _runners(self, request: web.Request) -> Any:
        rows = await self._radar.store.runners(chain_id=await self._chain_id(request), limit=300)
        return [views.runner(row, self._radar.registry) for row in rows]

    async def _runner(self, request: web.Request) -> Any:
        chain_id = await self._chain_id(request)
        if chain_id is None:
            raise Refused("De quelle chaîne ?")
        hits = await self._radar.store.early_buyers(chain_id, request.query.get("token", ""))
        followed = {f.wallet: f for f in await self._radar.store.followed()}
        return [views.buyer(hit, followed) for hit in hits]

    async def _wallets(self, request: web.Request) -> Any:
        return views.people(await self._radar.store.best_wallets(chain_id=await self._chain_id(request), limit=300))

    async def _wallet(self, request: web.Request) -> Any:
        known = await self._radar.store.wallet(request.match_info["address"])
        return known and views.wallet_in_full(known, self._radar.registry)

    async def _places(self, request: web.Request) -> Any:
        wallet = clean_address(request.match_info["address"])
        return views.places((await self._radar.whereabouts(wallet)).of(wallet))

    async def _followed(self, _request: web.Request) -> Any:
        return [views.followed(one) for one in await self._radar.store.followed()]

    async def _outcomes(self, _request: web.Request) -> Any:
        return views.outcomes(await self._radar.store.alerts(), self._radar.registry)

    async def _chains(self, _request: web.Request) -> Any:
        scans = await self._radar.store.last_scans()
        chains = sorted(self._radar.registry, key=lambda chain: chain.swaps_per_hour, reverse=True)
        return [
            {"key": c.key, "name": c.name, "id": c.chain_id, "scanned_at": scans[c.chain_id].timestamp() if c.chain_id in scans else None}
            for c in chains
        ]

    async def _doctor(self, _request: web.Request) -> Any:
        checks = await examine(self._radar, self._control.settings())
        return [{"name": _CHECKS.get(c.name, c.name), "ok": c.ok, "text": french(c.text)} for c in checks]

    async def _settings(self, _request: web.Request) -> Any:
        s = self._control.settings()
        return {
            "webhook_set": bool(s.discord_webhook_url), "follow": s.radar_follow, "chains": s.radar_chains,
            "every_hours": s.radar_every_hours, "search": s.radar_autopilot, "only_agreed": s.radar_only_agreed,
            "majors": s.radar_major_chains,
        }

    async def _change(self, request: web.Request) -> Any:
        await self._control.change(await _body(request))
        return await self._settings(request)

    async def _try_webhook(self, _request: web.Request) -> Any:
        return {"name": await self._control.try_webhook()}

    async def _switch(self, request: web.Request) -> Any:
        if (await _body(request)).get("on") is True:
            await self._control.start()
        else:
            await self._control.stop()
        return {"running": self._control.is_running}

    async def _ask(self, request: web.Request) -> Any:
        body = await _body(request)
        job = await self._control.ask(
            _text(body, "kind"),
            chain=_text(body, "chain"),
            hours=_number(body, "hours", 36, 6, 72),
            count=int(_number(body, "count", 20, 1, 100)),
            majors=body.get("majors") is True,
        )
        return views.job(job)

    async def _cancel(self, _request: web.Request) -> Any:
        await self._control.cancel()
        return {}

    async def _follow(self, request: web.Request) -> Any:
        body = await _body(request)
        if "top" in body:
            wallets = await self._radar.store.follow_best(int(_number(body, "top", 15, 1, 200)))
            if not wallets:
                raise Refused("Personne ne mérite encore d'être suivi : il faut au moins deux runners trouvés tôt. Analyse d'autres chaînes.")
            return {"wallets": wallets}
        await self._radar.store.follow(_text(body, "address"), name=_text(body, "name")[:64] or None)
        return {"wallets": [clean_address(_text(body, "address"))]}

    async def _unfollow(self, request: web.Request) -> Any:
        if not await self._radar.store.unfollow(_text(await _body(request), "address")):
            raise Refused("Ce wallet n'est pas suivi.")
        return {}

    async def _token(self, request: web.Request) -> Any:
        body = await _body(request)
        chain = await self._radar.chain(_text(body, "chain"))
        return views.safety(chain, await self._radar.check(chain, _text(body, "address")))

    async def _quit(self, _request: web.Request) -> Any:
        self._control.quitting.set()
        return {}
