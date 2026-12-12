import unittest

import app


class ReturnToListTests(unittest.TestCase):
    def test_keeps_page_and_filters_of_same_list(self):
        self.assertEqual(
            app.merge_back_location("/properties?ok=1", "/properties?page=2"),
            "/properties?page=2&ok=1",
        )
        self.assertEqual(
            app.merge_back_location("/concepts?ok=1", "/concepts?concept_page=2&rate_page=3&ok=1"),
            "/concepts?concept_page=2&rate_page=3&ok=1",
        )

    def test_ignores_other_paths_and_external_urls(self):
        self.assertEqual(app.merge_back_location("/properties?ok=1", "/movements?page=2"), "/properties?ok=1")
        self.assertEqual(app.merge_back_location("/properties?ok=1", "//evil.example/properties"), "/properties?ok=1")
        self.assertEqual(app.merge_back_location("/properties?ok=1", ""), "/properties?ok=1")

    def test_pages_include_return_script(self):
        self.assertIn('name = \'back\'', app.page("Prueba", "<p></p>"))


if __name__ == "__main__":
    unittest.main()
