/* Chats with lane's agents, for any web page. No dependencies, no build.

   <script type="module" src="/lane/lane.js"></script>
   <lane-chat src="/lane"></lane-chat>                    the whole interface; give it a height with CSS

   import { Lane } from "/lane/lane.js"                   or your own interface
   const chat = await new Lane("/lane").chat()            chat(id) goes on with an earlier one
   for await (const block of chat.send("Hello")) …        each block when it is new or has changed
   const answer = await chat.send("And in short?")        or only the last text

   What agents write is not to be trusted: it becomes text nodes here, never HTML, and only http(s) and mailto links. */

// -- the client ---------------------------------------------------------------------------------------------------------

const page = globalThis.document;

export class LaneError extends Error {
  constructor(message, status, kind) {
    super(message);
    Object.assign(this, { name: "LaneError", status, kind });
  }
}

export class Lane {
  /** url: where lane is mounted. token: if lane was started with one. headers: sent with each request. */
  constructor(url = "/lane", { token, headers } = {}) {
    this.url = new URL(String(url).replace(/\/*$/, "/"), page?.baseURI).href;
    this.headers = { ...headers, ...(token ? { Authorization: `Bearer ${token}` } : {}) };
  }

  /** The visitor's chats, the last one first: [{id, title, status, updated}], updated in seconds since 1970 */
  async chats() {
    return (await this.request("chats")).json();
  }

  /** A new chat, or the one with this id with all that was said. */
  async chat(id) {
    const chat = new Chat(this, id);
    if (id) await chat.ready.catch((e) => { chat.close(); throw e; });
    return chat;
  }

  async request(path, body, { headers, ...more } = {}) {
    const r = await fetch(this.url + path, {
      credentials: "include", ...more, method: body ? "POST" : "GET", body: body && JSON.stringify(body),
      headers: { ...this.headers, ...headers, ...(body ? { "Content-Type": "application/json" } : {}) },
    });
    if (r.ok) return r;
    const { error, kind } = await r.json().catch(() => ({}));
    throw new LaneError(error || `The server says ${r.status}`, r.status, kind);
  }
}

/** One conversation. blocks, agents and questions are Maps that are kept up to date;
    status is idle, working, waiting (for its agents or jobs), paused, stopped or failed. */
export class Chat {
  blocks = new Map();
  agents = new Map();
  questions = new Map();
  status = "idle";
  title = "";
  connected = true;
  #hearers = {};
  #turn = 0;
  #told;  // the last event about the chat itself
  #first;  // the request that makes the chat, as long as it has no id
  #loaded = false;
  #over = false;
  #refused = false;  // it does not listen, until a message is accepted or one comes back to the page
  #asleep = false;
  #abort;
  #wake;
  #nap;

  constructor(lane, id) {
    this.lane = lane;
    this.id = id;
    this.ready = new Promise((yes, no) => { this.#hear("loaded", yes), this.#hear("error", no); });
    this.ready.catch(() => {});
    page?.addEventListener("visibilitychange", this.#seen);
    for (const e of ["online", "pagehide"]) globalThis.addEventListener?.(e, this.#seen);
    if (id) this.#listen();
  }

  get busy() {
    return this.status === "working" || this.status === "waiting";
  }

  /** f is called with each "block", "agent" and open "question" that is there, and the "status"; then whenever one of them is new or has
      changed; and on "connected", "reset" (all is sent again) and "error" (it has given up). Returns a function that ends this. */
  on(event, f) {
    const off = this.#hear(event, f), there = { block: this.blocks, agent: this.agents, question: this.questions }[event];
    if (there) [...there.values()].forEach((x) => f(x));
    else if (event === "status" && this.#loaded) f(this.status);
    return off;
  }

  /** f is called with what comes from now on. */
  #hear(event, f) {
    (this.#hearers[event] ??= new Set()).add(f);
    return () => this.#hearers[event].delete(f);
  }

  /** Send a message, at once. While the agent works it reads it with its next step. The result can be awaited, which gives
      the last text, or looped over with `for await`, which gives the blocks until the agent is done. Both throw a LaneError
      if that fails; its kind is "interrupted" if the server was started again in the meantime. */
  send(text) {
    const old = new Set([...this.blocks.values()].filter((b) => b.state !== "running").map(key));
    const changed = new Set();
    let last = "", wake = () => {}, over = false;
    const offs = [this.#hear("block", (b) => {
      if (old.has(key(b))) return;
      if (b.kind === "text" && b.md && !b.agent) last = b.md;
      changed.add(b), wake();
    })];
    const done = (async () => {
      try {
        const { turn } = await this.#post(text);
        await new Promise((yes, no) => {
          const look = () => {
            if (this.#turn < turn) no(new LaneError("This was interrupted. Send it again.", undefined, "interrupted"));  // see "reset"
            else if (!this.busy && this.#loaded) yes();
          };
          offs.push(this.#hear("status", look), this.#hear("error", no));
          look();
        });
        if (this.status === "failed") throw new LaneError([...this.blocks.values()].findLast((b) => b.level === "error")?.text || "The agent failed", undefined, this.#told.kind);
        return last;
      } finally {
        offs.forEach((off) => off());
        over = true, wake();
      }
    })();
    done.catch(() => {});  // whoever awaits it hears about it
    return {
      then: (yes, no) => done.then(yes, no),
      async *[Symbol.asyncIterator]() {
        while (changed.size || !over) {
          for (const b of changed) {
            changed.delete(b);
            yield b;
          }
          if (!over && !changed.size) await new Promise((yes) => { wake = yes; });
        }
        await done;
      },
    };
  }

  /** The same as send, for when you do not wait for what comes. */
  async steer(text) {
    await this.#post(text);
  }

  /** Stop what the agent does, and its subagents. */
  async stop() {
    if (this.id) await this.lane.request(`chats/${this.id}/stop`, {});
  }

  /** Answer one of chat.questions; null: no answer. */
  async answer(id, answer) {
    await this.lane.request(`chats/${this.id}/answer`, { id, answer });
  }

  /** Listen no longer. The agent goes on with its work. */
  close() {
    this.#over = true;
    this.#abort?.abort(), this.#wake?.();
    clearTimeout(this.#nap);
    page?.removeEventListener("visibilitychange", this.#seen);
    for (const e of ["online", "pagehide"]) globalThis.removeEventListener?.(e, this.#seen);
  }

  async #post(text) {
    while (!this.id && this.#first) await this.#first;  // the first message makes the chat to which the others belong
    const told = this.#told, going = this.lane.request(this.id ? `chats/${this.id}` : "chats", { text }).then((r) => r.json());
    if (!this.id) this.#first = going.then(() => {}, () => { this.#first = null; });
    const r = await going;
    this.#turn = Math.max(this.#turn, r.turn);
    if (told === this.#told || this.#told.turn < r.turn) this.#status("working");  // else the events were faster and know better
    if (!this.id || this.#refused) {
      this.id = r.id;
      this.#refused = false;
      this.#listen();
    }
    return r;
  }

  #emit(event, value) {
    for (const f of [...(this.#hearers[event] ?? [])]) {
      try {
        f(value);
      } catch (e) {
        console.error(e);  // one hearer's mistake is not to end the connection
      }
    }
  }

  #status(status) {
    this.status = status;
    this.#emit("status", status);
  }

  #apply(m) {
    const value = m[m.type];
    if (m.type === "reset") {
      if (this.#loaded) this.#turn = 0;  // the server has started again and counts from the beginning
      this.blocks.clear(), this.agents.clear(), this.questions.clear();
      this.#emit("reset");
    } else if (m.type === "chat") {
      this.title = value.title, this.cost = value.cost, this.#told = value;
      if (value.turn >= this.#turn) this.#turn = value.turn, this.#status(value.status);
      if (!this.#loaded) this.#loaded = true, this.#emit("loaded"), this.#emit("status", this.status);
    } else if (m.type === "block") {
      let b = this.blocks.get(key(value));
      if (!b) this.blocks.set(key(value), (b = value));
      else if (value.add) for (const k in value.add) b[k] = (b[k] ?? "") + value.add[k];
      else {
        for (const k in b) delete b[k];
        Object.assign(b, value);
      }
      if (b.state === "gone") this.blocks.delete(key(b));
      this.#emit("block", b);
    } else if (m.type === "agent") {
      this.agents.set(value.name, value);
      this.#emit("agent", value);
    } else if (m.type === "question") {
      value.over ? this.questions.delete(value.id) : this.questions.set(value.id, value);
      this.#emit("question", value);
    }
  }

  /** Read the events; after an interruption go on from the last one. */
  async #listen() {
    let pause = 500, last = "", dog;
    while (!this.#over) {
      const abort = (this.#abort = new AbortController());
      const alive = () => {
        clearTimeout(dog);
        dog = setTimeout(() => abort.abort(), 40000);  // there is a sign of life every 15 s
      };
      try {
        alive();
        const r = await this.lane.request(`chats/${this.id}/events`, null, { signal: abort.signal, headers: last ? { "Last-Event-ID": last } : {} });
        const reader = r.body.pipeThrough(new TextDecoderStream()).getReader();
        this.#connection(true);
        for (let rest = "", part; !(part = await reader.read()).done;) {
          alive();
          pause = 500;
          const events = (rest + part.value).split("\n\n");
          rest = events.pop();
          for (const e of events) {
            for (const line of e.split("\n")) {
              if (line.startsWith("data: ")) this.#apply(JSON.parse(line.slice(6)));
              else if (line.startsWith("id: ")) last = line.slice(4);
            }
          }
        }
      } catch (e) {
        if ([401, 403, 404].includes(e.status)) {
          this.#refused = true;
          this.#connection(false);
          return this.#emit("error", e);
        }
      } finally {
        clearTimeout(dog);
      }
      if (this.#over) return;
      if (!this.#asleep) this.#connection(false);
      await new Promise((yes) => {
        this.#wake = yes;
        if (!this.#asleep) setTimeout(yes, pause * (1 + Math.random() / 2));
      });
      pause = Math.min(pause * 2, 10000);
    }
  }

  #connection(is) {
    if (is !== this.connected) this.connected = is, this.#emit("connected", is);
  }

  /** A browser allows few connections to one server, so a hidden page with nothing to wait for gives its own back, and so does
      one that was left: the browser may keep it as it is, to go back to. */
  #seen = ({ type }) => {
    clearTimeout(this.#nap);
    const sleep = () => { this.#asleep = true, this.#abort?.abort(); };
    if (type === "pagehide") sleep();
    else if (page?.hidden) this.#nap = setTimeout(() => this.busy || sleep(), 30000);
    else {
      this.#asleep = false;
      this.#wake?.();
      if (this.#refused) this.#refused = false, this.#listen();
    }
  };
}

const key = (b) => `${b.agent ?? ""}/${b.id}`;

// -- making nodes -----------------------------------------------------------------------------------------------------------

/** el("div.name", {attributes, onclick: f}, child, …): strings become text, null is left out. */
function el(what, attributes = {}, ...children) {
  const [tag, ...names] = what.split(".");
  const node = page.createElement(tag || "div");
  if (names.length) node.className = names.join(" ");
  for (const [k, v] of Object.entries(attributes)) {
    if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
    else if (v !== false && v != null) node.setAttribute(k, v === true ? "" : v);
  }
  node.append(...children.flat().filter((c) => c != null));
  return node;
}

function icon(d) {
  const make = (name, attributes) => {
    const node = page.createElementNS("http://www.w3.org/2000/svg", name);
    for (const k in attributes) node.setAttribute(k, attributes[k]);
    return node;
  };
  const svg = make("svg", { viewBox: "0 0 16 16", width: 16, height: 16, fill: "none", stroke: "currentColor", "stroke-width": 1.6, "stroke-linecap": "round", "stroke-linejoin": "round", "aria-hidden": "true" });
  svg.append(make("path", { d }));
  return svg;
}

const ICONS = {
  send: "M8 13V3M3.5 7.5 8 3l4.5 4.5", stop: "M4.5 4.5h7v7h-7z", back: "M10 3 5 8l5 5", more: "M6 3l5 5-5 5", down: "M8 3v10M3.5 8.5 8 13l4.5-4.5",
  plus: "M8 3v10M3 8h10", past: "M8 4.5V8l2.5 1.5M2.5 8a5.5 5.5 0 1 0 1.6-3.9L2.5 5.7M2.5 2.5v3.2h3.2", copy: "M5.5 5.5h8v8h-8zM3.5 10.5h-1v-8h8v1", check: "M3 8.5 6.5 12 13 4.5",
};

function copy(text) {
  const b = el("button.icon.copy", { type: "button", "aria-label": LaneChat.words.copy, title: LaneChat.words.copy, part: "copy" }, icon(ICONS.copy));
  b.addEventListener("click", async () => {
    if (navigator.clipboard) await navigator.clipboard.writeText(text());
    else {  // a page over plain http has none
      const all = el("textarea.sr");
      all.value = text();
      b.after(all);
      all.select();
      const copied = page.execCommand("copy");
      all.remove(), b.focus();
      if (!copied) return;
    }
    b.replaceChildren(icon(ICONS.check));
    setTimeout(() => b.replaceChildren(icon(ICONS.copy)), 1200);
  });
  return b;
}

// -- code ------------------------------------------------------------------------------------------------------------------------

const KEYWORDS = "and|as|assert|async|await|break|case|catch|class|const|continue|def|del|do|done|elif|else|enum|esac|except|export|extends|False|false|fi|final|finally|fn|for|from|func|function|global|if|impl|import|in|interface|is|lambda|let|local|match|mut|new|nil|None|nonlocal|not|null|or|package|pass|private|pub|public|raise|return|self|static|struct|super|switch|then|this|throw|True|true|try|type|undefined|use|var|void|while|with|yield|SELECT|FROM|WHERE|JOIN|GROUP|ORDER|BY|INSERT|UPDATE|DELETE|CREATE|TABLE|AND|OR|NOT|NULL|AS|ON|LIMIT";
const TOKENS = (comment) => new RegExp(`(${comment}|/\\*[^]*?\\*/)|("(?:\\\\.|[^"\\\\\\n])*"|'(?:\\\\.|[^'\\\\\\n])*')|\\b(\\d[\\w.]*)|\\b(${KEYWORDS})\\b`, "g");
const HASH = TOKENS("#.*"), SLASH = TOKENS("//.*|--\\s.*");
const PLAIN = new Set(["", "text", "txt", "plain", "console", "output", "log", "md", "markdown", "csv"]);

/** Nodes for source code. No parser, only what helps the eye: comments, strings, numbers, keywords. */
function highlight(code, language) {
  language = language.toLowerCase();
  if (language === "diff" || language === "patch") return diff(code);
  if (PLAIN.has(language) || code.length > 20000) return [code];
  const out = [];
  let at = 0;
  for (const m of code.matchAll(/^(python|py|bash|sh|shell|zsh|fish|ruby|rb|r|perl|yaml|yml|toml|ini|make|makefile|dockerfile)$/.test(language) ? HASH : SLASH)) {
    if (m.index > at) out.push(code.slice(at, m.index));
    out.push(el(m[1] ? "span.c" : m[2] ? "span.s" : m[3] ? "span.n" : "span.k", {}, m[0]));
    at = m.index + m[0].length;
  }
  out.push(code.slice(at));
  return out;
}

function diff(text) {
  const all = text.split("\n");
  const names = (n) => /^--- /.test(all[n]) && /^\+\+\+ /.test(all[n + 1]) && /^(@@|$)/.test(all[n + 2] ?? "");  // "--- x" may also be a "-- x" that went
  const kind = (x, n) => (names(n) || names(n - 1) || /^(@@|diff |index )/.test(x) ? "at" : x[0] === "+" ? "plus" : x[0] === "-" ? "minus" : "same");
  return all.map((x, n) => el(`span.line.${kind(x, n)}`, {}, x || "\n"));
}

function code(text, language = "") {
  return el("div.code", { part: "code" },
    el("div.bar", {}, el("span", {}, language), copy(() => text)),
    el("pre", { tabindex: "0" }, el("code", {}, ...highlight(text, language))));
}

// -- Markdown ----------------------------------------------------------------------------------------------------------------------
// Written by hand to be safe and quick with any text: every loop goes on, what fits nothing is text, and nesting has a limit.

const DEEP = 8;
const FENCE = /^ {0,3}(`{3,}|~{3,})\s*([\w+#.-]*)/;
const ITEM = /^( *)([-*+]|\d{1,9}[.)])( +|$)(.*)$/;
const RULE = /^ {0,3}(?:(?:- *){3,}|(?:\* *){3,}|(?:_ *){3,})$/;
const ROW = /^\|?(?: *:?-+:? *\|)* *:?-+:? *\|?$/;
const table = (x, next = "") => x.includes("|") && ROW.test(next.trim()) && cells(x).length === cells(next).length;
const starts = (x) => FENCE.test(x) || /^#{1,6} /.test(x) || /^ {0,3}>/.test(x) || ITEM.test(x) || RULE.test(x);

/** The parts of a text that can be drawn one by one, so that while it grows only the last one is drawn again. */
function parts(text) {
  const out = [];
  let now = [], fence = null, empty = false;
  for (const x of text.replace(/\r\n?/g, "\n").replaceAll("\t", "    ").split("\n")) {
    const f = FENCE.exec(x);
    if (!fence && empty && x.trim() && now.length && !(ITEM.test(now[0]) && (/^ /.test(x) || ITEM.test(x)))) {
      out.push(now.join("\n"));
      now = [];
    }
    if (fence ? f && f[1].startsWith(fence) && x.trim() === f[1] : f) fence = fence ? null : f[1];
    empty = !fence && !x.trim();
    if (x.trim() || now.length) now.push(x);
  }
  return now.length ? [...out, now.join("\n")] : out;
}

/** A Markdown text as a DocumentFragment, for your own interface. */
export function markdown(text) {
  const out = page.createDocumentFragment();
  out.append(...draw(parts(text).join("\n\n").split("\n")));
  return out;
}

/** Nodes for the lines of a Markdown text. */
function draw(lines, deep = 0) {
  if (deep > DEEP) return [lines.join("\n")];
  const out = [];
  let i = 0, m;
  while (i < lines.length) {
    const x = lines[i];
    if (!x.trim()) i++;
    else if ((m = FENCE.exec(x))) {
      const [, mark, language] = m, indent = x.search(/\S/), body = [];
      const end = (y) => y.trim().startsWith(mark) && !y.trim().replaceAll(mark[0], "");
      while (++i < lines.length && !end(lines[i])) body.push(lines[i].slice(Math.min(indent, Math.max(0, lines[i].search(/\S|$/)))));
      i++;
      out.push(code(body.join("\n"), language));
    } else if ((m = /^(#{1,6}) +(.*)$/.exec(x))) {
      out.push(el(`h${Math.min(6, m[1].length + 2)}.h${m[1].length}`, {}, ...inline(m[2].replace(/ #+ *$/, ""))));
      i++;
    } else if (RULE.test(x)) {
      out.push(el("hr"));
      i++;
    } else if (/^ {0,3}>/.test(x)) {
      const body = [];
      while (i < lines.length && lines[i].trim() && (/^ {0,3}>/.test(lines[i]) || !starts(lines[i]))) body.push(lines[i++].replace(/^ {0,3}> ?/, ""));
      out.push(el("blockquote", {}, ...draw(body, deep + 1)));
    } else if (table(x, lines[i + 1])) {
      const sides = cells(lines[i + 1]).map((c) => (/^:.*:$/.test(c) ? "center" : /:$/.test(c) ? "end" : null));
      const row = (line, tag) => el("tr", {}, ...sides.map((s, n) => el(s ? `${tag}.${s}` : tag, {}, ...inline(cells(line)[n] ?? ""))));
      const head = row(x, "th"), body = [];
      for (i += 2; i < lines.length && lines[i].includes("|"); i++) body.push(row(lines[i], "td"));
      out.push(el("div.table", { tabindex: "0" }, el("table", {}, el("thead", {}, head), el("tbody", {}, ...body))));
    } else if ((m = ITEM.exec(x))) {
      const indent = m[1].length, ordered = /\d/.test(m[2]), list = el(ordered ? "ol" : "ul", ordered ? { start: parseInt(m[2]) } : {});
      while (i < lines.length && (m = ITEM.exec(lines[i])) && m[1].length <= indent + 1 && /\d/.test(m[2]) === ordered) {
        const inner = m[1].length + m[2].length + 1, body = [m[4]];
        for (i++; i < lines.length; i++) {
          const y = lines[i], far = y.search(/\S/);
          if (far < 0 ? !/^ /.test(lines[i + 1] ?? "") && !lines[i + 1]?.match(ITEM) : far < inner && (far <= indent + 1 && starts(y) || !lines[i - 1].trim())) break;
          body.push(y.slice(Math.min(inner, Math.max(0, far))));
        }
        list.append(item(body, deep));
        while (i < lines.length && !lines[i].trim()) i++;
      }
      out.push(list);
    } else {
      const body = [x];
      while (++i < lines.length && lines[i].trim() && !starts(lines[i]) && !table(lines[i], lines[i + 1])) body.push(lines[i]);
      out.push(el("p", {}, ...inline(body.map((y) => y.trimStart()).join("\n").trimEnd())));
    }
  }
  return out;
}

function item(lines, deep) {
  const box = /^\[([ xX])\] +/.exec(lines[0]);
  if (box) lines[0] = lines[0].slice(box[0].length);
  const nodes = draw(lines, deep + 1);
  if (nodes[0]?.tagName === "P" && !nodes.slice(1).some((n) => n.tagName === "P")) nodes.splice(0, 1, ...nodes[0].childNodes);
  return el(box ? "li.task" : "li", {}, box && el("input", { type: "checkbox", disabled: true, checked: box[1] !== " " }), ...nodes);
}

/** The cells of a table row; \| and | in `code` do not end one. */
function cells(line) {
  const out = [];
  let cell = "", ticks = false;
  line = line.trim().replace(/^\|/, "");
  for (let i = 0; i < line.length; i++) {
    if (line[i] === "\\" && line[i + 1] === "|") cell += line[++i];
    else if (line[i] === "|" && !ticks) out.push(cell.trim()), (cell = "");
    else {
      if (line[i] === "`") ticks = !ticks && line.includes("`", i + 1);
      cell += line[i];
    }
  }
  return cell.trim() ? [...out, cell.trim()] : out;
}

/** Nodes for the text of a paragraph. */
function inline(text, deep = 0) {
  const out = [], none = new Set();  // marks that nothing closes from here on; without this many of them would take forever
  let plain = "", i = 0;
  const add = (node, next) => {
    if (plain) out.push(plain);
    plain = "", i = next;
    out.push(node);
  };
  const close = (mark, from, fits) => {
    if (none.has(mark)) return -1;
    for (let at = text.indexOf(mark, from); at >= 0; at = text.indexOf(mark, at + 1)) if (fits(at)) return at;
    none.add(mark);
    return -1;
  };
  while (i < text.length) {
    const c = text[i];
    let mark, at, m;
    if (c === "\\" && /[!-/:-@[-`{-~]/.test(text[i + 1] ?? "")) plain += text[i + 1], i += 2;
    else if (c === "\n" || c === "\\" && text[i + 1] === "\n") {
      const hard = c === "\\" || plain.endsWith("  ");
      plain = plain.trimEnd();
      hard ? add(el("br"), i + (c === "\\" ? 2 : 1)) : (plain += " ", i++);
    } else if (c === "`") {
      mark = run(text, i);
      at = mark.length > 9 ? -1 : close(mark, i + mark.length, (n) => text[n - 1] !== "`" && text[n + mark.length] !== "`");
      if (at < 0) plain += mark, i += mark.length;
      else add(el("code", {}, text.slice(i + mark.length, at).replace(/^ (.*\S.*) $/s, "$1").replaceAll("\n", " ")), at + mark.length);
    } else if ("*_~".includes(c)) {
      mark = run(text, i).slice(0, c === "~" ? 2 : 3);
      const word = (n) => c === "_" && /[\p{L}\p{N}]/u.test(text[n] ?? "");
      at = deep > DEEP || mark === "~" || word(i - 1) || /\s|^$/.test(text[i + mark.length] ?? "") ? -1
        : close(mark, i + mark.length + 1, (n) => !/\s/.test(text[n - 1]) && !word(n + mark.length) && (mark.length > 1 || text[n - 1] !== c && text[n + 1] !== c));
      if (at < 0) plain += mark, i += mark.length;
      else {
        const inside = inline(text.slice(i + mark.length, at), deep + 1);
        add(mark === "~~" ? el("del", {}, ...inside) : mark.length === 3 ? el("strong", {}, el("em", {}, ...inside)) : el(mark.length === 2 ? "strong" : "em", {}, ...inside), at + mark.length);
      }
    } else if (c === "[" || c === "!" && text[i + 1] === "[") {
      const from = i + (c === "!" ? 2 : 1);
      at = deep > DEEP ? -1 : close("](", from, () => true);
      const end = at < 0 || at - from > 2000 || text.lastIndexOf("[", at) >= from ? -1 : closing(text, at + 2);
      if (end < 0) plain += text.slice(i, from), (i = from);
      else {
        const target = text.slice(at + 2, end).trim().replace(/^<(.*)>$/, "$1").replace(/ +["'].*$/, "");
        add(link(target, c === "!" ? [text.slice(from, at) || target] : inline(text.slice(from, at), deep + 1)), end + 1);
      }
    } else if (c === "<" && (m = /^<(?:(br) *\/?|((?:https?:|mailto:)[^\s<>]+))>/i.exec(text.slice(i, i + 2000)))) add(m[1] ? el("br") : link(m[2], [m[2]]), i + m[0].length);
    else if (c === "h" && !/\w/.test(text[i - 1] ?? "") && (m = /^https?:\/\/[^\s<>"`|]+/.exec(text.slice(i, i + 2000)))) {
      let url = m[0].replace(/[.,;:!?'*_\]]{1,9}$/, "");
      if (url.endsWith(")") && !url.includes("(")) url = url.slice(0, -1);
      add(link(url, [url]), i + url.length);
    } else plain += c, i++;
  }
  if (plain) out.push(plain);
  return out;
}

function run(text, i) {
  let n = i + 1;
  while (text[n] === text[i]) n++;
  return text.slice(i, n);
}

/** Where the ")" of a link is; its address may have pairs of them. */
function closing(text, from) {
  for (let i = from, open = 0; i < Math.min(text.length, from + 4000); i++) {
    if (text[i] === "(") open++;
    else if (text[i] === ")" && !open--) return i;
    else if (text[i] === "\n") return -1;
  }
  return -1;
}

/** A link if its address is harmless, else only its text. Pictures are links too: loading one tells its server something. */
function link(target, inside) {
  let url;
  try {
    url = new URL(target);  // without a base: an address in your own site is not for agents to choose
  } catch { /* none */ }
  const said = el("span", {}, ...inside);
  if (!url || !["http:", "https:", "mailto:"].includes(url.protocol)) return said;
  const shown = said.textContent.trim(), host = URL.parse?.(shown.replace(/^www\./i, "https://$&"))?.host;
  if (/^(https?:|www\.)/i.test(shown)) said.textContent = target.includes(shown) && host === url.host ? shown : url.href;  // it must not say one address and mean another
  return el("a", { href: url.href, title: url.href, target: "_blank", rel: "noopener noreferrer nofollow" }, ...said.childNodes);
}

/** Change what is in a node; its boxes stay scrolled as they are. */
function redraw(node, change) {
  const boxes = () => [...node.querySelectorAll("pre, .table, .thought")], at = boxes().map((x) => [x.scrollLeft, x.scrollTop]);
  change();
  boxes().slice(0, at.length).forEach((x, i) => x.scroll(...at[i]));
}

/** Draws a text that may grow; keeps what has not changed, with what is selected there. */
class Markdown {
  node = el("div.md", { part: "text" });
  #parts = [];

  set(text, grows = false) {
    const now = parts(text), last = now.at(-1);
    if (grows && last && !FENCE.test(last) && last.split("**").length % 2 === 0 && !/\*\s*$/.test(last)) now[now.length - 1] = `${last.trimEnd()}**`;  // bold from its first word on
    let same = 0;
    while (same < now.length && this.#parts[same]?.text === now[same]) same++;
    redraw(this.node, () => {
      for (const old of this.#parts.splice(same)) old.nodes.forEach((n) => n.remove());
      for (const part of now.slice(same)) {
        const nodes = draw(part.split("\n")).map((n) => (typeof n === "string" ? page.createTextNode(n) : n));
        this.node.append(...nodes);
        this.#parts.push({ text: part, nodes });
      }
    });
  }
}

// -- the interface ---------------------------------------------------------------------------------------------------------------------

const first = (text, n = 160) => {
  const line = String(text ?? "").split("\n").find((x) => x.trim())?.trim() ?? "";
  return line.length > n ? `${line.slice(0, n)}…` : line;
};
const seconds = (n) => (n >= 60 ? `${Math.floor(n / 60)} min ${Math.round(n % 60)} s` : `${n < 10 ? n.toFixed(1).replace(".0", "") : Math.round(n)} s`);
const over = (status) => ["done", "failed", "stopped", "idle"].includes(status);
const source = (b) => {
  const a = b.args ?? {};
  return String(a.code ?? a.script ?? JSON.stringify(a, null, 1));
};

/** How a kind of block that is a step on the way looks: {title, mark, state, seconds, body: () => nodes}. */
const STEPS = {
  tool: (b) => ({
    title: first(b.title ?? source(b)), sign: { python: "py", bash: "$" }[b.tool] ?? String(b.tool), state: b.state, seconds: b.seconds,
    body: () => [code(source(b), { python: "python", bash: "bash" }[b.tool] ?? "json"), b.output && el("pre.output", { tabindex: "0", part: "output" }, b.output)],
  }),
  event: (b) => ({ title: first(b.text), sign: "·", state: "done", body: () => [el("pre.output", { tabindex: "0" }, b.text ?? "")] }),
};

/** The conversation with one agent as a list of nodes; main is the visitor's own. */
class View {
  node = el("div.list");
  running = new Set();  // groups of steps with one that runs
  #drawn = new Map();  // key of a block -> what it has here, {update(b)}
  #group;

  constructor(chat, agent, open) {
    Object.assign(this, { chat, agent, open });
  }

  draw(b) {
    let d = this.#drawn.get(b.id);
    if (b.state === "gone") return void (d?.update({}), this.#drawn.delete(b.id));
    const kind = "pane" in b ? "pane" : b.kind;
    if (d && d.kind !== kind) d.update({}), (d = null);
    if (!d) this.#drawn.set(b.id, (d = { kind, update: "pane" in b ? this.#pane() : this.#new(b) }));
    try {
      d.update(b);
    } catch (e) {
      console.error(e);  // agents may put anything into a block
    }
  }

  #new(b) {
    const own = LaneChat.renderers.get(b.kind);
    if (own) {
      let node = page.createComment("");
      this.#put(node);
      return (b) => {
        const now = (b.kind && own(b, this.chat)) || page.createComment("");
        node.replaceWith(now);
        node = now;
      };
    }
    if (STEPS[b.kind]) return this.#step(STEPS[b.kind]);
    return (this[`_${b.kind}`] ?? this._other).call(this, b);
  }

  /** What an agent shows under a name is replaced as a whole, also by another kind. */
  #pane() {
    const node = this.#put(el("div", { part: "pane" }));
    return ({ pane, ...b }) => {
      if (!b.kind) return node.remove();
      const view = new View(this.chat, this.agent, this.open);
      view.draw(b);
      node.replaceChildren(view.node);
    };
  }

  #put(node) {
    this.#group = null;
    this.node.append(node);
    return node;
  }

  _user(b) {
    const text = el("div.words"), note = el("small");
    const node = this.#put(el("div.user", { part: "user" }, b.sender && el("small", {}, b.sender), text, note));
    return (b) => {
      if (!b.kind) return node.remove();  // it has been read, and stands there now
      text.textContent = b.text ?? "";
      note.textContent = { queued: LaneChat.words.queued, withdrawn: LaneChat.words.unread }[b.state] ?? "";
    };
  }

  _text() {
    const step = {}, md = new Markdown();
    let made = false;
    return (b) => {
      const words = LaneChat.words, thinks = b.state === "running" && !b.md;
      if (b.reasoning) (step.thought ??= this.#step((b) => ({ title: b.state === "running" && !b.md ? words.thinking : words.thought, sign: "", state: b.state === "running" && !b.md ? "running" : "done", body: () => [el("div.thought", {}, b.reasoning)] })))(b);
      if (made) made.hidden = !b.md;  // the model broke off and began anew
      if (b.md) {
        if (!made) made = this.#put(el("div.answer", { part: "answer" }, b.title && el("b", {}, b.title), md.node));
        md.set(b.md, b.state === "running");
        if (b.final && !made.copy) made.append((made.copy = el("div.under", {}, copy(() => b.md))));
      }
      const busy = b.state === "running" && (b.note || b.writing && words.writing(b.writing));
      if (busy && !step.writing) step.writing = this.#step((b) => ({ title: b.note || words.writing(b.writing ?? 0), sign: "", state: "running", hidden: !(b.state === "running" && (b.note || b.writing)), body: () => [] }));
      step.writing?.(b);
    };
  }

  _say(b) {
    return this._text(b);
  }

  _notice() {
    const node = this.#put(el("div.notice", { part: "notice" }));
    return (b) => {
      node.textContent = b.text ?? "";
      node.classList.toggle("error", b.level === "error");
    };
  }

  _diff() {
    const title = el("span"), plus = el("span.plus"), minus = el("span.minus"), body = el("pre", { tabindex: "0" });
    const node = this.#put(el("details.file", { part: "diff" }, el("summary", {}, title, plus, minus), el("div.code", {}, body)));
    return (b) => {
      const lines = diff(String(b.diff ?? "").replace(/\n$/, "")), count = (kind) => lines.filter((x) => x.classList.contains(kind)).length;
      title.textContent = b.title ?? "";
      plus.textContent = `+${count("plus")}`, (minus.textContent = `−${count("minus")}`);
      body.replaceChildren(...lines);
      if (!node.drawn) node.drawn = true, (node.open = lines.length < 25);
    };
  }

  _file() {
    const node = this.#put(el("div", { part: "file" }));
    return (b) => node.replaceChildren(el("div.where", {}, b.title || `${b.path ?? ""}:${b.line ?? 1}`), code(String(b.code ?? ""), String(b.path ?? "").split(".").pop()));
  }

  _agent(b) {
    const name = String(b.name), mark = el("span.mark"), task = el("span.task"), now = el("small");
    this.#put(el("button.agent", { type: "button", part: "agent", onclick: (e) => this.open(name, e.currentTarget) }, mark, el("span.words", {}, el("b", {}, name), task, now), icon(ICONS.more)));
    const update = () => {
      const a = this.chat.agents.get(name), words = LaneChat.words, at = [...this.chat.blocks.values()].findLast((x) => x.agent === name && (x.kind === "tool" || x.kind === "text" && x.md));
      mark.dataset.state = !a || over(a.status) ? a?.status ?? "done" : "running";
      task.textContent = first(a?.task || b.task);
      const did = at && first(at.kind === "tool" ? source(at) : at.md.replace(/[*`#]/g, ""), 100);
      now.textContent = (a && over(a.status) && words.agent[a.status]) || did || words.agent[a?.status] || (a && !over(a.status) ? words.working : "");
    };
    (this.cards ??= new Map()).set(name, update);
    return update;
  }

  _other() {
    const node = this.#put(el("div"));
    return (b) => {
      const { id, kind, agent, ...rest } = b;
      const md = new Markdown();
      if (typeof b.md === "string") md.set(b.md), node.replaceChildren(md.node);
      else node.replaceChildren(el("details.file", {}, el("summary", {}, el("span", {}, kind)), el("pre.output", {}, JSON.stringify(rest, null, 1))));
    };
  }

  /** Steps that follow each other are one line until you open them. */
  #step(look) {
    const group = (this.#group ??= this.#newGroup()), node = el("details.step", { part: "step" }), summary = el("summary"), body = el("div.inside");
    let now;
    const fill = () => node.open && now && redraw(body, () => body.replaceChildren(...now.body().filter(Boolean)));
    node.append(summary, body);
    node.addEventListener("toggle", fill);
    group.rows.append(node);
    const row = {};
    group.steps.push(row);
    return (b) => {
      now = Object.assign(row, { seconds: 0 }, look(b));
      node.hidden = Boolean(now.hidden);
      summary.replaceChildren(el("span.mark", { "data-state": now.state ?? "running", role: "img", "aria-label": LaneChat.words.state[now.state] ?? "" }), ...(now.sign ? [el("span.sign", {}, now.sign)] : []), el(now.sign ? "code.title" : "span.title", {}, now.title), ...(now.seconds >= 1 ? [el("small", {}, seconds(now.seconds))] : []));
      fill();
      group.show();
    };
  }

  #newGroup() {
    const rows = el("div.rows"), title = el("span.title"), mark = el("span.mark"), steps = [], running = this.running;
    const head = el("button.head", { type: "button", "aria-expanded": "false", onclick: () => head.setAttribute("aria-expanded", node.classList.toggle("open")) }, mark, title, icon(ICONS.more));
    const node = el("div.steps", { part: "steps" }, head, rows);
    this.node.append(node);
    return {
      rows, steps, show() {
        const all = steps.filter((s) => s.title !== undefined && !s.hidden), last = all.findLast((s) => (s.state ?? "running") === "running");
        node.classList.toggle("one", all.length < 2);
        node.hidden = !all.length;
        const time = all.reduce((n, s) => n + (Number(s.seconds) || 0), 0), said = LaneChat.words.steps(all.length) + (time >= 1 ? ` · ${seconds(time)}` : "");
        title.textContent = last ? last.title : said;
        title.classList.toggle("mono", Boolean(last?.sign));
        mark.dataset.state = last ? "running" : "done";
        last ? running.add(node) : running.delete(node);
      },
    };
  }
}

const STYLE = `
:host { display: block; position: relative; box-sizing: border-box; height: min(40rem, 100dvh); min-height: 0; overflow: hidden; container-type: inline-size; text-align: start;
  font: 400 1rem/1.6 var(--lane-font, system-ui, sans-serif); letter-spacing: normal; color: var(--text); background: var(--bg); -webkit-text-size-adjust: 100%;
  --text: var(--lane-text, light-dark(#1b1c1f, #e8e9ec)); --bg: var(--lane-bg, light-dark(#fff, #17181b)); --muted: var(--lane-muted, light-dark(#62656d, #a2a6af));
  --line: var(--lane-line, light-dark(#e3e4e8, #33353b)); --soft: var(--lane-soft, light-dark(#f4f4f6, #222327)); --accent: var(--lane-accent, light-dark(#2a56c6, #93b2ff));
  --on-accent: var(--lane-on-accent, light-dark(#fff, #10131c)); --good: light-dark(#1f7a4a, #6cc795); --bad: light-dark(#b3261e, #f59a92); --radius: var(--lane-radius, 12px); --mono: var(--lane-mono, ui-monospace, SFMono-Regular, Menlo, Consolas, monospace) }
:host([hidden]), [hidden] { display: none !important }
:host([theme=light]) { color-scheme: light } :host([theme=dark]) { color-scheme: dark }
*, *::before { box-sizing: border-box }
button { font: inherit; color: inherit; background: none; border: 0; padding: 0; cursor: pointer; text-align: start }
:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px } .log:focus-visible, pre:focus-visible { outline-offset: -2px } :is(textarea, h2):focus-visible { outline: 0 }
small { font-size: .8125rem; color: var(--muted) }
.frame { display: flex; flex-direction: column; height: 100% }
header { display: flex; align-items: center; gap: .25rem; padding: .5rem .75rem; min-height: 3.25rem; border-bottom: 1px solid var(--line) }
header h2 { flex: 1; min-width: 0; margin: 0 .25rem; font-size: .9375rem; font-weight: 600; overflow: hidden; text-overflow: ellipsis; white-space: nowrap }
.icon { display: inline-grid; place-items: center; flex: none; width: 2.25rem; height: 2.25rem; border-radius: 8px; color: var(--muted) }
.icon:hover { background: var(--soft); color: var(--text) }
.log { flex: 1; min-height: 0; overflow: hidden auto; overscroll-behavior: contain; overflow-anchor: none; scrollbar-gutter: stable both-edges; scrollbar-width: thin; scrollbar-color: var(--line) transparent }
.wide { width: 100%; max-width: var(--lane-width, 46rem); margin: 0 auto; padding: 0 1.25rem }
.log > .wide { min-height: 100%; padding-block: 1.25rem; display: flex; flex-direction: column }
.list { display: flex; flex-direction: column; gap: 1rem; min-width: 0 } .list > * { min-width: 0 }
.empty { margin: auto; padding: 2rem 0; text-align: center; color: var(--muted); font-size: 1.125rem; text-wrap: balance }
.user { align-self: flex-end; max-width: min(85%, 36rem); display: flex; flex-direction: column; align-items: flex-end }
.user .words { padding: .5rem .9rem; border-radius: calc(var(--radius) * 1.4); background: var(--soft); white-space: pre-wrap; overflow-wrap: anywhere }
.user.sending .words { opacity: .6 }
.answer { overflow-wrap: anywhere } .under { height: 1.75rem; margin: .125rem 0 -.75rem -.375rem } .under .icon { width: 1.75rem; height: 1.75rem }
@media (hover: hover) { .answer:not(:last-child, :hover, :focus-within) .under { opacity: 0 } }
.md > :first-child { margin-top: 0 } .md > :last-child { margin-bottom: 0 }
.md p, .md ul, .md ol, .md blockquote, .md .table, .md .code { margin: 0 0 .85rem } .md li > ul, .md li > ol { margin: .2rem 0 }
.md ul, .md ol { padding-inline-start: 1.5rem } .md li { margin: .2rem 0 } .md li::marker { color: var(--muted) } .md li.task { list-style: none; margin-inline-start: -1.35rem } .task input { margin: 0 .45rem 0 0 }
.md :is(h3, h4, h5, h6) { margin: 1.4rem 0 .5rem; line-height: 1.3; font-weight: 650 } .md .h1 { font-size: 1.35rem } .md .h2 { font-size: 1.2rem } .md .h3 { font-size: 1.05rem } .md :is(.h4, .h5, .h6) { font-size: 1rem }
.md blockquote { padding-inline-start: .9rem; border-inline-start: 3px solid var(--line); color: var(--muted) } .md hr { width: 100%; border: 0; border-top: 1px solid var(--line); margin: 1.25rem 0 }
a { color: var(--accent); text-underline-offset: .15em; text-decoration-thickness: 1px }
code, pre { font-family: var(--mono); font-size: .84375rem; font-variant-ligatures: none } .md :not(pre) > code { box-decoration-break: clone; -webkit-box-decoration-break: clone; padding: .1em .35em; border-radius: 5px; background: var(--soft) }
.table { overflow-x: auto } table { border-collapse: collapse; font-size: .9375rem } th, td { padding: .4rem .75rem .4rem 0; border-bottom: 1px solid var(--line); text-align: start; vertical-align: top; min-width: 3rem; overflow-wrap: normal } th { font-weight: 600 } .center { text-align: center } .end { text-align: end; font-variant-numeric: tabular-nums }
.code { position: relative; border: 1px solid var(--line); border-radius: var(--radius); background: var(--soft); overflow: hidden }
.code .bar { display: flex; align-items: center; justify-content: space-between; padding: .125rem .25rem 0 .9rem; font-size: .75rem; color: var(--muted) } .bar .icon { width: 1.75rem; height: 1.75rem }
pre { margin: 0; overflow: auto; line-height: 1.55; tab-size: 4; scrollbar-width: thin } .code pre { padding: .25rem .9rem .75rem; max-height: 32rem } .code > pre:first-child { padding-top: .6rem }
.c { color: var(--muted) } .s { color: light-dark(#1a7040, #93d3a2) } .n { color: light-dark(#9a4d00, #f0b77d) } .k { color: light-dark(#8a2c94, #dba4ea) }
.line { display: block; width: max-content; min-width: 100% } .line.plus { background: color-mix(in srgb, var(--good) 14%, transparent) } .line.minus { background: color-mix(in srgb, var(--bad) 14%, transparent) } .line.at { color: var(--muted) }
summary .plus, .plus { color: var(--good) } summary .minus, .minus { color: var(--bad) } .line { color: var(--text) }
summary { cursor: pointer; list-style: none } summary::-webkit-details-marker { display: none }
.steps { color: var(--muted); font-size: .875rem } .steps.one > .head { display: none } .steps:not(.one, .open) > .rows { display: none } .steps.open:not(.one) > .rows { margin: .125rem 0 0 .4375rem; padding-inline-start: .875rem; border-inline-start: 1px solid var(--line) }
.head, .step > summary { display: flex; align-items: center; gap: .5rem; max-width: 100%; min-height: 2rem; border-radius: 6px } .step > summary { width: 100% } :is(.head, .step > summary):hover .title { color: var(--text) }
.title { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap } .title.mono, code.title { font-family: var(--mono); font-size: .8125rem } .sign { font: 600 .75rem var(--mono); opacity: .8 } .step small { flex: none; margin-inline-start: auto }
.head svg { flex: none; width: 12px; transition: rotate .15s } .open > .head svg { rotate: 90deg }
.mark { flex: none; width: .9375rem; height: .9375rem; display: grid; place-items: center } .mark::before { content: ""; width: .4375rem; height: .4375rem; border-radius: 50%; background: currentColor; opacity: .45 }
.mark[data-state=failed]::before { background: var(--bad); opacity: 1 } .mark[data-state=running]::before { width: .8125rem; height: .8125rem; background: none; border: 2px solid var(--line); border-top-color: var(--accent); opacity: 1; animation: turn .9s linear infinite }
.inside { padding: .25rem 0 .75rem 1.4375rem; color: var(--text) } .inside > * + * { margin-top: .5rem } .inside .code pre { max-height: 20rem } .thought { white-space: pre-wrap; overflow-wrap: anywhere; color: var(--muted); max-height: 20rem; overflow: auto }
.output { padding: .25rem .9rem; max-height: 20rem; white-space: pre-wrap; overflow-wrap: anywhere; color: var(--muted); border-inline-start: 2px solid var(--line) }
.file > summary { display: flex; gap: .6rem; align-items: baseline; font-size: .875rem; margin-bottom: .375rem; overflow-wrap: anywhere } .file > summary:hover, .where { color: var(--text) } .where { font-size: .875rem; margin-bottom: .375rem; overflow-wrap: anywhere }
.agent { display: flex; align-items: center; gap: .75rem; width: 100%; padding: .7rem .9rem; border: 1px solid var(--line); border-radius: var(--radius); color: var(--muted) } .agent:hover { background: var(--soft) } .agent + .agent { margin-top: -.5rem }
.agent .words { flex: 1; min-width: 0; display: grid; font-size: .9375rem; line-height: 1.45 } .agent .words > * { overflow: hidden; text-overflow: ellipsis; white-space: nowrap } .agent b { color: var(--text); font-weight: 600 } .agent small:empty { display: none } .agent svg { flex: none }
.notice { font-size: .875rem; color: var(--muted); white-space: pre-wrap; overflow-wrap: anywhere } .notice::first-letter { text-transform: uppercase } .notice.error { color: var(--bad) }
.working { display: flex; align-items: center; gap: .5rem; margin-top: 1rem; font-size: .875rem; color: var(--muted) }
.low { position: relative; display: flex; flex-direction: column; min-height: 0; padding-top: .5rem; padding-bottom: max(1rem, env(safe-area-inset-bottom)) }
.latest { position: absolute; top: -3rem; left: 50%; translate: -50%; border-radius: 50%; border: 1px solid var(--line); background: var(--bg); box-shadow: 0 2px 8px #0002 }
.says { display: flex; gap: .5rem; align-items: center; margin: 0 0 .5rem; font-size: .875rem; color: var(--muted) } .says.error { color: var(--bad) }
.questions { min-height: 0; overflow: auto } .question { margin-bottom: .625rem; padding: .8rem .9rem .9rem; border: 1px solid var(--accent); border-radius: var(--radius); background: color-mix(in srgb, var(--accent) 6%, var(--bg)) } .question p { margin: 0 0 .7rem; max-height: 12rem; overflow: auto; white-space: pre-wrap; overflow-wrap: anywhere }
.choices { display: flex; flex-wrap: wrap; gap: .5rem; max-height: 14rem; overflow: auto; padding: 4px; margin: -4px } .choices button { min-height: 2.25rem; padding: .3rem .9rem; border: 1px solid var(--line); border-radius: 999px; background: var(--bg); font-size: .9375rem; overflow-wrap: anywhere } .choices button:hover:enabled { border-color: var(--accent) } .choices input { flex: 1; min-width: 8rem; padding: .4rem .8rem; border-radius: 8px } button:disabled { opacity: .5; cursor: default }
input:not([type]), textarea { font: inherit; color: inherit; background: var(--bg); border: 1px solid var(--line) } ::placeholder { color: var(--muted); opacity: 1 }
form { display: flex; align-items: flex-end; gap: .375rem; padding: .375rem; border: 1px solid var(--line); border-radius: calc(var(--radius) * 1.5); background: var(--bg); box-shadow: 0 1px 4px #0000000d } form:focus-within { border-color: var(--accent) }
textarea { flex: 1; min-width: 0; height: 2.375rem; max-height: 12rem; padding: .375rem .625rem; border: 0; background: none; outline: 0; resize: none; line-height: 1.6; scrollbar-width: thin }
.go { display: grid; place-items: center; flex: none; width: 2.375rem; height: 2.375rem; border-radius: calc(var(--radius) * 1.5 - .4rem); background: var(--accent); color: var(--on-accent) } .go.stop { background: var(--soft); color: var(--text) } .go.stop svg { fill: currentColor }
.past { display: flex; flex-direction: column; gap: .125rem } .past button { display: grid; grid-template-columns: 1fr auto; gap: .75rem; align-items: baseline; padding: .6rem .75rem; border-radius: 8px } .past button:hover, .past [aria-current] { background: var(--soft) } .past span { overflow: hidden; text-overflow: ellipsis; white-space: nowrap }
.sr { position: absolute; width: 1px; height: 1px; overflow: hidden; clip-path: inset(50%); white-space: nowrap }
@keyframes turn { to { rotate: 360deg } }
@container (max-width: 30rem) { .wide { padding-inline: .875rem } .user { max-width: 92% } .icon { width: 2.5rem; height: 2.5rem } .inside { padding-inline-start: 0 } }
@media (pointer: coarse) { .under { margin-inline-start: -.75rem; height: 2.5rem } .go, .icon { min-width: 2.5rem; min-height: 2.5rem } .head, .step > summary { min-height: 2.5rem } }
@media (prefers-reduced-motion: reduce) { *, *::before { transition: none !important } .mark[data-state=running]::before { animation-duration: 4s } }
`;

/** <lane-chat src="/lane">. Attributes: token; chat, the id of one to go on with; placeholder; greeting; theme="light" or "dark"
    (otherwise that of the page, see color-scheme); bare, without the line on top. In a slot named "empty" you can put what is
    shown before the first message. Methods: send(text), fresh(), show(id). It tells when a chat begins or changes with a "chat" event.
    Looks: the variables --lane-font, -mono, -text, -bg, -muted, -line, -soft, -accent, -on-accent, -radius, -width, and ::part(…). */
export class LaneChat extends (globalThis.HTMLElement ?? class {}) {
  static renderers = new Map();

  /** Draw a kind of block yourself: LaneChat.render("tool", (block, chat) => Node). null: do not show it. */
  static render(kind, f) {
    this.renderers.set(kind, f);
  }

  /** All that it says itself; change it for another language. */
  static words = {
    greeting: "What can I do for you?", placeholder: "Write a message", steer: "Add something while it works", send: "Send", stop: "Stop", chat: "Conversation",
    fresh: "New chat", past: "Earlier chats", none: "No earlier chats", back: "Back", copy: "Copy", latest: "Go to the latest message",
    working: "Working", waiting: "Waiting for work in the background", done: "Done", thinking: "Thinking", thought: "Thought about it", queued: "It reads this with its next step", unread: "It has not read this",
    writing: (n) => `Writing code, ${n} characters`, steps: (n) => `${n} steps`, asks: (name) => `${name} asks`, own: "or write your answer below", reconnecting: "Connection lost. Trying again…", unsent: "Not sent, there is no connection.",
    agent: { waiting: "Waiting for its turn", starting: "Starting", failed: "Failed", stopped: "Stopped", paused: "Paused" }, state: { running: "Running", done: "Done", failed: "Failed" },
  };

  static observedAttributes = ["src", "chat", "placeholder", "greeting", "bare"];

  #ui;
  #views;
  #dirty = new Set();
  #soon = 0;
  #stick = true;
  #at = "";  // the agent whose conversation is shown; "" is the visitor's own
  #back = new Map();
  #offs = [];
  #token;
  #began;  // when the visitor began to write what is in the box
  #unsent;  // takes back what was given back, if it had arrived after all

  connectedCallback() {
    for (const k of ["src", "token"]) {  // set before this class was there
      if (Object.hasOwn(this, k)) {
        const v = this[k];
        delete this[k];
        this[k] = v;
      }
    }
    this.#build();
    this.#start(this.chat?.id ?? this.getAttribute("chat") ?? this.#kept());
  }

  disconnectedCallback() {
    this.#end();
  }

  attributeChangedCallback(name, old, now) {
    if (!this.#ui || !this.isConnected || old === now) return;
    if (name === "src") this.#start(this.getAttribute("chat") ?? this.#kept());
    else if (name === "chat") this.#start(now);
    else this.#show();
  }

  get src() {
    return this.getAttribute("src") ?? "/lane";
  }
  set src(url) {
    this.setAttribute("src", url);
  }
  get token() {
    return this.#token ?? this.getAttribute("token");
  }
  /** Set as a property it is not seen in the page. */
  set token(token) {
    this.#token = token;
    if (this.#ui && this.isConnected) this.#start(this.chat?.id);
  }

  /** Send a message as the visitor would. */
  send(text) {
    const mine = el("div.user.sending", {}, el("div.words", {}, text)), chat = this.chat, box = this.#ui.text;
    const count = () => [...chat.blocks.values()].filter((b) => b.kind === "user" && !b.agent && b.text === text).length;
    const before = chat.id && !chat.title ? Infinity : count();  // as long as it loads nobody knows which ones are old
    this.#unsent = null;
    mine.text = text;
    this.#ui.sending.append(mine);
    this.#stick = true;
    this.#go("");
    this.#say("");
    const sent = chat.send(text), fresh = !chat.id;
    this.#show();
    const begun = fresh && chat.on("status", () => {
      if (!chat.id) return;
      begun();
      if (chat === this.chat) this.#keep(chat.id);
    });
    sent.then(null, (e) => {
      if (chat !== this.chat) return;
      if ((e.status || !(e instanceof LaneError)) && count() <= before) {  // it was not sent: give it back
        const typed = box.value;
        box.setRangeText(typed ? `\n\n${text}` : text, typed.length, typed.length, typed ? "preserve" : "end");
        this.#size();
        this.#say(e.status ? e.message : LaneChat.words.unsent, true);
        this.#unsent = () => count() > before && box.value === text && (box.value = "", this.#size(), this.#say(""));
      }
      mine.remove();
      this.#show();
    });
    return sent;
  }

  /** Begin a new chat. */
  fresh() {
    this.#keep(null);
    this.#start(null);
    this.#ui.text.focus();
  }

  /** Go on with the chat that has this id. */
  show(id) {
    this.#start(id);
    this.#keep(id);
  }

  // -- inside -------------------------------------------------------------------------------------------------------------------------

  #kept() {
    try {
      return sessionStorage.getItem(`lane ${this.src}`);
    } catch { /* not allowed here */ }
  }

  /** Remember the chat, so that it is still there when the page is loaded again. */
  #keep(id) {
    try {
      id ? sessionStorage.setItem(`lane ${this.src}`, id) : sessionStorage.removeItem(`lane ${this.src}`);
    } catch { /* not allowed here */ }
    this.dispatchEvent(new CustomEvent("chat", { detail: id }));
  }

  #build() {
    if (this.#ui) return;
    const root = this.shadowRoot ?? this.attachShadow({ mode: "open" }), words = LaneChat.words;
    const style = new CSSStyleSheet();
    style.replaceSync(STYLE);
    root.adoptedStyleSheets = [style];
    const u = (this.#ui = {});
    const button = (what, label, d, onclick, more) => (u[what] = el("button.icon", { type: "button", "aria-label": label, title: label, onclick, ...more }, icon(d)));
    u.header = el("header", { part: "header" },
      button("back", words.back, ICONS.back, () => this.#up()), (u.title = el("h2", { tabindex: "-1" })),
      button("past", words.past, ICONS.past, () => this.#list(), { "aria-expanded": "false" }), button("new", words.fresh, ICONS.plus, () => this.fresh()));
    u.empty = el("div.empty", { part: "empty" }, el("slot", { name: "empty" }, (u.greeting = el("span"))));
    u.sending = el("div.list");
    u.working = el("div.working", { part: "working" }, el("span.mark", { "data-state": "running" }), (u.doing = el("span")));
    u.chats = el("div.past");
    u.wide = el("div.wide");
    u.log = el("div.log", { part: "log", role: "log", tabindex: "0", "aria-label": words.chat, onscroll: () => {
      this.#stick = u.log.scrollHeight - u.log.scrollTop - u.log.clientHeight < 60;
      u.latest.hidden = this.#stick;
    } }, u.wide);
    u.says = el("p.says", { role: "alert" });
    u.questions = el("div.questions");
    u.text = el("textarea", { part: "input", rows: "1", oninput: () => (this.#began = u.text.value.trim() ? this.#began ?? Date.now() : undefined, this.#size(), this.#show()), onkeydown: (e) => {
      if (e.key !== "Enter" || e.shiftKey || e.isComposing || e.keyCode === 229 || matchMedia("(pointer: coarse)").matches) return;
      e.preventDefault();
      this.#submit();
    } });
    u.stop = el("button.go.stop", { type: "button", part: "stop", "aria-label": words.stop, title: words.stop, onclick: () => this.chat.stop().catch((e) => this.#say(e.message, true)) }, icon(ICONS.stop));
    u.send = el("button.go", { part: "send", "aria-label": words.send, title: words.send }, icon(ICONS.send));
    u.form = el("form", { part: "composer", onsubmit: (e) => (e.preventDefault(), this.#submit()) }, u.text, u.stop, u.send);
    button("latest", words.latest, ICONS.down, () => (this.#stick = true, this.#down()));
    u.latest.classList.add("latest");
    u.latest.hidden = true;
    u.low = el("div.wide.low", {}, u.latest, u.says, u.questions, u.form);
    u.status = el("div.sr", { role: "status" });
    root.append(el("div.frame", { part: "frame", onkeydown: (e) => e.key === "Escape" && (this.#at || u.listing) && (e.stopPropagation(), this.#up()) }, u.header, u.log, u.low, u.status));
    new ResizeObserver(() => this.#down()).observe(u.log);
  }

  #end() {
    this.#offs.splice(0).forEach((off) => off());
    this.chat?.close();
  }

  /** Show the chat with this id, or an empty one. */
  #start(id) {
    this.#end();
    this.lane = new Lane(this.src, { token: this.token });
    const chat = (this.chat = new Chat(this.lane, id || undefined)), u = this.#ui;
    const mark = (b) => {
      this.#dirty.add(b);
      this.#soon ||= requestAnimationFrame(() => this.#draw());
    };
    this.#clear();
    this.#offs = [
      chat.on("block", mark), chat.on("agent", mark), chat.on("reset", () => this.#clear()), chat.on("question", (q) => this.#question(q)),
      chat.on("status", (s) => {
        const word = chat.busy ? LaneChat.words[s] : s === "idle" ? LaneChat.words.done : LaneChat.words.agent[s];
        if (chat.turned !== chat.busy) chat.turned = chat.busy, u.status.textContent = chat.busy || s !== "idle" || u.status.textContent ? word : "";
        if (!chat.busy) u.sending.replaceChildren();  // in case it was changed on its way
        this.#show();
      }),
      chat.on("connected", (is) => {
        clearTimeout(this.lost);
        if (is) this.#say("");
        else this.lost = setTimeout(() => this.#say(LaneChat.words.reconnecting), 1500);
      }),
      chat.on("error", (e) => {
        clearTimeout(this.lost);
        if (e.status === 404 && !this.hasAttribute("chat")) return this.#keep(null), this.#start(null);  // we remembered one that is gone
        this.#say(e.message, true);
      }),
      () => clearTimeout(this.lost),
    ];
    this.#say("");
    u.sending.replaceChildren();
    this.#go("");
  }

  #clear() {
    this.#dirty.clear();
    this.#views = new Map();
    this.#ui.questions.replaceChildren();
    this.#view("");
    this.#go(this.#at);
  }

  #view(agent) {
    let v = this.#views.get(agent);
    if (!v) {
      this.#views.set(agent, (v = new View(this.chat, agent, (name, from) => this.#go(name, from))));
      for (const b of this.chat.blocks.values()) if ((b.agent ?? "") === agent) v.draw(b);
    }
    return v;
  }

  /** Bring the page up to date, at most once per frame. */
  #draw() {
    this.#soon = 0;
    const cards = new Set();
    for (const b of this.#dirty) {
      if (b.kind || b.state === "gone") {
        this.#views.get(b.agent ?? "")?.draw(b);
        if (b.agent) cards.add(b.agent);
        else if (b.kind === "user" && !b.sender) this.#arrived(b);
      } else cards.add(b.name);
    }
    this.#dirty.clear();
    for (const v of this.#views.values()) for (const name of cards) v.cards?.get(name)?.();
    this.#show();
    this.#down();
  }

  #arrived(b) {
    if (b.known) return;
    Object.defineProperty(b, "known", { value: true });  // not one of its fields
    [...this.#ui.sending.children].find((x) => x.text === b.text)?.remove();
    this.#unsent?.();
  }

  #down() {
    if (this.#stick && !this.#ui.listing) this.#ui.log.scrollTop = this.#ui.log.scrollHeight;
  }

  /** Show the conversation with an agent; "" is the visitor's own. */
  #go(agent, from) {
    const u = this.#ui, old = this.#at;
    if (from) this.#back.set(agent, { from, top: u.log.scrollTop, agent: old });
    this.#at = agent;
    u.listing = false;
    u.wide.replaceChildren(this.#view(agent).node, ...(agent ? [] : [u.empty, u.sending]), u.working);
    this.#show();
    if (from) this.#stick = true, this.#down(), u.title.focus();
  }

  #up() {
    if (this.#ui.listing) {
      const { stick, top } = this.#ui.listing;
      this.#go(this.#at);
      this.#stick = stick;
      this.#ui.log.scrollTop = top;
      this.#down();
      return this.#ui.past.focus();
    }
    const { from, top, agent } = this.#back.get(this.#at) ?? { agent: "" };
    this.#go(agent);
    this.#stick = false;
    this.#ui.log.scrollTop = top ?? 0;
    from?.focus();
  }

  async #list() {
    const u = this.#ui;
    if (u.listing) return this.#up();
    try {
      const all = await this.lane.chats(), day = (t) => new Date(t).toLocaleDateString(undefined, { dateStyle: "medium" });
      const when = (t) => (day(t) === day(Date.now()) ? new Date(t).toLocaleTimeString(undefined, { timeStyle: "short" }) : day(t));
      u.listing ||= { stick: this.#stick, top: u.log.scrollTop };
      u.chats.replaceChildren(...(all.length ? all.map((c) => el("button", { type: "button", "aria-current": c.id === this.chat.id && "true", onclick: () => this.show(c.id) },
        el("span", {}, c.title), el("small", {}, c.status === "working" ? LaneChat.words.working : when(c.updated * 1000)))) : [el("div.empty", {}, LaneChat.words.none)]));
      u.wide.replaceChildren(u.chats);
      this.#show();
      u.chats.querySelector("button")?.focus();
    } catch (e) {
      this.#say(e.message, true);
    }
  }

  /** Everything around the conversation. */
  #show() {
    const u = this.#ui, words = LaneChat.words, a = this.#at && this.chat.agents.get(this.#at), busy = a ? !over(a.status) : this.chat.busy || u.sending.childElementCount > 0;
    const nothing = !this.chat.id && !u.sending.childElementCount;
    u.header.hidden = this.hasAttribute("bare") && !this.#at && !u.listing;
    u.title.textContent = u.listing ? words.past : this.#at || this.chat.title || "";
    u.back.hidden = !this.#at && !u.listing;
    u.past.setAttribute("aria-expanded", Boolean(u.listing));
    u.new.hidden = nothing && !u.listing;
    u.greeting.textContent = this.getAttribute("greeting") ?? words.greeting;
    u.empty.hidden = !nothing;
    u.working.hidden = !busy || this.#views.get(this.#at).running.size > 0;  // the step itself shows it
    u.doing.textContent = !a && this.chat.status === "waiting" ? words.waiting : words.working;
    u.log.setAttribute("aria-busy", busy);
    u.form.hidden = Boolean(this.#at || u.listing);
    u.stop.hidden = !this.chat.busy;
    u.send.hidden = this.chat.busy && !u.text.value.trim();
    u.text.placeholder = this.chat.busy ? words.steer : this.getAttribute("placeholder") ?? words.placeholder;
    u.text.setAttribute("aria-label", u.text.placeholder);
    if (u.listing) u.latest.hidden = true;
  }

  #say(text, error = false) {
    this.#ui.says.textContent = text;
    this.#ui.says.hidden = !text;
    this.#ui.says.classList.toggle("error", error);
  }

  #size() {
    const t = this.#ui.text;
    t.style.height = "";
    if (t.value) t.style.height = `${t.scrollHeight}px`;
  }

  #submit() {
    const u = this.#ui, text = u.text.value.trim();
    if (!text) return;
    const q = [...u.questions.children].find((n) => n.own), began = this.#began;
    u.text.value = "";
    this.#began = undefined;
    this.#size();
    if (q && began > q.shown + 500) q.say(q.options[text - 1] ?? text).then((ok) => ok || u.text.value || (u.text.value = text, this.#size()));  // as in the terminal: not what was begun before
    else this.send(text);
  }

  #question(q) {
    const u = this.#ui, old = [...u.questions.children].find((n) => n.asked === q.id);
    if (q.over || old) return old && q.over && (old.contains(this.shadowRoot.activeElement) && u.text.focus(), old.remove());
    const own = q.free && !q.agent;  // the message box writes to the visitor's own agent
    const say = async (answer) => {
      const all = node.querySelectorAll("button, input");
      all.forEach((b) => (b.disabled = true));
      try {
        await this.chat.answer(q.id, answer);
        return true;
      } catch (e) {
        this.#say(e.message, true);
        all.forEach((b) => (b.disabled = false));
      }
    };
    const input = el("input", { "aria-label": LaneChat.words.placeholder, onkeydown: (e) => e.key === "Enter" && !e.isComposing && input.value.trim() && say(input.value) });
    const node = el("div.question", { part: "question", role: "group", "aria-label": q.text }, q.agent && el("small", {}, LaneChat.words.asks(q.agent)), el("p", {}, String(q.text)),
      el("div.choices", {}, ...(q.options?.length ? q.options.map((o) => el("button", { type: "button", onclick: () => say(o) }, o)) : [input, el("button", { type: "button", onclick: () => input.value.trim() && say(input.value) }, LaneChat.words.send)])), own && q.options?.length ? el("small", {}, LaneChat.words.own) : null);
    Object.assign(node, { asked: q.id, own, say, options: q.options ?? [], shown: Date.now() });
    u.questions.append(node);
    u.status.textContent = q.text;
    this.#down();
  }
}

Object.assign(globalThis, { Lane, LaneChat });  // for scripts that are not modules
globalThis.customElements?.get("lane-chat") || globalThis.customElements?.define("lane-chat", LaneChat);
