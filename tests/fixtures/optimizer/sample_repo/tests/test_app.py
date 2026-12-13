"""Unit tests for sample_repo."""

import unittest
from src import auth, parser


class AppTests(unittest.TestCase):
    def test_parse_kv(self) -> None:
        self.assertEqual(parser.parse_kv("a=1\n# c\nb=2\n"), {"a": "1", "b": "2"})

    def test_auth_token(self) -> None:
        tok = auth.make_token("u1", "s3cr3t")
        self.assertTrue(auth.verify_token(tok, "s3cr3t"))


if __name__ == "__main__":
    unittest.main()
