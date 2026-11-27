"""Run a loopback-only repository viewer: python -m gita.web."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
from tempfile import TemporaryFile
from threading import BoundedSemaphore
from urllib.parse import parse_qs, urlsplit
import weakref

from gita.index import context_pack, coupling, query as index_query
from gita.index.model import GitOid
from gita.mcp.tools import (
    diff_tool, history_tool, id_tool, index_tool, show_tool, source_tool,
)
from gita.vcs.git import CommittedRepo, Repo
from gita.web.demo import create_demo, git


ASSETS = Path(__file__).parent
SCOPE = "relay"
BUDGET = 60000
INLINE_ENTITY_LIMIT = 500
CLI_SLOTS = BoundedSemaphore(2)


class _PinnedReader:
    """Owns a single read-only CommittedRepo + IndexSession on a dedicated thread."""

    def __init__(self, repo: Path, scope: str, generation: str):
        self._repo_path = str(repo)
        self._scope = scope
        self._generation = generation
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="gita-web-reader")
        self._repository: CommittedRepo | None = None
        self._session: index_query.IndexSession | None = None
        self._closed = False

    def _ensure_session(self) -> index_query.IndexSession:
        if self._closed:
            raise ValueError("Reader has been closed.")
        if self._session is None:
            self._repository = CommittedRepo(self._repo_path)
            self._session = index_query.open_index(self._repository, self._scope, self._generation)
        return self._session

    def run(self, fn):
        if self._closed:
            raise ValueError("Reader has been closed.")
        return self._executor.submit(lambda: fn(self._ensure_session())).result()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True

        def _cleanup() -> None:
            if self._session is not None:
                self._session.close()
                self._session = None
            if self._repository is not None:
                self._repository.close()
                self._repository = None

        try:
            self._executor.submit(_cleanup).result(timeout=5)
        except Exception:
            pass
        finally:
            self._executor.shutdown(wait=False)


class DemoView:
    def __init__(self, repo: Path, scope: str = SCOPE):
        self.repo = repo.resolve()
        self.scope = scope
        self.commits = []
        for record in git(self.repo, "log", "--first-parent", "--format=%H%x00%s%x00%an%x00%as").splitlines():
            sha, subject, author, date = record.split("\0")
            self.commits.append({"sha": sha, "subject": subject, "author": author, "date": date})
        if not self.commits:
            raise ValueError("The repository needs at least one committed revision.")
        self.head = self.commits[0]["sha"]
        self._object_format = "sha256" if len(self.head) == 64 else "sha1"
        self.branch = git(self.repo, "rev-parse", "--abbrev-ref", "HEAD") or "HEAD"
        self.revisions = {commit["sha"] for commit in self.commits}
        self.tags = []
        tag_records = git(
            self.repo, "for-each-ref",
            "--format=%(refname:short)%00%(*objectname)%00%(objectname)", "refs/tags",
        )
        for line in tag_records.splitlines():
            parts = line.split("\0")
            if len(parts) != 3:
                continue
            name, peeled, target = parts
            sha = peeled or target
            if sha in self.revisions:
                self.tags.append({"name": name, "sha": sha})
        self.status = index_tool(str(self.repo), scope=self.scope)
        if self.status.get("error"):
            raise ValueError(f"Index unavailable: {self.status['error']}")
        self.generation = self.status["generation"]
        self._reader = _PinnedReader(self.repo, self.scope, self.generation)
        self._finalizer = weakref.finalize(self, self._reader.close)
        self._reader.run(lambda session: None)

    def close(self) -> None:
        self._reader.close()

    def _oid(self, sha: str) -> GitOid:
        return GitOid.from_hex(self._object_format, sha)

    def revision(self, value: str | None) -> str:
        value = value or self.head
        if value not in self.revisions:
            raise ValueError("Select a commit from this repository's history.")
        return value

    @lru_cache(maxsize=32)
    def catalog(self, at: str) -> dict:
        try:
            result = self._reader.run(
                lambda session: session.catalog(self._oid(at), include_entities_up_to=INLINE_ENTITY_LIMIT),
            )
        except index_query.QueryError as error:
            raise ValueError(str(error)) from error
        return {
            "entities": result["entities"],
            "files": result["files"],
            "total_files": result["total_files"],
            "total_entities": result["total_entities"],
            "entities_lazy": result["entities_lazy"],
            "coverage": result["coverage"],
        }

    @lru_cache(maxsize=256)
    def file_entities(self, path: str, at: str, limit: int = 1000) -> dict:
        try:
            result = self._reader.run(
                lambda session: session.file_entities(path.encode("utf-8"), self._oid(at), limit=limit),
            )
        except index_query.QueryError as error:
            raise ValueError(str(error)) from error
        return {
            "path": result["path"],
            "status": result["status"],
            "language": result["language"],
            "total": result["total"],
            "truncated": result["truncated"],
            "entities": result["entities"],
        }

    @lru_cache(maxsize=128)
    def search_entities(self, query_text: str, at: str, limit: int = 100) -> dict:
        try:
            result = self._reader.run(
                lambda session: session.search_entities(query_text, self._oid(at), limit=limit),
            )
        except index_query.QueryError as error:
            raise ValueError(str(error)) from error
        return {
            "query": result["query"],
            "total": result["total"],
            "truncated": result["truncated"],
            "entities": result["entities"],
        }

    def bootstrap(self) -> dict:
        default_base = next((tag["sha"] for tag in self.tags if tag["name"] == "v0.2.0"),
                            self.commits[min(1, len(self.commits) - 1)]["sha"])
        try:
            catalog_data = self.catalog(self.head)
        except ValueError:
            try:
                fallback = self._reader.run(
                    lambda session: session.catalog(None, include_entities_up_to=INLINE_ENTITY_LIMIT),
                )
            except index_query.QueryError as error:
                raise ValueError(str(error)) from error
            catalog_data = {
                "entities": fallback["entities"],
                "files": fallback["files"],
                "total_files": fallback["total_files"],
                "total_entities": fallback["total_entities"],
                "entities_lazy": fallback["entities_lazy"],
                "coverage": fallback["coverage"],
            }
        return {"name": self.repo.name, "branch": self.branch, "commits": self.commits,
                "tags": self.tags, "head": self.head, "base": default_base,
                "scope": self.scope, "generation": self.generation,
                "freshness": self.status.get("freshness"), **catalog_data}

    @lru_cache(maxsize=64)
    def compare(self, base: str, head: str) -> dict:
        return diff_tool(str(self.repo), base=base, head=head, budget=12000)

    @lru_cache(maxsize=128)
    def patch(self, entity: str, base: str, head: str) -> dict:
        return show_tool(str(self.repo), entity=entity, base=base, head=head)

    @lru_cache(maxsize=128)
    def entity(self, entity: str, at: str) -> dict:
        identity = id_tool(str(self.repo), entity, at=at, scope=self.scope,
                           generation=self.generation, historical=True, budget=BUDGET)
        if identity.get("error"):
            return identity
        matches = identity.get("results", [])
        if len(matches) != 1:
            return {"error": {"message": "This name has multiple identities. Select a more specific entity."}}
        match = matches[0]
        occurrence = match.get("occurrence") or match.get("last_known_occurrence")
        history = history_tool(str(self.repo), entity=match["eid"], at=at, indexed=True,
                               scope=self.scope, generation=self.generation, limit=100, budget=BUDGET)
        source = source_tool(str(self.repo), occurrence, scope=self.scope, budget=BUDGET) if occurrence else None
        return {"identity": match, "history": history, "source": source,
                "coverage": identity["coverage"], "generation": self.generation}

    def hotspots(
        self, at: str, *, since: str | None = None, limit: int = 20,
        category: str | None = None, path_filter: str | None = None,
    ) -> dict:
        repo = Repo(self.repo)
        try:
            return self._reader.run(
                lambda session: context_pack.hotspots(
                    session,
                    repo=repo,
                    at=self._oid(at),
                    since=since or None,
                    limit=limit,
                    path_filter=path_filter or None,
                    category=category or None,
                ),
            )
        except index_query.QueryError as error:
            raise ValueError(str(error)) from error

    def related(self, entity: str, at: str, *, limit: int = 15) -> dict:
        try:
            def _run(session: index_query.IndexSession) -> dict:
                oid = self._oid(at)
                resolved = session.resolve(entity, at=oid, limit=20)
                if resolved["status"] != "unique":
                    return resolved
                eid = resolved["results"][0]["eid"]
                return coupling.related_entities(session, eid, at=oid, limit=limit)

            return self._reader.run(_run)
        except index_query.QueryError as error:
            raise ValueError(str(error)) from error

    def entity_context(self, entity: str, at: str, *, budget: int = 3000) -> dict:
        repo = Repo(self.repo)
        try:
            def _run(session: index_query.IndexSession) -> dict:
                committed = self._reader._repository
                assert committed is not None
                res = context_pack.entity_context(
                    repo,
                    committed,
                    session,
                    entity,
                    at=self._oid(at),
                    include_worktree=False,
                    budget=budget,
                )
                if res.get("status") == "unique":
                    res["status"] = "ok"
                return res

            return self._reader.run(_run)
        except index_query.QueryError as error:
            raise ValueError(str(error)) from error

    def api(self, route: str, params: dict[str, list[str]]) -> dict:
        def argument(name: str, default: str = "") -> str:
            values = params.get(name, [default])
            if len(values) != 1 or len(values[0]) > 2048:
                raise ValueError(f"Invalid {name} parameter.")
            return values[0]

        def int_argument(name: str, default: int, minimum: int, maximum: int) -> int:
            raw = argument(name, str(default)).strip()
            if not raw:
                return default
            if not raw.isdigit():
                raise ValueError(f"Invalid {name} parameter.")
            value = int(raw)
            if not minimum <= value <= maximum:
                raise ValueError(f"{name} must be between {minimum} and {maximum}.")
            return value

        if route == "/api/bootstrap":
            return self.bootstrap()
        if route == "/api/catalog":
            return self.catalog(self.revision(argument("at")))
        if route == "/api/file-entities":
            path = argument("path")
            if not path or "\0" in path:
                raise ValueError("Select a file path.")
            limit = int_argument("limit", 1000, 1, 5000)
            return self.file_entities(path, self.revision(argument("at")), limit=limit)
        if route == "/api/search-entities":
            query_text = argument("q", "")
            if "\0" in query_text:
                raise ValueError("Invalid search query.")
            limit = int_argument("limit", 100, 1, 500)
            return self.search_entities(query_text, self.revision(argument("at")), limit=limit)
        if route == "/api/diff":
            return self.compare(self.revision(argument("base")), self.revision(argument("head")))
        if route == "/api/hotspots":
            limit = int_argument("limit", 20, 1, 200)
            since = argument("since", "").strip() or None
            category = argument("category", "").strip() or None
            path_filter = argument("filter", "").strip() or None
            return self.hotspots(
                self.revision(argument("at")),
                since=since, limit=limit, category=category, path_filter=path_filter,
            )
        if route in {"/api/related", "/api/context"}:
            entity = argument("entity")
            if not entity or "\0" in entity:
                raise ValueError("Select a named entity.")
            if route == "/api/related":
                limit = int_argument("limit", 15, 1, 100)
                return self.related(entity, self.revision(argument("at")), limit=limit)
            budget = int_argument("budget", 3000, 200, 12000)
            return self.entity_context(entity, self.revision(argument("at")), budget=budget)
        if route in {"/api/patch", "/api/entity"}:
            entity = argument("entity")
            if not entity or "\0" in entity:
                raise ValueError("Select a named entity.")
            if route == "/api/patch":
                return self.patch(entity, self.revision(argument("base")), self.revision(argument("head")))
            return self.entity(entity, self.revision(argument("at")))
        raise FileNotFoundError("Unknown API route.")

    def cli_revision(self, value: str) -> str:
        if value == "HEAD":
            return self.head
        relative = re.fullmatch(r"HEAD(?:~(\d{1,3})|(\^+))", value)
        if relative:
            offset = int(relative[1]) if relative[1] is not None else len(relative[2])
            if offset < len(self.commits):
                return self.commits[offset]["sha"]
        for tag in self.tags:
            if value == tag["name"]:
                return tag["sha"]
        matches = [sha for sha in self.revisions if sha.startswith(value)]
        if re.fullmatch(r"[0-9a-f]{7,64}", value) and len(matches) == 1:
            return matches[0]
        raise ValueError("Revision is outside the published repository history.")

    def cli(self, command: str) -> dict:
        from gita.cli import _parser

        if not isinstance(command, str) or not command or len(command) > 2048:
            raise ValueError("Enter a Gita command of at most 2048 characters.")
        if any(character in command for character in ("\n", "\r", "\0", ";", "|", "&", "`", "$")):
            raise ValueError("Shell operators are not supported.")
        tokens = shlex.split(command)
        if not tokens or tokens.pop(0) != "gita":
            raise ValueError("Commands must start with gita.")
        parser = _parser(indexed_errors=True)
        if not tokens or tokens == ["--help"]:
            return {"output": "Read-only Gita CLI\n\nCommands: diff, show, expand, history, id, index --status\n\n" 
                    "gita diff v0.2.0 HEAD\ngita history calculate_order_total --indexed\ngita id shipping_cost\n",
                    "exit_code": 0, "truncated": False}
        verb = tokens[0]
        if verb not in {"diff", "show", "expand", "history", "id", "index"}:
            raise ValueError("Only diff, show, expand, history, id and index --status are available.")
        if tokens[1:] in (["--help"], ["-h"]):
            return {"output": parser.subcommands[verb].format_help(), "exit_code": 0, "truncated": False}
        switches = {"--json", "--no-color", "--brief", "--interface-only", "--patch", "--indexed", "--historical", "--status"}
        values = {"--filter", "--intent", "--budget", "--limit", "--order", "--at", "--since", "--until"}
        positional_tokens = []
        remaining = iter(tokens[1:])
        for token in remaining:
            if not token.startswith("-"):
                positional_tokens.append(token)
                continue
            flag, separator, value = token.partition("=")
            if flag in values:
                if not separator and next(remaining, None) is None:
                    raise ValueError(f"Missing value for {flag}.")
            elif flag not in switches or separator:
                raise ValueError(f"Option {flag} is not available in the public CLI.")
        args = parser.parse_args(tokens)
        if not 0 <= args.budget <= 12000 or not 1 <= getattr(args, "limit", 20) <= 100:
            raise ValueError("Use a budget of 0-12000 tokens and a limit of 1-100.")
        options = ["--no-color"]
        if args.as_json:
            options.append("--json")
        positionals = []
        if verb in {"diff", "show", "expand"}:
            if verb != "diff":
                positionals.append(args.entity)
            base = self.cli_revision(args.base)
            head = self.cli_revision(args.head or "HEAD")
            if verb == "diff" and not positional_tokens:
                base = self.commits[min(1, len(self.commits) - 1)]["sha"]
            positionals.extend([base, head])
        elif verb == "history":
            options.extend(["--indexed", "--scope", self.scope, "--generation", self.generation])
            if args.entity and args.base:
                if args.head or args.since or args.until or args.at:
                    raise ValueError("Select an entity or exactly two revisions.")
                options.extend(["--since", self.cli_revision(args.entity), "--until", self.cli_revision(args.base)])
            elif args.entity:
                if args.since or args.until:
                    raise ValueError("Entity history uses --at, not --since or --until.")
                positionals.append(args.entity)
                options.extend(["--at", self.cli_revision(args.at or "HEAD")])
            elif args.since and args.until and not args.at:
                options.extend(["--since", self.cli_revision(args.since), "--until", self.cli_revision(args.until)])
            else:
                raise ValueError("Select an entity or two revisions for history.")
        elif verb == "id":
            positionals.append(args.entity)
            options.extend(["--scope", self.scope, "--generation", self.generation,
                            "--at", self.cli_revision(args.at or "HEAD")])
        elif not args.status:
            raise ValueError("Index writes are disabled. Use gita index --status.")
        else:
            options.extend(["--status", "--scope", self.scope])
        for name in ("brief", "interface_only", "patch", "historical"):
            if getattr(args, name, False):
                options.append("--" + name.replace("_", "-"))
        for name in ("filter", "intent", "limit", "order"):
            value = getattr(args, name, None)
            if value not in (None, ""):
                options.append("--" + name + "=" + str(value))
        if verb != "show":
            options.append(f"--budget={args.budget}")
        if verb == "diff" and args.indexed:
            options.extend(["--indexed", "--scope", self.scope, "--generation", self.generation])
        arguments = [sys.executable, "-m", "gita", "-C", str(self.repo), verb, *options]
        if positionals:
            arguments.extend(["--", *positionals])
        if not CLI_SLOTS.acquire(blocking=False):
            raise ValueError("CLI is busy. Try again shortly.")
        try:
            env = {name: os.environ[name] for name in ("PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "HOME", "LOCALAPPDATA", "USERPROFILE") if name in os.environ}
            env.update(PYTHONPATH=str(ASSETS.parents[1]), PYTHONUTF8="1", PYTHONIOENCODING="utf-8",
                       GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0")
            with TemporaryFile() as output:
                try:
                    result = subprocess.run(arguments, cwd=self.repo, env=env, stdin=subprocess.DEVNULL,
                                            stdout=output, stderr=subprocess.STDOUT, timeout=25)
                except subprocess.TimeoutExpired:
                    return {"output": "Command exceeded the 25-second limit.", "exit_code": 124, "truncated": False}
                output.seek(0)
                content = output.read(128001)
            return {"output": content[:128000].decode("utf-8", errors="replace"),
                    "exit_code": result.returncode, "truncated": len(content) > 128000}
        finally:
            CLI_SLOTS.release()


def make_server(view: DemoView, port: int) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def setup(self) -> None:
            super().setup()
            self.connection.settimeout(35)

        def log_message(self, format: str, *args) -> None:
            pass

        def respond(self, status: int, data: bytes, content_type: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; object-src 'none'; base-uri 'none'; frame-ancestors 'none'")
            self.end_headers()
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def do_GET(self) -> None:
            allowed_hosts = {f"127.0.0.1:{self.server.server_port}", f"localhost:{self.server.server_port}"}
            if self.headers.get("Host") not in allowed_hosts:
                self.respond(403, b'{"error":"Local requests only."}', "application/json")
                return
            url = urlsplit(self.path)
            try:
                if url.path.startswith("/api/"):
                    result = view.api(url.path, parse_qs(url.query, keep_blank_values=True, max_num_fields=10))
                    self.respond(200, json.dumps(result).encode("utf-8"), "application/json; charset=utf-8")
                    return
                assets = {"/": ("index.html", "text/html"), "/app.js": ("app.js", "text/javascript"),
                          "/style.css": ("style.css", "text/css"), "/lucide.min.js": ("lucide.min.js", "text/javascript")}
                if url.path not in assets:
                    raise FileNotFoundError("Not found.")
                filename, content_type = assets[url.path]
                self.respond(200, (ASSETS / filename).read_bytes(), content_type + "; charset=utf-8")
            except FileNotFoundError as error:
                self.respond(404, json.dumps({"error": str(error)}).encode(), "application/json")
            except ValueError as error:
                self.respond(400, json.dumps({"error": str(error)}).encode(), "application/json")
            except Exception:
                self.respond(500, b'{"error":"The local query failed. Check the repository and index."}', "application/json")

        def do_POST(self) -> None:
            hosts = {f"127.0.0.1:{self.server.server_port}", f"localhost:{self.server.server_port}"}
            if self.headers.get("Host") not in hosts:
                self.respond(403, b'{"error":"Local requests only."}', "application/json")
                return
            if self.path != "/api/cli":
                self.respond(405, b'{"error":"Read-only endpoint."}', "application/json")
                return
            if self.headers.get("Sec-Fetch-Site", "same-origin") not in {"same-origin", "none"}:
                self.respond(403, b'{"error":"Same-origin requests only."}', "application/json")
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 8192 or self.headers.get("Content-Type") != "application/json":
                    raise ValueError("Expected a JSON command body, at most 8192 bytes.")
                payload = json.loads(self.rfile.read(length))
                if not isinstance(payload, dict) or set(payload) != {"command"}:
                    raise ValueError("Expected a command field.")
                result = view.cli(payload["command"])
                self.respond(200, json.dumps(result).encode("utf-8"), "application/json; charset=utf-8")
            except (ValueError, TypeError) as error:
                self.respond(400, json.dumps({"error": str(error)}).encode(), "application/json")
            except Exception:
                self.respond(500, b'{"error":"Command execution failed."}', "application/json")

    return ThreadingHTTPServer(("127.0.0.1", port), Handler)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=Path(".demo/relay"))
    parser.add_argument("--scope", default=SCOPE)
    parser.add_argument("--port", type=int, default=7357)
    parser.add_argument("--create-demo", action="store_true", help="Create the sample repo at --repo; refuses existing paths")
    parser.add_argument("--build-index", action="store_true", help="Explicitly build or update this repository's named index")
    args = parser.parse_args()
    try:
        if args.create_demo:
            create_demo(args.repo)
        if args.create_demo or args.build_index:
            print("Building the repository index...", flush=True)
            result = index_tool(str(args.repo), action="build", scope=args.scope, budget=BUDGET)
            if result.get("error"):
                raise ValueError(str(result["error"]))
        view = DemoView(args.repo, args.scope)
        server = make_server(view, args.port)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        parser.exit(1, f"gita web: {error}\n")
    print(f"Gita: http://127.0.0.1:{server.server_port} (read-only, {view.repo})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        view.close()


if __name__ == "__main__":
    main()