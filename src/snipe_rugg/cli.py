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
from datetime import UTC, datetime
from pathlib import Path

from snipe_rugg.chains.registry import UnknownChain
from snipe_rugg.config import Settings
from snipe_rugg.db.base import DEFAULT_SQLITE_URL
from snipe_rugg.evm.rpc import EvmRpcError
from snipe_rugg.logging_setup import configure_logging
from snipe_rugg.radar import report
from snipe_rugg.radar.alerts import Alert
from snipe_rugg.radar.outcomes import summarize
from snipe_rugg.radar.service import Radar
from snipe_rugg.radar.store import clean_address
from snipe_rugg.radar.text import label
from snipe_rugg.radar.watch import WatchSettings
from snipe_rugg.radar.webhook import DiscordWebhook, WebhookError

CHAINS_FILE = Path("snipe_rugg_chains.json")
LOG_FILE = Path("snipe_rugg.log")

_START = """\
Find the wallets that get into runners early, on any EVM chain, and follow them live.

  snipe-rugg hot                 which small chains are moving right now
  snipe-rugg scan <chain>        its runners of the last days, and who bought them early
  snipe-rugg follow --top 10     follow the best wallets found so far
  snipe-rugg watch               tell what they buy, on every chain they use

snipe-rugg <command> --help explains one command. A chain can be given by name, by
number, or by the address of one of its nodes when it is too new to be in any list."""


class Refused(Exception):
    """Something the person can fix; its message says how."""


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="snipe-rugg", description=_START, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    commands = parser.add_subparsers(title="commands", metavar="<command>")

    def command(name: str, action: Callable[[Radar, argparse.Namespace], Awaitable[None]], text: str) -> argparse.ArgumentParser:
        added = commands.add_parser(name, help=text, description=text)
        added.set_defaults(action=action)
        return added

    hot = command("hot", _hot, "Which small chains are moving right now")
    hot.add_argument("--all", action="store_true", help="look at the big ones too (Ethereum, Base, BSC...)")
    scan = command("scan", _scan, "Find a chain's runners of the last days, and who bought them early")
    scan.add_argument("chain", help="its name, its number, or the address of one of its nodes")
    runners = command("runners", _runners, "The runners found so far")
    runners.add_argument("chain", nargs="?")
    wallets = command("wallets", _wallets, "The best early buyers found so far, all chains together")
    wallets.add_argument("chain", nargs="?")
    wallet = command("wallet", _wallet, "Everything known about a wallet, and the chains it uses")
    wallet.add_argument("address")
    follow = command("follow", _follow, "Follow a wallet, or the best ones found so far")
    follow.add_argument("address", nargs="?")
    follow.add_argument("name", nargs="*", help="what to call it in the alerts")
    follow.add_argument("--top", type=int, metavar="N", help="follow the N best people, with their other wallets")
    command("unfollow", _unfollow, "Stop following a wallet").add_argument("address")
    command("followed", _followed, "The wallets being followed")
    watch = command("watch", _watch, "Tell live what the followed wallets buy (also on Discord with DISCORD_WEBHOOK_URL)")
    watch.add_argument("--majors", action="store_true", help="on the big chains too")
    watch.add_argument("--agreed", action="store_true", help="only when several people buy the same token")
    command("outcomes", _outcomes, "What became of the tokens alerted so far")
    token = command("token", _token, "Check a token for traps before buying it")
    token.add_argument("chain")
    token.add_argument("address")
    judge = command("validate", _validate, "Would following the best wallets of a chain have paid since? Compared with others, at random")
    judge.add_argument("chain")
    judge.add_argument("--hours", type=float, default=36, help="how long ago they are chosen (36 by default)")
    judge.add_argument("--count", type=int, default=20, help="how many people are chosen (20 by default)")
    chains = command("chains", _chains, "The chains that can be scanned")
    chains.add_argument("--refresh", action="store_true", help="look for new chains and nodes (about ten minutes)")
    return parser


def main(words: Sequence[str] | None = None) -> int:
    prepare_terminal()
    parser = _parser()
    options = parser.parse_args(words)
    if not hasattr(options, "action"):
        parser.print_help()
        return 0
    settings = Settings()
    configure_logging(level="WARNING", fmt="console", file=LOG_FILE)
    try:
        asyncio.run(_run(options, settings))
    except KeyboardInterrupt:
        print("Stopped.")
    except (Refused, UnknownChain, EvmRpcError, WebhookError, ValueError) as exc:
        print(_plain(exc), file=sys.stderr)
        return 1
    return 0


def _plain(exc: Exception) -> str:
    # A LookupError's own text comes with quotes around it.
    return str(exc.args[0]) if isinstance(exc, LookupError) and exc.args else str(exc)


def prepare_terminal() -> None:
    """Token names come in every alphabet; some consoles don't: show a ? there."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(errors="replace")


async def _run(options: argparse.Namespace, settings: Settings) -> None:
    async with Radar.open(settings.database_url or DEFAULT_SQLITE_URL, CHAINS_FILE) as radar:
        await options.action(radar, options)


def _progress() -> Callable[[str], None]:
    started = time.monotonic()
    return lambda step: print(f"[{time.monotonic() - started:4.0f} s] {step}", file=sys.stderr, flush=True)


# -- commands ------------------------------------------------------------------------------


async def _hot(radar: Radar, options: argparse.Namespace) -> None:
    print(report.hot(await radar.hot(majors=options.all, report=_progress())))


async def _scan(radar: Radar, options: argparse.Namespace) -> None:
    chain = await radar.chain(options.chain)
    print(report.scan(chain, await radar.scan(chain, report=_progress())))


async def _runners(radar: Radar, options: argparse.Namespace) -> None:
    chain = await radar.chain(options.chain) if options.chain else None
    rows = await radar.store.runners(chain_id=chain.chain_id if chain else None)
    print(report.runners(rows, now=datetime.now(UTC)))


async def _wallets(radar: Radar, options: argparse.Namespace) -> None:
    chain = await radar.chain(options.chain) if options.chain else None
    print(report.wallets(await radar.store.best_wallets(chain_id=chain.chain_id if chain else None, limit=60)))


async def _wallet(radar: Radar, options: argparse.Namespace) -> None:
    address = clean_address(options.address)
    known = await radar.store.wallet(address)
    places = (await radar.whereabouts(address)).of(address)
    if known is None:
        raise Refused(report.stranger(places))
    print(report.wallet(known, places))


async def _follow(radar: Radar, options: argparse.Namespace) -> None:
    if options.top:
        chosen = await radar.store.follow_best(options.top)
        if not chosen:
            raise Refused("No wallet worth following was found yet. Start with: snipe-rugg hot, then snipe-rugg scan <chain>")
        print(f"Following {report.count(len(chosen), 'person', 'people')}, with the wallets linked to them:")
        print("\n".join(f"  {wallet}" for wallet in chosen))
    elif options.address:
        name = " ".join(options.name)[:64] or None
        new = await radar.store.follow(options.address, name=name)
        who = clean_address(options.address) + (f" ({label(name)})" if name else "")
        print(f"Following {who}." if new else f"{who} was followed already.")
    else:
        raise Refused("Give a wallet's address, or --top 10 for the best ones found so far.")
    print("To see what they buy as it happens: snipe-rugg watch")


async def _unfollow(radar: Radar, options: argparse.Namespace) -> None:
    if not await radar.store.unfollow(options.address):
        raise Refused("This wallet is not followed.")
    print("No longer followed.")


async def _followed(radar: Radar, options: argparse.Namespace) -> None:
    print(report.followed(await radar.store.followed()))


async def _watch(radar: Radar, options: argparse.Namespace) -> None:
    followed = await radar.store.followed()
    if not followed:
        raise Refused("Nobody is followed yet. Start with: snipe-rugg scan <chain>, then snipe-rugg follow --top 10")
    print(f"Watching {report.count(len(followed), 'wallet')}. Ctrl+C to stop.")
    settings = WatchSettings(major_chains=options.majors, only_strong=options.agreed)
    await radar.watch(_messenger(radar), settings, report=_progress()).run()


def _messenger(radar: Radar) -> Callable[[Alert], Awaitable[None]]:
    """Alerts go to the terminal, and to a Discord channel if one is set."""
    url = Settings().discord_webhook_url
    webhook = DiscordWebhook(radar.network.client, url) if url else None

    async def deliver(alert: Alert) -> None:
        print(f"\n{alert.plain()}", flush=True)
        if webhook is not None:
            await webhook.send(alert)

    return deliver


async def _outcomes(radar: Radar, options: argparse.Namespace) -> None:
    alerts = await radar.store.alerts()
    print(report.outcomes(summarize([(alert.kind, alert.follow_up) for alert in alerts if alert.follow_up])))


async def _token(radar: Radar, options: argparse.Namespace) -> None:
    chain = await radar.chain(options.chain)
    print(report.safety(chain, await radar.check(chain, options.address)))


async def _validate(radar: Radar, options: argparse.Namespace) -> None:
    chain = await radar.chain(options.chain)
    print(report.validation(chain, await radar.validate(chain, hours=options.hours, count=options.count, report=_progress())))


async def _chains(radar: Radar, options: argparse.Namespace) -> None:
    if options.refresh:
        await radar.refresh_chains(report=_progress())
    print(report.chains(radar.registry))


if __name__ == "__main__":
    sys.exit(main())
