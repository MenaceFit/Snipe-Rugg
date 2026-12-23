"""What the window commands: the radar turned on or off, one search at a time, settings."""
from __future__ import annotations

import asyncio
import logging
import secrets
import time
from collections import deque
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from snipe_rugg.app import views
from snipe_rugg.app.env_file import update_env
from snipe_rugg.app.french import french
from snipe_rugg.config import Settings
from snipe_rugg.radar.alerts import Alert
from snipe_rugg.radar.answers import REFUSALS, Refused, explain
from snipe_rugg.radar.autopilot import Autopilot, AutopilotSettings
from snipe_rugg.radar.service import Radar
from snipe_rugg.radar.watch import WatchSettings
from snipe_rugg.radar.webhook import DiscordWebhook, WebhookError

logger = logging.getLogger(__name__)

_NEWS_KEPT, _FEED_KEPT, _STEPS_KEPT = 200, 300, 60


@dataclass(slots=True)
class Job:
    """One search asked for in the window."""

    id: int
    kind: str
    chain: str | None
    state: Literal["waiting", "running", "done", "failed", "cancelled"] = "waiting"
    started: float = field(default_factory=time.time)
    ended: float | None = None
    steps: deque[dict[str, Any]] = field(default_factory=lambda: deque(maxlen=_STEPS_KEPT))
    result: dict[str, Any] | None = None
    error: str | None = None

    @property
    def is_over(self) -> bool:
        return self.state in ("done", "failed", "cancelled")


class Changes(BaseModel):
    """Settings changed in the window; what is left out stays as it is."""

    model_config = ConfigDict(extra="forbid")

    webhook: str | None = None
    follow: int | None = Field(None, ge=1, le=200)
    chains: int | None = Field(None, ge=1, le=50)
    every_hours: float | None = Field(None, ge=1, le=168)
    search: bool | None = None
    only_agreed: bool | None = None
    majors: bool | None = None


_NAMES = {
    "webhook": "DISCORD_WEBHOOK_URL", "follow": "RADAR_FOLLOW", "chains": "RADAR_CHAINS", "every_hours": "RADAR_EVERY_HOURS",
    "search": "RADAR_AUTOPILOT", "only_agreed": "RADAR_ONLY_AGREED", "majors": "RADAR_MAJOR_CHAINS",
}


class Control:
    def __init__(self, radar: Radar, *, env_file: Path = Path(".env")) -> None:
        self.radar = radar
        self.key = secrets.token_urlsafe(24)
        """Known to the page served by this program, and to nobody else."""
        self.quitting = asyncio.Event()
        self.job: Job | None = None
        self._env_file = env_file
        self._news: deque[dict[str, Any]] = deque(maxlen=_NEWS_KEPT)
        self._feed: deque[dict[str, Any]] = deque(maxlen=_FEED_KEPT)
        self._told = 0
        self._jobs = 0
        self._running: asyncio.Task[None] | None = None
        self._since: float | None = None
        self._searching: asyncio.Task[None] | None = None

    # -- the radar ------------------------------------------------------------------------

    @property
    def is_running(self) -> bool:
        return self._running is not None and not self._running.done()

    async def start(self) -> None:
        if not self.is_running:
            self._since = time.time()
            self._running = asyncio.create_task(self._watch())

    async def stop(self) -> None:
        await _end(self._running)
        self._running = None

    async def _watch(self) -> None:
        settings = self.settings()
        watching = WatchSettings(major_chains=settings.radar_major_chains, only_strong=settings.radar_only_agreed)
        rhythm = AutopilotSettings(settings.radar_chains, settings.radar_every_hours, follow=settings.radar_follow)
        try:
            if settings.radar_autopilot:
                await Autopilot(self.radar, self.deliver, rhythm, watching, report=self.note).run()
            else:
                await self.radar.watch(self.deliver, watching, report=self.note).run()
        except Exception:
            logger.exception("radar_stopped")
            self.note("Le radar s'est arrêté à cause d'une erreur, détails dans snipe_rugg.log. Tu peux le redémarrer.")

    def note(self, text: str) -> None:
        self._news.append({"at": time.time(), "text": french(text)})

    async def deliver(self, alert: Alert) -> None:
        """To the window, and to Discord if it is set."""
        self._told += 1
        self._feed.append({
            "id": self._told, "at": time.time(), "title": alert.title, "text": alert.text, "strong": alert.strong,
            "links": [{"name": name, "url": url} for name, url in alert.links], "facts": views.facts(alert.facts),
        })
        url = self.settings().discord_webhook_url
        if url:
            try:
                await DiscordWebhook(self.radar.network.client, url).send(alert)
            except WebhookError as exc:
                self.note(str(exc))

    # -- searches -----------------------------------------------------------------------------

    async def ask(self, kind: str, *, chain: str | None = None, hours: float = 36, count: int = 20, majors: bool = False) -> Job:
        if self.job is not None and not self.job.is_over:
            raise Refused("Une recherche est déjà en cours : attends sa fin, ou arrête-la.")
        if kind == "hot":
            where = None
        elif kind in ("scan", "validate"):
            where = await self.radar.chain(chain or "")
        else:
            raise Refused("Recherche inconnue.")
        self._jobs += 1
        self.job = job = Job(self._jobs, kind, where.name if where else None)

        def step(text: str) -> None:
            job.steps.append({"at": time.time(), "text": french(text)})

        async def search() -> dict[str, Any]:
            if where is None:
                return views.ranking(await self.radar.hot(majors=majors, report=step))
            if kind == "scan":
                return views.scan(where, await self.radar.scan(where, report=step))
            return views.validation(where, await self.radar.validate(where, hours=hours, count=count, report=step))

        self._searching = asyncio.create_task(self._carry_out(job, search))
        return job

    async def _carry_out(self, job: Job, search: Callable[[], Coroutine[Any, Any, dict[str, Any]]]) -> None:
        try:
            async with self.radar.search:
                job.state, job.started = "running", time.time()
                job.result = await search()
            job.state = "done"
        except asyncio.CancelledError:
            job.state = "cancelled"
            raise
        except REFUSALS as exc:
            job.state, job.error = "failed", french(explain(exc))
        except Exception as exc:
            logger.exception("search_failed", extra={"fields": {"kind": job.kind}})
            job.state, job.error = "failed", f"Erreur inattendue ({type(exc).__name__}), détails dans snipe_rugg.log."
        finally:
            job.ended = time.time()

    async def cancel(self) -> None:
        await _end(self._searching)
        if self.job is not None and not self.job.is_over:  # stopped before it had begun
            self.job.state, self.job.ended = "cancelled", time.time()

    # -- settings --------------------------------------------------------------------------------

    def settings(self) -> Settings:
        return Settings(_env_file=self._env_file)  # type: ignore[call-arg]

    async def change(self, wanted: dict[str, Any]) -> None:
        try:
            changes = Changes.model_validate(wanted)
        except ValidationError as exc:
            names = ", ".join(str(error["loc"][0]) for error in exc.errors() if error["loc"])
            raise Refused(f"Ce réglage n'est pas possible : {names}.") from None
        if changes.webhook is not None:
            changes.webhook = changes.webhook.strip()
            if changes.webhook:
                DiscordWebhook(self.radar.network.client, changes.webhook)  # refuses what isn't one
        values = {
            _NAMES[name]: str(value).lower() if isinstance(value, bool) else str(value)
            for name, value in changes.model_dump(exclude_none=True).items()
        }
        update_env(self._env_file, values)
        if self.is_running and set(values) != {"DISCORD_WEBHOOK_URL"}:
            await self.stop()  # what it does depends on them
            await self.start()

    async def try_webhook(self) -> str:
        url = self.settings().discord_webhook_url
        if not url:
            raise Refused("Aucun webhook Discord n'est réglé.")
        webhook = DiscordWebhook(self.radar.network.client, url)
        name = await webhook.name()
        await webhook.send(Alert("Snipe-Rugg est bien relié à ce salon", "Les prochaines alertes arriveront ici."))
        return name

    # -- what the page shows -------------------------------------------------------------------------

    async def state(self, after: int) -> dict[str, Any]:
        scans, followed = await self.radar.store.last_scans(), await self.radar.store.followed()
        return {
            "now": time.time(),
            "running": self.is_running,
            "since": self._since if self.is_running else None,
            "news": list(self._news)[-60:],
            "feed": [item for item in self._feed if item["id"] > after],
            "job": self.job and views.job(self.job),
            "counts": {"chains": len(scans), "followed": len(followed)},
        }

    async def close(self) -> None:
        await self.cancel()
        await self.stop()


async def _end(task: asyncio.Task[Any] | None) -> None:
    if task is not None and not task.done():
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


