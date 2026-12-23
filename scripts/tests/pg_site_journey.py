"""HTTP smoke test for disposable AgentLab sites before/after a database migration.

Set AGENTLAB_PG_SITE_JOURNEY=synthetic only for an isolated test site. Run
seed --port PORT --receipt PATH once, then verify against the migrated site
or a restored backup using that same receipt. No external services required.
"""

import argparse
import json
import os
import secrets
from http.client import HTTPConnection
from pathlib import Path


SOURCES = "/api/datasources"
SPACES = "/api/modeling/workspaces"
SAMPLES = "/api/modeling/samples/mfg_teep_pack/download"
SPACE_NAME = "合成演练 · PostgreSQL 迁移"
EXCEL_NAME = "pg_fixture_factory"
SAVED_NOTE = "合成演练 · 迁移后可继续保存"
ORACLE = {
    "name": "pg_fixture_yf", "kind": "oracle", "host": "yf.invalid", "port": 1521,
    "username": "fixture_reader", "options": {"service_name": "YF_FIXTURE"},
    "readonly": True, "enabled": False,
}


def require(ok, message):
    if not ok:
        raise SystemExit(message)


class Site:
    def __init__(self, port):
        self.port = port

    def request(self, path, data=None, *, method="GET", content_type="application/json", binary=False):
        # Direct loopback socket. Never use environment proxies or follow redirects.
        conn = HTTPConnection("127.0.0.1", self.port, timeout=180)
        headers = {"X-AgentLab-Request": "1", "X-Actor": "pg_site_fixture", "Content-Type": content_type}
        if isinstance(data, dict):
            data = json.dumps(data).encode()
        try:
            conn.request(method, path, body=data, headers=headers)
            response = conn.getresponse()
            require(response.status in (200, 201), f"{method} {path} returned HTTP {response.status}")
            body = response.read()
            return body if binary else json.loads(body)
        finally:
            conn.close()

    def upload_sample(self, path, key, filename, mime, name=None):
        blob = self.request(f"{SAMPLES}/{key}", binary=True)
        require(blob.startswith(b"PK"), f"Invalid Office sample {key}")
        boundary = secrets.token_hex(20)
        prefix = ""
        if name:
            prefix = f'--{boundary}\r\nContent-Disposition: form-data; name="name"\r\n\r\n{name}\r\n'
        prefix += (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{filename}"\r\n'
                   f"Content-Type: application/vnd.openxmlformats-officedocument.{mime}\r\n\r\n")
        body = prefix.encode() + blob + f"\r\n--{boundary}--\r\n".encode()
        return self.request(path, body, method="POST", content_type=f"multipart/form-data; boundary={boundary}")

    def seed(self):
        require(self.request(SOURCES) == [] and self.request(SPACES)["items"] == [],
                "Refusing to seed a nonempty site")
        # Keep the disabled Oracle fixture out of the workspace and never call test/introspect.
        self.request(SOURCES, {**ORACLE, "password": "synthetic-only"}, method="POST")
        upload = self.upload_sample(f"{SOURCES}/upload", "data_xlsx", "factory.xlsx",
                                    "spreadsheetml.sheet", EXCEL_NAME)
        workspace = self.request(SPACES, {
            "name": SPACE_NAME, "domain_label": "离散制造", "source_ids": [upload["source"]["id"]],
        }, method="POST")
        path = f"{SPACES}/{workspace['id']}"
        self.upload_sample(f"{path}/documents/upload", "spec_docx", "spec.docx", "wordprocessingml.document")
        result = self.request(f"{path}/analyze", {}, method="POST")
        question = shift_question(result)
        self.request(f"{path}/questions/{question['id']}/resolve", {
            "expected_revision": question["revision"], "action": "answer", "selected_option": "shift_start_date",
        }, method="POST")

    def snapshot(self):
        sources = {s["name"]: s for s in self.request(SOURCES)}
        spaces = self.request(SPACES)["items"]
        require(set(sources) == {ORACLE["name"], EXCEL_NAME} and len(spaces) == 1
                and spaces[0]["name"] == SPACE_NAME, "Unexpected site contents")
        oracle, excel = sources[ORACLE["name"]], sources[EXCEL_NAME]
        require(all(oracle[k] == v for k, v in ORACLE.items()), "Oracle metadata changed")
        require(oracle["has_password"] and oracle["password_masked"] == "synt••••only",
                "Synthetic Oracle credential could not be read")
        require(excel["origin"] == "upload" and excel["table_count"] == 4, "Excel metadata missing")
        sample = self.request(f"{SOURCES}/{excel['id']}/tables/mfg_shift_prod/sample?limit=3")
        columns, rows = sample["columns"], sample["rows"]
        require({"factory_code", "line_code", "good_racks"} <= set(columns) and len(rows) == 3
                and all(row[columns.index("factory_code")] == "F01" for row in rows), "Invalid Excel sample")
        ws = self.request(f"{SPACES}/{spaces[0]['id']}")
        require(ws["source_ids"] == [excel["id"]], "Workspace source binding changed")
        [doc] = ws["documents"]
        require(doc["parse_status"] == "parsed" and doc["attachment_id"], "Parsed document missing")
        artifact = self.request(f"/api/artifacts/{doc['attachment_id']}")["content"]
        require(artifact["filename"] == "spec.docx" and artifact["chunks"], "Attachment content missing")
        require(any(c["kind"] == "metric" for c in ws["candidates"]), "No metric candidates")
        question = shift_question(ws)
        require(question["status"] == "answered" and question["selected_option"] == "shift_start_date"
                and [entry["action"] for entry in question["audit_log"]] == ["answer"], "Answer or audit lost")
        return {
            "oracle": oracle["id"], "excel": excel["id"], "snapshot": excel["current_snapshot"]["id"],
            "workspace": [ws["id"], ws["status"], ws["revision"]],
            "document": [doc["id"], doc["attachment_id"], doc["content_hash"]],
            "questions": sorted([q["id"], q["question_key"], q["revision"], q["status"]] for q in ws["questions"]),
            "candidates": sorted([c["id"], c["candidate_key"], c["revision"], c["status"], c["verification_status"]]
                                 for c in ws["candidates"]),
        }

    def verify(self, receipt):
        current = self.snapshot()
        require(current == receipt, "Site IDs, revisions or business state differ from receipt")
        self.request(f"{SOURCES}/{current['excel']}", {"description": SAVED_NOTE}, method="PATCH")
        saved = next(s for s in self.request(SOURCES) if s["id"] == current["excel"])
        require(saved["description"] == SAVED_NOTE, "Saved description missing after reloading")
        require(self.snapshot() == receipt, "Saving the description unexpectedly changed business state")


def shift_question(workspace):
    matches = [q for q in workspace["questions"] if q["question_key"] == "cross_day_shift_attribution"]
    require(len(matches) == 1, "Expected a cross-day shift question")
    return matches[0]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("seed", "verify"))
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--receipt", type=Path, required=True)
    args = parser.parse_args()
    require(os.environ.get("AGENTLAB_PG_SITE_JOURNEY") == "synthetic", "Disposable synthetic test site only")
    require(0 < args.port <= 65535, "Invalid test port")
    site = Site(args.port)
    health = site.request("/api/health")
    require(health.get("service") == "agentlab" and health.get("status") == "ok", "AgentLab unavailable")
    require(site.request("/api/auth/me")["mode"] == "off", "Expected an isolated site with login off")
    if args.action == "seed":
        require(not args.receipt.exists() and args.receipt.parent.is_dir(), "Use a new receipt in an existing directory")
        site.seed()
        with args.receipt.open("x", encoding="utf-8") as file:
            json.dump(site.snapshot(), file, indent=2)
    else:
        site.verify(json.loads(args.receipt.read_text(encoding="utf-8")))
    print(f"PostgreSQL migration journey {args.action} passed")


if __name__ == "__main__":
    main()
