// Numbers, and the alerts told in French from their facts.
const number = (value, digits = 0) => value.toLocaleString("fr-FR", { minimumFractionDigits: digits, maximumFractionDigits: digits });

export const whole = (value) => number(value);
export const times = (value) => value == null ? "?" : `x${number(value, value >= 9.95 ? 0 : value >= 1 ? 1 : 2)}`;
export const percent = (value) => `${number(value * 100)} %`;
export const count = (n, one, many = `${one}s`) => `${number(n)} ${n > 1 ? many : one}`;
export const short = (address) => `${address.slice(0, 6)}…${address.slice(-4)}`;

export function dollars(value) {
  if (value == null) return "?";
  const size = Math.abs(value);
  for (const [unit, name] of [[1e9, "Md$"], [1e6, "M$"], [1e3, "k$"]]) {
    if (size >= unit) return `${number(value / unit, size / unit < 10 ? 1 : 0)} ${name}`;
  }
  return `${number(value, size >= 10 || !size ? 0 : 2)} $`;
}

export function price(value) {
  if (value == null) return "?";
  const digits = value > 0 ? Math.min(20, Math.max(2, 2 - Math.floor(Math.log10(value)))) : 0;
  return `${number(value, digits)} $`;
}

export function span(seconds) {
  const s = Math.max(0, seconds);
  if (s < 60) return `${Math.round(s)} s`;
  if (s < 3600) return `${Math.floor(s / 60)} min`;
  if (s < 72 * 3600) return `${number(s / 3600, s < 36000 ? 1 : 0)} h`;
  return `${Math.floor(s / 86400)} jours`;
}

export const clock = (at) => new Date(at * 1000).toLocaleTimeString("fr-FR", { hour: "2-digit", minute: "2-digit" });
export const day = (at) => new Date(at * 1000).toLocaleString("fr-FR", { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });

export const LABELS = {
  "BOT-LIKE": ["ressemble à un robot", ""],
  "SNIPER": ["sniper", ""],
  "POSSIBLE INSIDER": ["insider possible", "warn"],
  "POSSIBLE SIDE WALLET": ["wallet secondaire possible", ""],
  "HIGH-RISK REPEATED PATTERN": ["schéma à risque répété", "bad"],
};
export const CHECKS = {
  sales: "Vente", tax: "Taxe", owner: "Propriétaire", code: "Code", holders: "Détenteurs", liquidity: "Liquidité", withdrawal: "Retrait",
};
export const PARTS = {
  repeat: "Plusieurs trouvailles", precision: "Achète peu d'autres tokens", wins: "Taux de réussite", profit: "Profit", copy: "Facile à copier",
};

export const who = (person) => person.name || short(person.wallet);

export function verdict(safety) {
  if (!safety) return { level: "warning", text: "Pièges non vérifiés à temps : vérifie-le avant toute chose." };
  for (const [level, opening] of [["danger", "Danger"], ["warning", "Prudence"]]) {
    const found = safety.checks.filter((check) => check.level === level).map((check) => check.detail);
    if (found.length) return { level, text: `${opening} : ${found.join(" ; ")}.` };
  }
  return { level: "ok", text: "Aucun piège connu trouvé, ce qui n'est pas une garantie." };
}

export function record(person) {
  if (person.score == null) return "pas encore d'historique";
  const parts = [];
  if (person.runners) parts.push(`${count(person.runners, "runner")} trouvé${person.runners > 1 ? "s" : ""} tôt, le meilleur ${times(person.best)}`);
  if (person.wins + person.losses) parts.push(`${person.wins} gagnés et ${person.losses} perdus`);
  parts.push(`score ${Math.round(person.score)} sur 100`, ...person.labels.map((label) => (LABELS[label] || [label])[0]));
  return parts.join(", ");
}

const stillIn = (people) => people ? `${count(people, "personne suivie y est", "personnes suivies y sont")} encore.` : "Plus aucune personne suivie n'y est.";

// → { title, lines, verdict }
export function tell(item) {
  const f = item.facts;
  const place = `sur ${f.chain_name}`;
  switch (f.topic) {
    case "buy":
    case "convergence": {
      const buyer = f.wallets[0];
      const age = f.age == null ? "" : ` Token créé il y a ${span(f.age)}.`;
      const paid = f.value_usd == null ? "" : ` pour ${dollars(f.value_usd)}, à ${price(f.price_usd)} l'unité`;
      return {
        title: f.topic === "buy" ? `${who(buyer)} a acheté ${f.symbol} ${place}` : `${f.people} personnes sont sur ${f.symbol} ${place}`,
        lines: [`${f.topic === "buy" ? "Achat" : `Dernier achat, par ${who(buyer)},`}${paid}.${age}`,
          ...f.wallets.slice(0, 8).map((person) => f.wallets.length > 1 ? `${who(person)} : ${record(person)}` : `Son bilan : ${record(person)}`)],
        verdict: verdict(f.safety),
      };
    }
    case "exit":
      return {
        title: `${who(f.wallets[0])} quitte ${f.symbol} ${place}`,
        lines: [
          f.multiple == null ? "Vendu." : `Vendu à ${times(f.multiple)} son prix d'achat.`,
          ...(f.since_alert == null ? [] : [`Le prix est à ${times(f.since_alert)} celui de l'alerte.`]),
          stillIn(f.people),
        ],
      };
    case "climb":
      return {
        title: f.now < f.step / 2 ? `${f.symbol} est monté à x${f.step} depuis l'alerte puis retombé, ${place}` : `${f.symbol} a atteint x${f.step} depuis l'alerte, ${place}`,
        faded: f.now < f.step / 2,
        lines: [`Il est maintenant à ${times(f.now)}. ${stillIn(f.people)}`, "La plupart des tokens qui montent retombent, parfois à zéro."],
      };
    case "withdrawal":
      return { title: `La liquidité de ${f.symbol} a été retirée ${place}`, lines: ["Plus personne ne peut vendre : il ne vaut plus rien."] };
    case "arrival":
      return {
        title: `${f.wallets.length > 1 ? `${f.wallets.length} wallets suivis commencent` : `${who(f.wallets[0])} commence`} à utiliser ${f.chain_name}`,
        lines: ["Leurs achats y seront annoncés. Tu peux analyser cette chaîne depuis la page Explorer."],
      };
    case "round":
      return {
        title: `${count(f.runners, "runner")} trouvé${f.runners > 1 ? "s" : ""} sur ${count(f.chains.length, "chaîne")}`,
        lines: [f.chains.map((c) => `${c.chain_name} ${c.runners}`).join(", ") + ".", `${count(f.following, "personne suivie", "personnes suivies")}.`],
      };
    case "noise":
      return {
        title: `${who(f.wallets[0])} achète trop de tokens`,
        lines: [`${f.tokens} nouveaux en une heure : seuls ceux que d'autres achètent aussi seront annoncés.`],
      };
    case "start":
      return {
        title: `${f.chain_name}, ${Math.round(f.hours)} dernières heures : ${count(f.held.length, "token acheté et encore détenu", "tokens achetés et encore détenus")}`,
        lines: f.held.slice(0, 10).map((h) => `${h.symbol} : ${count(h.people, "personne")}, premier achat il y a ${span(item.at - h.since)}`),
      };
    default:
      return { title: item.title, lines: item.text.split("\n") };
  }
}
