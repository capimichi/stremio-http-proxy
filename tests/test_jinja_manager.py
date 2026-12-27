from stremio_http_proxy.manager.jinja_manager import JinjaManager


def test_jinja_manager_html_autoescapes_context_values(tmp_path):
    (tmp_path / "page.html").write_text("<h1>{{ title }}</h1>", encoding="utf-8")
    manager = JinjaManager(str(tmp_path))

    rendered = manager.render("page.html", title='<script>alert("x")</script>')

    assert "<script>" not in rendered
    assert "&lt;script&gt;alert(&#34;x&#34;)&lt;/script&gt;" in rendered
