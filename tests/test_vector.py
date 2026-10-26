"""The shared vector rules: what a scorer may compare, and the score itself."""
import unittest

from aios.infra.errors import AiosError
from aios.infra.vector import MAX_DIMENSIONS, cosine, norm, validate


class ValidateTests(unittest.TestCase):
    def test_a_bounded_list_of_finite_numbers_is_accepted(self):
        self.assertEqual(validate([0, 1.5, -2]), [0, 1.5, -2])

    def test_the_empty_vector_is_refused_by_default_and_allowed_on_request(self):
        with self.assertRaises(AiosError) as caught:
            validate([])
        self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")
        self.assertEqual(validate([], minimum=0), [])

    def test_not_a_list_or_a_bad_element_is_refused(self):
        for value in (None, "1,2", (1, 2), [1, "2"], [True], [float("nan")],
                      [float("inf")], [None]):
            with self.subTest(value=value):
                with self.assertRaises(AiosError) as caught:
                    validate(value)
                self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")

    def test_dimension_is_bounded(self):
        self.assertEqual(validate([0] * MAX_DIMENSIONS), [0] * MAX_DIMENSIONS)
        with self.assertRaises(AiosError):
            validate([0] * (MAX_DIMENSIONS + 1))

    def test_the_field_name_reaches_the_message(self):
        with self.assertRaises(AiosError) as caught:
            validate("not a vector", "query vector")
        self.assertIn("query vector", caught.exception.message)


class NormTests(unittest.TestCase):
    def test_norm_is_euclidean(self):
        self.assertEqual(norm([3, 4]), 5.0)
        self.assertEqual(norm([]), 0.0)

    def test_norm_is_none_when_it_overflows(self):
        self.assertIsNone(norm([1e308] * 4))


class CosineTests(unittest.TestCase):
    def test_identical_directions_score_one(self):
        self.assertAlmostEqual(cosine([1, 0], [5, 0]), 1.0)
        self.assertAlmostEqual(cosine([2, 2], [-3, -3]), -1.0)

    def test_orthogonal_directions_score_zero(self):
        self.assertEqual(cosine([1, 0], [0, 1]), 0.0)

    def test_incomparable_vectors_score_none(self):
        self.assertIsNone(cosine([1, 0], [1, 0, 0]))
        self.assertIsNone(cosine([0, 0], [1, 0]))
        self.assertIsNone(cosine([], []))

    def test_magnitude_does_not_change_the_score(self):
        self.assertAlmostEqual(cosine([1, 2, 3], [10, 20, 30]), 1.0)


if __name__ == "__main__":
    unittest.main()
