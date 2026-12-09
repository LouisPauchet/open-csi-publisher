from __future__ import annotations

from fastapi.testclient import TestClient
from starlette.middleware.sessions import SessionMiddleware

from open_csi_publisher import settings as settings_module
from open_csi_publisher.api.app import create_app

from ..conftest import REPO_ROOT, requires_mount


def _use_throwaway_db(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(
        settings_module.settings, "database_url", f"sqlite:///{tmp_path / 'test.db'}"
    )


def test_create_app_serves_static_files(tmp_path, monkeypatch):
    _use_throwaway_db(monkeypatch, tmp_path)
    client = TestClient(create_app())

    assert client.get("/static/css/site.css").status_code == 200
    assert client.get("/static/js/filter.js").status_code == 200
    assert client.get("/static/js/map.js").status_code == 200
    assert client.get("/static/vendor/leaflet/leaflet.js").status_code == 200
    assert client.get("/static/vendor/leaflet/leaflet.css").status_code == 200


@requires_mount
def test_create_app_wires_pages_and_api_routers(tmp_path, monkeypatch):
    _use_throwaway_db(monkeypatch, tmp_path)
    client = TestClient(create_app())

    page = client.get("/")
    assert page.status_code == 200
    assert "text/html" in page.headers["content-type"]

    api = client.get("/datasets")
    assert api.status_code == 200
    assert api.json()["total"] == 3

    detail = client.get("/datasets/hanna_resvoll_10min")
    assert detail.status_code == 200
    assert detail.json()["id"] == "hanna_resvoll_10min"

    opendap = client.get("/opendap/datasets/hanna_resvoll_10min/opendap.dds")
    assert opendap.status_code == 200
    assert "air_temperature" in opendap.text

    publish = client.get("/publish/datasets")
    assert publish.status_code == 401  # wired in and gated, no key supplied

    map_page = client.get("/map")
    assert map_page.status_code == 200

    status_page = client.get("/status")
    assert status_page.status_code == 200
    assert "Station status" in status_page.text


def _set_full_oidc_config(monkeypatch) -> None:
    monkeypatch.setattr(settings_module.settings, "oidc_issuer", "https://example.com/issuer")
    monkeypatch.setattr(settings_module.settings, "oidc_client_id", "client-id")
    monkeypatch.setattr(settings_module.settings, "oidc_client_secret", "client-secret")
    monkeypatch.setattr(settings_module.settings, "session_secret_key", "session-secret")


def test_create_app_does_not_register_session_middleware_by_default(tmp_path, monkeypatch):
    _use_throwaway_db(monkeypatch, tmp_path)
    app = create_app()
    assert not any(m.cls is SessionMiddleware for m in app.user_middleware)


def test_create_app_registers_session_middleware_when_oidc_fully_configured(tmp_path, monkeypatch):
    _use_throwaway_db(monkeypatch, tmp_path)
    _set_full_oidc_config(monkeypatch)
    app = create_app()
    assert any(m.cls is SessionMiddleware for m in app.user_middleware)


def test_create_app_skips_session_middleware_and_logs_when_oidc_partially_configured(
    tmp_path, monkeypatch, caplog
):
    _use_throwaway_db(monkeypatch, tmp_path)
    monkeypatch.setattr(settings_module.settings, "oidc_issuer", "https://example.com/issuer")
    monkeypatch.setattr(settings_module.settings, "oidc_client_id", None)
    monkeypatch.setattr(settings_module.settings, "oidc_client_secret", None)
    monkeypatch.setattr(settings_module.settings, "session_secret_key", None)

    app = create_app()

    assert not any(m.cls is SessionMiddleware for m in app.user_middleware)
    assert "oidc" in caplog.text.lower()


def test_create_app_does_not_set_fastapi_root_path(tmp_path, monkeypatch):
    # Deliberately not wired — see create_app()'s docstring: FastAPI's own
    # root_path forces scope["root_path"], which breaks nested Mount routing
    # (/static, /opendap) once there's no real proxy reflecting it in the
    # actual request path. Settings.root_path is applied manually to outbound
    # URLs instead (see the other tests in this file).
    _use_throwaway_db(monkeypatch, tmp_path)
    monkeypatch.setattr(settings_module.settings, "root_path", "/csi-publisher")

    app = create_app()

    assert app.root_path == ""


def test_create_app_prefixes_static_and_nav_links_with_root_path(tmp_path, monkeypatch):
    _use_throwaway_db(monkeypatch, tmp_path)
    monkeypatch.setattr(settings_module.settings, "root_path", "/csi-publisher")
    client = TestClient(create_app())

    body = client.get("/").text

    assert 'href="/csi-publisher/"' in body
    assert "/csi-publisher/static/css/site.css" in body
    assert 'href="/csi-publisher/status"' in body


def test_status_url_moves_only_the_status_nav_link(tmp_path, monkeypatch):
    # e.g. the catalog under https://host/catalog/ but the status page
    # published by the proxy at https://host/status
    _use_throwaway_db(monkeypatch, tmp_path)
    monkeypatch.setattr(settings_module.settings, "root_path", "/catalog")
    monkeypatch.setattr(settings_module.settings, "status_url", "/status")
    client = TestClient(create_app())

    for page in ("/", "/config-validator", "/status"):
        body = client.get(page).text
        assert 'href="/status"' in body, page
        assert 'href="/catalog/status"' not in body, page
        assert 'href="/catalog/visualize"' in body, page
        assert "/catalog/static/css/site.css" in body, page


@requires_mount
def test_create_app_wires_opendap_mount_under_a_configured_root_path(tmp_path, monkeypatch):
    # Settings.root_path only changes outbound URLs this app hands back to
    # the browser (templates/JS/redirects/JSON) — the app's own internal
    # routing, including the nested /opendap Mount, is untouched by it and
    # must still be reachable at the same (proxy-already-stripped) path a
    # real deployment's requests would actually arrive at.
    _use_throwaway_db(monkeypatch, tmp_path)
    monkeypatch.setattr(settings_module.settings, "root_path", "/csi-publisher")
    client = TestClient(create_app())

    opendap = client.get("/opendap/datasets/hanna_resvoll_10min/opendap.dds")
    assert opendap.status_code == 200
    assert "air_temperature" in opendap.text


# --- exception handlers (Fix A: undebuggable silent 500s) ------------------------


def test_create_app_still_returns_404_via_default_http_exception_handling(tmp_path, monkeypatch):
    _use_throwaway_db(monkeypatch, tmp_path)
    client = TestClient(create_app())
    response = client.get("/datasets/does_not_exist")
    assert response.status_code == 404


def test_create_app_logs_and_returns_500_for_an_unhandled_exception(tmp_path, monkeypatch, caplog):
    _use_throwaway_db(monkeypatch, tmp_path)
    app = create_app()

    def _boom():
        raise ValueError("deliberate failure for test_create_app_logs_and_returns_500")

    app.add_api_route("/__test_unhandled_exception__", _boom, methods=["GET"])
    # A bare Exception/500 handler is installed on Starlette's
    # ServerErrorMiddleware, which builds the response for the client AND
    # re-raises so the ASGI server's own logging still sees it too (Starlette's
    # documented behavior) — raise_server_exceptions=False is what makes
    # TestClient behave like a real deployed server here instead of
    # surfacing that re-raise as a test failure. The typed handlers below
    # (DatasetBuildTimeoutError, DatasetTooLargeError) don't need this: they
    # go through ExceptionMiddleware, which doesn't re-raise.
    client = TestClient(app, raise_server_exceptions=False)

    response = client.get("/__test_unhandled_exception__")

    assert response.status_code == 500
    assert response.json() == {"detail": "internal server error"}
    assert "deliberate failure for test_create_app_logs_and_returns_500" in caplog.text
    assert "ValueError" in caplog.text  # loguru's logger.exception() includes the traceback


def test_create_app_returns_504_for_a_dataset_build_timeout(tmp_path, monkeypatch):
    from open_csi_publisher.core.timeouts import DatasetBuildTimeoutError

    _use_throwaway_db(monkeypatch, tmp_path)
    app = create_app()

    def _timeout():
        raise DatasetBuildTimeoutError("file index refresh for dataset 'x' exceeded 120.0s")

    app.add_api_route("/__test_build_timeout__", _timeout, methods=["GET"])
    client = TestClient(app)

    response = client.get("/__test_build_timeout__")

    assert response.status_code == 504
    assert "exceeded 120.0s" in response.json()["detail"]


def test_create_app_returns_413_for_a_too_large_dataset(tmp_path, monkeypatch):
    from open_csi_publisher.core.builder import DatasetTooLargeError

    _use_throwaway_db(monkeypatch, tmp_path)
    app = create_app()

    def _too_large():
        raise DatasetTooLargeError(
            "dataset 'x': selected files total 12.0 GB, which exceeds the 5.0 GB limit — "
            "narrow the request with start/end query parameters"
        )

    app.add_api_route("/__test_too_large__", _too_large, methods=["GET"])
    client = TestClient(app)

    response = client.get("/__test_too_large__")

    assert response.status_code == 413
    assert "exceeds the 5.0 GB limit" in response.json()["detail"]


def test_create_app_resolves_templates_independently_of_process_cwd(tmp_path, monkeypatch):
    # a real deployment's sources/data paths are explicit config (absolute paths
    # via settings), not implicitly CWD-relative — set base_dir explicitly to
    # simulate that, then change CWD to prove template resolution (which must be
    # Path(__file__)-relative, not CWD-relative) still works regardless
    _use_throwaway_db(monkeypatch, tmp_path)
    monkeypatch.setattr(settings_module.settings, "base_dir", str(REPO_ROOT))
    monkeypatch.chdir(tmp_path)

    client = TestClient(create_app())
    response = client.get("/")
    assert response.status_code == 200
    assert "UNIS AT Example Solar Park AWS" in response.text
