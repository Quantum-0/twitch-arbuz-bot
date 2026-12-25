# ruff: noqa: S101, ARG001, ARG002

"""Док-панель Словотрона для OBS (routers/web/obs_dock.py): канал по логину + overlay_secret в ссылке."""

from uuid import uuid4

from utils.overlay_secret import compute_legacy_overlay_secret

CHANNEL = "test_user"
DOCK = f"/dock/{CHANNEL}/slovotron"
LEGACY_SECRET = compute_legacy_overlay_secret(CHANNEL)  # test_user без overlay_secret


async def test_secret_is_required(client, test_user):
    resp = await client.get(DOCK)

    assert resp.status_code == 422


async def test_secret_must_be_a_uuid(client, test_user):
    resp = await client.get(DOCK, params={"secret": "not-a-uuid"})

    assert resp.status_code == 422


async def test_unknown_channel_is_404(client, test_user):
    resp = await client.get("/dock/nobody_here/slovotron", params={"secret": str(LEGACY_SECRET)})

    assert resp.status_code == 404


async def test_wrong_secret_is_403(client, test_user):
    resp = await client.get(DOCK, params={"secret": str(uuid4())})

    assert resp.status_code == 403


async def test_panel_is_wired_to_channel_streams_and_commands(client, test_user):
    """Док-панель в OBS открывается по ссылке без сессии: секрет в ссылке открывает SSE-канал
    словотрона и подписывает команды подсказки/перезапуска от имени канала."""
    resp = await client.get(DOCK, params={"secret": str(LEGACY_SECRET)})

    assert resp.status_code == 200
    assert "text/html" in resp.headers["content-type"]
    assert f"/sse/{test_user.twitch_id}/slovotron?secret={LEGACY_SECRET}" in resp.text
    assert f"'X-Overlay-Secret': '{LEGACY_SECRET}'" in resp.text
    assert f"api/user/slovotron/tip?channel={CHANNEL}" in resp.text
    assert f"api/user/slovotron/restart?channel={CHANNEL}" in resp.text
