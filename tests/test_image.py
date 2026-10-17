from __future__ import annotations

import asyncio
import base64
import json
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.storage import Store

from custom_components.unifi_protect_bridge import async_remove_entry
from custom_components.unifi_protect_bridge.const import (
    CONF_HOST,
    CONF_PASSWORD,
    CONF_USERNAME,
    CONF_VERIFY_SSL,
    CONF_WEBHOOK_ID,
    EVENT_WEBHOOK,
)
from custom_components.unifi_protect_bridge.image import (
    HaProtectBridgeImage,
    async_setup_entry,
    image_storage_key,
)
from custom_components.unifi_protect_bridge.normalize import (
    normalize_event_payload,
    normalize_webhook_payload,
)
from custom_components.unifi_protect_bridge.runtime import (
    BridgeImage,
    BridgeSensorSpec,
    HaProtectBridgeRuntime,
)
from custom_components.unifi_protect_bridge.webhook import async_handle_protect_webhook

JPEG_A = b"\xff\xd8\xff\xe0first-snapshot\xff\xd9"
JPEG_B = b"\xff\xd8\xff\xe0second-snapshot\xff\xd9"


def _data_url(data: bytes, content_type: str = "image/jpeg") -> str:
    return f"data:{content_type};base64,{base64.b64encode(data).decode()}"


def _person_payload(thumbnail: str | None, timestamp_ms: int) -> dict[str, Any]:
    alarm: dict[str, Any] = {
        "name": "Front Door detected a person",
        "conditions": [{"condition": {"type": "is", "source": "person"}}],
        "triggers": [{"key": "person", "device": "CAM1"}],
    }
    if thumbnail is not None:
        alarm["thumbnail"] = thumbnail
    return {"alarm": alarm, "timestamp": timestamp_ms}


def test_normalize_decodes_alarm_thumbnail_data_url() -> None:
    normalized = normalize_webhook_payload(_person_payload(_data_url(JPEG_A), 1772265600000))

    assert normalized["thumbnail"] == {"content_type": "image/jpeg", "data": JPEG_A}


def test_normalize_ignores_missing_or_malformed_thumbnail() -> None:
    for thumbnail in (
        None,
        "",
        "data:image/jpeg;base64,",
        "data:image/jpeg;base64,not*base64",
        "data:text/plain;base64," + base64.b64encode(b"hello").decode(),
        "https://protect.local/thumbnail.jpg",
    ):
        normalized = normalize_webhook_payload(_person_payload(thumbnail, 1772265600000))
        assert normalized["thumbnail"] is None, thumbnail

    assert normalize_event_payload({"type": "motion", "camera": "cam-1"})["thumbnail"] is None


def test_runtime_stores_thumbnail_for_global_and_camera_specs() -> None:
    runtime = _runtime_with_camera(["person", "audio_alarm_smoke"])
    normalized = normalize_webhook_payload(_person_payload(_data_url(JPEG_A), 1772265600000))

    asyncio.run(runtime.async_process_webhook(normalized))

    for key in ("global:person", "cam-1:person"):
        image = runtime.get_image(key)
        assert image is not None
        assert image.data == JPEG_A
        assert image.content_type == "image/jpeg"
        assert image.captured_at == datetime(2026, 2, 28, 8, 0, tzinfo=UTC)
        assert image.summary["last_alarm_name"] == "Front Door detected a person"
    assert {spec.key for spec in runtime.iter_image_specs()} == {"global:person", "cam-1:person"}


def test_runtime_keeps_previous_image_when_newer_webhook_has_no_thumbnail() -> None:
    runtime = _runtime_with_camera(["person"])
    first = normalize_webhook_payload(_person_payload(_data_url(JPEG_A), 1772265600000))
    second = normalize_webhook_payload(_person_payload(None, 1772265660000))

    asyncio.run(runtime.async_process_webhook(first))
    asyncio.run(runtime.async_process_webhook(second))

    assert runtime.get_sensor_state("cam-1:person") == datetime(2026, 2, 28, 8, 1, tzinfo=UTC)
    image = runtime.get_image("cam-1:person")
    assert image is not None
    assert image.data == JPEG_A
    assert image.captured_at == datetime(2026, 2, 28, 8, 0, tzinfo=UTC)


def test_runtime_ignores_older_thumbnail() -> None:
    runtime = _runtime_with_camera(["person"])
    newer = normalize_webhook_payload(_person_payload(_data_url(JPEG_B), 1772265660000))
    older = normalize_webhook_payload(_person_payload(_data_url(JPEG_A), 1772265600000))

    asyncio.run(runtime.async_process_webhook(newer))
    asyncio.run(runtime.async_process_webhook(older))

    image = runtime.get_image("cam-1:person")
    assert image is not None
    assert image.data == JPEG_B


def test_runtime_stores_thumbnail_for_recognized_face_specs() -> None:
    runtime = _runtime_with_camera(["face", "face_known"])
    payload = {
        "alarm": {
            "name": "Known face",
            "conditions": [{"condition": {"type": "is", "source": "face_known"}}],
            "triggers": [{"key": "face_known", "device": "CAM1", "value": "Alice"}],
            "thumbnail": _data_url(JPEG_A),
        },
        "timestamp": 1772265600000,
    }

    asyncio.run(runtime.async_process_webhook(normalize_webhook_payload(payload)))

    for key in ("cam-1:face_known", "recognized_face:global:alice", "recognized_face:cam-1:alice"):
        image = runtime.get_image(key)
        assert image is not None, key
        assert image.data == JPEG_A


def test_runtime_removes_stale_image_registry_entries() -> None:
    hass = SimpleNamespace(entity_registry=er.EntityRegistry())
    runtime = HaProtectBridgeRuntime(hass, _mock_entry())
    runtime._sensor_specs = {
        "global:person": _spec("global:person", "entry-1_global_person", "person"),
        "global:audio_alarm_smoke": _spec(
            "global:audio_alarm_smoke",
            "entry-1_global_audio_alarm_smoke",
            "audio_alarm_smoke",
        ),
    }
    hass.entity_registry.entities = [
        _registry_entry("image.keep_person", "entry-1_global_person_image"),
        _registry_entry("image.stale_vehicle", "entry-1_global_vehicle_image"),
        _registry_entry("image.audio", "entry-1_global_audio_alarm_smoke_image"),
        _registry_entry("sensor.keep_person", "entry-1_global_person", domain="sensor"),
        _registry_entry("sensor.bridge_status", "entry-1_status", domain="sensor"),
    ]

    runtime._remove_stale_sensor_registry_entries()

    assert hass.entity_registry.removed == ["image.stale_vehicle", "image.audio"]


def test_image_entity_serves_runtime_image_and_persists_updates() -> None:
    runtime = _runtime_with_camera(["person"])
    spec = runtime._sensor_specs["cam-1:person"]
    Store.instances.pop(image_storage_key(spec.image_unique_id), None)
    entity = HaProtectBridgeImage(SimpleNamespace(), runtime, spec)
    asyncio.run(entity.async_added_to_hass())

    assert entity.unique_id == "entry-1_cam-1_person_image"
    assert entity.available is True
    assert entity.image_last_updated is None
    assert asyncio.run(entity.async_image()) is None

    asyncio.run(
        runtime.async_process_webhook(
            normalize_webhook_payload(_person_payload(_data_url(JPEG_A), 1772265600000))
        )
    )

    assert asyncio.run(entity.async_image()) == JPEG_A
    assert entity.content_type == "image/jpeg"
    assert entity.image_last_updated == datetime(2026, 2, 28, 8, 0, tzinfo=UTC)
    assert entity.extra_state_attributes["last_alarm_name"] == "Front Door detected a person"
    store = Store.instances[image_storage_key("entry-1_cam-1_person_image")]
    assert len(store.saves) == 1
    saved, delay = store.saves[0]
    assert delay > 0
    assert base64.b64decode(saved["data"]) == JPEG_A
    json.dumps(saved)

    # A newer webhook without a thumbnail must not resave the old image.
    asyncio.run(
        runtime.async_process_webhook(
            normalize_webhook_payload(_person_payload(None, 1772265660000))
        )
    )
    assert len(store.saves) == 1


def test_image_entity_restores_persisted_image_after_restart() -> None:
    runtime = _runtime_with_camera(["person"])
    spec = runtime._sensor_specs["cam-1:person"]
    store_key = image_storage_key(spec.image_unique_id)
    Store.instances.pop(store_key, None)
    entity = HaProtectBridgeImage(SimpleNamespace(), runtime, spec)
    Store.instances[store_key].data = {
        "content_type": "image/jpeg",
        "captured_at": "2026-02-28T08:00:00+00:00",
        "summary": {"last_alarm_name": "Front Door detected a person"},
        "data": base64.b64encode(JPEG_A).decode(),
    }

    asyncio.run(entity.async_added_to_hass())

    assert asyncio.run(entity.async_image()) == JPEG_A
    assert entity.image_last_updated == datetime(2026, 2, 28, 8, 0, tzinfo=UTC)
    assert Store.instances[store_key].saves == []


def test_image_entity_ignores_corrupt_persisted_image() -> None:
    runtime = _runtime_with_camera(["person"])
    spec = runtime._sensor_specs["cam-1:person"]
    store_key = image_storage_key(spec.image_unique_id)
    Store.instances.pop(store_key, None)
    entity = HaProtectBridgeImage(SimpleNamespace(), runtime, spec)
    Store.instances[store_key].data = {"captured_at": "yesterday", "data": "***"}

    asyncio.run(entity.async_added_to_hass())

    assert runtime.get_image("cam-1:person") is None
    assert entity.image_last_updated is None


def test_image_entity_restore_does_not_override_newer_runtime_image() -> None:
    runtime = _runtime_with_camera(["person"])
    asyncio.run(
        runtime.async_process_webhook(
            normalize_webhook_payload(_person_payload(_data_url(JPEG_B), 1772265660000))
        )
    )
    restored = BridgeImage("image/jpeg", JPEG_A, datetime(2026, 2, 28, 8, 0, tzinfo=UTC), {})

    assert runtime.restore_image("cam-1:person", restored) is False
    assert runtime.get_image("cam-1:person").data == JPEG_B


def test_image_setup_skips_audio_and_disables_motion_by_default() -> None:
    runtime = _runtime_with_camera(["motion", "person", "audio_alarm_smoke"])
    entry = SimpleNamespace(runtime_data=runtime, async_on_unload=lambda _callback: None)
    added: list[HaProtectBridgeImage] = []

    asyncio.run(async_setup_entry(SimpleNamespace(), entry, added.extend))

    enabled = {entity._spec.key: entity._attr_entity_registry_enabled_default for entity in added}
    assert enabled == {
        "global:motion": False,
        "global:person": True,
        "cam-1:motion": False,
        "cam-1:person": True,
    }


def test_webhook_event_data_does_not_expose_thumbnail() -> None:
    runtime = _runtime_with_camera(["person"])
    events: list[tuple[str, dict[str, Any]]] = []
    hass = SimpleNamespace(
        bus=SimpleNamespace(async_fire=lambda event_type, data: events.append((event_type, data))),
        config_entries=SimpleNamespace(
            async_entries=lambda _domain: [SimpleNamespace(runtime_data=runtime)]
        ),
    )
    body = json.dumps(_person_payload(_data_url(JPEG_A), 1772265600000))
    request = SimpleNamespace(
        method="POST",
        headers={"Content-Type": "application/json"},
        query={},
        content_length=len(body),
        text=lambda: _async_value(body),
    )

    asyncio.run(async_handle_protect_webhook(hass, "webhook-id", request))

    assert runtime.get_image("cam-1:person").data == JPEG_A
    webhook_events = [data for event_type, data in events if event_type == EVENT_WEBHOOK]
    assert len(webhook_events) == 1
    assert "thumbnail" not in json.dumps(webhook_events[0])
    assert base64.b64encode(JPEG_A).decode() not in json.dumps(webhook_events[0])


def test_remove_entry_deletes_only_that_entrys_image_storage(tmp_path) -> None:
    storage = tmp_path / ".storage"
    storage.mkdir()
    own = storage / image_storage_key("entry-1_cam-1_person_image")
    other = storage / image_storage_key("entry-2_cam-1_person_image")
    unrelated = storage / "core.entity_registry"
    for path in (own, other, unrelated):
        path.write_text("{}")

    async def _executor(func, *args):
        return func(*args)

    hass = SimpleNamespace(
        config=SimpleNamespace(path=lambda *parts: str(tmp_path.joinpath(*parts))),
        async_add_executor_job=_executor,
    )

    asyncio.run(async_remove_entry(hass, SimpleNamespace(entry_id="entry-1")))

    assert not own.exists()
    assert other.exists()
    assert unrelated.exists()


async def _async_value(value: str) -> str:
    return value


def _runtime_with_camera(sources: list[str]) -> HaProtectBridgeRuntime:
    runtime = HaProtectBridgeRuntime(SimpleNamespace(), _mock_entry())
    runtime.catalog = {
        "lookup": {"CAM1": "cam-1"},
        "managed_sources": list(sources),
        "cameras": [
            {
                "camera_key": "cam-1",
                "camera_id": "cam-1",
                "device_mac": "CAM1",
                "name": "Front Door",
                "supported_sources": list(sources),
            }
        ],
    }
    runtime._rebuild_sensor_specs()
    return runtime


def _spec(key: str, unique_id: str, source: str) -> BridgeSensorSpec:
    return BridgeSensorSpec(key=key, unique_id=unique_id, name="Last", icon=None, source=source)


def _registry_entry(entity_id: str, unique_id: str, *, domain: str = "image") -> SimpleNamespace:
    return SimpleNamespace(
        entity_id=entity_id,
        unique_id=unique_id,
        domain=domain,
        platform="unifi_protect_bridge",
        config_entry_id="entry-1",
    )


def _mock_entry() -> SimpleNamespace:
    return SimpleNamespace(
        entry_id="entry-1",
        data={
            CONF_HOST: "protect.local",
            CONF_USERNAME: "admin",
            CONF_PASSWORD: "secret",
            CONF_VERIFY_SSL: False,
            CONF_WEBHOOK_ID: "webhook-id",
        },
        options={},
    )
