"""Local knowledge: episodic memory, document search, help retrieval.

Everything here runs on this machine and stores one JSON file the
user can inspect.  Document search is TF-IDF cosine over chunks,
implemented in plain Python so it works with no extra packages.
If a local embedding model is present (sentence-transformers
installed AND a model directory configured on disk), search uses
it and says so in every result; otherwise results are labelled
"tfidf".  Nothing is downloaded and no document text leaves the
machine.  Web search is the one exception and only through a
provider the user configured themselves: with no provider set,
the tool reports that plainly instead of guessing.
"""
from __future__ import annotations
import logging

import hashlib
import json
import math
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections import Counter

log=logging.getLogger(__name__)

MAX_DOCUMENT_BYTES = 2_000_000
MAX_CHUNK_CHARS = 900
MAX_EPISODES = 1000
TEXT_SUFFIXES = {".txt", ".md", ".markdown", ".rst", ".csv", ".tsv",
                 ".json", ".log", ".py", ".js", ".html", ".htm",
                 ".xml", ".yaml", ".yml", ".toml", ".ini", ".cfg"}
_STOP = set(
    "the a an and or of to in on for with is are was were be been "
    "it its this that these those i you he she we they my your our "
    "at by from as not no do does did have has had will would can "
    "could should what when where which who how".split())


def tokenize(text):
    return [t for t in re.findall(r"[a-z0-9][a-z0-9_\-]*",
                                  (text or "").lower())
            if t not in _STOP and len(t) > 1]


class TfidfIndex:
    """Small exact TF-IDF cosine index.  Rebuilt from the stored
    chunks on each search: corpora here are personal-scale, and a
    rebuild can never drift out of sync with the store."""

    def __init__(self, docs):
        # docs: list of (key, text)
        self.keys = []
        self.vectors = []
        df = Counter()
        tokenised = []
        for key, text in docs:
            toks = tokenize(text)
            tokenised.append(toks)
            df.update(set(toks))
            self.keys.append(key)
        n = max(1, len(docs))
        self.idf = {t: math.log((n + 1) / (c + 0.5)) + 1.0
                    for t, c in df.items()}
        for toks in tokenised:
            self.vectors.append(self._vector(toks))

    def _vector(self, toks):
        counts = Counter(toks)
        vec = {t: (1.0 + math.log(c)) * self.idf.get(t, 1.0)
               for t, c in counts.items()}
        norm = math.sqrt(sum(v * v for v in vec.values())) or 1.0
        return {t: v / norm for t, v in vec.items()}

    def search(self, query, limit=8):
        qvec = self._vector(tokenize(query))
        if not qvec:
            return []
        scored = []
        for key, vec in zip(self.keys, self.vectors):
            score = sum(qvec[t] * vec.get(t, 0.0) for t in qvec)
            if score > 0:
                scored.append((key, round(score, 4)))
        scored.sort(key=lambda kv: -kv[1])
        return scored[:max(1, limit)]


def chunk_text(text, max_chars=MAX_CHUNK_CHARS):
    """Split text into chunks on paragraph boundaries, keeping the
    1-based line range of each chunk for citations."""
    chunks = []
    lines = (text or "").splitlines()
    buf, start = [], 1

    def flush(end_line):
        body = "\n".join(buf).strip()
        if body:
            chunks.append({"text": body, "line_start": start,
                           "line_end": end_line})

    for i, line in enumerate(lines, 1):
        if not buf:
            start = i
        if line.strip() == "" and sum(len(x) for x in buf) > 200:
            flush(i - 1)
            buf = []
            continue
        buf.append(line)
        if sum(len(x) + 1 for x in buf) >= max_chars:
            flush(i)
            buf = []
    if buf:
        flush(len(lines))
    if not chunks and (text or "").strip():
        chunks.append({"text": text.strip()[:max_chars],
                       "line_start": 1, "line_end": len(lines) or 1})
    return chunks


# Built-in help documents.  Original text about this product, used
# for help retrieval.  Each section is one citable chunk.
HELP_DOCS = [
    ("Confirmations",
     "DeskDora asks before deleting, sending, submitting or "
     "installing. Deleting, moving "
     "over an existing file, sending a message and anything that "
     "spends money always need a person to confirm. Money can "
     "always ask first in Settings under Autonomy. No "
     "category can be set to run without asking."),
    ("Autonomy categories",
     "Settings under Autonomy sets files, apps, web, messages and "
     "money to ask first or not run. The per-app list in "
     "Settings names apps the agent should not use, whatever the "
     "category setting says."),
    ("Memory and places",
     "The Memory view holds named places, app habits and goal "
     "habits learned from successful runs. Teaching a place, for "
     "example invoices pointing at a folder, lets later goals use "
     "that name. Entries can be forgotten one by one or cleared "
     "all at once. Memory stays in a local file."),
    ("Knowledge search",
     "The Memory view can index text documents you choose and "
     "search them on this machine. Results show the document, the "
     "line range and the matching passage so an answer can be "
     "checked against its source. Search matches words unless a "
     "local embedding model is configured."),
    ("Web search provider",
     "Web search is off until a provider is configured in "
     "Settings under Knowledge and search. Supported providers "
     "are a self-hosted SearXNG instance, Brave, Tavily, or a "
     "custom JSON endpoint. The query goes to that provider only. "
     "With nothing configured, DeskDora says so and does not "
     "search the web."),
    ("Sandbox desktop",
     "Settings under Sandbox desktop starts a separate nested "
     "desktop when the sandbox display tool is installed. It has its own "
     "home folder, checkpoints snapshot that folder, and the "
     "takeover switch pauses the agent so a person can drive. "
     "When the tools are missing the panel says unavailable and "
     "names what is missing. A sandbox is never reported as "
     "running unless its process is alive."),
    ("History, tags and transcripts",
     "History lists every run. A run can be pinned, archived and "
     "tagged, and its transcript can be exported as Markdown, "
     "plain text or JSON. The recorded steps of a run can be "
     "reviewed as a replay plan and run again as a normal task, "
     "with the same confirmations as any other task."),
    ("Cost caps",
     "Settings under Cost caps sets a per-run and per-day spend "
     "cap and a per-run token cap for paid planners. A cap of "
     "zero means not set. Local planners cost nothing and are not "
     "blocked by money caps."),
    ("MCP server and client",
     "DeskDora can be driven by an MCP client through the "
     "deskdora-mcp command, and can call tools from MCP servers "
     "configured in Settings. Runs started either way appear in "
     "History and keep the same confirmation rules."),
    ("Companion",
     "The phone companion opens at /companion.html on the local "
     "network. A PIN set in Settings unlocks its controls. The "
     "companion can start and queue tasks, confirm or deny a "
     "pending action, stop the agent, search memory and see the "
     "sandbox and cost-cap state."),
    ("Benchmark",
     "The Benchmark view shows measured task results, each "
     "checked against the task end state rather than the agent "
     "claim. The harness section lists the task specifications "
     "and can run the local fixture tasks, which exercise file "
     "operations in a throwaway folder and score every check."),
    ("Undo",
     "File changes a run makes are journaled. Undo in History "
     "reverses the moves of that run. If a file has changed "
     "since, undo reports the conflict instead of overwriting."),
]


def _now():
    return time.time()


class KnowledgeStore:
    """Documents, episodes and per-element docs in one JSON file."""

    def __init__(self, path, embedding_model_dir=""):
        self.path = path
        self.embedding_model_dir = embedding_model_dir or ""
        self._lock = threading.Lock()
        self.data = {"documents": [], "episodes": [], "elements": []}
        self._embedder = None
        self._embedder_tried = False
        self.load()

    # -- persistence -------------------------------------------------
    def load(self):
        if not os.path.exists(self.path):
            return
        try:
            with open(self.path) as fh:
                raw = json.load(fh)
            for key in self.data:
                if isinstance(raw.get(key), list):
                    self.data[key] = raw[key]
        except (OSError, ValueError):
            try:
                os.replace(self.path, self.path + ".corrupt")
            except OSError as _exc:
                log.warning('suppressed error in knowledge: %s',_exc)

    def save(self):
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(self.data, fh, indent=1)
        os.replace(tmp, self.path)

    # -- embedding honesty --------------------------------------------
    def embedding_status(self):
        """Whether a local embedding model can actually be used.
        Both halves must hold: the library importable and a model
        directory present on disk.  Nothing is downloaded."""
        if not self.embedding_model_dir:
            return {"available": False, "method": "tfidf",
                    "reason": "no local embedding model configured"}
        if not os.path.isdir(self.embedding_model_dir):
            return {"available": False, "method": "tfidf",
                    "reason": "configured embedding model folder "
                              "does not exist"}
        try:
            import sentence_transformers  # noqa: F401
        except Exception:
            return {"available": False, "method": "tfidf",
                    "reason": "sentence-transformers is not installed"}
        return {"available": True, "method": "embeddings",
                "model_dir": self.embedding_model_dir}

    def _embed(self, texts):
        if not self._embedder_tried:
            self._embedder_tried = True
            if self.embedding_status()["available"]:
                try:
                    from sentence_transformers import SentenceTransformer
                    self._embedder = SentenceTransformer(
                        self.embedding_model_dir)
                except Exception:
                    self._embedder = None
        if self._embedder is None:
            return None
        try:
            vecs = self._embedder.encode(list(texts),
                                         normalize_embeddings=True)
            return [[float(x) for x in v] for v in vecs]
        except Exception:
            return None

    def _rank(self, query, items, limit):
        """items: list of (key, text).  Returns [(key, score)] and
        the method actually used."""
        embedded = self._embed([query] + [t for _k, t in items]) \
            if items else None
        if embedded:
            q = embedded[0]
            scored = []
            for (key, _t), vec in zip(items, embedded[1:]):
                score = sum(a * b for a, b in zip(q, vec))
                if score > 0:
                    scored.append((key, round(score, 4)))
            scored.sort(key=lambda kv: -kv[1])
            return scored[:max(1, limit)], "embeddings"
        return TfidfIndex(items).search(query, limit), "tfidf"

    # -- documents ------------------------------------------------------
    def index_text(self, title, text, source="pasted text"):
        text = text or ""
        if not text.strip():
            raise ValueError("document text is empty")
        if len(text.encode("utf-8", "ignore")) > MAX_DOCUMENT_BYTES:
            raise ValueError("document is larger than 2 MB")
        doc_id = hashlib.sha256(
            (source + "\n" + text).encode()).hexdigest()[:16]
        chunks = []
        for i, c in enumerate(chunk_text(text)):
            chunks.append({"id": f"{doc_id}:{i}", **c})
        doc = {"id": doc_id, "title": title or source,
               "source": source, "indexed_at": _now(),
               "chunks": chunks, "chars": len(text)}
        with self._lock:
            self.data["documents"] = [
                d for d in self.data["documents"]
                if d["id"] != doc_id]
            self.data["documents"].append(doc)
            self.save()
        return {k: doc[k] for k in
                ("id", "title", "source", "indexed_at", "chars")} | \
            {"chunk_count": len(chunks)}

    def index_file(self, path):
        path = os.path.expanduser(path or "")
        if not os.path.isfile(path):
            raise ValueError(f"no such file: {path}")
        suffix = os.path.splitext(path)[1].lower()
        if suffix and suffix not in TEXT_SUFFIXES:
            raise ValueError(
                f"{suffix} files are not indexed; text formats only")
        if os.path.getsize(path) > MAX_DOCUMENT_BYTES:
            raise ValueError("document is larger than 2 MB")
        with open(path, "rb") as fh:
            raw = fh.read()
        if b"\x00" in raw[:4096]:
            raise ValueError("file looks binary, not text")
        text = raw.decode("utf-8", "replace")
        return self.index_text(os.path.basename(path), text,
                               source=path)

    def index_folder(self, folder, limit=200):
        folder = os.path.expanduser(folder or "")
        if not os.path.isdir(folder):
            raise ValueError(f"no such folder: {folder}")
        indexed, skipped = [], []
        for root, dirs, files in os.walk(folder):
            dirs[:] = [d for d in dirs if not d.startswith(".")]
            for name in sorted(files):
                if len(indexed) >= limit:
                    break
                if os.path.splitext(name)[1].lower() \
                        not in TEXT_SUFFIXES:
                    continue
                path = os.path.join(root, name)
                try:
                    indexed.append(self.index_file(path))
                except (ValueError, OSError) as exc:
                    skipped.append({"path": path, "reason": str(exc)})
        return {"indexed": indexed, "skipped": skipped}

    def documents(self):
        return [{k: d.get(k) for k in
                 ("id", "title", "source", "indexed_at", "chars")}
                | {"chunk_count": len(d.get("chunks") or [])}
                for d in self.data["documents"]]

    def remove_document(self, doc_id):
        with self._lock:
            before = len(self.data["documents"])
            self.data["documents"] = [
                d for d in self.data["documents"]
                if d["id"] != doc_id]
            if len(self.data["documents"]) == before:
                return False
            self.save()
            return True

    def search_documents(self, query, limit=8):
        items, by_key = [], {}
        for doc in self.data["documents"]:
            for chunk in doc.get("chunks") or []:
                items.append((chunk["id"],
                              doc["title"] + "\n" + chunk["text"]))
                by_key[chunk["id"]] = (doc, chunk)
        ranked, method = self._rank(query, items, limit)
        hits = []
        for key, score in ranked:
            doc, chunk = by_key[key]
            hits.append({
                "kind": "document", "score": score, "method": method,
                "title": doc["title"], "source": doc["source"],
                "passage": chunk["text"][:600],
                "citation": {
                    "document_id": doc["id"], "title": doc["title"],
                    "source": doc["source"],
                    "chunk_id": chunk["id"],
                    "line_start": chunk["line_start"],
                    "line_end": chunk["line_end"],
                    "quote": chunk["text"][:240]}})
        return hits

    # -- episodes: what happened, in order ------------------------------
    def add_episode(self, goal, status, summary="", steps=None,
                    tags=None, when=None, run_id=""):
        episode = {
            "id": uuid.uuid4().hex[:12], "goal": goal or "",
            "status": status or "", "summary": summary or "",
            "steps": list(steps or [])[:50],
            "tags": [str(t)[:40] for t in (tags or [])][:10],
            "run_id": run_id or "", "when": when or _now()}
        with self._lock:
            self.data["episodes"].append(episode)
            self.data["episodes"] = \
                self.data["episodes"][-MAX_EPISODES:]
            self.save()
        return episode

    def episodes(self, limit=50):
        return list(reversed(self.data["episodes"]))[:max(1, limit)]

    def search_episodes(self, query, limit=8, extra_episodes=None):
        pool = list(self.data["episodes"]) + list(extra_episodes or [])
        items = []
        by_key = {}
        for i, ep in enumerate(pool):
            key = ep.get("id") or f"extra-{i}"
            text = " ".join([ep.get("goal", ""), ep.get("summary", ""),
                             " ".join(ep.get("tags") or []),
                             " ".join(str(s) for s in
                                      ep.get("steps") or [])])
            items.append((key, text))
            by_key[key] = ep
        ranked, method = self._rank(query, items, limit)
        return [{"kind": "episode", "score": score, "method": method,
                 "title": by_key[key].get("goal", ""),
                 "source": "run history",
                 "passage": by_key[key].get("summary")
                 or by_key[key].get("goal", ""),
                 "episode": by_key[key],
                 "citation": {"episode_id": key,
                              "run_id": by_key[key].get("run_id", ""),
                              "when": by_key[key].get("when")}}
                for key, score in ranked]

    def narrative(self, days=7, extra_episodes=None):
        """A plain-words account of recent activity, built only
        from recorded episodes.  Counts and goals, no invention."""
        cutoff = _now() - max(1, days) * 86400
        pool = [e for e in list(self.data["episodes"])
                + list(extra_episodes or [])
                if (e.get("when") or 0) >= cutoff]
        pool.sort(key=lambda e: e.get("when") or 0)
        if not pool:
            return {"days": days, "episodes": 0,
                    "text": f"No recorded runs in the last {days} "
                            "days."}
        by_status = Counter(e.get("status") or "unknown"
                            for e in pool)
        goals = Counter((e.get("goal") or "").strip().lower()
                        for e in pool if e.get("goal"))
        repeated = [(g, c) for g, c in goals.most_common(3) if c > 1]
        lines = [f"In the last {days} days DeskDora recorded "
                 f"{len(pool)} run(s): "
                 + ", ".join(f"{c} {s}" for s, c in
                             sorted(by_status.items())) + "."]
        recent = pool[-5:]
        lines.append("Most recent: " + "; ".join(
            f"{e.get('goal') or 'untitled'} "
            f"({e.get('status') or 'unknown'})" for e in recent)
            + ".")
        if repeated:
            lines.append("Repeated goals: " + "; ".join(
                f"{g} ({c} times)" for g, c in repeated) + ".")
        return {"days": days, "episodes": len(pool),
                "by_status": dict(by_status),
                "text": " ".join(lines)}

    # -- per-element documentation --------------------------------------
    def record_element(self, app, role, name, description="",
                       source="observed"):
        app, role, name = (app or "").strip(), (role or "").strip(), \
            (name or "").strip()
        if not name:
            raise ValueError("element name is required")
        key = f"{app.lower()}|{role.lower()}|{name.lower()}"
        with self._lock:
            for el in self.data["elements"]:
                if el["key"] == key:
                    el["seen"] = el.get("seen", 1) + 1
                    el["last_seen"] = _now()
                    if description:
                        el["description"] = description
                    self.save()
                    return el
            el = {"key": key, "app": app, "role": role, "name": name,
                  "description": description or "", "source": source,
                  "seen": 1, "first_seen": _now(),
                  "last_seen": _now()}
            self.data["elements"].append(el)
            self.save()
            return el

    def ingest_observation(self, app, elements):
        """Learn element docs from one accessibility observation:
        a list of dicts with role/name keys."""
        count = 0
        for el in elements or []:
            name = el.get("name") or ""
            if not name:
                continue
            self.record_element(app or el.get("app", ""),
                                el.get("role", ""), name,
                                el.get("description", ""))
            count += 1
        return count

    def elements(self, app="", query="", limit=100):
        rows = self.data["elements"]
        if app:
            rows = [e for e in rows
                    if e["app"].lower() == app.lower()]
        if query:
            items = [(e["key"],
                      f"{e['app']} {e['role']} {e['name']} "
                      f"{e['description']}") for e in rows]
            ranked, _m = self._rank(query, items, limit)
            by_key = {e["key"]: e for e in rows}
            return [by_key[k] | {"score": s} for k, s in ranked]
        return sorted(rows, key=lambda e: -e.get("seen", 0))[:limit]

    # -- help retrieval ---------------------------------------------------
    def search_help(self, query, limit=5):
        items = [(title, title + "\n" + body)
                 for title, body in HELP_DOCS]
        ranked, method = self._rank(query, items, limit)
        bodies = dict(HELP_DOCS)
        return [{"kind": "help", "score": score, "method": method,
                 "title": title, "source": "DeskDora help",
                 "passage": bodies[title],
                 "citation": {"help_section": title}}
                for title, score in ranked]

    # -- combined search and extractive answer ----------------------------
    def search(self, query, limit=8, kinds=None, extra_episodes=None):
        kinds = kinds or ("document", "episode", "help", "element")
        hits = []
        if "document" in kinds:
            hits += self.search_documents(query, limit)
        if "episode" in kinds:
            hits += self.search_episodes(query, limit,
                                         extra_episodes)
        if "help" in kinds:
            hits += self.search_help(query, min(limit, 5))
        if "element" in kinds:
            for el in self.elements(query=query, limit=min(limit, 5)):
                hits.append({
                    "kind": "element", "score": el.get("score", 0),
                    "method": "tfidf",
                    "title": f"{el['app']} {el['role']} "
                             f"{el['name']}".strip(),
                    "source": "element documentation",
                    "passage": el["description"] or
                    f"{el['role']} named {el['name']} in "
                    f"{el['app']}, seen {el['seen']} time(s).",
                    "citation": {"element_key": el["key"]}})
        hits.sort(key=lambda h: -h["score"])
        return {"query": query, "method":
                self.embedding_status()["method"],
                "embedding": self.embedding_status(),
                "hits": hits[:max(1, limit)]}

    def answer(self, query, limit=5, extra_episodes=None):
        """Extractive answer: sentences lifted from the best
        passages, each carrying its citation number.  When nothing
        matches, that is the answer."""
        result = self.search(query, limit=limit,
                             extra_episodes=extra_episodes)
        hits = result["hits"]
        if not hits:
            return {"query": query, "answer":
                    "Nothing in local memory, documents or help "
                    "matches that.", "citations": [],
                    "method": result["method"]}
        parts, citations = [], []
        for i, hit in enumerate(hits, 1):
            passage = " ".join(hit["passage"].split())
            parts.append(f"{passage[:320]} [{i}]")
            citations.append({"n": i, "kind": hit["kind"],
                              "title": hit["title"],
                              **hit["citation"]})
        return {"query": query, "answer": " ".join(parts),
                "citations": citations, "method": result["method"]}

    def status(self):
        return {"documents": len(self.data["documents"]),
                "chunks": sum(len(d.get("chunks") or [])
                              for d in self.data["documents"]),
                "episodes": len(self.data["episodes"]),
                "elements": len(self.data["elements"]),
                "help_sections": len(HELP_DOCS),
                "embedding": self.embedding_status()}


# ----------------------------------------------------------------------
# Web search: caller-configured provider only.
# ----------------------------------------------------------------------

WEB_PROVIDERS = ("searxng", "brave", "tavily", "custom_json")


class WebSearchTool:
    """Search the web through a provider the user configured.

    Config shape: {"provider": "", "endpoint": "", "api_key": ""}.
    An empty provider means unconfigured and every call says so.
    The endpoint is the caller's own choice (a self-hosted
    SearXNG on the LAN is a normal setup), so no host filtering
    is applied beyond requiring http or https.
    """

    def __init__(self, config=None, opener=None, timeout=15):
        cfg = config or {}
        self.provider = (cfg.get("provider") or "").strip().lower()
        self.endpoint = (cfg.get("endpoint") or "").strip()
        self.api_key = cfg.get("api_key") or ""
        self.timeout = timeout
        self._opener = opener or urllib.request.urlopen

    def status(self):
        # The endpoint is the caller's choice, but only over
        # http/https: a file:// endpoint would turn search into
        # a local file read.
        scheme = urllib.parse.urlparse(self.endpoint).scheme.lower()
        configured = self.provider in WEB_PROVIDERS and bool(
            self.endpoint or self.provider in ("brave", "tavily"))
        if self.endpoint and scheme not in ("http", "https"):
            configured = False
        if self.provider in ("brave", "tavily") and not self.api_key:
            configured = False
        return {"configured": configured, "provider": self.provider,
                "endpoint": self.endpoint,
                "has_key": bool(self.api_key),
                "providers": list(WEB_PROVIDERS),
                "note": "" if configured else
                "Web search is not configured. Set a provider in "
                "Settings under Knowledge and search."}

    def _request(self, url, headers=None, body=None):
        req = urllib.request.Request(
            url, data=body,
            headers={"User-Agent": "DeskDora", **(headers or {})})
        with self._opener(req, timeout=self.timeout) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))

    def search(self, query, limit=8):
        st = self.status()
        if not st["configured"]:
            return {"configured": False, "query": query,
                    "results": [], "error": st["note"]}
        if not (query or "").strip():
            return {"configured": True, "query": query,
                    "results": [], "error": "query is empty"}
        limit = max(1, min(int(limit or 8), 20))
        try:
            if self.provider == "searxng":
                base = self.endpoint.rstrip("/")
                url = base + "/search?" + urllib.parse.urlencode(
                    {"q": query, "format": "json"})
                data = self._request(url)
                rows = data.get("results") or []
            elif self.provider == "brave":
                url = ("https://api.search.brave.com/res/v1/web/"
                       "search?" + urllib.parse.urlencode(
                           {"q": query, "count": limit}))
                data = self._request(url, headers={
                    "X-Subscription-Token": self.api_key,
                    "Accept": "application/json"})
                rows = (data.get("web") or {}).get("results") or []
            elif self.provider == "tavily":
                body = json.dumps({
                    "api_key": self.api_key, "query": query,
                    "max_results": limit}).encode()
                data = self._request(
                    "https://api.tavily.com/search",
                    headers={"Content-Type": "application/json"},
                    body=body)
                rows = data.get("results") or []
            else:  # custom_json
                sep = "&" if "?" in self.endpoint else "?"
                url = self.endpoint + sep + urllib.parse.urlencode(
                    {"q": query, "limit": limit})
                headers = {"Authorization": f"Bearer {self.api_key}"} \
                    if self.api_key else {}
                data = self._request(url, headers=headers)
                rows = data.get("results") if isinstance(data, dict) \
                    else data
                rows = rows or []
        except (urllib.error.URLError, OSError, ValueError) as exc:
            return {"configured": True, "query": query, "results": [],
                    "error": f"web search provider failed: {exc}"}
        results = []
        for row in rows[:limit]:
            if not isinstance(row, dict):
                continue
            results.append({
                "title": row.get("title") or "",
                "url": row.get("url") or row.get("link") or "",
                "snippet": row.get("content") or
                row.get("description") or row.get("snippet") or ""})
        return {"configured": True, "provider": self.provider,
                "query": query, "results": results, "error": ""}
