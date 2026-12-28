"""Exercise the shipped client adapter with Python responses. No network or saved challenges."""
import json
from pathlib import Path
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend" / "tests"))

from fastapi.encoders import jsonable_encoder
from app.tally.host import access, intent, service
from app.tally.tse.request import Request
from test_tally_m3_intent import Intent, WINDOW, parts

CLIENT = """
import fs from 'node:fs'
import {readPreview, decisionBody, reviewedRequest, executionBody} from './frontend/src/pages/tally/AskReview.ts'
const {offer, body, releases, answer, plan} = JSON.parse(fs.readFileSync(0, 'utf8'))
const pending = readPreview(offer, body, releases, Date.now())
const checked = new Set(pending.preview.segments.map(part => part.id))
const result = answer
  ? executionBody({...pending, request: reviewedRequest(answer, pending), plan, key: 'synthetic-query'})
  : decisionBody(pending, 'accept', checked, true)
process.stdout.write(JSON.stringify(result))
"""


def client(**fields):
    # The ephemeral synthetic token is exchanged only on stdin/stdout.
    result = subprocess.run(
        ["node", "--experimental-strip-types", "--input-type=module", "-e", CLIENT],
        input=json.dumps(jsonable_encoder(fields)), text=True, capture_output=True, cwd=ROOT, timeout=20,
    )
    if result.returncode:
        raise AssertionError("Client rejected the server's " + ("plan" if "plan" in fields else "preview"))
    return json.loads(result.stdout)


class Boundary(Intent):
    async def crossing(self):
        for name in ("manual", "scoped"):
            release = await access.authorize(self.s, self.p, self.releases[name].id)
            releases = [access.descriptor(release, self.p)]
            clauses = parts() + [dict(use="and", quote="&"), dict(parts()[2], quote="Y", op="exclude", members=["y"])]
            self.reply["clauses"] = clauses
            original = self.body(name, text="".join(c["quote"] for c in clauses),
                                 source_ids=[s.id for s in self.sources])
            offer = await self.request(original)
            inputs = dict(body=original.wire(), offer=offer, releases=releases)
            choice = intent.Question.model_validate(client(**inputs))
            answer = await self.request(choice)
            q = Request.model_validate(answer["request"])
            planned = await service.prepare(self.s, self.p, q)
            request = client(**inputs, answer=answer, plan=planned.plan)
            self.assertEqual(request["request"], q.wire())
            self.assertEqual(request["plan_id"], planned.plan["plan_id"])
            self.assertFalse(request["allow_partial"])
            # Both selected and excluded codes must have evidence in the window.
            uid, _ = await self._execute_confirmed(q, extra=[(WINDOW["start"], "k2", "y", 31)])
            graph = await service.records.load(self.s, self.p, uid)
            values = [row.body["endpoint"]["parent"]["value"]
                      for row in graph.values() if row.kind == "observation"]
            self.assertEqual(values, ["4"])


if __name__ == "__main__":
    result = unittest.TextTestRunner().run(Boundary("crossing"))
    sys.exit(0 if result.wasSuccessful() else 1)
