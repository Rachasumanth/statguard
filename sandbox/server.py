"""HTTP server and CLI entrypoint for the Local Flagsmith Sandbox Server.

Exposes Flagsmith-compatible SDK (`/api/v1/flags/`, `/identities/`, `/events/`),
Admin (`/api/v1/environments/...`, `/projects/...`, `/experiments/...`), and deterministic
sandbox control routes (`/_sandbox/reset`, `/_sandbox/seed-scenario`) with CORS & auth checks.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from sandbox.stats import MAX_BODY_BYTES
from sandbox.store import DEFAULT_CLIENT_KEY, DEFAULT_SERVER_KEY, SandboxAPIError, SandboxStore

_ALLOWED_CORS_HEADERS = (
    "X-Environment-Key, Content-Type, Authorization, Flagsmith-SDK-User-Agent, X-Requested-With"
)
_ALLOWED_CORS_METHODS = "GET, POST, PUT, PATCH, DELETE, OPTIONS"


class SandboxHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], store: SandboxStore) -> None:
        self.store = store
        super().__init__(server_address, SandboxRequestHandler)


class SandboxRequestHandler(BaseHTTPRequestHandler):
    server: SandboxHTTPServer
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: object) -> None:
        # Keep sandbox output concise unless VERBOSE env var is enabled.
        if os.environ.get("SANDBOX_VERBOSE") == "1":
            super().log_message(format, *args)

    # ------------------------------------------------------------------
    # Response & CORS Helpers
    # ------------------------------------------------------------------

    def _send_cors_headers(self) -> None:
        origin = self.headers.get("Origin")
        self.send_header("Access-Control-Allow-Origin", origin if origin else "*")
        if origin:
            self.send_header("Vary", "Origin")
        self.send_header("Access-Control-Allow-Methods", _ALLOWED_CORS_METHODS)
        self.send_header("Access-Control-Allow-Headers", _ALLOWED_CORS_HEADERS)
        self.send_header("Access-Control-Expose-Headers", "Retry-After, Content-Length")
        self.send_header("Access-Control-Max-Age", "86400")

    def _send_json(
        self,
        status_code: int,
        payload: Any,
        *,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        body = b"" if status_code == 204 or payload is None else json.dumps(payload).encode("utf-8")
        self.send_response(status_code)
        self._send_cors_headers()
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        if status_code != 204:
            self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _send_text(self, status_code: int, text: str) -> None:
        body = text.encode("utf-8")
        self.send_response(status_code)
        self._send_cors_headers()
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self) -> dict[str, Any]:
        raw_len = self.headers.get("Content-Length")
        if raw_len is None:
            return {}
        try:
            length = int(raw_len)
        except ValueError:
            raise SandboxAPIError(400, "Invalid Content-Length header.")
        if length < 0:
            raise SandboxAPIError(400, "Invalid Content-Length header.")
        if length > MAX_BODY_BYTES:
            raise SandboxAPIError(413, "Failed to buffer the request body: length limit exceeded")
        if length == 0:
            return {}
        raw = self.rfile.read(length)
        if not raw.strip():
            return {}
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise SandboxAPIError(400, f"Malformed JSON body: {exc}")
        if not isinstance(parsed, dict):
            raise SandboxAPIError(400, "Request body must be a JSON object.")
        return parsed

    # ------------------------------------------------------------------
    # Authentication Helpers
    # ------------------------------------------------------------------

    def _require_admin_auth(self) -> None:
        auth = (self.headers.get("Authorization") or "").strip()
        if not auth:
            raise SandboxAPIError(401, "Authentication credentials were not provided.")
        parts = auth.split(" ", 1)
        if len(parts) != 2 or parts[0] not in ("Api-Key", "Bearer") or not parts[1].strip():
            raise SandboxAPIError(401, "Invalid authentication credentials.")
        if parts[1].strip() in ("invalid", "bad", "wrong"):
            raise SandboxAPIError(401, "Invalid authentication token.")

    def _require_sdk_key(self) -> str:
        env_key = (self.headers.get("X-Environment-Key") or "").strip()
        if not env_key:
            raise SandboxAPIError(401, "X-Environment-Key header is required.")
        if env_key not in (DEFAULT_CLIENT_KEY, DEFAULT_SERVER_KEY):
            raise SandboxAPIError(401, "Invalid Environment Key.")
        return env_key

    # ------------------------------------------------------------------
    # HTTP Method Entrypoints
    # ------------------------------------------------------------------

    def do_OPTIONS(self) -> None:
        self._send_json(204, None)

    def do_GET(self) -> None:
        self._dispatch("GET")

    def do_POST(self) -> None:
        self._dispatch("POST")

    def do_PATCH(self) -> None:
        self._dispatch("PATCH")

    def do_PUT(self) -> None:
        self._dispatch("PUT")

    def do_DELETE(self) -> None:
        self._dispatch("DELETE")

    def _dispatch(self, method: str) -> None:
        try:
            self._route(method)
        except SandboxAPIError as exc:
            if exc.status_code == 413:
                self._send_text(413, str(exc.payload.get("detail", exc)))
            else:
                self._send_json(exc.status_code, exc.payload, extra_headers=exc.headers)
        except Exception as exc:  # pragma: no cover - defensive fallback
            self._send_json(500, {"detail": f"Internal sandbox error: {exc}"})

    def _route(self, method: str) -> None:
        split = urlsplit(self.path)
        path = split.path
        norm = path.rstrip("/") or "/"
        query = parse_qs(split.query)
        store = self.server.store

        # Health & sandbox control routes
        if method == "GET" and norm == "/health":
            self._send_json(200, {"status": "ok"})
            return
        if method == "POST" and norm == "/_sandbox/reset":
            body = self._read_json_body()
            preseed = body.get("preseed")
            self._send_json(200, store.reset(preseed=preseed if isinstance(preseed, bool) else None))
            return
        if method == "POST" and norm == "/_sandbox/seed-scenario":
            body = self._read_json_body()
            scenario = str(body.get("scenario") or "")
            self._send_json(200, store.seed_scenario(scenario))
            return

        # Version check for CLI v2+
        if method == "GET" and norm in ("/version", "/api/v1/version"):
            self._send_json(200, {"ci_commit_sha": "sandbox", "image_tag": "2.270.0"})
            return

        # SDK endpoints
        if method == "GET" and norm == "/api/v1/flags":
            env_key = self._require_sdk_key()
            self._send_json(200, store.get_flags(env_key))
            return

        if norm == "/api/v1/identities":
            env_key = self._require_sdk_key()
            if method == "GET":
                identifier = (query.get("identifier") or [""])[0]
                self._send_json(200, store.evaluate_identity(env_key, identifier))
                return
            if method == "POST":
                body = self._read_json_body()
                identifier = str(body.get("identifier") or "")
                traits = body.get("traits") if isinstance(body.get("traits"), list) else None
                self._send_json(200, store.evaluate_identity(env_key, identifier, traits))
                return

        if method == "POST" and norm in ("/api/v1/events", "/v1/events"):
            env_key = self._require_sdk_key()
            body = self._read_json_body()
            code, payload = store.ingest_events(env_key, body)
            self._send_json(code, payload)
            return

        # Admin endpoints below require Admin auth
        self._require_admin_auth()

        if method == "GET" and norm == "/api/v1/auth/users/me":
            self._send_json(
                200,
                {
                    "id": 1,
                    "email": "sandbox@statguard.local",
                    "first_name": "StatGuard",
                    "last_name": "Sandbox",
                    "uuid": "00000000-0000-4000-8000-000000000001",
                },
            )
            return

        if method == "GET" and norm == "/api/v1/organisations":
            self._send_json(
                200,
                {
                    "count": len(store.organisations),
                    "next": None,
                    "previous": None,
                    "results": store.organisations,
                },
            )
            return

        if m := re.fullmatch(r"/api/v1/organisations/(\d+)", norm):
            org_id = int(m.group(1))
            org = next((o for o in store.organisations if o["id"] == org_id), None)
            if org is None:
                raise SandboxAPIError(404, f"Organisation {org_id} not found.")
            if method == "GET":
                self._send_json(200, org)
                return

        if method == "GET" and norm == "/api/v1/projects":
            org_filter = (query.get("organisation") or [None])[0]
            projs = [
                p
                for p in store.projects
                if org_filter is None or str(p["organisation"]) == str(org_filter)
            ]
            self._send_json(200, projs)
            return

        if m := re.fullmatch(r"/api/v1/projects/(\d+)", norm):
            proj_id = int(m.group(1))
            if method == "GET":
                self._send_json(200, store._get_project(proj_id))
                return

        if m := re.fullmatch(r"/api/v1/projects/(\d+)/features", norm):
            proj_id = int(m.group(1))
            if method == "GET":
                archived_raw = (query.get("is_archived") or [None])[0]
                is_archived = None if archived_raw is None else archived_raw.lower() == "true"
                search = (query.get("search") or [None])[0]
                items = store.list_features(proj_id, is_archived=is_archived, search=search)
                self._send_json(
                    200, {"count": len(items), "next": None, "previous": None, "results": items}
                )
                return
            if method == "POST":
                body = self._read_json_body()
                self._send_json(201, store.create_feature(proj_id, body))
                return

        if m := re.fullmatch(r"/api/v1/projects/(\d+)/features/(\d+)", norm):
            proj_id, feat_id = int(m.group(1)), int(m.group(2))
            if method == "GET":
                self._send_json(200, store.get_feature(proj_id, feat_id))
                return
            if method in ("PATCH", "PUT"):
                self._send_json(200, store.update_feature(proj_id, feat_id, self._read_json_body()))
                return
            if method == "DELETE":
                store.delete_feature(proj_id, feat_id)
                self._send_json(204, None)
                return

        if m := re.fullmatch(r"/api/v1/projects/(\d+)/features/(\d+)/mv-options", norm):
            proj_id, feat_id = int(m.group(1)), int(m.group(2))
            if method == "POST":
                self._send_json(201, store.create_mv_option(proj_id, feat_id, self._read_json_body()))
                return

        if m := re.fullmatch(r"/api/v1/projects/(\d+)/features/(\d+)/mv-options/(\d+)", norm):
            proj_id, feat_id, opt_id = int(m.group(1)), int(m.group(2)), int(m.group(3))
            if method in ("PATCH", "PUT"):
                self._send_json(
                    200, store.update_mv_option(proj_id, feat_id, opt_id, self._read_json_body())
                )
                return
            if method == "DELETE":
                store.delete_mv_option(proj_id, feat_id, opt_id)
                self._send_json(204, None)
                return

        if method == "GET" and norm == "/api/v1/features/featurestates":
            try:
                env_id = int((query.get("environment") or ["1"])[0])
                feat_id = int((query.get("feature") or ["0"])[0])
            except ValueError as exc:
                raise SandboxAPIError(400, "Invalid integer query parameter for environment or feature.") from exc
            items = store.list_feature_states(env_id, feat_id)
            self._send_json(200, {"count": len(items), "next": None, "previous": None, "results": items})
            return

        if method == "GET" and norm == "/api/v1/features/feature-segments":
            self._send_json(200, {"count": 0, "next": None, "previous": None, "results": []})
            return

        if m := re.fullmatch(r"/api/__future__/environments/([^/]+)/features/(\d+)", norm):
            env_key, feat_id = m.group(1), int(m.group(2))
            if method in ("PATCH", "PUT"):
                self._send_json(200, store.update_flag_future(env_key, feat_id, self._read_json_body()))
                return

        if method == "GET" and norm == "/api/v1/environments":
            proj_filter = (query.get("project") or [None])[0]
            envs = [
                e
                for e in store.environments
                if proj_filter is None or str(e["project"]) == str(proj_filter)
            ]
            self._send_json(200, {"count": len(envs), "next": None, "previous": None, "results": envs})
            return

        if m := re.fullmatch(r"/api/v1/environments/([^/]+)", norm):
            env_key = m.group(1)
            if method == "GET":
                self._send_json(200, store.get_environment(env_key))
                return

        if m := re.fullmatch(r"/api/v1/environments/([^/]+)/api-keys", norm):
            env_key = m.group(1)
            store.resolve_env_key(env_key)
            if method == "GET":
                self._send_json(200, store.server_keys)
                return

        if m := re.fullmatch(r"/api/v1/environments/([^/]+)/document", norm):
            env_key = m.group(1)
            if method == "GET":
                self._send_json(200, store.get_environment_document(env_key))
                return

        if m := re.fullmatch(r"/api/v1/environments/([^/]+)/warehouse-connections", norm):
            env_key = m.group(1)
            if method == "GET":
                self._send_json(200, store.list_warehouse_connections(env_key))
                return

        if m := re.fullmatch(r"/api/v1/environments/([^/]+)/warehouse-connections/(\d+)/events", norm):
            env_key = m.group(1)
            if method == "GET":
                self._send_json(200, store.list_warehouse_events(env_key))
                return

        if m := re.fullmatch(r"/api/v1/environments/([^/]+)/experiment-metrics", norm):
            env_key = m.group(1)
            if method == "GET":
                q = (query.get("q") or [None])[0]
                items = store.list_metrics(env_key, q=q)
                self._send_json(200, {"count": len(items), "next": None, "previous": None, "results": items})
                return
            if method == "POST":
                self._send_json(201, store.create_metric(env_key, self._read_json_body()))
                return

        if m := re.fullmatch(r"/api/v1/environments/([^/]+)/experiment-metrics/(\d+)", norm):
            env_key, mid = m.group(1), int(m.group(2))
            if method == "GET":
                self._send_json(200, store.get_metric(env_key, mid))
                return
            if method in ("PATCH", "PUT"):
                self._send_json(200, store.update_metric(env_key, mid, self._read_json_body()))
                return
            if method == "DELETE":
                store.delete_metric(env_key, mid)
                self._send_json(204, None)
                return

        if m := re.fullmatch(r"/api/v1/environments/([^/]+)/experiments", norm):
            env_key = m.group(1)
            if method == "GET":
                statuses = query.get("status")
                q = (query.get("q") or [None])[0]
                self._send_json(200, store.list_experiments(env_key, statuses=statuses, q=q))
                return
            if method == "POST":
                self._send_json(201, store.create_experiment(env_key, self._read_json_body()))
                return

        if m := re.fullmatch(r"/api/v1/environments/([^/]+)/experiments/(\d+)", norm):
            env_key, eid = m.group(1), int(m.group(2))
            if method == "GET":
                self._send_json(200, store.get_experiment(env_key, eid))
                return
            if method in ("PATCH", "PUT"):
                self._send_json(200, store.update_experiment(env_key, eid, self._read_json_body()))
                return
            if method == "DELETE":
                store.delete_experiment(env_key, eid)
                self._send_json(204, None)
                return

        if m := re.fullmatch(r"/api/v1/environments/([^/]+)/experiments/(\d+)/(start|pause|complete)", norm):
            env_key, eid, action = m.group(1), int(m.group(2)), m.group(3)
            if method == "POST":
                if action == "start":
                    self._send_json(200, store.start_experiment(env_key, eid))
                elif action == "pause":
                    self._send_json(200, store.pause_experiment(env_key, eid))
                else:
                    self._send_json(200, store.complete_experiment(env_key, eid, self._read_json_body()))
                return

        if m := re.fullmatch(r"/api/v1/environments/([^/]+)/experiments/(\d+)/rollout", norm):
            env_key, eid = m.group(1), int(m.group(2))
            if method == "PATCH":
                self._send_json(200, store.update_rollout(env_key, eid, self._read_json_body()))
                return

        if m := re.fullmatch(r"/api/v1/environments/([^/]+)/experiments/(\d+)/results/refresh", norm):
            env_key, eid = m.group(1), int(m.group(2))
            if method == "POST":
                store.refresh_results(env_key, eid)
                self._send_json(202, {"detail": "Refresh accepted."})
                return

        if m := re.fullmatch(r"/api/v1/environments/([^/]+)/experiments/(\d+)/results", norm):
            env_key, eid = m.group(1), int(m.group(2))
            if method == "GET":
                self._send_json(200, store.get_results(env_key, eid))
                return

        if m := re.fullmatch(r"/api/v1/environments/([^/]+)/experiments/(\d+)/exposures/refresh", norm):
            env_key, eid = m.group(1), int(m.group(2))
            if method == "POST":
                store.refresh_exposures(env_key, eid)
                self._send_json(202, {"detail": "Refresh accepted."})
                return

        if m := re.fullmatch(r"/api/v1/environments/([^/]+)/experiments/(\d+)/exposures", norm):
            env_key, eid = m.group(1), int(m.group(2))
            if method == "GET":
                self._send_json(200, store.get_exposures(env_key, eid))
                return

        raise SandboxAPIError(404, f"Not found: {method} {path}")


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Local Flagsmith Sandbox Server")
    parser.add_argument("--host", default=os.environ.get("SANDBOX_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("SANDBOX_PORT", "8000")))
    parser.add_argument(
        "--state-dir",
        type=Path,
        default=None,
        help="Optional directory for persistent sandbox_state.json",
    )
    parser.add_argument(
        "--preseed-experiment",
        action="store_true",
        help="Pre-seed workspace_onboarding_mode, metrics, and running experiment on startup",
    )
    parser.add_argument(
        "--no-rate-limit",
        action="store_true",
        default=os.environ.get("SANDBOX_NO_RATE_LIMIT") == "1",
        help="Disable 5-minute refresh endpoint cooldown for fast local testing",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    store = SandboxStore(
        state_dir=args.state_dir,
        preseed_experiment=args.preseed_experiment,
        rate_limit_enabled=not args.no_rate_limit,
    )
    server = SandboxHTTPServer((args.host, args.port), store)
    print(
        f"Flagsmith Sandbox listening on http://{args.host}:{args.port} "
        f"(preseeded={args.preseed_experiment}, rate_limit={not args.no_rate_limit})",
        flush=True,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
