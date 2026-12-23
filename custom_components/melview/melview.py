"""Client for the MelView cloud API and the Wi-Fi adapter's local interface."""

from asyncio import timeout
import json
import logging
import math
import time

from aiohttp import ClientError, ClientSession
from homeassistant.components.climate.const import HVACMode

from .const import APIVERSION, APPVERSION, HEADERS, REPORT_ISSUE_URL

_LOGGER = logging.getLogger(__name__)


LOCAL_DATA = """<?xml version="1.0" encoding="UTF-8"?>
<ESV>{}</ESV>"""

# Seconds to wait for MelView to answer a request
API_TIMEOUT = 15

# Seconds to wait for the adapter to accept a command over the LAN
LOCAL_TIMEOUT = 5

# Personal details in the login response, left out of debug logs
LOGIN_PERSONAL_FIELDS = ("fullname", "countryinfo")

MODE = {
    HVACMode.AUTO: 8,
    HVACMode.HEAT: 1,
    HVACMode.COOL: 3,
    HVACMode.DRY: 2,
    HVACMode.FAN_ONLY: 7,
}

FANSTAGES = {
    0: {},
    1: {5: "on"},
    2: {2: "low", 5: "high"},
    3: {2: "low", 3: "medium", 5: "high"},
    4: {2: "low", 3: "medium", 5: "high", 6: "Max"},
    5: {1: "low", 2: "medium", 3: "Medium High", 5: "high", 6: "Max"},
}

ZONE_IDS = {str(i) for i in range(1, 11)}

LOSSNAY_PRESETS = {
    "Lossnay": 1,
    "Bypass": 7,
    "Auto Lossnay": 3,
}


class MelViewError(Exception):
    """Error communicating with the MelView API."""


class MelViewAuthError(MelViewError):
    """MelView rejected the account credentials."""


class MelViewValidationError(MelViewError):
    """A command was rejected because its input is not valid for the unit."""


class MelViewAuthentication:
    """Implementation to remember and refresh MelView cookies."""

    def __init__(self, email, password, session: ClientSession):
        """Store the account credentials and the shared HTTP session."""
        self._email = email
        self._password = password
        self._session = session
        self._cookie = None
        self._login_json = None

    @property
    def session(self) -> ClientSession:
        """Return the shared HTTP session."""
        return self._session

    async def async_login(self):
        """Generate a new login cookie.

        Return False if the credentials are rejected; raise MelViewError if
        the server returns an error status or does not answer in time.
        """
        _LOGGER.debug("Trying to login")
        self._cookie = None
        self._login_json = None
        try:
            async with (
                timeout(API_TIMEOUT),
                self._session.post(
                    "https://api.melview.net/api/login.aspx",
                    json={
                        "user": self._email,
                        "pass": self._password,
                        "appversion": APPVERSION,
                    },
                    headers=HEADERS,
                ) as req,
            ):
                status = req.status
                auth = req.cookies.get("auth")
                if status == 200:
                    self._login_json = await req.json()
        except TimeoutError as err:
            raise MelViewError(f"Login timed out after {API_TIMEOUT} seconds") from err
        _LOGGER.debug("Login status code: %d", status)
        if status != 200:
            raise MelViewError(f"Login failed (status {status})")
        _LOGGER.debug(
            "Login response json:\n%s",
            json.dumps(
                {
                    key: value
                    for key, value in self._login_json.items()
                    if key not in LOGIN_PERSONAL_FIELDS
                },
                indent=2,
            ),
        )
        # Rejected credentials still return 200, but with an empty auth cookie
        if auth is None or not auth.value:
            _LOGGER.debug("Login rejected (empty auth cookie)")
            return False
        _LOGGER.debug(
            "Auth cookie obtained: %s... (%d chars)", auth.value[:8], len(auth.value)
        )
        self._cookie = auth.value
        return True

    def get_cookie(self):
        """Return authentication cookie."""
        return {"auth": self._cookie}

    async def async_api_post(self, endpoint, payload, *, headers=None, retry=True):
        """POST to the MelView API and return the JSON response.

        On 401 or 503 (MelView returns 503 for an invalidated session), log in
        again once; raise MelViewAuthError if the credentials are rejected.
        Raise MelViewError for any other failure status or if MelView does
        not answer in time; callers polling via the coordinator rely on it to
        log the failure once, not every update.
        """
        try:
            async with (
                timeout(API_TIMEOUT),
                self._session.post(
                    f"https://api.melview.net/api/{endpoint}",
                    json=payload,
                    headers=headers,
                    cookies=self.get_cookie(),
                ) as resp,
            ):
                if resp.status == 200:
                    return await resp.json()
                status = resp.status
        except TimeoutError as err:
            raise MelViewError(
                f"{endpoint} timed out after {API_TIMEOUT} seconds"
            ) from err
        if status in (401, 503) and retry:
            _LOGGER.debug("%s returned %d, logging in again", endpoint, status)
            if not await self.async_login():
                raise MelViewAuthError("MelView rejected the stored credentials")
            return await self.async_api_post(
                endpoint, payload, headers=headers, retry=False
            )
        raise MelViewError(f"{endpoint} failed (status {status})")

    def number_units(self):
        """Return the number of units in login response."""
        if not self._login_json:
            return False
        try:
            return int(self._login_json.get("userunits", 0))
        except (AttributeError, TypeError, ValueError):
            return False


def _number(value):
    """Read a finite number from the API, which also uses numeric strings."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


class MelViewZone:
    """A zone of a ducted unit, as last reported by MelView."""

    def __init__(self, id, name, status, data=None):
        """Initialize the zone."""
        self.id = id
        self.name = name
        self.status = status
        self.data = data or {}


class MelViewDevice:
    """Handler class for a MelView unit."""

    def __init__(self, deviceid, friendlyname, authentication, localcontrol=False):
        """Initialize the unit handler; capabilities are fetched separately."""
        self._deviceid = deviceid
        self._friendlyname = friendlyname
        self._authentication = authentication

        self._caps = None
        self._info_lease_seconds = 30  # Data lasts for 30s.
        self._json = None
        self._localcontrol = localcontrol
        self._localip = None
        self._zones = {}
        self.configured_zone_ids = set()
        self._zone_names = {}

        self.fan = dict(FANSTAGES[3])
        self.halfdeg = False
        self.model = None
        self.modes = dict(MODE)
        self.temp_ranges = {}

    async def async_refresh_device_caps(self):
        """Fetch the unit capabilities and derive fan speeds, temperature ranges and local IP."""
        self._caps = await self._authentication.async_api_post(
            "unitcapabilities.aspx", {"unitid": self._deviceid, "v": APIVERSION}
        )
        _LOGGER.debug("Unit capabilities: %s", json.dumps(self._caps, indent=2))
        if self.linear_zones:
            for zone in self._caps.get("zones") or []:
                zone_id = zone.get("id", zone.get("zoneid"))
                if str(zone_id) in ZONE_IDS:
                    self._zone_names[int(zone_id)] = zone.get("name")
                    if str(zone.get("display")) == "1":
                        self.configured_zone_ids.add(int(zone_id))
        if self._localcontrol:
            self._localip = self._caps.get("localip")
            if not self._localip:
                _LOGGER.warning(
                    "%s did not report a local IP address, so commands will "
                    "only be sent through MelView",
                    self.get_friendly_name(),
                )
        # Fanstage 0 means the unit has no fan control, e.g. air-to-water units
        fanstage = self._caps.get("fanstage")
        if fanstage in FANSTAGES:
            self.fan = dict(FANSTAGES[fanstage])
        else:
            _LOGGER.warning(
                "Unit %s reports fanstage %s, which this integration does not "
                "know, so it is given the low, medium and high speeds. Please "
                "raise an issue with a diagnostics download attached: %s",
                self.get_friendly_name(),
                fanstage,
                REPORT_ISSUE_URL,
            )
        if "hasautofan" in self._caps and self._caps["hasautofan"] == 1:
            self.fan[0] = "auto"
        self.fan_keyed = {value: key for key, value in self.fan.items()}
        # Leave out modes only when the unit says it does not have them
        unsupported = set()
        if self._caps.get("hasautomode") == 0:
            unsupported.add(HVACMode.AUTO)
        if self._caps.get("hasdrymode") == 0:
            unsupported.add(HVACMode.DRY)
        if self._caps.get("hascoolonly") == 1:
            unsupported |= {HVACMode.HEAT, HVACMode.AUTO}
        self.modes = {
            mode: code for mode, code in MODE.items() if mode not in unsupported
        }
        if "max" in self._caps:
            for hvac_mode, mode_id in MODE.items():
                caps_range = self._caps["max"].get(str(mode_id))
                if caps_range and "min" in caps_range and "max" in caps_range:
                    self.temp_ranges[hvac_mode] = {
                        "min": caps_range["min"],
                        "max": caps_range["max"],
                    }
                    if hvac_mode == HVACMode.COOL:
                        self.temp_ranges[HVACMode.DRY] = dict(
                            self.temp_ranges[HVACMode.COOL]
                        )
        if "modelname" in self._caps:
            self.model = self._caps["modelname"]
        if "halfdeg" in self._caps and self._caps["halfdeg"] == 1:
            self.halfdeg = True
        if "error" in self._caps and self._caps["error"] != "ok":
            _LOGGER.warning(
                "%s unit capabilities error: %s, attempting to continue",
                self.get_friendly_name(),
                self._caps["error"],
            )
        if "fault" in self._caps and self._caps["fault"] != "":
            _LOGGER.warning(
                "%s unit capabilities fault: %s, attempting to continue",
                self.get_friendly_name(),
                self._caps["fault"],
            )
        return True

    @property
    def linear_zones(self):
        """Whether the unit identifies a second-generation linear zone controller."""
        caps = self._caps or {}
        return (
            caps.get("unittype") == "ATA"
            and str(caps.get("zonever")) == "2"
            and str(caps.get("linear")) == "1"
        )

    @property
    def _command_version(self):
        """Use the Wi-Fi Control app's zone payload on linear units only."""
        return 5 if self.linear_zones else APIVERSION

    async def async_refresh_device_info(self):
        """Fetch and return the current unit state.

        Raise if the unit is not communicating.
        """
        self._json = None
        self._last_info_time_s = time.time()

        data = await self._authentication.async_api_post(
            "unitcommand.aspx", {"unitid": self._deviceid, "v": self._command_version}
        )
        if missing := [key for key in ("fault", "error") if key not in data]:
            _LOGGER.debug("Unexpected unit data: %s", data)
            raise MelViewError(
                f"MelView sent unit data without {' or '.join(missing)} "
                f"(fields received: {', '.join(data) or 'none'})"
            )
        self._json = data

        fault = self._json["fault"]
        error = self._json["error"]
        if fault == "COMM":
            raise ConnectionError(
                "Unit is not communicating with the MelView server (COMM fault). "
                "Check the adapter is connected to Wi-Fi with an internet connection. "
                "For further troubleshooting, refer to the Mitsubishi Electric "
                "Wi-Fi Control adapter User Manual."
            )
        if fault != "":
            _LOGGER.warning(
                "Unit %s fault: %s",
                self.get_friendly_name(),
                fault,
            )
        if error != "ok":
            _LOGGER.warning(
                "Unit %s error: %s. Unexpected value, please raise an issue at "
                "https://github.com/jz-v/ha-melview/issues",
                self.get_friendly_name(),
                error,
            )

        self._zones = {}
        for zone in data.get("zones") or []:
            zone_id = zone.get("zoneid", zone.get("id"))
            if self.linear_zones and str(zone_id) in ZONE_IDS:
                zone_id = int(zone_id)
                self.configured_zone_ids.add(zone_id)
            if zone_id is not None:
                self._zones[zone_id] = MelViewZone(
                    zone_id,
                    zone.get("name") or self._zone_names.get(zone_id) or str(zone_id),
                    zone["status"],
                    zone,
                )
        return self._json

    async def async_is_info_valid(self):
        """Ensure cached unit info is fresh; raise if it cannot be refreshed."""
        if self._json is None:
            return await self.async_refresh_device_info()

        if (time.time() - self._last_info_time_s) >= self._info_lease_seconds:
            _LOGGER.debug("Current settings out of date, refreshing")
            return await self.async_refresh_device_info()

        return True

    async def async_send_command(self, command):
        """Send a command to the unit; raise if it cannot be sent."""
        _LOGGER.debug("Command issued: %s", command)

        await self.async_is_info_valid()

        data = await self._authentication.async_api_post(
            "unitcommand.aspx",
            {
                "unitid": self._deviceid,
                "v": self._command_version,
                "commands": command,
                "lc": 1,
            },
        )
        if data.get("error") not in (None, "", "ok") or data.get("fault"):
            raise MelViewError(
                f"Unit reported an error: {data.get('fault') or data.get('error')}"
            )
        _LOGGER.debug("Command sent to server")

        if self._localip:
            await self._async_send_local_command(data.get("lc"))

    async def _async_send_local_command(self, key):
        """Push a command MelView has accepted straight to the adapter.

        Problems are only logged: the adapter still collects the command from
        MelView at its next check-in.
        """
        if key is None:
            _LOGGER.error("Missing local command key")
            return
        if await self._async_post_local_command(key):
            return
        # The adapter may have been given a new address since setup
        if await self._async_refresh_local_ip():
            await self._async_post_local_command(key)

    async def _async_post_local_command(self, key):
        """Post a command to the adapter; return False if it was not reached."""
        try:
            async with (
                timeout(LOCAL_TIMEOUT),
                self._authentication.session.post(
                    f"http://{self._localip}/smart", data=LOCAL_DATA.format(key)
                ) as req,
            ):
                status = req.status
        except (ClientError, TimeoutError) as err:
            _LOGGER.warning(
                "Local command to %s at %s not delivered (%s); the unit will "
                "get it from MelView instead",
                self.get_friendly_name(),
                self._localip,
                str(err) or "timed out",
            )
            return False
        if status == 200:
            _LOGGER.debug("Command sent locally")
        else:
            _LOGGER.error("Local command failed")
        return True

    async def _async_refresh_local_ip(self):
        """Ask MelView for the adapter's local IP; return True if it changed."""
        try:
            caps = await self._authentication.async_api_post(
                "unitcapabilities.aspx", {"unitid": self._deviceid, "v": APIVERSION}
            )
        except (MelViewError, ClientError) as err:
            _LOGGER.debug("Unable to check the local IP address: %s", err)
            return False
        localip = caps.get("localip")
        if not localip or localip == self._localip:
            return False
        _LOGGER.info(
            "%s local IP address changed from %s to %s",
            self.get_friendly_name(),
            self._localip,
            localip,
        )
        self._localip = localip
        self._caps["localip"] = localip
        return True

    def get_id(self):
        """Get device ID."""
        return self._deviceid

    def get_friendly_name(self):
        """Get customised device name."""
        return self._friendlyname

    @property
    def authentication(self) -> MelViewAuthentication:
        """Return the account login the unit is reached through."""
        return self._authentication

    @property
    def capabilities(self) -> dict:
        """Return the capabilities MelView last reported for the unit."""
        return self._caps

    def get_unit_type(self):
        """Return the unit type from capabilities."""
        return self._caps.get("unittype")

    async def async_get_mode(self):
        """Get the set mode (reported even when the unit is off)."""
        await self.async_is_info_valid()

        for key, val in MODE.items():
            if self._json["setmode"] == val:
                return key

        return HVACMode.AUTO

    def get_zone(self, zoneid):
        """Return the zone with this ID, or None if the unit no longer reports it."""
        return self._zones.get(zoneid)

    def get_zones(self):
        """Return all zones the unit reports."""
        return self._zones.values()

    async def async_is_power_on(self):
        """Check unit is on."""
        await self.async_is_info_valid()

        return self._json["power"]

    async def async_set_temperature(self, temperature):
        """Set the target temperature."""
        mode = await self.async_get_mode()
        temp_range = self.temp_ranges.get(mode)
        if not temp_range:
            _LOGGER.warning("No temperature range available for mode %s", mode.value)
            return await self.async_send_command(f"TS{temperature:.2f}")
        min_temp = temp_range["min"]
        max_temp = temp_range["max"]
        if not min_temp <= temperature <= max_temp:
            raise MelViewValidationError(
                f"Temperature {temperature:.1f} is outside the range "
                f"{min_temp} to {max_temp} for {mode.value} mode"
            )
        return await self.async_send_command(f"TS{temperature:.2f}")

    async def _async_ensure_power_on(self):
        """Turn the unit on if it is off."""
        if not await self.async_is_power_on():
            await self.async_power_on()

    async def async_set_speed(self, speed):
        """Set the fan speed by label (fan stage name)."""
        if speed not in self.fan_keyed:
            raise MelViewValidationError(f"Fan speed {speed} not supported")
        await self._async_ensure_power_on()
        return await self.async_send_command(f"FS{self.fan_keyed[speed]:.2f}")

    async def async_set_speed_code(self, speed_code):
        """Set the fan speed by code (fan stage integer)."""
        if speed_code not in self.fan:
            raise MelViewValidationError(f"Fan speed code {speed_code} not supported")
        await self._async_ensure_power_on()
        return await self.async_send_command(f"FS{speed_code:.2f}")

    async def async_set_mode(self, mode):
        """Set operating mode."""
        if mode not in self.modes:
            raise MelViewValidationError(f"Mode {mode} not supported")
        await self._async_ensure_power_on()
        return await self.async_send_command(f"MD{self.modes[mode]}")

    def zone_target_field(self):
        """Select the room target used by the current fixed heating/cooling mode."""
        return {"1": "heat", "3": "cool"}.get(str((self._json or {}).get("setmode")))

    def zone_target_limits(self):
        """Apply the unit capabilities and, in manual system control, the main target."""
        field = self.zone_target_field()
        if (
            not self.linear_zones
            or field is None
            or str(self._json.get("power")) != "1"
        ):
            return None
        bounds = self.temp_ranges.get(HVACMode(field), {})
        low, high = _number(bounds.get("min")), _number(bounds.get("max"))
        if low is None or high is None:
            return None
        if str(self._json.get("ztc")) != "1":
            main = _number(self._json.get(f"set{field}"))
            if main is None or main <= 0:
                return None
            if field == "cool":
                low = max(low, main)
            else:
                high = min(high, main)
        return (low, high) if 0 < low <= high else None

    def zone_target(self, zone):
        """Return a writable target for a sensed zone using automatic airflow."""
        if zone is None or str(zone.data.get("damper")) != "128":
            return None
        if _number(zone.data.get("temp", zone.data.get("roomtemp"))) is None:
            return None
        target = _number(zone.data.get(self.zone_target_field()))
        return target if target is not None and target > 0 else None

    async def async_set_zone_target(self, requested_id, temperature):
        """Validate every requested room before sending one batch of setpoints."""
        await self.async_is_info_valid()
        limits = self.zone_target_limits()
        step = 0.5 if self.halfdeg else 1
        if (
            not limits
            or not limits[0] <= temperature <= limits[1]
            or temperature % step
        ):
            raise MelViewValidationError(
                "Temperature is outside the available zone range or step"
            )
        prefix = "ZH" if self.zone_target_field() == "heat" else "ZL"
        commands = []
        zone_ids = (
            sorted(self.configured_zone_ids) if requested_id is None else [requested_id]
        )
        if not zone_ids:
            raise MelViewValidationError("No configured zones")
        for zone_id in zone_ids:
            target = self.zone_target(self.get_zone(zone_id))
            if target is None or str(zone_id) not in ZONE_IDS:
                raise MelViewValidationError(f"Zone {zone_id} has no adjustable target")
            if target != temperature:
                commands.append(f"{prefix}{int(zone_id) % 10}{temperature:g}")
        if commands:
            await self.async_send_command(",".join(commands))

    async def async_enable_zone(self, zoneid):
        """Turn on a zone."""
        return await self.async_send_command(
            f"Z{0 if str(zoneid) == '10' else zoneid}1"
        )

    async def async_disable_zone(self, zoneid):
        """Turn off a zone."""
        return await self.async_send_command(
            f"Z{0 if str(zoneid) == '10' else zoneid}0"
        )

    async def async_power_on(self):
        """Turn on the unit."""
        return await self.async_send_command("PW1")

    async def async_power_off(self):
        """Turn off the unit."""
        return await self.async_send_command("PW0")

    async def async_set_lossnay_preset(self, preset_name: str) -> None:
        """Set Lossnay ERV preset mode."""
        code = LOSSNAY_PRESETS.get(preset_name)
        if code is None:
            raise MelViewValidationError(f"Unknown Lossnay preset {preset_name}")
        return await self.async_send_command(f"MD{code}")


class MelView:
    """Handler for multiple MelView devices under one user."""

    def __init__(self, authentication, localcontrol=False):
        """Initialize the account handler."""
        self._authentication = authentication
        self._localcontrol = localcontrol

    async def async_get_devices_list(self):
        """Return all the devices found, as handlers.

        Raise if MelView cannot be reached or does not return the list, so
        setup can retry with the reason.
        """
        reply = await self._authentication.async_api_post(
            "rooms.aspx", {"unitid": 0}, headers=HEADERS
        )

        devices = []
        for building in reply:
            for unit in building["units"]:
                device = MelViewDevice(
                    unit["unitid"],
                    unit["room"],
                    self._authentication,
                    self._localcontrol,
                )
                await device.async_refresh_device_caps()
                devices.append(device)
        return devices
