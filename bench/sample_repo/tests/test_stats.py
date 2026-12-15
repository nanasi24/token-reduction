import unittest

from textkit.stats import char_count, word_count


class TestCharCount(unittest.TestCase):
    def test_with_spaces(self):
        self.assertEqual(char_count("a b c"), 5)

    def test_without_spaces(self):
        self.assertEqual(char_count("a b c", include_spaces=False), 3)


class TestWordCount(unittest.TestCase):
    def test_simple(self):
        self.assertEqual(word_count("hello world"), 2)


if __name__ == "__main__":
    unittest.main()
