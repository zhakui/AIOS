"""The static documentation site must cover every catalogued method.

The site is generated, which is the point: a method added to the catalog cannot be
documented by remembering to edit a page. These tests build into a temporary directory
and check coverage, the three language examples, operator-credential guidance and every
internal link/fragment.
"""
import re
import tempfile
import unittest
from pathlib import Path

from aios.infra.catalog import METHOD_INDEX
from tools import build_docs_site
from tools import docs_content as content
from tools import docs_deployment as deployment


class DocsSiteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="aios-docs-")
        cls.out = Path(cls.tmp.name)
        cls.report = build_docs_site.build_site(cls.out)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def read(self, relative):
        return (self.out / relative).read_text(encoding="utf-8")

    def test_every_catalog_method_has_a_page_anchor_and_three_examples(self):
        self.assertEqual(self.report["methods"], len(METHOD_INDEX))
        self.assertEqual(self.report["examples"], len(METHOD_INDEX) * 3)
        pages = sorted((self.out / "sdk").glob("*.html"))
        anchors = set()
        for page in pages:
            anchors.update(re.findall(r'id="(method-[^"]+)"', page.read_text(encoding="utf-8")))
        self.assertEqual(anchors, {"method-" + method for method in METHOD_INDEX})

    def test_every_method_appears_in_the_indexes(self):
        index = self.read("index.html")
        sdk_index = self.read("sdk/index.html")
        for method in METHOD_INDEX:
            self.assertIn('href="sdk/%s.html#method-%s"' % (
                build_docs_site.namespace_of(method), method), index)
            self.assertIn('href="%s.html#method-%s"' % (
                build_docs_site.namespace_of(method), method), sdk_index)

    def test_each_namespace_page_has_python_java_and_rust_blocks(self):
        for namespace in {build_docs_site.namespace_of(m) for m in METHOD_INDEX}:
            page = self.read("sdk/%s.html" % namespace)
            count = sum(1 for m in METHOD_INDEX
                        if build_docs_site.namespace_of(m) == namespace)
            self.assertEqual(page.count('class="example"'), count * 3, namespace)
            self.assertIn("<span>Python</span>", page)
            self.assertIn("<span>Java</span>", page)
            self.assertIn("<span>Rust</span>", page)

    def test_operator_pages_use_the_admin_credential(self):
        admin = self.read("sdk/admin.html")
        self.assertIn("admin.token", admin)
        self.assertIn("仅管理员", admin)
        # An ordinary application page must not suggest the administrator credential.
        memory = self.read("sdk/memory.html")
        self.assertNotIn("admin.token", memory)
        self.assertIn("from_env()", memory)

    def test_deployment_manual_contains_all_sections_and_its_own_toc(self):
        page = self.read("deployment.html")
        for anchor, title, _ in deployment.SECTIONS:
            self.assertIn('id="%s"' % anchor, page)
            self.assertIn(title, page)
            self.assertIn('href="#%s"' % anchor, page)

    def test_the_site_is_self_contained(self):
        for asset in ("assets/style.css", "assets/docs.js"):
            self.assertTrue((self.out / asset).is_file(), asset)
        for page in self.out.rglob("*.html"):
            text = page.read_text(encoding="utf-8")
            self.assertNotIn("http://cdn.", text)
            self.assertNotIn("https://cdn.", text)
            self.assertNotIn("<script src=\"http", text)

    def test_every_method_has_a_chinese_description_and_a_valid_example(self):
        self.assertEqual(set(content.DESCRIPTIONS), set(METHOD_INDEX))
        for method in METHOD_INDEX:
            params = build_docs_site.example_params(method)
            required = set(build_docs_site.required_params(method))
            self.assertTrue(required <= set(params), method)


if __name__ == "__main__":
    unittest.main()
