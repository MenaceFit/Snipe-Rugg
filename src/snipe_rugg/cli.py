"""snipe-rugg: the radar from a terminal, without any account, key or set-up.

What it learns is kept in snipe_rugg.db, in the current folder (or wherever
DATABASE_URL says), chains added by hand in snipe_rugg_chains.json next to it.
"""
from __future__ import annotations

import argparse
import asyncio
import sys
import time
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path

from snipe_rugg.chains.registry import USER_CHAINS_FILE
from snipe_rugg.config import Settings
from snipe_rugg.db.base import DatabaseUnusable
from snipe_rugg.doctor import examine
from snipe_rugg.logging_setup import configure_logging
from snipe_rugg.radar.alerts import Alert
from snipe_rugg.radar.answers import REFUSALS, Answers, Refused, explain
from snipe_rugg.radar.autopilot import Autopilot, AutopilotSettings
from snipe_rugg.radar.service import Radar
from snipe_rugg.radar.text import count
from snipe_rugg.radar.watch import WatchSettings
from snipe_rugg.radar.webhook import DiscordWebhook, WebhookError

LOG_FILE = Path("snipe_rugg.log")

_START = """\
Find the wallets that get into runners early, on any EVM chain, and follow them live.

  snipe-rugg app                 everything, in a window
  snipe-rugg run                 all of the following, on its own

  snipe-rugg hot                 which small chains are moving right now
  snipe-rugg scan <chain>        its runners of the last days, and who bought them early
  snipe-rugg follow --top 10     follow the best wallets found so far
  snipe-rugg watch               tell what they buy, on every chain they use

snipe-rugg <command> --help explains one command. A chain can be given by name, by
number, or by the address of one of its nodes when it is too new to be in any list."""


Action = Callable[[Answers, argparse.Namespace], Awaitable[None]]


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="snipe-rugg", description=_START, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    commands = parser.add_subparsers(title="commands", metavar="<command>")

    def command(name: str, action: Action, text: str) -> argparse.ArgumentParser:
        added = commands.add_parser(name, help=text, description=text)
        added.set_defaults(action=action)
        return added

    app = command("app", _window, "Everything in a window (in French), for this computer only")
    app.add_argument("--no-window", action="store_true", help="only tell its address")
    run = command("run", _run_alone, "All of it, on its own: find chains, scan them, follow the best wallets, tell what they buy")
    run.add_argument("--top", type=int, default=15, metavar="N", help="how many people to follow (15 by default)")
    run.add_argument("--chains", type=int, default=8, metavar="N", help="chains scanned each time (8 by default)")
    run.add_argument("--every", type=float, default=8, metavar="HOURS", help="time between two searches (8 by default)")

    hot = command("hot", _tell(lambda a, o: a.hot(majors=o.all)), "Which small chains are moving right now")
    hot.add_argument("--all", action="store_true", help="look at the big ones too (Ethereum, Base, BSC...)")
    scan = command("scan", _tell(lambda a, o: a.scan(o.chain)), "Find a chain's runners of the last days, and who bought them early")
    scan.add_argument("chain", help="its name, its number, or the address of one of its nodes")
    runners = command("runners", _tell(lambda a, o: a.runners(o.chain)), "The runners found so far")
    runners.add_argument("chain", nargs="?")
    wallets = command("wallets", _tell(lambda a, o: a.wallets(o.chain)), "The best early buyers found so far, all chains together")
    wallets.add_argument("chain", nargs="?")
    wallet = command("wallet", _tell(lambda a, o: a.wallet(o.address)), "Everything known about a wallet, and the chains it uses")
    wallet.add_argument("address")

    follow = command(
        "follow", _tell(lambda a, o: a.follow(o.address, " ".join(o.name), top=o.top)), "Follow a wallet, or the best ones found so far"
    )
    follow.add_argument("address", nargs="?")
    follow.add_argument("name", nargs="*", help="what to call it in the alerts")
    follow.add_argument("--top", type=int, metavar="N", help="follow the N best people, with their other wallets")
    command("unfollow", _tell(lambda a, o: a.unfollow(o.address)), "Stop following a wallet").add_argument("address")
    command("followed", _tell(lambda a, o: a.followed()), "The wallets being followed")
    watch = command("watch", _watch, "Tell live what the followed wallets buy (also on Discord with DISCORD_WEBHOOK_URL)")
    watch.add_argument("--majors", action="store_true", help="on the big chains too")
    watch.add_argument("--agreed", action="store_true", help="only when several people buy the same token")

    command("outcomes", _tell(lambda a, o: a.outcomes()), "What became of the tokens alerted so far")
    token = command("token", _tell(lambda a, o: a.token(o.chain, o.address)), "Check a token for traps before buying it")
    token.add_argument("chain")
    token.add_argument("address")
    judge = command(
        "validate", _tell(lambda a, o: a.validate(o.chain, hours=o.hours, count=o.count)),
        "Would following a chain's best wallets have paid since? Compared with others, drawn at random",
    )
    judge.add_argument("chain")
    judge.add_argument("--hours", type=float, default=36, help="how long ago they are chosen (36 by default)")
    judge.add_argument("--count", type=int, default=20, help="how many people are chosen (20 by default)")
    chains = command("chains", _tell(lambda a, o: a.chains(refresh=o.refresh)), "The chains that can be scanned")
    chains.add_argument("--refresh", action="store_true", help="look for new chains and nodes (about ten minutes)")
    command("doctor", _doctor, "Check that everything is in place: memory, nodes, Discord")
    bot = commands.add_parser("bot", help="Start the Discord bot: the same commands in Discord, and Solana too")
    bot.set_defaults(action=None)
    return parser


def main(words: Sequence[str] | None = None) -> int:
    prepare_terminal()
    parser = _parser()
    options = parser.parse_args(words)
    if not hasattr(options, "action"):
        parser.print_help()
        return 0
    settings = Settings()
    if options.action is None:  # the bot has nothing else to show than its log
        configure_logging(level=settings.log_level, fmt=settings.log_format)
    else:
        configure_logging(level="WARNING", fmt="console", file=LOG_FILE)
    try:
        asyncio.run(_run(options, settings))
    except KeyboardInterrupt:
        print("Stopped.")
    except (*REFUSALS, WebhookError, DatabaseUnusable) as exc:
        print(explain(exc), file=sys.stderr)
        return 1
    return 0


def prepare_terminal() -> None:
    """Token names come in every alphabet; some consoles don't: show a ? there."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(errors="replace")


async def _run(options: argparse.Namespace, settings: Settings) -> None:
    if options.action is None:
        from snipe_rugg.bot_main import run  # a slow import, only useful here

        return await run()
    async with Radar.open(settings.database_url, USER_CHAINS_FILE) as radar:
        await options.action(Answers(radar, progress=_progress()), options)


def _progress() -> Callable[[str], None]:
    started = time.monotonic()
    return lambda step: print(f"[{time.monotonic() - started:4.0f} s] {step}", file=sys.stderr, flush=True)


def _tell(question: Callable[[Answers, argparse.Namespace], Awaitable[str]]) -> Action:
    async def action(answers: Answers, options: argparse.Namespace) -> None:
        print(await question(answers, options))

    return action


async def _window(answers: Answers, options: argparse.Namespace) -> None:
    from snipe_rugg.app.launch import find_running, open_window, serve  # only useful here

    folder = Path.cwd()
    show = (lambda address: None) if options.no_window else open_window
    running = await find_running(folder)
    if running:
        print(f"Snipe-Rugg est déjà ouvert : {running}")
        show(running)
        return

    def opened(address: str) -> None:
        print(f"Snipe-Rugg est ouvert : {address}\nGarde cette fenêtre : la fermer arrête le programme.", flush=True)
        show(address)

    await serve(answers.radar, folder, opened)


async def _watch(answers: Answers, options: argparse.Namespace) -> None:
    followed = await answers.radar.store.followed()
    if not followed:
        raise Refused("Nobody is followed yet. Start with: snipe-rugg scan <chain>, then snipe-rugg follow --top 10")
    print(f"Watching {count(len(followed), 'wallet')}. Ctrl+C to stop.")
    settings = WatchSettings(major_chains=options.majors, only_strong=options.agreed)
    await answers.radar.watch(_messenger(answers.radar), settings, report=_progress()).run()


async def _run_alone(answers: Answers, options: argparse.Namespace) -> None:
    print("Looking for chains, runners and wallets, and following the best ones. Ctrl+C to stop.")
    settings = AutopilotSettings(chains_per_round=options.chains, every_hours=options.every, follow=options.top)
    await Autopilot(answers.radar, _messenger(answers.radar), settings, report=_progress()).run()


async def _doctor(answers: Answers, _options: argparse.Namespace) -> None:
    checks = await examine(answers.radar, Settings())
    words = {True: "ok", None: "-", False: "PROBLEM"}
    print("\n".join(f"{words[check.ok]:8}{check.name}: {check.text}" for check in checks))
    if any(check.ok is False for check in checks):
        raise Refused("\nSomething needs your attention.")


def _messenger(radar: Radar) -> Callable[[Alert], Awaitable[None]]:
    """Alerts go to the terminal, and to a Discord channel if one is set."""
    url = Settings().discord_webhook_url
    webhook = DiscordWebhook(radar.network.client, url) if url else None

    async def deliver(alert: Alert) -> None:
        print(f"\n{alert.plain()}", flush=True)
        if webhook is not None:
            try:
                await webhook.send(alert)
            except WebhookError as exc:
                print(exc, file=sys.stderr, flush=True)

    return deliver


if __name__ == "__main__":
    sys.exit(main())
