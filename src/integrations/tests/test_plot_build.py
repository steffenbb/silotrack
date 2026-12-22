"""integrations.plot_build against a stand-in for Cloudflare Workers AI."""

import json
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

import duckdb
import numpy as np
from django.test import SimpleTestCase

from integrations import plot_build


class _Fake(BaseHTTPRequestHandler):
    calls = []
    limit = None  # answer "allowance used up" after this many requests
    gateways = []  # the AI Gateway each call asked for ("" when none)
    refuse_gateway = False

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        _Fake.calls.append((self.path, self.headers["Authorization"], body))
        gateway = self.headers.get("cf-aig-gateway-id") or ""
        _Fake.gateways.append(gateway)
        if gateway and _Fake.refuse_gateway:
            self.send_response(401)
            self.end_headers()
            self.wfile.write(b'{"errors":[{"code":2009,"message":"Unauthorized"}]}')
            return
        if _Fake.limit is not None and len(_Fake.calls) > _Fake.limit:
            self.send_response(429)
            self.end_headers()
            self.wfile.write(
                b'{"errors":[{"code":4006,"message":"you have used up your daily free allocation of 10,000 neurons"}]}'
            )
            return
        data = []
        for text in body["text"]:
            rng = np.random.default_rng(abs(hash(text)) % 2**32)
            data.append(rng.normal(size=plot_build.FULL).tolist())
        answer = json.dumps(
            {
                "success": True,
                "result": {"shape": [len(data), plot_build.FULL], "data": data},
            }
        )
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(answer.encode())

    def log_message(self, *args):
        pass


class PlotBuildTests(SimpleTestCase):
    def setUp(self):
        _Fake.calls = []
        _Fake.limit = None
        self.server = HTTPServer(("127.0.0.1", 0), _Fake)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.dir = Path(tempfile.mkdtemp())
        url = f"http://127.0.0.1:{self.server.server_port}/{{account}}/{{model}}"
        patches = [
            mock.patch.object(plot_build, "API", url),
            mock.patch.object(plot_build, "BATCH", 10),
            mock.patch.dict("os.environ", {"WORKER_ID": "acct", "WORKER_API": "tok"}),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def tearDown(self):
        self.server.shutdown()

    def _texts(self, count, changed=()):
        path = self.dir / "texts.ndjson"
        with path.open("w") as out:
            for i in range(count):
                text = f"Title {i}. A plot about thing {i}" + (
                    " again" if i in changed else ""
                )
                out.write(
                    json.dumps({"c": f"movie:{i}", "h": str(hash(text)), "t": text})
                    + "\n"
                )
        return str(path)

    def _run(self, texts):
        return plot_build.run(
            "@cf/baai/bge-m3",
            texts,
            str(self.dir / "work.duckdb"),
            str(self.dir / "plots.duckdb"),
            60,
        )

    def test_embeds_everything_and_publishes_short_vectors(self):
        result = self._run(self._texts(300))
        assert result["embedded"] == 300
        assert result["published"] == 300
        assert result["stopped"] is None
        path, auth, body = _Fake.calls[0]
        assert path == "/acct/@cf/baai/bge-m3"
        assert auth == "Bearer tok"
        assert len(body["text"]) == 10
        con = duckdb.connect(str(self.dir / "plots.duckdb"), read_only=True)
        count, length = con.execute(
            "SELECT count(*), max(len(v)) FROM plots"
        ).fetchone()
        assert (count, length) == (300, plot_build.DIMS)

    def test_only_new_or_changed_titles_are_sent_again(self):
        self._run(self._texts(300))
        _Fake.calls = []
        result = self._run(self._texts(305, changed={3}))
        assert result["embedded"] == 6
        assert sum(len(body["text"]) for _p, _a, body in _Fake.calls) == 6

    def test_a_publish_that_broke_off_is_made_by_the_next_run(self):
        self._run(self._texts(300))
        with (
            mock.patch.object(
                plot_build, "_publish", side_effect=MemoryError("out of memory")
            ),
            self.assertRaises(MemoryError),
        ):
            self._run(
                self._texts(300, changed={1, 2})
            )  # the vectors are saved, the publish dies
        _Fake.calls = []
        result = self._run(self._texts(300, changed={1, 2}))
        assert result["embedded"] == 0
        assert result["published"] == 300
        assert not _Fake.calls
        again = self._run(self._texts(300, changed={1, 2}))
        assert again["published"] == 0  # nothing owed any more

    def test_stops_when_the_allowance_is_used_up_and_goes_on_later(self):
        _Fake.limit = 8
        first = self._run(self._texts(300))
        assert first["stopped"] == "allowance"
        assert 0 < first["embedded"] < 300
        assert first["waiting"] == 300 - first["embedded"]
        _Fake.limit = None
        second = self._run(self._texts(300))
        assert second["embedded"] == first["waiting"]
        assert second["stored"] == 300

    def test_a_new_model_starts_over(self):
        self._run(self._texts(50))
        con = duckdb.connect(str(self.dir / "work.duckdb"))
        con.execute("UPDATE meta SET model = 'old'")
        con.close()
        assert self._run(self._texts(50))["embedded"] == 50


class _FakeEncoder:
    def __init__(self, folder):
        self.folder = folder

    def encode_one(self, text):
        rng = np.random.default_rng(abs(hash(text)) % 2**32)
        vector = rng.normal(size=plot_build.FULL)
        return vector / np.linalg.norm(vector)


class PlotsHereTests(PlotBuildTests):
    def test_a_small_backlog_is_worked_out_here_without_cloudflare(self):
        _Fake.limit = 2
        first = self._run(self._texts(60))
        assert first["stopped"] == "allowance"
        asked = len(_Fake.calls)
        fake_module = mock.Mock(Encoder=_FakeEncoder)
        with mock.patch.dict("sys.modules", {"local_embed": fake_module}):
            second = plot_build.run(
                "@cf/baai/bge-m3",
                self._texts(60),
                str(self.dir / "work.duckdb"),
                str(self.dir / "plots.duckdb"),
                60,
                local=str(self.dir),
            )
        assert len(_Fake.calls) == asked  # nothing went to Cloudflare
        assert second["here"] is True
        assert second["embedded"] == first["waiting"]
        assert second["stored"] == 60
        assert second["waiting"] == 0
