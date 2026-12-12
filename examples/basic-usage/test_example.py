"""Offline HTTP checks; no OAM service, provider, or database required."""

import importlib.util
import json
import subprocess
import sys
import threading
import unittest
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

SPEC = importlib.util.spec_from_file_location(
    "basic_example", Path(__file__).with_name("example.py")
)


class ExampleTest(unittest.TestCase):
    @contextmanager
    def example_server(self):
        requests = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                requests.append((self.path, body, self.headers))
                if self.path == "/v1/recall":
                    response = {"context": "Preference: concise [source-1]"}
                    self.send_response(200)
                elif self.path == "/v1/users/lin/profile/generate":
                    response = {
                        "content": "Keep the update short [1].",
                        "references": [{"support_id": "fact-9", "kind": "fact"}],
                    }
                    self.send_response(200)
                elif self.path == "/v1/users/lin/conversation-turns":
                    response = {"turn_id": "server-turn-1", "status": "buffered"}
                    self.send_response(202)
                else:
                    self.send_error(404)
                    return
                self.end_headers()
                self.wfile.write(json.dumps(response).encode())

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        worker = threading.Thread(target=server.serve_forever)
        worker.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", requests
        finally:
            server.shutdown()
            worker.join()
            server.server_close()

    def test_compare_shows_evidence_and_generated_answer_without_capture(self):
        question = "What style should I use for the update?"
        with self.example_server() as (url, requests):
            result = subprocess.run(
                [sys.executable, SPEC.origin, "--compare", question],
                env={"OAM_BASE_URL": url, "OAM_USER_ID": "lin", "OAM_USER_KEY": "fake-key"},
                capture_output=True,
                text=True,
                timeout=10,
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            [(path, body) for path, body, _ in requests],
            [
                ("/v1/recall", {"user_id": "lin", "query": question, "recall_level": "fast"}),
                ("/v1/users/lin/profile/generate", {"instruction": question}),
            ],
        )
        for _, _, headers in requests:
            self.assertEqual(headers["Authorization"], "Bearer fake-key")
        retrieval, reflect = result.stdout.split("Reflect")
        self.assertIn("Retrieval", retrieval)
        self.assertIn("Preference: concise [source-1]", retrieval)
        self.assertIn("Keep the update short [1].", reflect)
        self.assertIn("[1] fact-9", reflect)

    def test_current_query_context_and_completed_capture(self):
        module = importlib.util.module_from_spec(SPEC)
        SPEC.loader.exec_module(module)
        with self.example_server() as (url, requests):
            client = module.Client(url, "lin", "fake-key")

            def answer(query, context):
                self.assertEqual(query, "How should I write this?")
                self.assertEqual(context, "Preference: concise [source-1]")
                self.assertEqual(len(requests), 1)  # Capture must follow successful answer.
                return "Keep it concise [source-1]."

            result, receipt = module.run_turn(
                client, "conversation-1", "turn-1", "How should I write this?", True, answer
            )
            self.assertEqual(result, "Keep it concise [source-1].")
            self.assertEqual(receipt["status"], "buffered")
            self.assertEqual(requests[0][1]["query"], "How should I write this?")
            self.assertEqual(requests[0][1]["recall_level"], "fast")
            path, body, headers = requests[1]
            self.assertEqual(path, "/v1/users/lin/conversation-turns")
            self.assertEqual(headers["Authorization"], "Bearer fake-key")
            self.assertEqual(headers["Idempotency-Key"], "turn-1")
            self.assertEqual(body["messages"][0]["content"], "How should I write this?")
            self.assertFalse(body["messages"][1]["learning_eligible"])
            self.assertNotIn("Preference:", json.dumps(body))
            module.run_turn(client, "conversation-1", "turn-2", "Hello!", False, lambda q, c: "Hi!")
            self.assertEqual(len(requests), 3)  # Greeting still captured; no recall.
            with self.assertRaises(ValueError):
                module.run_turn(client, "conversation-1", "turn-3", "Hi", False, lambda q, c: "")
            self.assertEqual(len(requests), 3)  # Failed answer never captured.


if __name__ == "__main__":
    unittest.main()
