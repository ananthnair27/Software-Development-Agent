import unittest

from shortener.codes import ALPHABET, generate_code, is_valid_alias
from shortener.errors import ValidationError
from shortener.validation import validate_target_url


class CodeTests(unittest.TestCase):
    def test_generate_code_length_and_alphabet(self):
        code = generate_code(9)
        self.assertEqual(len(code), 9)
        self.assertTrue(set(code) <= set(ALPHABET))

    def test_generate_code_is_random(self):
        self.assertGreater(len({generate_code() for _ in range(200)}), 195)

    def test_short_length_rejected(self):
        with self.assertRaises(ValueError):
            generate_code(3)

    def test_alias_rules(self):
        self.assertTrue(is_valid_alias("my-link_1"))
        for bad in ["ab", "a" * 33, "has space", "api", "HEALTHZ", "x/y"]:
            self.assertFalse(is_valid_alias(bad), bad)


class UrlValidationTests(unittest.TestCase):
    def test_accepts_http_and_https(self):
        self.assertEqual(validate_target_url(" https://example.com/a?b=1 "), "https://example.com/a?b=1")
        validate_target_url("http://example.com")

    def test_rejects_bad_urls(self):
        for bad in [None, "", "ftp://x.com", "javascript:alert(1)", "https://", "http://exa mple.com",
                    "https://example.com/" + "a" * 3000, 42]:
            with self.assertRaises(ValidationError, msg=repr(bad)):
                validate_target_url(bad)


if __name__ == "__main__":
    unittest.main()
