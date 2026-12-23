"""The program's messages, in French for the window.

The radar speaks English, in terminals and logs. Each pattern here is one of its
sentences; one that is missing is shown as it is rather than hidden.
"""
from __future__ import annotations

import re
from collections.abc import Callable

_Wording = str | Callable[[re.Match[str]], str]

_PHRASES: list[tuple[str, _Wording]] = [
    # What is being done
    (r"looking for the chains that move", "cherche les chaînes qui bougent"),
    (r"(\d+)/(\d+) chains looked at", r"\1 chaînes regardées sur \2"),
    (r"sampling recent trades", "prend un échantillon des échanges récents"),
    (r"([\d,]+) trades sampled \((\S+)% of the period\); identifying pools", r"échantillon de \1 échanges (\2 % de la période) ; identifie les pools"),
    (r"(\d+) pools; looking for tokens that took off", r"\1 pools ; cherche les tokens qui ont décollé"),
    (r"(\d+) tokens, (\d+) of them .*?; reading (\d+) in full", r"\1 tokens, dont \2 récents ; en lit \3 en entier"),
    (r"(\d+) runners, (\d+) early buyers; reading the best ones' full records", r"\1 runners, \2 acheteurs précoces ; lit l'historique des meilleurs"),
    (r"(\d+) runners, (\d+) early buyers", r"\1 runners, \2 acheteurs précoces"),
    (r"looking for links between them", "cherche les liens entre eux"),
    (r"reading what (\d+) chosen wallets and (\d+) others bought since", r"lit ce que \1 wallets choisis et \2 autres ont acheté depuis"),
    (r"following ([\d,]+) wallets?", r"\1 wallets surveillés"),
    (r"following the (\d+) best people found so far", r"suit les \1 meilleures personnes trouvées"),
    (r"nobody worth following yet", "personne qui mérite d'être suivi pour l'instant"),
    (r"answering again", "répond de nouveau"),
    (r"no answer from its nodes, trying again regularly", "ses nœuds ne répondent pas, nouvel essai régulièrement"),
    (r"its nodes did not follow \(.*\)", "ses nœuds n'ont pas suivi"),
    (r"the scan failed \((\w+)\), see the log", r"l'analyse a échoué (\1), détails dans snipe_rugg.log"),
    (r"this round failed, see the log; another one comes later", "cette recherche a échoué, une autre viendra ; détails dans snipe_rugg.log"),
    (r"watching; next search in (\S+) h", r"surveille ; prochaine recherche dans \1 h"),
    # A token's checks
    (r"holders can no longer sell: the contract refuses their transfers to the pool", "on ne peut plus vendre : le contrat refuse les transferts vers le pool"),
    (r"holders cannot sell: the contract refuses their transfers to the pool", "impossible de vendre : le contrat refuse les transferts vers le pool"),
    (r"only small amounts can be sold at a time", "on ne peut vendre que par petites quantités"),
    (r"(\d+) wallets sold it recently", r"\1 wallets l'ont vendu récemment"),
    (r"(?:only (\d+) wallets sold it so far|nobody sold it yet), although a simulated sale works", "presque personne ne l'a encore vendu, mais une vente simulée fonctionne"),
    (r"(?:only (\d+) wallets sold it so far|nobody sold it yet), and a sale could not be simulated", "presque personne ne l'a encore vendu, et une vente n'a pas pu être simulée"),
    (r"no trade to measure a tax on", "aucun échange pour mesurer une taxe"),
    (r"no tax on recent trades", "aucune taxe sur les échanges récents"),
    (r"tax of (\d+)% on purchases, (\d+)% on sales", r"taxe de \1 % à l'achat, \2 % à la vente"),
    (r"tax of (\d+)% on purchases, unknown on sales", r"taxe de \1 % à l'achat, inconnue à la vente"),
    (r"its code could not be read", "son code n'a pas pu être lu"),
    (r"its owner gave up control", "son propriétaire a renoncé au contrôle"),
    (r"no known way for an owner to harm holders", "aucun moyen connu pour un propriétaire de nuire aux détenteurs"),
    (r"its code cannot be replaced", "son code ne peut pas être remplacé"),
    (r"its code can be replaced at any time", "son code peut être remplacé à tout moment"),
    (r"code unknown", "code inconnu"),
    (r"its holders could not be read", "ses détenteurs n'ont pas pu être lus"),
    (r"no recent trade to measure its liquidity on", "aucun échange récent pour mesurer sa liquidité"),
    (r"its liquidity was withdrawn: nobody can sell it any more", "sa liquidité a été retirée : plus personne ne peut vendre"),
    (r"selling less than \$1 lowers its price by 10%", "vendre moins de 1 $ fait baisser son prix de 10 %"),
    (r"selling \$(\S+) lowers its price by 10%", r"vendre \1 $ fait baisser son prix de 10 %"),
    (r"selling (.+) lowers its price by 10%", r"vendre \1 fait baisser son prix de 10 %"),
    (r"whether its liquidity can be withdrawn was not checked", "non vérifié : si sa liquidité peut être retirée"),
    (r"whether its liquidity can be withdrawn could not be read", "impossible de savoir si sa liquidité peut être retirée"),
    (r"(\d+)% of its liquidity is burnt", r"\1 % de sa liquidité est brûlée"),
    (r"whoever provided its liquidity may withdraw it", "celui qui a fourni la liquidité peut la retirer"),
    # Why a wallet has a label
    (r"created (.+)", r"a créé \1"),
    (r"got free (.+) from its creator", r"a reçu \1 gratuitement de son créateur"),
    (r"bought (.+) in the very block it was created", r"a acheté \1 dans le bloc même de sa création"),
    (r"early on (\d+) tokens of the same creator \((.+?)\): (.+)", r"tôt sur \1 tokens du même créateur (\2) : \3"),
    (r"early on (\d+) tokens? whose liquidity was then withdrawn: (.+)", r"tôt sur \1 tokens dont la liquidité a ensuite été retirée : \2"),
    # Problems
    (r"No chain called (.+?)\.(?: Did you mean: (.+?)\?)?(?: A chain missing.*)?", lambda m: f"Aucune chaîne ne s'appelle {m[1]}." + (f" Peut-être : {m[2]} ?" if m[2] else "") + " Une chaîne absente de la liste peut être donnée par l'adresse d'un de ses nœuds (https://...)."),
    (r"(\S+) did not answer as the node of an EVM chain does\.", r"\1 n'a pas répondu comme le nœud d'une chaîne EVM."),
    (r"There is no token at this address on (.+): is it on another chain\?", r"Il n'y a pas de token à cette adresse sur \1 : est-il sur une autre chaîne ?"),
    (r"This is a Solana address: .*", "C'est une adresse Solana : cette fenêtre couvre les chaînes EVM. Les wallets Solana se suivent avec le bot Discord."),
    (r"This is not a wallet address\. If it is a private key.*", "Ce n'est pas une adresse de wallet. Si c'est une clé privée, ne la colle jamais nulle part et déplace tes fonds vers un nouveau wallet maintenant."),
    (r"This is not a wallet address\..*", "Ce n'est pas une adresse de wallet : elle commence par 0x, suivi de 40 caractères."),
    (r"This wallet is not followed\.", "Ce wallet n'est pas suivi."),
    (r"no usable RPC endpoint.*|eth_\w+ failed.*", "Les nœuds publics de cette chaîne ne répondent pas pour l'instant. Réessaie dans quelques minutes."),
    (r"This is not a Discord webhook address.*", "Ce n'est pas l'adresse d'un webhook Discord (https://discord.com/api/webhooks/...)."),
    (r"Discord says this webhook no longer exists.*", "Ce webhook n'existe plus dans Discord : crée-en un nouveau dans les réglages du salon."),
    (r"Discord did not answer as expected \((\w+)\): try again later\.?", r"Discord n'a pas répondu comme prévu (\1) : réessaie plus tard."),
    (r"The message could not be sent to Discord: (.*)", r"Le message n'a pas pu être envoyé à Discord : \1"),
    # The diagnosis
    (r"([\d,]+) chains? scanned so far, ([\d,]+) wallets? followed", r"\1 chaînes analysées, \2 wallets suivis"),
    (r"no chain answers: check.*", "aucune chaîne ne répond : vérifie la connexion de cet ordinateur, son pare-feu ou son VPN"),
    (r"(\d+) of the (\d+) busiest chains answer, ([\d,]+) chains? known", r"\1 des \2 chaînes les plus actives répondent, \3 chaînes connues"),
    (r"not set up: alerts are only shown.*", "pas réglé : les alertes ne s'affichent qu'ici"),
    (r"alerts also go to '(.*)'", r"les alertes vont aussi vers « \1 »"),
    (r"not set up: only needed for the commands in Discord.*", "pas réglé : seulement utile pour les commandes dans Discord"),
    (r"Discord refuses DISCORD_TOKEN.*", "Discord refuse DISCORD_TOKEN : recopie-le depuis le portail développeur, page Bot"),
    (r"(.+) is ready, but doesn't know where to write.*", r"\1 est prêt mais ne sait pas où écrire : remplis DISCORD_ALERT_CHANNEL_ID"),
    (r"(.+) is ready, but no channel has the number.*", r"\1 est prêt, mais aucun salon n'a le numéro donné dans DISCORD_ALERT_CHANNEL_ID"),
    (r"(.+) can't see its channel.*", r"\1 ne voit pas son salon : invite-le sur le serveur et laisse-le y lire et écrire"),
    (r"(.+) writes in #(.*)", r"\1 écrit dans #\2"),
    (r"its node answers", "son nœud répond"),
    (r"its node doesn't answer \((.+?)\).*", r"son nœud ne répond pas (\1) : seules les commandes Solana du bot en ont besoin"),
]

_POWERS = {
    "create more tokens": "créer de nouveaux tokens", "block wallets": "bloquer des wallets",
    "stop all transfers": "arrêter tous les transferts", "change the tax": "changer la taxe",
}
_CLUES = {
    "served by the same transaction": "servis par la même transaction", "bought within the same second": "ont acheté à la même seconde",
    "sent tokens or money to each other": "se sont envoyé des tokens ou de l'argent", "funded by the same private wallet": "alimentés par le même wallet privé",
}


def _powers(found: re.Match[str]) -> str:
    listed = ", ".join(_POWERS.get(power, power) for power in found[2].split(", "))
    if found[1] == "owner":
        return f"son propriétaire peut {listed}"
    return f"son code permet de {listed}, et on ne sait pas qui peut le faire"


def _holders(found: re.Match[str]) -> str:
    whose = "les 10 plus gros wallets" if found[1].startswith("the") else "10 des wallets vus récemment"
    contracts = f", et des contrats (verrous ou autres pools) {found[3]} %" if found[3] else ""
    return f"{whose} détiennent {found[2]} % des tokens{contracts}"


def _clue(found: re.Match[str]) -> str:
    return f"{_CLUES[found[1]]}{(' ' + _more(found[2])) if found[2] else ''}"


def _more(text: str) -> str:
    return re.sub(r" and (\d+) more", r" et \1 autres", text)


_RULES: list[tuple[re.Pattern[str], _Wording]] = [
    (re.compile(pattern, re.DOTALL), wording)
    for pattern, wording in [
        (r"its (owner|code) can ((?:create|block|stop|change) .+?)(?:, and who may do it is unknown)?", _powers),
        (r"(the 10 largest wallets|10 wallets among those seen lately) hold (\d+)% of the supply(?:, contracts that may be lockers or other pools (\d+)%)?", _holders),
        (rf"({'|'.join(_CLUES)})(?: (\(.*\)))?", _clue),
        (r"(\d+) wallets early on the same tokens, far more often than by chance(.*)",
         lambda m: f"{m[1]} wallets présents tôt sur les mêmes tokens, bien plus souvent que par hasard{_more(m[2])}"),
        *_PHRASES,
    ]
]
_NAMED = re.compile(r"([^:\n]{1,60}): (.+)", re.DOTALL)


def french(text: str) -> str:
    known = _known(text)
    if known is None and (named := _NAMED.fullmatch(text)):  # "Ink: sampling recent trades"
        rest = _known(named[2])
        known = rest and f"{named[1]} : {rest}"
    return known or text


def _known(text: str) -> str | None:
    for pattern, wording in _RULES:
        found = pattern.fullmatch(text)
        if found:
            return found.expand(wording) if isinstance(wording, str) else wording(found)
    return None
