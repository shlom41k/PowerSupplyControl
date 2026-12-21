import contextlib
import io
import unittest
from examples.n5700_readonly_benchmark import run
from test_ethernet_transport import server, read_line

class BenchmarkTests(unittest.TestCase):
    def test_only_read_queries_and_grouped_responses(self):
        responses = {
            "*IDN?": "Agilent Technologies,N5767A,SN123,A.03.03,REV:E",
            "VOLT?": "12", "CURR?": "1", "OUTP?": "0",
            "STAT:QUES:COND?": "0", "STAT:OPER:COND?": "0",
            "VOLT?;:CURR?": "12;1",
            "OUTP?;:STAT:QUES:COND?;:STAT:OPER:COND?": "0;0;0",
        }
        seen = []
        def handler(conn):
            for _ in responses:
                command = read_line(conn).decode().strip()
                seen.append(command)
                conn.sendall((responses[command] + "\n").encode())
        with server(handler) as port, contextlib.redirect_stdout(io.StringIO()) as output:
            run("127.0.0.1", port)
        self.assertEqual(seen, list(responses))
        self.assertIn("Both groups returned", output.getvalue())

    def test_no_grouped_query_if_output_on(self):
        responses = ["Agilent Technologies,N5767A,SN123,A.03.03,REV:E", "12", "1", "1", "0", "256"]
        def handler(conn):
            for response in responses:
                read_line(conn)
                conn.sendall((response + "\n").encode())
            self.assertEqual(conn.recv(1), b"")
        with server(handler) as port, contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(ValueError, "OFF"):
                run("127.0.0.1", port)
