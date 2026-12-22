# Snipe-Rugg

Trouve les **runners** (tokens qui se multiplient après leur lancement) sur les blockchains
peu connues, repère **qui les achète tôt, plusieurs fois**, suit ces wallets en direct et
prévient quand ils achètent.

- 212 chaînes EVM connues d'avance (Robinhood Chain, Ink, Elysium, Monad, Abstract…), et
  n'importe quelle autre à partir de l'adresse d'un de ses nœuds.
- Aucune clé d'API, aucun compte, aucune configuration : tout est lu sur les nœuds publics.
- Terminal, webhook Discord ou bot Discord complet. Solana est géré par le bot.
- Le programme **observe seulement**. Il n'achète rien et ne demande jamais de clé privée.

## Installer

Il faut Python 3.12 ou plus récent.

```bash
python -m venv .venv
.venv/bin/pip install .          # Windows : .venv\Scripts\pip install .
.venv/bin/snipe-rugg doctor      # Windows : .venv\Scripts\snipe-rugg doctor
```

`doctor` vérifie que la mémoire, les nœuds et Discord répondent.

## Utiliser

Le plus simple, tout automatique :

```bash
snipe-rugg run
```

Il classe les chaînes qui bougent, analyse les plus chaudes, choisit les meilleurs wallets,
les suit et recommence toutes les 8 heures. Pour recevoir les alertes sur Discord sans créer
de bot, copie `.env.example` sous le nom `.env` et remplis `DISCORD_WEBHOOK_URL`.

Étape par étape :

| Commande | Ce qu'elle fait | Durée constatée |
|---|---|---|
| `snipe-rugg hot` | quelles petites chaînes bougent en ce moment | environ 2 min |
| `snipe-rugg scan ink` | les runners des 3 derniers jours et leurs premiers acheteurs | 2 à 10 min |
| `snipe-rugg wallets` / `runners` | ce qui a été trouvé, toutes chaînes confondues | immédiat |
| `snipe-rugg wallet 0x…` | tout sur un wallet, et les chaînes qu'il utilise | quelques secondes |
| `snipe-rugg follow --top 10` | suivre les meilleurs (ou `follow 0x… nom`) | immédiat |
| `snipe-rugg watch` | annoncer en direct ce qu'ils achètent | en continu |
| `snipe-rugg token ink 0x…` | chercher les pièges d'un token avant d'acheter | quelques secondes |
| `snipe-rugg outcomes` | ce que sont devenus les tokens annoncés | immédiat |
| `snipe-rugg validate ink` | aurait-il été rentable de suivre ces wallets ? | 5 à 15 min |
| `snipe-rugg chains --refresh` | redécouvrir les chaînes et leurs nœuds | quelques minutes |

Une chaîne trop récente pour la liste : `snipe-rugg scan https://adresse-de-son-noeud`.

### Bot Discord

Remplis `DISCORD_TOKEN` et `DISCORD_ALERT_CHANNEL_ID` dans `.env`, puis `snipe-rugg bot`.
Il répond à `/radar` (les commandes ci-dessus) et, pour Solana, à `/wallet`, `/watchlist`,
`/token trending`, `/token traders`, `/dev`, `/strategy` et `/backtest`.

Avec Docker : `docker compose up --build`.

## Lire les résultats

- **score** (sur 100) : trouvailles répétées, sélectivité, taux de réussite réel, profit, et
  ce qu'aurait gagné quelqu'un qui le copie avec 30 secondes de retard.
- **+3 linked** : d'autres wallets très probablement tenus par la même personne. Ils comptent
  pour une seule.
- **POSSIBLE INSIDER**, **POSSIBLE SIDE WALLET** : des indices, jamais une preuve.
- **HIGH-RISK REPEATED PATTERN** : souvent présent tôt sur des tokens dont la liquidité a
  ensuite été retirée. Jamais suivi automatiquement.
- **Left out, their liquidity was withdrawn** : ils ont monté, puis quelqu'un a vidé le pool.
  Plus personne ne peut vendre : ce ne sont pas des trouvailles.
- **No known trap found** ne veut pas dire « sûr ». Le programme ne dit jamais qu'un token l'est.

## Est-ce que ça marche ?

**Rien ne le prouve pour l'instant.** Le programme sait se tester à l'aveugle : il choisit les
wallets avec ce qui était connu 36 heures plus tôt, puis regarde ce qu'auraient donné leurs achats
au prix obtenu 30 secondes après eux, comparé à d'autres acheteurs précoces tirés au hasard.
Mesures du 22 décembre 2026 :

| Chaîne | Groupe | Tokens | Sommet médian | Prix médian après 24 h | Ont touché x2 | Liquidité retirée |
|---|---|---|---|---|---|---|
| Ink | choisis | 43 | x1,1 | x0,73 | 9 % | 5 % |
| Ink | autres | 61 | x1,1 | x0,81 | 11 % | 5 % |
| Robinhood | choisis | 4 | x11 | x0,05 | 75 % | 50 % |
| Robinhood | autres | 76 | x1,5 | x0,57 | 42 % | 4 % |

Sur Ink, aucun avantage. Sur Robinhood, les wallets choisis trouvent des tokens qui montent bien
plus haut, mais qui finissent presque à zéro : tout dépend du moment de la vente, et quatre tokens
sont trop peu pour conclure. Considère les alertes comme des pistes à vérifier, pas comme des ordres d'achat.

Refais ce test toi-même avec `snipe-rugg validate <chaîne>` avant de risquer quoi que ce soit.

## Limites connues

- **BSC** ne peut pas être analysée gratuitement : aucun de ses nœuds publics testés n'accepte
  les recherches nécessaires. Tu peux ajouter un nœud payant avec `scan https://…`.
- Les nœuds gratuits limitent les demandes. Une dizaine de chaînes sur 206 ne répondent pas à
  temps à un instant donné ; ce ne sont pas toujours les mêmes.
- Les chaînes sont lues par échantillons : un runner très bref peut passer inaperçu.
- Un virement direct en monnaie native (ETH…) ne laisse pas d'événement sur EVM : certains liens
  entre wallets restent invisibles.
- Le retrait de liquidité est détecté après coup. Il ne peut pas être prédit.
- Frais et glissement de prix ne sont pas déduits des résultats.

## Pour les développeurs

```bash
pip install -e ".[dev]"
pytest -q && ruff check src tests && mypy src
```

Les tests n'utilisent pas Internet. Voir [l'architecture](docs/ARCHITECTURE.md),
[l'historique](docs/ROADMAP.md) et [les sources de données](docs/API_MATRIX.md).
