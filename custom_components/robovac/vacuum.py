# Copyright 2022 Brendan McCluskey
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#    https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Eufy Robovac sensor platform."""
from __future__ import annotations
from collections.abc import Mapping

from datetime import timedelta
import logging
import asyncio
import base64
import json
import time
import ast

from typing import Any
from enum import IntEnum, StrEnum
from homeassistant.loader import bind_hass
from homeassistant.components.vacuum import (
    StateVacuumEntity,
    VacuumEntityFeature,
    STATE_CLEANING,
    STATE_DOCKED,
    STATE_ERROR,
    STATE_IDLE,
    STATE_RETURNING,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import (
    CONNECTION_NETWORK_MAC,
)
from homeassistant.helpers.entity import DeviceInfo

from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.const import (
    CONF_ACCESS_TOKEN,
    CONF_MODEL,
    CONF_NAME,
    CONF_ID,
    CONF_IP_ADDRESS,
    CONF_DESCRIPTION,
    CONF_MAC,
    STATE_UNAVAILABLE,
)

from .tuyalocalapi import TuyaException
from .const import CONF_VACS, DOMAIN, REFRESH_RATE, PING_RATE, TIMEOUT

from .errors import getErrorMessage
from .robovac import (
    SUPPORTED_ROBOVAC_MODELS,
    ModelNotSupportedException,
    RoboVac,
    RoboVacEntityFeature,
)

# Import protobuf utilities for L60
try:
    from .utils import encode, encode_message, decode
    from .proto.cloud.control_pb2 import ModeCtrlRequest, AutoClean, SelectRoomsClean
    from .proto.cloud.stream_pb2 import RoomParams
    from .proto.cloud.universal_data_pb2 import UniversalDataResponse
    PROTOBUF_AVAILABLE = True
except ImportError as e:
    PROTOBUF_AVAILABLE = False
    _LOGGER_IMPORT = logging.getLogger(__name__)
    _LOGGER_IMPORT.warning("Protobuf imports failed: %s. L60 commands may not work.", e)

from homeassistant.const import ATTR_BATTERY_LEVEL

ATTR_BATTERY_ICON = "battery_icon"
ATTR_ERROR = "error"
ATTR_FAN_SPEED = "fan_speed"
ATTR_FAN_SPEED_LIST = "fan_speed_list"
ATTR_STATUS = "status"
ATTR_ERROR_CODE = "error_code"
ATTR_MODEL_CODE = "model_code"
ATTR_CLEANING_AREA = "cleaning_area"
ATTR_CLEANING_TIME = "cleaning_time"
ATTR_AUTO_RETURN = "auto_return"
ATTR_DO_NOT_DISTURB = "do_not_disturb"
ATTR_BOOST_IQ = "boost_iq"
ATTR_CONSUMABLES = "consumables"
ATTR_MODE = "mode"
ATTR_ROOMS = "rooms"
ATTR_MAP_ID = "map_id"

_LOGGER = logging.getLogger(__name__)
SCAN_INTERVAL = timedelta(seconds=REFRESH_RATE)
UPDATE_RETRIES = 3


class TUYA_CODES(StrEnum):
    BATTERY_LEVEL = "104"
    STATE = "15"
    ERROR_CODE = "106"
    MODE = "5"
    FAN_SPEED = "102"
    CLEANING_AREA = "110"
    CLEANING_TIME = "109"
    AUTO_RETURN = "135"
    DO_NOT_DISTURB = "107"
    BOOST_IQ = "118"
    PLAY_PAUSE = "2"
    DIRECTION = "3"
    GO_HOME = "101"
    FIND_ROBOT = "103"


# L60 (T2267) uses different DPS codes
class TUYA_CODES_L60(StrEnum):
    BATTERY_LEVEL = "163"
    STATE = "161"
    ERROR_CODE = "162"
    MODE = "151"
    FAN_SPEED = "158"
    CLEANING_AREA = "160"
    CLEANING_TIME = "159"
    AUTO_RETURN = "156"
    DO_NOT_DISTURB = "157"
    BOOST_IQ = "155"
    PLAY_PAUSE = "152"
    DIRECTION = "153"
    GO_HOME = "173"
    FIND_ROBOT = "160"
    # Map/Room related
    MAP_DATA = "165"
    MAP_STREAM = "166"
    UNSETTING = "176"
    SCENE_INFO = "180"


# Models that use L60-style DPS codes (with protobuf)
L60_STYLE_MODELS = ["T2267", "T2268"]


def get_tuya_codes(model_code):
    """Return appropriate TUYA_CODES based on model."""
    if model_code and model_code[:5] in L60_STYLE_MODELS:
        return TUYA_CODES_L60
    return TUYA_CODES


# L60 Control Methods (matches ModeCtrlRequest.Method enum)
class L60_CONTROL(IntEnum):
    START_AUTO_CLEAN = 0
    START_SELECT_ROOMS_CLEAN = 1
    START_SELECT_ZONES_CLEAN = 2
    START_SPOT_CLEAN = 3
    START_GOTO_CLEAN = 4
    START_RC_CLEAN = 5
    START_GOHOME = 6
    STOP_TASK = 12
    PAUSE_TASK = 13
    RESUME_TASK = 14


def build_l60_command(method: int, auto_clean_times: int = 1) -> str:
    """Build protobuf-encoded command for L60."""
    if not PROTOBUF_AVAILABLE:
        _LOGGER.error("Protobuf not available, cannot build L60 command")
        return ""

    data = {"method": int(method)}

    # For START_AUTO_CLEAN, include auto_clean parameters
    if method == L60_CONTROL.START_AUTO_CLEAN:
        data["auto_clean"] = AutoClean(clean_times=auto_clean_times, force_mapping=False)

    return encode(ModeCtrlRequest, data)


def build_l60_room_clean_command(room_ids: list[int], map_id: int = 3, clean_times: int = 1) -> str:
    """Build protobuf-encoded room clean command for L60."""
    if not PROTOBUF_AVAILABLE:
        _LOGGER.error("Protobuf not available, cannot build L60 room clean command")
        return ""

    rooms = [SelectRoomsClean.Room(id=rid, order=i + 1) for i, rid in enumerate(room_ids)]
    rooms_clean = SelectRoomsClean(
        rooms=rooms,
        mode=SelectRoomsClean.GENERAL,
        clean_times=clean_times,
        map_id=map_id,
    )

    request = ModeCtrlRequest(
        method=L60_CONTROL.START_SELECT_ROOMS_CLEAN,
        select_rooms_clean=rooms_clean,
    )

    return encode_message(request)


TUYA_CONSUMABLES_CODES = ["142", "116"]


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Initialize my test integration 2 config entry."""
    vacuums = config_entry.data[CONF_VACS]
    for item in vacuums:
        item = vacuums[item]
        entity = RoboVacEntity(item)
        hass.data[DOMAIN][CONF_VACS][item[CONF_ID]] = entity
        async_add_entities([entity])


class RoboVacEntity(StateVacuumEntity):
    """Eufy Robovac version of a Vacuum entity"""

    _attr_should_poll = True

    _attr_access_token: str | None = None
    _attr_ip_address: str | None = None
    _attr_model_code: str | None = None
    _attr_cleaning_area: str | None = None
    _attr_cleaning_time: str | None = None
    _attr_auto_return: str | None = None
    _attr_do_not_disturb: str | None = None
    _attr_boost_iq: str | None = None
    _attr_consumables: str | None = None
    _attr_mode: str | None = None
    _attr_robovac_supported: str | None = None
    _attr_rooms: list[dict[str, Any]] | None = None
    _attr_map_id: int | None = None

    @property
    def robovac_supported(self) -> str | None:
        """Return the supported features of the vacuum cleaner."""
        return self._attr_robovac_supported

    @property
    def mode(self) -> str | None:
        """Return the cleaning mode of the vacuum cleaner."""
        return self._attr_mode

    @property
    def consumables(self) -> str | None:
        """Return the consumables status of the vacuum cleaner."""
        return self._attr_consumables

    @property
    def cleaning_area(self) -> str | None:
        """Return the cleaning area of the vacuum cleaner."""
        return self._attr_cleaning_area

    @property
    def cleaning_time(self) -> str | None:
        """Return the cleaning time of the vacuum cleaner."""
        return self._attr_cleaning_time

    @property
    def auto_return(self) -> str | None:
        """Return the auto_return mode of the vacuum cleaner."""
        return self._attr_auto_return

    @property
    def do_not_disturb(self) -> str | None:
        """Return the do not disturb mode of the vacuum cleaner."""
        return self._attr_do_not_disturb

    @property
    def boost_iq(self) -> str | None:
        """Return the boost iq mode of the vacuum cleaner."""
        return self._attr_boost_iq

    @property
    def model_code(self) -> str | None:
        """Return the model code of the vacuum cleaner."""
        return self._attr_model_code

    @property
    def rooms(self) -> list[dict[str, Any]] | None:
        """Return the list of rooms from the vacuum's map."""
        return self._attr_rooms

    @property
    def map_id(self) -> int | None:
        """Return the current map ID."""
        return self._attr_map_id

    @property
    def access_token(self) -> str | None:
        """Return the fan speed of the vacuum cleaner."""
        return self._attr_access_token

    @property
    def ip_address(self) -> str | None:
        """Return the ip address of the vacuum cleaner."""
        return self._attr_ip_address

    @property
    def state(self) -> str | None:
        if self.tuya_state is None:
            return STATE_UNAVAILABLE
        elif (
            type(self.error_code) is not None
            and self.error_code
            and self.error_code
            not in [
                0,
                "no_error",
            ]
        ):
            _LOGGER.debug(
                "State changed to error. Error message: {}".format(
                    getErrorMessage(self.error_code)
                )
            )
            return STATE_ERROR
        # Handle string states (older models)
        elif self.tuya_state == "Charging" or self.tuya_state == "completed":
            return STATE_DOCKED
        elif self.tuya_state == "Recharge":
            return STATE_RETURNING
        elif self.tuya_state == "Sleeping" or self.tuya_state == "standby":
            return STATE_IDLE
        # Handle numeric states (L60 and similar)
        elif isinstance(self.tuya_state, int):
            # L60 state codes: 0=standby, 1=cleaning, 2=paused, 3=returning, 4=charging, 5=error, 11=docked
            if self.tuya_state in [0, 6]:
                return STATE_IDLE
            elif self.tuya_state in [1, 2]:
                return STATE_CLEANING
            elif self.tuya_state == 3:
                return STATE_RETURNING
            elif self.tuya_state in [4, 5, 11]:
                return STATE_DOCKED
            else:
                return STATE_CLEANING
        else:
            return STATE_CLEANING

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the device-specific state attributes of this vacuum."""
        data: dict[str, Any] = {}

        if type(self.error_code) is not None and self.error_code not in [0, "no_error"]:
            data[ATTR_ERROR] = getErrorMessage(self.error_code)
        if (
            self.robovac_supported & RoboVacEntityFeature.CLEANING_AREA
            and self.cleaning_area
        ):
            data[ATTR_CLEANING_AREA] = self.cleaning_area
        if (
            self.robovac_supported & RoboVacEntityFeature.CLEANING_TIME
            and self.cleaning_time
        ):
            data[ATTR_CLEANING_TIME] = self.cleaning_time
        if (
            self.robovac_supported & RoboVacEntityFeature.AUTO_RETURN
            and self.auto_return
        ):
            data[ATTR_AUTO_RETURN] = self.auto_return
        if (
            self.robovac_supported & RoboVacEntityFeature.DO_NOT_DISTURB
            and self.do_not_disturb
        ):
            data[ATTR_DO_NOT_DISTURB] = self.do_not_disturb
        if self.robovac_supported & RoboVacEntityFeature.BOOST_IQ and self.boost_iq:
            data[ATTR_BOOST_IQ] = self.boost_iq
        if (
            self.robovac_supported & RoboVacEntityFeature.CONSUMABLES
            and self.consumables
        ):
            data[ATTR_CONSUMABLES] = self.consumables
        if self.mode:
            data[ATTR_MODE] = self.mode
        if self.rooms:
            data[ATTR_ROOMS] = self.rooms
        if self.map_id:
            data[ATTR_MAP_ID] = self.map_id
        return data

    def __init__(self, item) -> None:
        """Initialize Eufy Robovac"""
        super().__init__()
        self._attr_battery_level = 0
        self._attr_name = item[CONF_NAME]
        self._attr_unique_id = item[CONF_ID]
        self._attr_model_code = item[CONF_MODEL]
        self._attr_ip_address = item[CONF_IP_ADDRESS]
        self._attr_access_token = item[CONF_ACCESS_TOKEN]

        self.update_failures = 0
        self._is_l60 = self.model_code and self.model_code[:5] in L60_STYLE_MODELS

        try:
            self.vacuum = RoboVac(
                device_id=self.unique_id,
                host=self.ip_address,
                local_key=self.access_token,
                timeout=TIMEOUT,
                ping_interval=PING_RATE,
                model_code=self.model_code[0:5],
                update_entity_state=self.pushed_update_handler,
            )
        except ModelNotSupportedException:
            self.error_code = "UNSUPPORTED_MODEL"

        self._attr_supported_features = self.vacuum.getHomeAssistantFeatures()
        self._attr_robovac_supported = self.vacuum.getRoboVacFeatures()
        self._attr_fan_speed_list = self.vacuum.getFanSpeeds()

        self._attr_mode = None
        self._attr_consumables = None
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, item[CONF_ID])},
            name=item[CONF_NAME],
            manufacturer="Eufy",
            model=item[CONF_DESCRIPTION],
            connections=[
                (CONNECTION_NETWORK_MAC, item[CONF_MAC]),
            ],
        )

        self.error_code = None
        self.tuya_state = None
        self.tuyastatus = None
        self.tuya_codes = get_tuya_codes(self.model_code)
        self._cached_dps_176 = None  # Cache DPS 176 as it's not sent every update

    async def async_update(self):
        """Synchronise state from the vacuum."""
        if self.error_code == "UNSUPPORTED_MODEL":
            return

        if self.ip_address == "":
            self.error_code = "IP_ADDRESS"
            return

        try:
            await self.vacuum.async_get()
            self.update_failures = 0
            self.update_entity_values()
        except TuyaException as e:
            self.update_failures += 1
            _LOGGER.warn(
                "Update errored. Current update failure count: {}. Reason: {}".format(
                    self.update_failures, e
                )
            )
            if self.update_failures >= UPDATE_RETRIES:
                self.error_code = "CONNECTION_FAILED"

    async def pushed_update_handler(self):
        self.update_entity_values()
        self.async_write_ha_state()

    def update_entity_values(self):
        self.tuyastatus = self.vacuum._dps
        codes = self.tuya_codes

        # Get values using model-specific DPS codes
        self._attr_battery_level = self.tuyastatus.get(codes.BATTERY_LEVEL)
        self.tuya_state = self.tuyastatus.get(codes.STATE)
        self.error_code = self.tuyastatus.get(codes.ERROR_CODE)
        self._attr_mode = self.tuyastatus.get(codes.MODE)
        self._attr_fan_speed = self.tuyastatus.get(codes.FAN_SPEED)
        if self.fan_speed == "No_suction":
            self._attr_fan_speed = "No Suction"
        elif self.fan_speed == "Boost_IQ":
            self._attr_fan_speed = "Boost IQ"
        elif self.fan_speed == "Quiet":
            self._attr_fan_speed = "Pure"
        # for G30 and L60
        self._attr_cleaning_area = self.tuyastatus.get(codes.CLEANING_AREA)
        self._attr_cleaning_time = self.tuyastatus.get(codes.CLEANING_TIME)
        self._attr_auto_return = self.tuyastatus.get(codes.AUTO_RETURN)
        self._attr_do_not_disturb = self.tuyastatus.get(codes.DO_NOT_DISTURB)
        self._attr_boost_iq = self.tuyastatus.get(codes.BOOST_IQ)
        # self.map_data = self.tuyastatus.get("121")
        # self.erro_msg? = self.tuyastatus.get("124")
        if self.robovac_supported & RoboVacEntityFeature.CONSUMABLES:
            for CONSUMABLE_CODE in TUYA_CONSUMABLES_CODES:
                if (
                    CONSUMABLE_CODE in self.tuyastatus
                    and self.tuyastatus.get(CONSUMABLE_CODE) is not None
                ):
                    consumables = ast.literal_eval(
                        base64.b64decode(self.tuyastatus.get(CONSUMABLE_CODE)).decode(
                            "ascii"
                        )
                    )
                    if (
                        "consumable" in consumables
                        and "duration" in consumables["consumable"]
                    ):
                        self._attr_consumables = consumables["consumable"]["duration"]

        # Cache DPS 176 when it's received (not sent every update)
        if "176" in self.tuyastatus and self.tuyastatus.get("176"):
            self._cached_dps_176 = self.tuyastatus.get("176")
            _LOGGER.info("Cached DPS 176 data")

        # Parse room data for L60
        if self._is_l60 and PROTOBUF_AVAILABLE:
            _LOGGER.info("Parsing room data for L60, cached DPS 176 present: %s", self._cached_dps_176 is not None)
            self._parse_room_data()

    def _parse_room_data(self):
        """Parse room data from L60 vacuum DPS."""
        codes = self.tuya_codes

        # Try MAP_DATA (DPS 165) first
        map_data_raw = self.tuyastatus.get("165")
        if map_data_raw:
            try:
                # Try UniversalDataResponse first
                universal_data = decode(UniversalDataResponse, map_data_raw, has_length=True)
                if universal_data and universal_data.cur_map_room.map_id:
                    self._attr_map_id = universal_data.cur_map_room.map_id
                    self._attr_rooms = [
                        {"id": r.id, "name": r.name} for r in universal_data.cur_map_room.data
                    ]
                    _LOGGER.debug("Parsed rooms from UniversalDataResponse: %s", self._attr_rooms)
                    return
            except Exception as e:
                _LOGGER.debug("UniversalDataResponse parse failed: %s", e)

            try:
                # Fall back to RoomParams
                room_params = decode(RoomParams, map_data_raw, has_length=True)
                if room_params and room_params.map_id:
                    self._attr_map_id = room_params.map_id
                    self._attr_rooms = [
                        {"id": r.id, "name": r.name} for r in room_params.rooms
                    ]
                    _LOGGER.debug("Parsed rooms from RoomParams: %s", self._attr_rooms)
                    return
            except Exception as e:
                _LOGGER.debug("RoomParams parse failed: %s", e)

        # Try extracting room names from DPS 176 (UNSETTING) - use cached value
        unsetting_raw = self._cached_dps_176
        _LOGGER.info("Cached DPS 176 data present: %s", unsetting_raw is not None)
        if unsetting_raw:
            try:
                # Decode base64 and extract room names from the raw bytes
                raw_bytes = base64.b64decode(unsetting_raw)
                _LOGGER.info("DPS 176 decoded bytes length: %d", len(raw_bytes))
                rooms = self._extract_room_names_from_bytes(raw_bytes)
                _LOGGER.info("Extracted rooms: %s", rooms)
                if rooms:
                    self._attr_rooms = rooms
                    self._attr_map_id = 3  # Default map ID
                    _LOGGER.info("Set rooms attribute to: %s", self._attr_rooms)
                    return
            except Exception as e:
                _LOGGER.warning("Failed to extract rooms from DPS 176: %s", e)

    def _extract_room_names_from_bytes(self, raw_bytes: bytes) -> list[dict[str, Any]]:
        """Extract room names from raw protobuf bytes by finding string patterns."""
        import re
        rooms = []
        room_id = 1

        # Look for printable ASCII strings that could be room names
        # Room names are typically length-prefixed strings in protobuf
        i = 0
        while i < len(raw_bytes) - 2:
            # Look for length-prefixed strings (wire type 2)
            # Format: field_tag, length, string_bytes
            if raw_bytes[i] == 0x0a or raw_bytes[i] == 0x12:  # Common field tags for strings
                i += 1
                if i < len(raw_bytes):
                    length = raw_bytes[i]
                    i += 1
                    if length > 3 and length < 50 and i + length <= len(raw_bytes):
                        try:
                            potential_name = raw_bytes[i:i+length].decode('utf-8')
                            # Check if it looks like a room name (printable, not a proto field name)
                            if potential_name.isprintable() and not potential_name.startswith('proto') and len(potential_name) > 2:
                                # Skip common non-room strings
                                if potential_name not in ['value', 'state', 'type', 'data']:
                                    rooms.append({"id": room_id, "name": potential_name})
                                    room_id += 1
                                    _LOGGER.debug("Found potential room name: %s", potential_name)
                        except UnicodeDecodeError:
                            pass
                        i += length
                        continue
            i += 1

        return rooms

    async def async_locate(self, **kwargs):
        """Locate the vacuum cleaner."""
        _LOGGER.info("Locate Pressed")
        if self.tuyastatus.get(self.tuya_codes.FIND_ROBOT.value):
            await self.vacuum.async_set({self.tuya_codes.FIND_ROBOT.value: False})
        else:
            await self.vacuum.async_set({self.tuya_codes.FIND_ROBOT.value: True})

    async def async_return_to_base(self, **kwargs):
        """Set the vacuum cleaner to return to the dock."""
        _LOGGER.info("Return home Pressed")
        if self._is_l60:
            # L60 uses protobuf-encoded command for go home
            cmd = build_l60_command(L60_CONTROL.START_GOHOME)
            _LOGGER.debug("L60 go home command: %s", cmd)
            await self.vacuum.async_set({self.tuya_codes.PLAY_PAUSE.value: cmd})
        else:
            await self.vacuum.async_set({"101": True})

    async def async_start(self, **kwargs):
        _LOGGER.info("Start Pressed")
        if self._is_l60:
            # L60 uses protobuf-encoded command for auto clean
            cmd = build_l60_command(L60_CONTROL.START_AUTO_CLEAN)
            _LOGGER.debug("L60 start command: %s", cmd)
            await self.vacuum.async_set({self.tuya_codes.PLAY_PAUSE.value: cmd})
        else:
            self._attr_mode = "auto"
            await self.vacuum.async_set({self.tuya_codes.MODE.value: self.mode})

    async def async_pause(self, **kwargs):
        _LOGGER.info("Pause Pressed")
        if self._is_l60:
            # L60 uses protobuf-encoded command for pause
            cmd = build_l60_command(L60_CONTROL.PAUSE_TASK)
            _LOGGER.debug("L60 pause command: %s", cmd)
            await self.vacuum.async_set({self.tuya_codes.PLAY_PAUSE.value: cmd})
        else:
            await self.vacuum.async_set({"2": False})

    async def async_stop(self, **kwargs):
        _LOGGER.info("Stop Pressed")
        if self._is_l60:
            # L60 uses protobuf-encoded command for stop
            cmd = build_l60_command(L60_CONTROL.STOP_TASK)
            _LOGGER.debug("L60 stop command: %s", cmd)
            await self.vacuum.async_set({self.tuya_codes.PLAY_PAUSE.value: cmd})
        else:
            await self.async_return_to_base()

    async def async_clean_spot(self, **kwargs):
        """Perform a spot clean-up."""
        _LOGGER.info("Spot Clean Pressed")
        if self._is_l60:
            cmd = build_l60_command(L60_CONTROL.START_SPOT_CLEAN)
            _LOGGER.debug("L60 spot clean command: %s", cmd)
            await self.vacuum.async_set({self.tuya_codes.PLAY_PAUSE.value: cmd})
        else:
            await self.vacuum.async_set({self.tuya_codes.MODE.value: "Spot"})

    async def async_set_fan_speed(self, fan_speed, **kwargs):
        """Set fan speed."""
        _LOGGER.info("Fan Speed Selected: %s", fan_speed)
        if fan_speed == "No Suction":
            fan_speed = "No_suction"
        elif fan_speed == "Boost IQ":
            fan_speed = "Boost_IQ"
        elif fan_speed == "Pure":
            fan_speed = "Quiet"
        await self.vacuum.async_set({self.tuya_codes.FAN_SPEED.value: fan_speed})

    async def async_send_command(
        self, command: str, params: dict | list | None = None, **kwargs
    ) -> None:
        """Send a command to a vacuum cleaner."""
        _LOGGER.info("Send Command %s Pressed", command)
        codes = self.tuya_codes
        if command == "edgeClean":
            await self.vacuum.async_set({codes.MODE.value: "Edge"})
        elif command == "smallRoomClean":
            await self.vacuum.async_set({codes.MODE.value: "SmallRoom"})
        elif command == "autoClean":
            await self.vacuum.async_set({codes.MODE.value: "auto"})
        elif command == "autoReturn":
            if self.auto_return:
                await self.vacuum.async_set({codes.AUTO_RETURN.value: False})
            else:
                await self.vacuum.async_set({codes.AUTO_RETURN.value: True})
        elif command == "doNotDisturb":
            if self.do_not_disturb:
                await self.vacuum.async_set({"139": "MEQ4MDAwMDAw"})
                await self.vacuum.async_set({codes.DO_NOT_DISTURB.value: False})
            else:
                await self.vacuum.async_set({"139": "MTAwMDAwMDAw"})
                await self.vacuum.async_set({codes.DO_NOT_DISTURB.value: True})
        elif command == "boostIQ":
            if self.boost_iq:
                await self.vacuum.async_set({codes.BOOST_IQ.value: False})
            else:
                await self.vacuum.async_set({codes.BOOST_IQ.value: True})
        elif command == "roomClean":
            roomIds = params.get("roomIds", [1])
            count = params.get("count", 1)
            if self._is_l60:
                # L60 uses protobuf-encoded room clean command
                map_id = self._attr_map_id or 3
                cmd = build_l60_room_clean_command(roomIds, map_id, count)
                _LOGGER.info("L60 roomClean command for rooms %s: %s", roomIds, cmd)
                await self.vacuum.async_set({self.tuya_codes.PLAY_PAUSE.value: cmd})
            else:
                clean_request = {"roomIds": roomIds, "cleanTimes": count}
                method_call = {
                    "method": "selectRoomsClean",
                    "data": clean_request,
                    "timestamp": round(time.time() * 1000),
                }
                json_str = json.dumps(method_call, separators=(",", ":"))
                base64_str = base64.b64encode(json_str.encode("utf8")).decode("utf8")
                _LOGGER.info("roomClean call %s", json_str)
                await self.vacuum.async_set({"124": base64_str})

    async def async_will_remove_from_hass(self):
        await self.vacuum.async_disable()
