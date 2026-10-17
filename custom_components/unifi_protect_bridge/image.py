from __future__ import annotations

import base64
import binascii
from datetime import UTC, datetime
from typing import Any

from homeassistant.components.image import ImageEntity
from homeassistant.core import callback
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers.storage import Store

from .catalog import humanize_source
from .const import DOMAIN
from .entry_runtime import get_entry_runtime
from .runtime import BridgeImage, BridgeSensorSpec, HaProtectBridgeRuntime

IMAGE_STORAGE_VERSION = 1
IMAGE_STORAGE_SAVE_DELAY_SECONDS = 5


def image_storage_key(unique_id: str) -> str:
    return f"{DOMAIN}.image.{unique_id}"


async def async_setup_entry(hass: Any, entry: Any, async_add_entities: Any) -> None:
    runtime = get_entry_runtime(entry)
    if runtime is None:
        raise ConfigEntryNotReady("UniFi Protect Bridge runtime is not ready")
    known_image_keys: set[str] = set()
    async_add_entities(_build_new_image_entities(hass, runtime, known_image_keys))

    @callback
    def _async_add_missing_entities() -> None:
        new_entities = _build_new_image_entities(hass, runtime, known_image_keys)
        if new_entities:
            async_add_entities(new_entities)

    entry.async_on_unload(runtime.async_subscribe(_async_add_missing_entities))


def _build_new_image_entities(
    hass: Any,
    runtime: HaProtectBridgeRuntime,
    known_image_keys: set[str],
) -> list[HaProtectBridgeImage]:
    new_entities: list[HaProtectBridgeImage] = []
    for spec in runtime.iter_image_specs():
        if spec.key in known_image_keys:
            continue
        known_image_keys.add(spec.key)
        new_entities.append(HaProtectBridgeImage(hass, runtime, spec))
    return new_entities


class HaProtectBridgeImage(ImageEntity):
    _attr_has_entity_name = True

    def __init__(
        self,
        hass: Any,
        runtime: HaProtectBridgeRuntime,
        spec: BridgeSensorSpec,
    ) -> None:
        super().__init__(hass)
        self._runtime = runtime
        self._spec = spec
        self._attr_unique_id = spec.image_unique_id
        self._attr_name = spec.name
        self._attr_icon = spec.icon
        # Motion fires far more often than the smart detections; opt in per entity.
        self._attr_entity_registry_enabled_default = spec.source != "motion"
        self._store = Store(
            hass,
            IMAGE_STORAGE_VERSION,
            image_storage_key(spec.image_unique_id),
            private=True,
        )
        self._shown: BridgeImage | None = None

    async def async_added_to_hass(self) -> None:
        if self._runtime.get_image(self._spec.key) is None:
            restored = _image_from_storage(await self._store.async_load())
            if restored is not None:
                self._runtime.restore_image(self._spec.key, restored)
        self._sync_from_runtime(persist=False)
        self.async_on_remove(self._runtime.async_subscribe(self._async_handle_update))

    @callback
    def _async_handle_update(self) -> None:
        self._sync_from_runtime(persist=True)
        self.async_write_ha_state()

    @callback
    def _sync_from_runtime(self, *, persist: bool) -> None:
        image = self._runtime.get_image(self._spec.key)
        if image is None or image is self._shown:
            return
        self._shown = image
        self._attr_content_type = image.content_type
        self._attr_image_last_updated = image.captured_at
        if persist:
            self._store.async_delay_save(
                lambda: _image_to_storage(image),
                IMAGE_STORAGE_SAVE_DELAY_SECONDS,
            )

    @property
    def available(self) -> bool:
        return self._runtime.has_sensor_spec(self._spec.key)

    async def async_image(self) -> bytes | None:
        image = self._runtime.get_image(self._spec.key)
        return image.data if image is not None else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        attributes: dict[str, Any] = {
            "source": self._spec.source,
            "source_label": humanize_source(self._spec.source),
        }
        if self._spec.recognized_face_name:
            attributes["recognized_face_name"] = self._spec.recognized_face_name
        image = self._runtime.get_image(self._spec.key)
        if image is not None:
            attributes.update(image.summary)
        return attributes

    @property
    def device_info(self) -> Any:
        if self._spec.camera_key:
            return self._runtime.camera_device_info(self._spec.camera_key)
        return self._runtime.bridge_device_info()


def _image_to_storage(image: BridgeImage) -> dict[str, Any]:
    return {
        "content_type": image.content_type,
        "captured_at": image.captured_at.isoformat(),
        "summary": image.summary,
        "data": base64.b64encode(image.data).decode("ascii"),
    }


def _image_from_storage(stored: Any) -> BridgeImage | None:
    if not isinstance(stored, dict):
        return None
    try:
        captured_at = datetime.fromisoformat(str(stored["captured_at"]))
        data = base64.b64decode(str(stored["data"]), validate=True)
    except (KeyError, TypeError, ValueError, binascii.Error):
        return None
    if not data:
        return None
    if captured_at.tzinfo is None:
        captured_at = captured_at.replace(tzinfo=UTC)
    return BridgeImage(
        content_type=str(stored.get("content_type") or "image/jpeg"),
        data=data,
        captured_at=captured_at,
        summary=dict(stored.get("summary") or {}),
    )
