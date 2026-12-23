from unittest.mock import MagicMock

from aiohttp.test_utils import TestClient, TestServer

from bot.config import Settings
from bot.services.http_server import (
    AudioHTTPServer,
    build_audio_url,
    decode_track_token,
    encode_track_token,
    sign_track_key,
    verify_track_key,
)


def test_token_and_signature_roundtrip() -> None:
    secret = b"test-secret"
    key = "sp:5mcRGpcaZyUgWjqZxEJioJ"
    token = encode_track_token(key)
    assert decode_track_token(token) == key

    sig = sign_track_key(key, secret)
    assert verify_track_key(key, sig, secret) is True
    assert verify_track_key(key, "bad_sig", secret) is False
    assert verify_track_key("yt:other", sig, secret) is False

    url = build_audio_url("https://audio.example.com/", key, secret, ext="m4a")
    assert url == f"https://audio.example.com/audio/{token}.m4a?sig={sig}"


async def test_health_and_forbidden_signature() -> None:
    settings = Settings(
        bot_token="1:abc",
        public_base_url="https://audio.example.com/",
        _env_file=None,
    )
    assert settings.public_base_url == "https://audio.example.com"
    assert settings.has_public_url is True

    server = AudioHTTPServer(
        settings=settings,
        bot=MagicMock(),
        db=MagicMock(),
        pipeline=MagicMock(),
        downloader=MagicMock(),
    )
    async with TestClient(TestServer(server.build_app())) as client:
        resp = await client.get("/health")
        assert resp.status == 200
        assert await resp.json() == {"status": "ok"}

        token = encode_track_token("sp:1234567890123456789012")
        bad = await client.get(f"/audio/{token}.m4a?sig=invalid")
        assert bad.status == 403


async def test_quick_tunnel_url_discovery() -> None:
    from aiohttp import web

    async def _quicktunnel(_request: web.Request) -> web.Response:
        return web.json_response({"hostname": "alpha-beta-gamma.trycloudflare.com"})

    fake_cf = web.Application()
    fake_cf.router.add_get("/quicktunnel", _quicktunnel)
    async with TestServer(fake_cf) as cf_server:
        metrics_url = str(cf_server.make_url("")).rstrip("/")
        settings = Settings(
            bot_token="1:abc",
            cloudflared_metrics_url=metrics_url,
            _env_file=None,
        )
        assert settings.has_public_url is True
        srv = AudioHTTPServer(
            settings=settings,
            bot=MagicMock(),
            db=MagicMock(),
            pipeline=MagicMock(),
            downloader=MagicMock(),
        )
        assert srv.public_base_url is None
        discovered = await srv.refresh_quick_tunnel_url()
        assert discovered == "https://alpha-beta-gamma.trycloudflare.com"
        assert srv.public_base_url == "https://alpha-beta-gamma.trycloudflare.com"
