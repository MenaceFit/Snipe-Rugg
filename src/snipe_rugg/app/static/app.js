import { soundings } from "./chart.js";
import { CHECKS, LABELS, PARTS, clock, count, day, dollars, percent, record, short, span, tell, times, verdict, whole } from "./words.js";

const KEY = document.querySelector("meta[name=key]").content;
const main = document.getElementById("main"), drawer = document.getElementById("drawer");
let state = null, feed = [], lastSeen = 0, page = "", chains = [], painted = {};

// Everything shown goes through here as text: token names are chosen by strangers.
function h(tag, attributes = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attributes || {})) {
    if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else if (key in node && key !== "list") node[key] = value;
    else if (value != null) node.setAttribute(key, value);
  }
  node.append(...children.flat(Infinity).filter((child) => child != null && child !== false));
  return node;
}

async function ask(path, body) {
  const options = { headers: { "X-Snipe-Rugg-Key": KEY } };
  if (body !== undefined) Object.assign(options, { method: "POST", body: JSON.stringify(body) });
  const response = await fetch(path, options);
  const answer = await response.json();
  if (!response.ok) throw new Error(answer.error);
  return answer;
}

let toastTimer;
function toast(text, wrong = false) {
  const box = document.getElementById("toast");
  box.textContent = text;
  box.classList.toggle("wrong", wrong);
  box.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { box.hidden = true; }, wrong ? 8000 : 3500);
}

// A button that waits for what it started, and tells what went wrong.
function action(text, work, attributes = {}) {
  const button = h("button", { type: "button", ...attributes }, text);
  button.addEventListener("click", () => run(button, work));
  return button;
}
async function run(button, work) {
  button.disabled = true;
  try { await work(); } catch (problem) { toast(problem.message, true); } finally { button.disabled = false; }
}

function table(headers, rows) {
  return h("div", { className: "scroll" }, h("table", {},
    h("thead", {}, h("tr", {}, headers.map(([text, numeric]) => h("th", { className: numeric ? "n" : "", scope: "col" }, text)))),
    h("tbody", {}, rows)));
}
const cell = (value, className = "") => h("td", { className }, value ?? "");
const links = (list) => list.map((l) => h("a", { href: l.url, target: "_blank", rel: "noreferrer" }, l.name));
const tags = (labels) => labels.map((label) => {
  const [text, tone] = LABELS[label] || [label, ""];
  return h("span", { className: `tag ${tone}` }, text);
});
const opener = (text, open) => h("button", { type: "button", className: "link", onclick: (e) => { e.stopPropagation(); open(); } }, text);
const line = (open, ...cells) => h("tr", { className: "open", onclick: open }, cells);

function copyable(address) {
  return h("span", { className: "row" }, h("span", { className: "address-text" }, address),
    action("Copier", async () => { await navigator.clipboard.writeText(address); toast("Adresse copiée"); }, { className: "small" }));
}

function chainField(name = "chain", value = "") {
  const list = h("datalist", { id: "chains" }, chains.map((c) => h("option", { value: c.key }, c.name)));
  return h("label", {}, "Chaîne", h("input", { name, value, list: "chains", required: true, placeholder: "ink", autocomplete: "off" }), list);
}

function form(submit, ...fields) {
  const node = h("form", { onsubmit: (event) => {
    event.preventDefault();
    run(event.submitter || node.querySelector("button"), () => submit(new FormData(node), node));
  } }, fields);
  return node;
}

// Redrawn only when what it shows changed, so that nothing moves under the pointer.
function redraw(id, value, build) {
  const box = document.getElementById(id), print = JSON.stringify(value);
  if (!box || painted[id] === print) return;
  painted[id] = print;
  box.replaceChildren(...[build()].flat().filter(Boolean));
}

// -- alerts --------------------------------------------------------------------------

function alertBox(item) {
  const told = tell(item), f = item.facts;
  const about = f.token ? [f.token, f.chain] : null;
  return h("article", { className: `alert ${item.strong && !told.faded ? "strong" : ""}` },
    h("h3", {}, told.title),
    told.verdict && told.verdict.level !== "ok" && h("p", { className: `verdict ${told.verdict.level}` }, told.verdict.text),
    told.lines.map((text) => h("p", {}, text)),
    told.verdict?.level === "ok" && h("p", { className: "soft" }, told.verdict.text),
    h("div", { className: "row" }, h("span", { className: "soft" }, clock(item.at)),
      item.links.map((l) => h("a", { href: l.url, target: "_blank", rel: "noreferrer" }, { Chart: "Graphique", Transaction: "Transaction", Token: "Explorateur", Wallet: "Wallet" }[l.name] || l.name)),
      about && h("a", { href: `#token/${about[1]}/${about[0]}` }, "Revérifier"),
      f.wallets?.length === 1 && opener("Voir le wallet", () => showWallet(f.wallets[0].wallet))));
}

function announce(items) {
  if (localStorage.getItem("notify") !== "yes" || !("Notification" in window) || Notification.permission !== "granted") return;
  for (const item of items.slice(-3)) {
    if (["start", "round", "noise"].includes(item.facts.topic)) continue;
    const told = tell(item);
    new Notification(told.title, { body: (told.verdict && told.verdict.level !== "ok" ? told.verdict.text : told.lines[0]) || "", icon: "/static/icon.svg" });
  }
}

// -- the drawer -------------------------------------------------------------------------

async function openDrawer(title, build) {
  const body = h("div", {}, h("p", { className: "soft" }, "Lecture en cours…"));
  drawer.replaceChildren(h("button", { type: "button", className: "close", onclick: () => drawer.close() }, "Fermer"), h("h1", {}, title), body);
  if (!drawer.open) drawer.showModal();
  try { body.replaceChildren(...(await build()).filter(Boolean)); } catch (problem) { body.replaceChildren(h("p", { className: "bad-text" }, problem.message)); }
}

function showRunner(r) {
  openDrawer(`${r.symbol} sur ${r.chain_name}`, async () => {
    const buyers = await ask(`/api/runner?chain=${encodeURIComponent(r.chain)}&token=${r.token}`);
    return [
      h("p", {}, `Monté à ${times(r.climb)} le ${day(r.peak_at)}. Il vaut encore ${percent(r.now_vs_peak)} de son sommet (${dollars(r.peak_value_usd)} au plus haut).`),
      copyable(r.token),
      h("p", { className: "row" }, links(r.links), h("a", { href: `#token/${r.chain}/${r.token}`, onclick: () => drawer.close() }, "Vérifier les pièges")),
      h("section", {}, h("h2", {}, `Premiers acheteurs${r.buyers > buyers.length ? `, les ${buyers.length} premiers sur ${whole(r.buyers)}` : ""}`),
        table([["Rang", 1], ["Wallet"], ["Après le 1er échange", 1], ["Payé", 1], ["Hausse depuis son prix", 1], [""]], buyers.map((b) => h("tr", {},
          cell(b.rank, "n"), cell(opener(b.name || short(b.wallet), () => showWallet(b.wallet))), cell(span(b.after), "n"), cell(dollars(b.cost_usd), "n"),
          cell(times(b.climb), "n"), cell(b.followed ? "suivi" : ""))))),
    ];
  });
}

function showWallet(address) {
  openDrawer(short(address), async () => {
    const [w, followed] = await Promise.all([ask(`/api/wallet/${address}`), ask("/api/followed")]);
    const mine = followed.find((f) => f.wallet === address);
    const places = h("div", {}, action("Où est-il actif ?", async () => {
      const found = await ask(`/api/wallet/${address}/places`);
      places.replaceChildren(found.length
        ? h("p", {}, found.slice(0, 20).map((p) => `${p.name} (${count(p.transactions, "transaction")})`).join(", "))
        : h("p", {}, "Aucune transaction sur les chaînes qui ont répondu."));
    }));
    const follow = mine
      ? action("Ne plus suivre", async () => { await ask("/api/unfollow", { address }); toast("Wallet retiré du suivi"); showWallet(address); refresh(); })
      : action("Suivre", async () => { await ask("/api/follow", { address }); toast("Wallet suivi"); showWallet(address); refresh(); }, { className: "main" });
    const top = [copyable(address), h("p", { className: "row" }, follow)];
    if (!w) return [...top, h("p", {}, "Aucune analyse n'a encore rencontré ce wallet."), places];
    return [
      ...top,
      h("p", {}, w.name && `${w.name}. `, `Score ${Math.round(w.score)} sur 100. `, w.too_busy ? "Il échange trop pour être lu en entier, ou pour être une personne." :
        w.wins + w.losses ? `${w.wins} gagnés et ${w.losses} perdus, sur ${count(w.bought, "token acheté", "tokens achetés")}. Profit ${dollars(w.profit_usd)}.` : "Aucun achat vu du début à la fin."),
      h("p", {}, tags(w.labels)), w.reasons.map((reason) => h("p", { className: "soft" }, reason)),
      h("section", {}, h("h2", {}, "Runners achetés tôt"),
        table([["Token"], ["Chaîne"], ["Rang", 1], ["Hausse", 1], ["Pour qui le copie", 1], ["Payé", 1], ["Quand"]], w.hits.map((hit) => h("tr", {},
          cell(hit.links[0] ? h("a", { href: hit.links[0].url, target: "_blank", rel: "noreferrer" }, hit.symbol) : hit.symbol), cell(hit.chain), cell(hit.rank, "n"),
          cell(times(hit.climb), "n"), cell(times(hit.copied), "n"), cell(dollars(hit.cost_usd), "n"), cell(day(hit.bought_at)))))),
      Object.keys(w.parts).length > 0 && h("section", {}, h("h2", {}, "D'où vient son score"),
        h("dl", { className: "checks" }, Object.entries(w.parts).map(([part, value]) => [h("dt", {}, PARTS[part] || part), h("dd", {}, percent(value))]))),
      w.linked_wallets.length > 0 && h("section", {}, h("h2", {}, `Probablement la même personne (${w.linked})`),
        h("p", {}, w.linked_wallets.map((other) => [opener(short(other), () => showWallet(other)), " "]))),
      h("section", {}, h("h2", {}, "Chaînes utilisées"), places),
    ].flat();
  });
}

// -- pages ---------------------------------------------------------------------------------

const PAGES = {
  radar: {
    async open() {
      const runners = await ask("/api/runners");
      return [
        h("header", { className: "head", id: "status" }),
        h("section", {}, h("h2", {}, "Runners trouvés"), runners.length
          ? [soundings(runners, showRunner), h("p", { className: "legend" }, h("span", {}, h("i"), "tient au moins la moitié de son sommet"), h("span", {}, h("i", { className: "fallen" }), "retombé depuis"), h("span", {}, "De bas en haut : hausse depuis le lancement"))]
          : h("p", { className: "soft" }, "Aucun pour l'instant. Démarre le radar, ou analyse une chaîne précise depuis la page Explorer.")),
        h("div", { className: "two" },
          h("section", {}, h("h2", {}, "Dernières alertes"), h("div", { id: "latest" })),
          h("section", {}, h("h2", {}, "Journal"), h("ol", { className: "log", id: "log" }))),
      ];
    },
    tick() {
      const { running, counts, since } = state;
      redraw("status", [running, counts, since && Math.floor((state.now - since) / 60)], () => [
        h("div", {}, h("h1", {}, running ? "Le radar surveille" : "Le radar est arrêté"),
          h("p", { className: "soft" }, running
            ? `Depuis ${span(state.now - since)}. ${count(counts.chains, "chaîne analysée", "chaînes analysées")}, ${count(counts.followed, "wallet suivi", "wallets suivis")}.`
            : counts.chains ? `${count(counts.chains, "chaîne analysée", "chaînes analysées")} et ${count(counts.followed, "wallet suivi", "wallets suivis")} en mémoire. Rien n'est surveillé tant qu'il est arrêté.`
              : "Démarre-le : il cherche les chaînes qui bougent, trouve les runners, choisit les meilleurs wallets et te prévient quand ils achètent. La première recherche prend 15 à 60 minutes.")),
        action(running ? "Arrêter le radar" : "Démarrer le radar", async () => { await ask("/api/radar", { on: !running }); await refresh(); }, { className: running ? "big" : "main big" }),
      ]);
      redraw("latest", feed.slice(-4).map((i) => i.id), () => feed.length
        ? feed.slice(-4).reverse().map(alertBox) : h("p", { className: "soft" }, "Les achats des wallets suivis s'afficheront ici."));
      redraw("log", state.news.slice(-12), () => state.news.length
        ? state.news.slice(-12).map((n) => h("li", {}, h("time", {}, clock(n.at)), h("span", {}, n.text))) : h("p", { className: "soft" }, "Ce que fait le radar s'écrira ici."));
    },
  },

  alertes: {
    async open() {
      const { results, tokens } = await ask("/api/outcomes");
      const box = h("input", { type: "checkbox", checked: localStorage.getItem("notify") === "yes", onchange: async () => {
        if (box.checked && (!("Notification" in window) || await Notification.requestPermission() !== "granted")) {
          box.checked = false;
          toast("Ce navigateur refuse les notifications : autorise-les pour cette page.", true);
        }
        localStorage.setItem("notify", box.checked ? "yes" : "no");
      } });
      const kinds = { buy: "Un wallet achète", convergence: "Plusieurs d'accord" };
      const mark = (r, name) => r.median[name] == null ? "–" : times(r.median[name]);
      return [
        h("header", { className: "head" }, h("div", {}, h("h1", {}, "Alertes"), h("p", { className: "soft" }, "Des pistes à vérifier, pas des ordres d'achat.")),
          h("label", { className: "check" }, box, "Me prévenir aussi par une notification de l'ordinateur")),
        h("div", { id: "feed" }),
        h("section", {}, h("h2", {}, "Ce que les alertes ont donné"), results.length ? [
          table([["Alerte"], ["Tokens", 1], ["Après 15 min", 1], ["1 h", 1], ["6 h", 1], ["24 h", 1], ["Meilleur", 1], ["Ont fait x2", 1], ["x5", 1], ["Perdu la moitié", 1], ["Liquidité retirée", 1]],
            results.map((r) => h("tr", {}, cell(kinds[r.kind] || r.kind), cell(r.tokens, "n"), ["15m", "1h", "6h", "24h"].map((m) => cell(mark(r, m), "n")),
              cell(times(r.best), "n"), cell(percent(r.x2), "n"), cell(percent(r.x5), "n"), cell(percent(r.lost_half), "n"), cell(percent(r.withdrawn), "n")))),
          h("p", { className: "soft" }, "Prix du token médian par rapport à celui de l'alerte. Frais et glissement non compris. En dessous de 20 tokens, c'est trop peu pour conclure."),
        ] : h("p", { className: "soft" }, "Les premiers résultats arrivent 15 minutes après une alerte, radar allumé.")),
        tokens.length > 0 && h("section", {}, h("h2", {}, "Tokens annoncés"),
          table([["Token"], ["Chaîne"], ["Annoncé"], ["Personnes", 1], ["Maintenant", 1], ["Au plus haut", 1], [""]], tokens.map((t) => h("tr", {},
            cell(h("strong", {}, t.symbol)), cell(t.chain_name), cell(day(t.at)), cell(t.people, "n"),
            cell(t.withdrawn ? "liquidité retirée" : times(t.last), `n ${t.withdrawn || t.last <= 0.5 ? "bad-text" : t.last >= 2 ? "good" : ""}`), cell(times(t.peak), "n"), cell(h("span", { className: "row" }, links(t.links))))))),
      ];
    },
    tick() {
      lastSeen = feed.at(-1)?.id || 0;
      redraw("feed", feed.map((i) => i.id), () => feed.length ? [...feed].reverse().map(alertBox)
        : h("p", {}, state.running ? "Le radar surveille. La première alerte s'affichera ici." : "Aucune alerte depuis l'ouverture. Démarre le radar pour en recevoir."));
    },
  },

  runners: {
    async open() {
      const runners = await ask("/api/runners");
      const rows = h("div");
      const pick = h("select", { onchange: () => fill() }, h("option", { value: "" }, "Toutes les chaînes"),
        [...new Map(runners.map((r) => [r.chain, r.chain_name]))].map(([key, name]) => h("option", { value: key }, name)));
      const order = h("select", { onchange: () => fill() }, h("option", { value: "climb" }, "Plus forte hausse"), h("option", { value: "peak_at" }, "Sommet le plus récent"), h("option", { value: "buyers" }, "Plus d'acheteurs"));
      const fill = () => rows.replaceChildren(table(
        [["Token"], ["Chaîne"], ["Hausse", 1], ["Reste du sommet", 1], ["Créé"], ["Valeur au plus haut", 1], ["Acheteurs", 1], [""]],
        runners.filter((r) => !pick.value || r.chain === pick.value).sort((a, b) => b[order.value] - a[order.value]).map((r) => line(() => showRunner(r),
          cell(opener(r.symbol, () => showRunner(r))), cell(r.chain_name), cell(h("strong", {}, times(r.climb)), "n"), cell(percent(r.now_vs_peak), "n"),
          cell(r.born_at ? `il y a ${span(Date.now() / 1000 - r.born_at)}` : "ancien"), cell(dollars(r.peak_value_usd), "n"), cell(whole(r.buyers), "n"),
          cell(h("span", { className: "row", onclick: (e) => e.stopPropagation() }, links(r.links)))))));
      fill();
      return [h("h1", {}, "Runners"), h("p", { className: "soft" }, "Les tokens qui se sont multipliés. Ouvre-en un pour voir qui l'a acheté tôt."),
        runners.length ? [h("div", { className: "row" }, h("label", {}, "Chaîne", pick), h("label", {}, "Trier par", order)), h("section", {}, rows)]
          : h("p", {}, "Aucun runner en mémoire. Démarre le radar ou analyse une chaîne depuis la page Explorer.")].flat();
    },
  },

  wallets: {
    async open() {
      const [people, followed] = await Promise.all([ask("/api/wallets"), ask("/api/followed")]);
      const again = () => show();
      const known = new Set(people.map((p) => p.wallet));
      const others = followed.filter((f) => !known.has(f.wallet));
      const toggle = (wallet, on) => action(on ? "Ne plus suivre" : "Suivre", async () => { await ask(on ? "/api/unfollow" : "/api/follow", { address: wallet }); await again(); }, { className: "small" });
      return [
        h("h1", {}, "Wallets"), h("p", { className: "soft" }, "Ceux qui achètent les runners tôt, plusieurs fois. Une ligne par personne : ses autres wallets sont seulement comptés."),
        h("div", { className: "row" },
          form(async (data) => { await ask("/api/follow", { address: data.get("address"), name: data.get("name") }); toast("Wallet suivi"); await again(); },
            h("div", { className: "row" }, h("label", {}, "Adresse à suivre", h("input", { name: "address", className: "address", placeholder: "0x…", required: true, autocomplete: "off", spellcheck: false })),
              h("label", {}, "Nom, facultatif", h("input", { name: "name", maxLength: 64 })), h("button", {}, "Suivre"))),
          people.length > 0 && action("Suivre les meilleurs", async () => { const done = await ask("/api/follow", { top: (await ask("/api/settings")).follow }); toast(`${count(done.wallets.length, "personne suivie", "personnes suivies")}, avec leurs autres wallets`); await again(); }, { className: "main" })),
        h("section", {}, people.length ? table([["Wallet"], ["Score", 1], ["Runners", 1], ["Meilleur", 1], ["Gagnés / perdus", 1], ["Profit", 1], ["Chaînes"], ["Remarques"], [""]],
          people.map((p) => line(() => showWallet(p.wallet), cell(opener(p.name || short(p.wallet), () => showWallet(p.wallet))), cell(h("strong", {}, String(Math.round(p.score))), "n"),
            cell(p.runners, "n"), cell(times(p.best), "n"), cell(`${p.wins} / ${p.losses}`, "n"), cell(dollars(p.profit_usd), `n ${p.profit_usd < 0 ? "bad-text" : ""}`), cell(p.chains.slice(0, 3).join(", ")),
            h("td", { className: "wrap" }, p.linked > 0 && h("span", { className: "tag" }, `+${count(p.linked, "wallet lié", "wallets liés")}`), tags(p.labels.filter((l) => l !== "POSSIBLE SIDE WALLET"))),
            h("td", { onclick: (e) => e.stopPropagation() }, toggle(p.wallet, p.followed)))))
          : h("p", {}, "Aucun wallet trouvé pour l'instant. Tu peux déjà en suivre un dont tu connais l'adresse.")),
        others.length > 0 && h("section", {}, h("h2", {}, `Aussi suivis (${others.length})`),
          table([["Wallet"], ["Choisi"], ["Depuis"], [""]], others.map((f) => h("tr", {}, cell(opener(f.name || short(f.wallet), () => showWallet(f.wallet))),
            cell(f.manual ? "par toi" : "lié à un des meilleurs"), cell(day(f.added_at)), cell(toggle(f.wallet, true)))))),
      ];
    },
  },

  explorer: {
    async open() {
      chains = await ask("/api/chains");
      const majors = h("input", { type: "checkbox" });
      const start = (body) => async () => { await ask("/api/job", body()); await refresh(); };
      const chosen = form(async (data, node) => { await ask("/api/job", { kind: node.dataset.kind || "scan", chain: data.get("chain") }); await refresh(); },
        h("div", { className: "row" }, chainField(),
          h("button", { className: "main", onclick: () => { chosen.dataset.kind = "scan"; } }, "Trouver ses runners"),
          h("button", { onclick: () => { chosen.dataset.kind = "validate"; } }, "Tester à l'aveugle")));
      const scanned = chains.filter((c) => c.scanned_at).sort((a, b) => b.scanned_at - a.scanned_at);
      return [
        h("h1", {}, "Explorer"), h("p", { className: "soft" }, `${chains.length} chaînes connues. Une chaîne absente de la liste se donne par l'adresse d'un de ses nœuds (https://…).`),
        h("section", {}, h("h2", {}, "Quelles chaînes bougent ?"), h("div", { className: "row" }, action("Chercher les chaînes actives", start(() => ({ kind: "hot", majors: majors.checked })), { className: "main" }),
          h("label", { className: "check" }, majors, "Avec les grandes (Ethereum, Base, BSC…)"))),
        h("section", {}, h("h2", {}, "Étudier une chaîne"), chosen,
          h("p", { className: "soft" }, "Le test à l'aveugle choisit les wallets avec ce qui était connu il y a 36 heures, puis regarde si les suivre aurait payé. Compte 5 à 15 minutes.")),
        h("section", { id: "job" }),
        scanned.length > 0 && h("section", {}, h("h2", {}, "Déjà analysées"), h("p", {}, scanned.map((c) => `${c.name} il y a ${span(Date.now() / 1000 - c.scanned_at)}`).join(", "))),
      ];
    },
    tick() { redraw("job", state.job, () => state.job ? jobView(state.job) : []); },
  },

  token: {
    async open([chain = "", address = ""]) {
      if (!chains.length) chains = await ask("/api/chains");
      const result = h("section");
      const check = async (body) => {
        result.replaceChildren(h("p", { className: "soft" }, "Vérification en cours, quelques secondes…"));
        try { result.replaceChildren(safetyView(await ask("/api/token", body))); } catch (problem) { result.replaceChildren(h("p", { className: "bad-text" }, problem.message)); }
      };
      if (address) check({ chain, address });
      return [
        h("h1", {}, "Vérifier un token"), h("p", { className: "soft" }, "Cherche les pièges connus avant un achat. Aucun résultat ne veut dire que le token est sûr."),
        form((data) => check({ chain: data.get("chain"), address: data.get("address") }), h("div", { className: "row" }, chainField("chain", chain),
          h("label", {}, "Adresse du token", h("input", { name: "address", className: "address", value: address, placeholder: "0x…", required: true, autocomplete: "off", spellcheck: false })), h("button", { className: "main" }, "Vérifier"))),
        result,
      ];
    },
  },

  reglages: {
    async open() {
      const s = await ask("/api/settings");
      const box = (name, text) => h("label", { className: "check" }, h("input", { type: "checkbox", name, checked: s[name] }), text);
      const amount = (name, text, min, max) => h("label", {}, text, h("input", { type: "number", name, className: "number", value: s[name], min, max, step: "any", required: true }));
      const checks = h("div");
      return [
        h("h1", {}, "Réglages"),
        h("section", {}, h("h2", {}, "Alertes sur Discord"),
          h("p", {}, s.webhook_set ? "Un webhook est réglé : les alertes partent aussi vers Discord." : "Dans Discord : Modifier le salon, Intégrations, Webhooks, Nouveau webhook, Copier l'URL. Puis colle-la ici."),
          form(async (data, node) => { await ask("/api/settings", { webhook: data.get("webhook") }); toast("Webhook enregistré"); await show(); },
            h("div", { className: "row" }, h("label", {}, s.webhook_set ? "Remplacer par" : "Adresse du webhook", h("input", { name: "webhook", className: "address", type: "password", autocomplete: "off", required: true })), h("button", {}, "Enregistrer"),
              s.webhook_set && action("Envoyer un essai", async () => { const { name } = await ask("/api/webhook/test", {}); toast(`Message envoyé par « ${name} »`); }),
              s.webhook_set && action("Retirer", async () => { await ask("/api/settings", { webhook: "" }); toast("Webhook retiré"); await show(); })))),
        h("section", {}, h("h2", {}, "Radar"), form(async (data, node) => {
          await ask("/api/settings", { follow: Number(data.get("follow")), chains: Number(data.get("chains")), every_hours: Number(data.get("every_hours")), search: data.has("search"), only_agreed: data.has("only_agreed"), majors: data.has("majors") });
          toast("Réglages enregistrés");
        }, h("div", { className: "form" },
          h("div", { className: "row" }, amount("follow", "Personnes à suivre", 1, 200), amount("chains", "Chaînes par recherche", 1, 50), amount("every_hours", "Heures entre deux recherches", 1, 168)),
          box("search", "Chercher seul de nouvelles chaînes et choisir les wallets à suivre"),
          box("only_agreed", "N'alerter que si plusieurs personnes suivies achètent le même token : moins d'alertes, plus fortes"),
          box("majors", "Suivre aussi les wallets sur Ethereum, Base, Arbitrum…"),
          h("button", { className: "main" }, "Enregistrer")))),
        h("section", {}, h("h2", {}, "Diagnostic"), checks, action("Vérifier que tout marche", async () => {
          const found = await ask("/api/doctor");
          checks.replaceChildren(h("dl", { className: "checks" }, found.map((c) => [h("dt", {}, c.name), h("dd", { className: c.ok ? "ok" : c.ok === false ? "danger" : "unknown" }, `${c.ok === false ? "Problème : " : ""}${c.text}`)]).flat()));
        })),
      ];
    },
  },
};

function safetyView(v) {
  const word = verdict(v);
  const levels = { ok: "Bon signe", unknown: "Inconnu", warning: "Prudence", danger: "Danger" };
  return h("div", {}, h("h2", {}, `${v.symbol} sur ${v.chain_name}`), h("p", {}, h("span", { className: `verdict ${word.level}` }, word.text)), copyable(v.token), h("p", { className: "row" }, links(v.links)),
    h("dl", { className: "checks" }, v.checks.map((c) => [h("dt", {}, CHECKS[c.name] || c.name), h("dd", { className: c.level }, `${levels[c.level]} : ${c.detail}`)]).flat()));
}

function jobView(job) {
  const what = { hot: "Recherche des chaînes actives", scan: `Analyse de ${job.chain}`, validate: `Test à l'aveugle sur ${job.chain}` }[job.kind];
  const busy = job.state === "waiting" || job.state === "running";
  const status = { waiting: "Attend que la recherche du radar se termine.", running: `En cours depuis ${span(state.now - job.started)}.`, cancelled: "Arrêtée.", failed: job.error, done: "" }[job.state];
  return [h("h2", {}, what), status && h("p", { className: job.state === "failed" ? "bad-text" : "soft" }, status),
    busy && h("ol", { className: "log" }, job.steps.slice(-6).map((s) => h("li", {}, h("time", {}, clock(s.at)), h("span", {}, s.text)))),
    busy && action("Arrêter", async () => { await ask("/api/job/cancel", {}); await refresh(); }),
    job.result && { hot: hotView, scan: scanView, validate: blindView }[job.kind](job.result)].flat();
}

function hotView(found) {
  if (!found.heats.length) return [h("p", {}, "Aucune chaîne n'a pu être lue.")];
  return [table([["Chaîne"], ["Échanges par heure", 1], ["Tendance", 1], ["Volume par jour", 1], ["Nouveaux tokens", 1], ["Décollent", 1], ["Par exemple"], [""]], found.heats.map((c) => h("tr", {},
    cell(h("strong", {}, c.name)), cell(whole(c.swaps_per_hour), "n"), cell(times(c.momentum), "n"), cell(dollars(c.usd_per_day), "n"), cell(c.new_tokens ?? "?", "n"), cell(c.taking_off, "n"),
    cell(c.movers.map((m) => `${m.symbol} ${times(m.climb)}`).join(", ")), cell(action("Trouver ses runners", async () => { await ask("/api/job", { kind: "scan", chain: c.chain }); await refresh(); }, { className: "small" }))))),
  h("p", { className: "soft" }, `Estimations sur deux jours, par échantillons. ${found.silent} chaînes sans échange, ${found.unreachable} sans réponse.`)];
}

function scanView(s) {
  return [
    h("p", {}, s.runners ? `${count(s.runners, "runner trouvé", "runners trouvés")} sur ${Math.round(s.days)} jours : ${s.best.map((b) => `${b.symbol} ${times(b.climb)}`).join(", ")}. ${count(s.early_buyers, "acheteur précoce", "acheteurs précoces")}.` : `Aucun runner sur les ${Math.round(s.days)} derniers jours.`),
    s.withdrawn_count > 0 && h("p", { className: "soft" }, `Écartés car leur liquidité a été retirée : ${s.withdrawn.map((b) => `${b.symbol} ${times(b.climb)}`).join(", ")}${s.withdrawn_count > s.withdrawn.length ? "…" : "."}`),
    s.records_missing && h("p", { className: "bad-text" }, "L'historique complet des wallets n'a pas pu être lu : relance l'analyse plus tard."),
    s.runners > 0 && h("p", { className: "row" }, h("a", { href: "#runners" }, "Voir les runners"), h("a", { href: "#wallets" }, "Voir leurs acheteurs")),
  ];
}

function blindView(v) {
  if (!v.chosen.results) return [h("p", {}, "Rien à mesurer : aucun wallet à choisir, ou aucun achat suivi depuis. Cela ne prouve rien.")];
  const row = (name, g) => g.results && h("tr", {}, cell(name), cell(g.wallets, "n"), cell(g.results.tokens, "n"), cell(times(g.results.best), "n"), cell(g.results.median["24h"] == null ? "–" : times(g.results.median["24h"]), "n"),
    cell(percent(g.results.x2), "n"), cell(percent(g.results.lost_half), "n"), cell(percent(g.results.withdrawn), "n"));
  const few = v.chosen.results.tokens < 20 ? ` ${count(v.chosen.results.tokens, "token")}, c'est trop peu pour conclure.` : "";
  const luck = v.luck == null ? "" : v.luck <= 0.05 ? `Des gens tirés au hasard font aussi bien ${v.luck < 0.01 ? "moins de 1 %" : percent(v.luck)} du temps : ce n'est sans doute pas de la chance.`
    : `Des gens tirés au hasard font aussi bien ${percent(v.luck)} du temps : cela ne prouve rien.`;
  return [table([["Wallets"], ["Combien", 1], ["Tokens", 1], ["Meilleur prix", 1], ["Prix après 24 h", 1], ["Ont fait x2", 1], ["Perdu la moitié", 1], ["Liquidité retirée", 1]], [row("Choisis", v.chosen), row("Autres, au hasard", v.others)].filter(Boolean)),
    h("p", {}, luck + few), h("p", { className: "soft" }, "Prix médians, comparés à ceux obtenus 30 secondes après le wallet. Le meilleur prix n'est que pour qui a vendu à ce moment-là. Frais non compris.")];
}

// -- the whole ----------------------------------------------------------------------------------

async function show() {
  const [name, ...rest] = decodeURIComponent(location.hash.slice(1)).split("/");
  page = name in PAGES ? name : "radar";
  document.querySelectorAll(".rail a").forEach((a) => {
    if (a.hash === `#${page}`) a.setAttribute("aria-current", "page"); else a.removeAttribute("aria-current");
  });
  const wanted = page + rest.join("/");
  show.wanted = wanted;
  let content;
  try { content = await PAGES[page].open(rest); } catch (problem) { content = [h("p", { className: "bad-text" }, problem.message)]; }
  if (show.wanted !== wanted) return;  // somebody went elsewhere meanwhile
  painted = {};
  main.replaceChildren(...content.flat().filter(Boolean));
  if (state) PAGES[page].tick?.();
}

let known = null;
async function refresh() {
  const after = feed.at(-1)?.id || 0;
  try {
    const latest = await ask(`/api/state?after=${after}`);
    document.getElementById("lost").hidden = true;
    const fresh = latest.feed.filter((item) => item.id > (feed.at(-1)?.id || 0));
    if (state === null) lastSeen = latest.feed.at(-1)?.id || 0; else announce(fresh);
    feed = [...feed, ...fresh].slice(-300);
    state = latest;
    const print = `${latest.counts.chains}/${latest.counts.followed}/${latest.job?.state}`;
    if (known !== null && known !== print && page === "radar") await show();  // new runners to draw
    known = print;
    PAGES[page]?.tick?.();
  } catch {
    document.getElementById("lost").hidden = false;
  }
  const unread = feed.filter((item) => item.id > lastSeen).length, badge = document.getElementById("unread");
  badge.hidden = !unread || page === "alertes";
  badge.textContent = unread;
  document.title = unread && page !== "alertes" ? `(${unread}) Snipe-Rugg` : "Snipe-Rugg";
}

document.getElementById("quit").addEventListener("click", async (event) => {
  if (!confirm("Quitter arrête le radar et les alertes. Ce qui a été trouvé est conservé.")) return;
  await run(event.target, () => ask("/api/quit", {}));
  clearInterval(timer);
  document.body.replaceChildren(h("main", {}, h("h1", {}, "Snipe-Rugg est arrêté"), h("p", {}, "Tu peux fermer cette fenêtre. Pour le relancer : Snipe-Rugg.bat.")));
});
drawer.addEventListener("click", (event) => { if (event.target === drawer) drawer.close(); });
window.addEventListener("hashchange", () => { if (drawer.open) drawer.close(); main.focus(); show(); });
await show();
await refresh();
const timer = setInterval(refresh, 2000);
