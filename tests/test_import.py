import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import http.server
import socketserver

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import firefly_csv_import as fci

SCRIPT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                      "firefly_csv_import.py")


class TestDateFormat(unittest.TestCase):
    def test_php_to_python(self):
        self.assertEqual(fci.php_date_to_python("Y-m-d"), "%Y-%m-%d")
        self.assertEqual(fci.php_date_to_python("d-m-Y"), "%d-%m-%Y")
        self.assertEqual(fci.php_date_to_python("d/m/Y H:i"), "%d/%m/%Y %H:%M")
        self.assertEqual(fci.php_date_to_python(r"j\.n\.Y"), "%-d.%-m.%Y")

    def test_validate_date(self):
        split = {"date": "2024-01-15"}
        self.assertTrue(fci.validate_date(split, "%Y-%m-%d"))
        self.assertFalse(fci.validate_date(split, "%d-%m-%Y"))


class TestBuildSplit(unittest.TestCase):
    HEADERS = ["Boekdatum", "Omschrijving", "Bedrag", "Rekening", "Tegenrekening"]

    def row(self, date="15-01-2024", amount="12.34", src="Checking", dst="Albert Heijn"):
        return [date, "test desc", amount, src, dst]

    def test_basic_mapping(self):
        mapping = {"date": "Boekdatum", "description": "Omschrijving",
                   "amount": "Bedrag", "source_account": "Rekening",
                   "destination_account": "Tegenrekening"}
        split, jid = fci.build_split(self.row(), self.HEADERS, mapping, "")
        self.assertEqual(split["type"], "withdrawal")
        self.assertEqual(split["date"], "15-01-2024")
        self.assertEqual(split["amount"], "12.34")
        self.assertEqual(split["description"], "test desc")
        self.assertEqual(split["source_name"], "Checking")
        self.assertEqual(split["destination_name"], "Albert Heijn")
        self.assertIsNone(jid)

    def test_type_and_tags(self):
        mapping = {"date": "Boekdatum", "amount": "Bedrag", "tags": "Omschrijving"}
        split, _ = fci.build_split(
            ["15-01-2024", "a,b,c", "10.00", "x", "y"], self.HEADERS, mapping, "")
        self.assertEqual(split["tags"], ["a", "b", "c"])
        split2, _ = fci.build_split(
            ["15-01-2024", "DEPOSIT", "10.00", "x", "y"],
            ["date", "type", "amount", "s", "d"], {}, "")
        self.assertEqual(split2["type"], "deposit")
        split3, _ = fci.build_split(
            ["15-01-2024", "bogus", "10.00", "x", "y"],
            ["date", "type", "amount", "s", "d"], {}, "")
        self.assertEqual(split3["type"], "withdrawal")

    def test_empty_fields_dropped(self):
        mapping = {"date": "Boekdatum", "amount": "Bedrag"}
        split, _ = fci.build_split(self.row(dst=""), self.HEADERS, mapping, "")
        self.assertNotIn("category_name", split)
        self.assertNotIn("tags", split)

    def test_own_iban_forces_transfer(self):
        # a row whose counterparty IBAN is an own asset account is always a transfer
        headers = self.HEADERS + ["TegenIBAN"]
        mapping = {"date": "Boekdatum", "amount": "Bedrag", "type": "Omschrijving",
                   "destination_account": "Tegenrekening",
                   "destination_account_iban": "TegenIBAN"}
        split, _ = fci.build_split(
            ["15-01-2024", "bogus-code", "-10.00", "Checking", "Spaar", "NL91ABNA0417164300"],
            headers, mapping, "", "nl", own_id="1", own_ibans={"NL91ABNA0417164300"})
        self.assertEqual(split["type"], "transfer")
        self.assertEqual(split["source_id"], "1")
        # without the IBAN in own_ibans the code column decides (withdrawal fallback)
        split2, _ = fci.build_split(
            ["15-01-2024", "bogus-code", "-10.00", "Checking", "Spaar", "NL91ABNA0417164300"],
            headers, mapping, "", "nl", own_id="1", own_ibans=set())
        self.assertEqual(split2["type"], "withdrawal")

    def test_transfer_counterparty_iban_resolved(self):
        headers = self.HEADERS + ["TegenIBAN"]
        mapping = {"date": "Boekdatum", "amount": "Bedrag", "type": "Omschrijving",
                   "destination_account": "Tegenrekening",
                   "destination_account_iban": "TegenIBAN"}
        split, _ = fci.build_split(
            ["15-01-2024", "transfer", "10.00", "Checking", "Spaar", "NL91ABNA0417164300"],
            headers, mapping, "", own_id="1", resolve_cp=lambda iban, name: "42")
        self.assertEqual(split["type"], "transfer")
        self.assertEqual(split["destination_id"], "1")   # own account
        self.assertEqual(split["source_id"], "42")       # counterparty by IBAN


class TestState(unittest.TestCase):
    def test_save_and_load(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "s.json")
            st = fci.State(p)
            st.save(120, [{"row": 3, "error": "bad date"}])
            st2 = fci.State(p)
            self.assertEqual(st2.done_rows, 120)
            self.assertEqual(st2.errors[0]["error"], "bad date")


class MockAPI(socketserver.ThreadingMixIn, http.server.HTTPServer):
    """Records pushed batches; rejects anything over 50 splits."""
    seen = []
    seen_types = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            n = int(self.headers.get("Content-Length", 0))
            data = json.loads(self.rfile.read(n))
            ntx = len(data["transactions"])
            MockAPI.seen.append(ntx)
            MockAPI.seen_types.append({t.get("type") for t in data["transactions"]})
            code = 200 if ntx <= 50 else 422
            body = json.dumps({"data": []}).encode()
            self.send_response(code)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path.startswith("/api/v1/accounts"):
                body = json.dumps({"data": [{"id": "1", "attributes": {
                    "type": "asset", "name": "Checking", "iban": "NL91ABNA0417164300"}}],
                    "meta": {"pagination": {"total": 1}}}).encode()
                self.send_response(200)
            else:
                body = json.dumps({"data": [], "meta": {"pagination": {"total": 0}}}).encode()
                self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass


class TestEndToEnd(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        MockAPI.seen = []
        MockAPI.seen_types = []
        cls.srv = MockAPI(("127.0.0.1", 0), MockAPI.Handler)
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def write_csv(self, d, rows=120):
        path = os.path.join(d, "in.csv")
        with open(path, "w", newline="", encoding="utf-8") as fh:
            fh.write("date,description,amount,source_account\n")
            for i in range(rows):
                fh.write("2024-01-15,desc %d,%d.00,Checking\n" % (i, i % 90))
        return path

    def run_cli(self, csv, extra):
        return subprocess.run(
            [sys.executable, os.path.join(os.path.dirname(os.path.dirname(
                os.path.abspath(__file__))), "firefly_csv_import.py"),
             csv, "--url", "http://127.0.0.1:%d" % self.port,
             "--token", "TEST"] + extra,
            capture_output=True, text=True)

    def test_batches_within_limit(self):
        # rows are posted in chunks of at most 20 (POST_CHUNK) per HTTP call
        with tempfile.TemporaryDirectory() as d:
            csv = self.write_csv(d, rows=120)
            r = self.run_cli(csv, ["--apply"])
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("120 rows processed", r.stdout)
            self.assertIn("120 transactions pushed", r.stdout)
            self.assertEqual(sum(MockAPI.seen[-6:]), 120)   # 6 chunks of 20
            self.assertTrue(all(n <= 20 for n in MockAPI.seen[-6:]))

    def test_mixed_types_posted_in_separate_chunks(self):
        # Firefly requires all transactions in one POST to share the same type
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "mixed.csv")
            with open(path, "w", newline="") as fh:
                fh.write("date,description,amount,type\n")
                for i in range(30):
                    t = "deposit" if i % 2 else "withdrawal"
                    fh.write("2024-01-15,desc %d,%d.00,%s\n" % (i, i % 90 + 1, t))
            before = len(MockAPI.seen_types)
            r = self.run_cli(path, ["--apply"])
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("30 transactions pushed", r.stdout)
            new = MockAPI.seen_types[before:]
            self.assertTrue(new)
            for types in new:
                self.assertEqual(len(types), 1, "mixed types in one POST: %s" % types)

    def test_bad_rows_reported(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "bad.csv")
            with open(path, "w", newline="") as fh:
                fh.write("date,description,amount,source_account\n"
                         "2024-01-15,good,1.00,Checking\n"
                         "32-13-2024,bad date,2.00,Checking\n"
                         "2024-01-16,no amount,,Checking\n")
            r = self.run_cli(path, ["--apply"])
            self.assertEqual(r.returncode, 1)
            with open(path + ".errors.json") as fh:
                errs = json.load(fh)
            self.assertEqual(len(errs), 2)
            self.assertIn("bad date", errs[0]["error"])

    def test_resume_skips_done_rows(self):
        with tempfile.TemporaryDirectory() as d:
            csv = self.write_csv(d, rows=60)
            before = len(MockAPI.seen)
            r = self.run_cli(csv, ["--apply"])
            self.assertEqual(r.returncode, 0)
            with open(csv + ".state.json") as fh:
                done = json.load(fh)["done_rows"]
            self.assertEqual(done, 60)
            r2 = self.run_cli(csv, ["--apply", "--resume"])
            self.assertEqual(r2.returncode, 0)
            self.assertIn("0 rows processed", r2.stdout)
            self.assertEqual(len(MockAPI.seen) - before, 3)  # 60 rows = 3 chunks of 20

    def test_dry_run_pushes_nothing(self):
        with tempfile.TemporaryDirectory() as d:
            csv = self.write_csv(d, rows=10)
            before = len(MockAPI.seen)
            r = self.run_cli(csv, [])
            self.assertEqual(r.returncode, 0)
            self.assertIn("DRY RUN", r.stdout)
            self.assertEqual(len(MockAPI.seen), before)

    def test_422_skipped_not_in_errors(self):
        # HTTP 422 (duplicate/validation) is reported on stderr but must NOT
        # end up in the errors file
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "dup.csv")
            with open(path, "w", newline="") as fh:
                fh.write("date,description,amount\n")
                for i in range(60):
                    fh.write("2024-01-15,x,1.00\n")

            class Reject422(MockAPI.Handler):
                def do_POST(self):
                    n = int(self.headers.get("Content-Length", 0))
                    self.rfile.read(n)
                    body = b'{"message":"validation failed"}'  # 422 zonder 'duplicate'
                    self.send_response(422)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
            srv2 = MockAPI(("127.0.0.1", 0), Reject422)
            threading.Thread(target=srv2.serve_forever, daemon=True).start()
            r = subprocess.run(
                [sys.executable, SCRIPT,
                 path, "--url", "http://127.0.0.1:%d" % srv2.server_address[1],
                 "--token", "TEST", "--apply"],
                capture_output=True, text=True)
            srv2.shutdown()
            self.assertEqual(r.returncode, 0, r.stderr)
            with open(path + ".errors.json") as fh:
                self.assertEqual(json.load(fh), [])
            self.assertIn("HTTP 422", r.stderr)

    def test_settings_file(self):
        with tempfile.TemporaryDirectory() as d:
            csv = self.write_csv(d, rows=10)
            settings = os.path.join(d, "settings.json")
            with open(settings, "w") as fh:
                json.dump({
                    "url": "http://127.0.0.1:%d" % self.port,
                    "token": "TEST",
                    "mapping": {"date": "date", "description": "description",
                                "amount": "amount", "source_account": "source_account"},
                    "date_format": "Y-m-d",
                    "apply": True,
                }, fh)
            before = len(MockAPI.seen)
            r = subprocess.run(
                [sys.executable, SCRIPT, csv, "--settings", settings],
                capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("10 transactions pushed", r.stdout)
            self.assertEqual(len(MockAPI.seen) - before, 1)

    def test_settings_cli_overrides(self):
        with tempfile.TemporaryDirectory() as d:
            csv = self.write_csv(d, rows=10)
            settings = os.path.join(d, "settings.json")
            with open(settings, "w") as fh:
                json.dump({"url": "http://127.0.0.1:1", "token": "FROM_SETTINGS",
                           "apply": False}, fh)
            before = len(MockAPI.seen)
            r = subprocess.run(
                [sys.executable, SCRIPT, csv, "--settings", settings,
                 "--url", "http://127.0.0.1:%d" % self.port, "--token", "TEST",
                 "--apply"],
                capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(len(MockAPI.seen) - before, 1)

    def test_settings_missing_url_token_fails(self):
        with tempfile.TemporaryDirectory() as d:
            csv = self.write_csv(d, rows=10)
            settings = os.path.join(d, "settings.json")
            with open(settings, "w") as fh:
                json.dump({"date_format": "Y-m-d"}, fh)
            r = subprocess.run(
                [sys.executable, SCRIPT, csv, "--settings", settings],
                capture_output=True, text=True)
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("--url and --token are required", r.stderr)

    def test_settings_auto_discovered_next_to_csv(self):
        with tempfile.TemporaryDirectory() as d:
            csv = self.write_csv(d, rows=10)
            settings = os.path.join(d, "settings.json")
            with open(settings, "w") as fh:
                json.dump({"url": "http://127.0.0.1:%d" % self.port,
                           "token": "TEST", "apply": True}, fh)
            before = len(MockAPI.seen)
            r = subprocess.run(
                [sys.executable, SCRIPT, csv],
                capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(len(MockAPI.seen) - before, 1)

    def test_retry_errors(self):
        """--retry-errors re-pushes failed batches and clears them from the file."""
        import contextlib
        with tempfile.TemporaryDirectory() as d:
            csv = self.write_csv(d, rows=60)

            class RejectAll(MockAPI.Handler):
                def do_POST(self):
                    n = int(self.headers.get("Content-Length", 0))
                    self.rfile.read(n)
                    body = b'{"message":"nope"}'
                    self.send_response(400)  # non-retryable, non-duplicate -> error file
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

            down = MockAPI(("127.0.0.1", 0), RejectAll)
            threading.Thread(target=down.serve_forever, daemon=True).start()
            r = subprocess.run(
                [sys.executable, SCRIPT, csv,
                 "--url", "http://127.0.0.1:%d" % down.server_address[1],
                 "--token", "TEST", "--apply"],
                capture_output=True, text=True)
            self.assertEqual(r.returncode, 1)
            down.shutdown()

            errs = json.load(open(csv + ".errors.json"))
            # batch fails as a whole -> per-row fallback -> one error entry per row
            self.assertEqual(len(errs), 60)
            self.assertEqual(sum(len(e["rows"]) for e in errs), 60)

            r2 = subprocess.run(
                [sys.executable, SCRIPT, csv,
                 "--url", "http://127.0.0.1:%d" % self.port,
                 "--token", "TEST", "--apply", "--retry-errors"],
                capture_output=True, text=True)
            self.assertEqual(r2.returncode, 0, r2.stderr)
            self.assertIn("60 transactions pushed", r2.stdout)
            self.assertIn("0 batches still failing", r2.stdout)
            with open(csv + ".errors.json") as fh:
                self.assertEqual(json.load(fh), [])

    def test_retry_errors_no_file(self):
        with tempfile.TemporaryDirectory() as d:
            csv = self.write_csv(d, rows=5)
            r = subprocess.run(
                [sys.executable, SCRIPT, csv, "--url", "http://127.0.0.1:1",
                 "--token", "TEST", "--apply", "--retry-errors"],
                capture_output=True, text=True)
            self.assertEqual(r.returncode, 0)
            self.assertIn("No errors file found", r.stdout)

    def test_mapping_forms(self):
        """mapping in settings may be an object, inline JSON string or file path."""
        base = {"url": "http://127.0.0.1:%d" % self.port, "token": "TEST",
                "apply": True}
        for label, mapping in (
            ("object", {"date": "date", "amount": "amount"}),
            ("inline-json", '{"date": "date", "amount": "amount"}'),
            ("file-path", "MAPPING_FILE"),
        ):
            with tempfile.TemporaryDirectory() as d:
                if mapping == "MAPPING_FILE":
                    mpath = os.path.join(d, "mymap.json")
                    with open(mpath, "w") as fh:
                        json.dump({"date": "date", "amount": "amount"}, fh)
                    mapping = mpath
                csv = self.write_csv(d, rows=10)
                settings = os.path.join(d, "settings.json")
                with open(settings, "w") as fh:
                    json.dump(dict(base, mapping=mapping), fh)
                before = len(MockAPI.seen)
                r = subprocess.run(
                    [sys.executable, SCRIPT, csv, "--settings", settings],
                    capture_output=True, text=True)
                self.assertEqual(r.returncode, 0, label + ": " + r.stderr)
                self.assertIn("10 transactions pushed", r.stdout)
                self.assertEqual(len(MockAPI.seen) - before, 1)

    def test_skip_own_transfers(self):
        """Rows whose counterparty IBAN is an own asset account are skipped."""
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "own.csv")
            with open(path, "w", newline="") as fh:
                fh.write("date,description,amount,cp_iban\n"
                         "2024-01-15,supermarkt,10.00,NL12RABO0000000001\n"
                         "2024-01-16,naar spaarrekening,500.00,NL91ABNA0417164300\n"
                         "2024-01-17,van spaarrekening,500.00,NL91ABNA0417164300\n")
            settings = os.path.join(d, "settings.json")
            with open(settings, "w") as fh:
                json.dump({
                    "url": "http://127.0.0.1:%d" % self.port, "token": "TEST", "apply": True,
                    "mapping": {"date": "date", "description": "description", "amount": "amount",
                                "destination_account_iban": "cp_iban"},
                    "account_name": "Checking", "account_iban": "NL91ABNA0417164300",
                }, fh)
            before = len(MockAPI.seen)
            r = subprocess.run(
                [sys.executable, SCRIPT, path, "--settings", settings, "--skip-own-transfers"],
                capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("1 rows processed", r.stdout)
            self.assertIn("1 transactions pushed", r.stdout)
            self.assertIn("2 own-transfer rows skipped", r.stdout)
            self.assertEqual(sum(MockAPI.seen[before:]), 1)

    def test_unknown_settings_key_warns(self):
        with tempfile.TemporaryDirectory() as d:
            csv = self.write_csv(d, rows=5)
            settings = os.path.join(d, "settings.json")
            with open(settings, "w") as fh:
                json.dump({"url": "http://127.0.0.1:%d" % self.port,
                           "token": "TEST", "bogus_key": 1}, fh)
            r = subprocess.run(
                [sys.executable, SCRIPT, csv, "--settings", settings],
                capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("unknown settings ignored: bogus_key", r.stderr)


if __name__ == "__main__":
    unittest.main()
