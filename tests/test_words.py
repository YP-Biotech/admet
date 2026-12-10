"""Word ids: an unused word of its list for every run and every session, compared without case, a digit once
the list is used up, never a command's name."""

import random
import unittest

from admet.kernel.words import new_id, new_run_id, new_session_id, reserved, run_words, session_words


class WordListTests(unittest.TestCase):
    def test_the_lists_are_the_eff_short_lists_letters_only(self):
        self.assertEqual((len(run_words()), len(session_words())), (1295, 1295))        # yo-yo left out of each
        self.assertTrue(all(word.isalpha() and word.islower() and 3 <= len(word) <= 5 for word in run_words()))
        self.assertTrue(all(word.isalpha() and word.islower() for word in session_words()))
        self.assertEqual((len(set(run_words())), len(set(session_words()))), (1295, 1295))
        self.assertTrue({"acorn", "cider", "otter"} <= set(run_words()))
        self.assertTrue({"aardvark", "abandoned"} <= set(session_words()))
        self.assertTrue({"view", "fetch", "help"} <= set(run_words()) & reserved())   # words a typed line would mean


class NewIdTests(unittest.TestCase):
    def test_a_new_id_is_an_unused_word_whatever_the_case_of_the_taken_ones(self):
        rng = random.Random(1)
        self.assertEqual(new_run_id({word.upper() for word in run_words() if word != "otter"}, rng), "otter")
        self.assertEqual(new_session_id([word for word in session_words() if word != "aardvark"], rng), "aardvark")
        self.assertIn(new_run_id([], rng), run_words())
        self.assertIn(new_session_id([], rng), session_words())
        drawn = {new_run_id([], random.Random(seed)) for seed in range(50)}
        self.assertGreater(len(drawn), 40)                                               # random, not the first free

    def test_once_the_list_is_used_up_a_digit_follows_the_word(self):
        rng = random.Random(1)
        second = new_run_id(run_words(), rng)
        self.assertTrue(second.endswith("2") and second[:-1] in run_words(), second)
        taken = set(run_words()) | {f"{word}2" for word in run_words()} | {f"{word}3" for word in run_words()}
        self.assertTrue(new_run_id(taken, rng).endswith("4"))
        self.assertEqual(new_id(["otter"], ["OTTER", "otter2"], rng), "otter3")

    def test_a_command_s_name_is_never_an_id(self):
        rng = random.Random(3)
        self.assertTrue(all(new_run_id([], rng) not in reserved() for _ in range(300)))
        only_view_free = set(run_words()) - {"view"}
        drawn = new_run_id(only_view_free, rng)
        self.assertNotEqual(drawn, "view")
        self.assertTrue(drawn.endswith("2"))                                             # used up rather than "view"


if __name__ == "__main__":
    unittest.main()
