"""Offline HTTP checks; no OAM service, provider, or database required."""

import importlib.util
import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

SPEC = importlib.util.spec_from_file_location(
    "basic_example", Path(__file__).with_name("example.py")
)


class ExampleTest(unittest.TestCase):
    def test_current_query_context_and_completed_capture(self):
        self.assertTrue(Path(__file__).with_name("example.py").exists(), "example not implemented")
        module = importlib.util.module_from_spec(SPEC)
        SPEC.loader.exec_module(module)
        requests = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                requests.append((self.path, body, self.headers))
                response = (
                    {"context": "Preference: concise [source-1]"}
                    if self.path == "/v1/recall"
                    else {"turn_id": "server-turn-1", "status": "buffered"}
                )
                self.send_response(200 if self.path == "/v1/recall" else 202)
                self.end_headers()
                self.wfile.write(json.dumps(response).encode())

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        worker = threading.Thread(target=server.serve_forever)
        worker.start()
        try:
            client = module.Client(f"http://127.0.0.1:{server.server_port}", "lin", "fake-key")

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
        finally:
            server.shutdown()
            worker.join()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
