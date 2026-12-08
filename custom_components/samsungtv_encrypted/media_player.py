"""Support for interface with an Samsung TV."""
import asyncio
from datetime import timedelta
import html
import logging
import socket
import voluptuous as vol
import wakeonlan
import subprocess
import urllib.request
import ipaddress
import xml.etree.ElementTree as ET

from .PySmartCrypto.pysmartcrypto import PySmartCrypto
from netdisco.ssdp import scan

try:
    from homeassistant.components.media_player import (
        MediaPlayerDeviceClass,
        MediaPlayerEntity,
        MediaPlayerEntityFeature,
        PLATFORM_SCHEMA,
    )

    DEVICE_CLASS_TV = MediaPlayerDeviceClass.TV
    SUPPORT_NEXT_TRACK = MediaPlayerEntityFeature.NEXT_TRACK
    SUPPORT_PAUSE = MediaPlayerEntityFeature.PAUSE
    SUPPORT_PLAY = MediaPlayerEntityFeature.PLAY
    SUPPORT_PLAY_MEDIA = MediaPlayerEntityFeature.PLAY_MEDIA
    SUPPORT_PREVIOUS_TRACK = MediaPlayerEntityFeature.PREVIOUS_TRACK
    SUPPORT_SELECT_SOURCE = MediaPlayerEntityFeature.SELECT_SOURCE
    SUPPORT_TURN_OFF = MediaPlayerEntityFeature.TURN_OFF
    SUPPORT_TURN_ON = MediaPlayerEntityFeature.TURN_ON
    SUPPORT_VOLUME_MUTE = MediaPlayerEntityFeature.VOLUME_MUTE
    SUPPORT_VOLUME_STEP = MediaPlayerEntityFeature.VOLUME_STEP
    SUPPORT_VOLUME_SET = MediaPlayerEntityFeature.VOLUME_SET
except ImportError:
    from homeassistant.components.media_player import (
        DEVICE_CLASS_TV,
        MediaPlayerEntity,
        PLATFORM_SCHEMA,
    )
    from homeassistant.components.media_player.const import (
        SUPPORT_NEXT_TRACK,
        SUPPORT_PAUSE,
        SUPPORT_PLAY,
        SUPPORT_PLAY_MEDIA,
        SUPPORT_PREVIOUS_TRACK,
        SUPPORT_SELECT_SOURCE,
        SUPPORT_TURN_OFF,
        SUPPORT_TURN_ON,
        SUPPORT_VOLUME_MUTE,
        SUPPORT_VOLUME_STEP,
        SUPPORT_VOLUME_SET,
    )

try:
    from homeassistant.components.media_player.const import MEDIA_TYPE_CHANNEL
except ImportError:
    from homeassistant.components.media_player.const import MediaType

    MEDIA_TYPE_CHANNEL = MediaType.CHANNEL
from homeassistant.const import (
    CONF_HOST,
    CONF_MAC,
    CONF_NAME,
    CONF_PORT,
    CONF_TIMEOUT,
    STATE_OFF,
    STATE_ON,
)
from homeassistant.exceptions import HomeAssistantError
import homeassistant.helpers.config_validation as cv
from homeassistant.helpers.script import Script, async_validate_actions_config
from homeassistant.util import dt as dt_util

_LOGGER = logging.getLogger(__name__)

MEDIA_TYPE_KEY = "send_key"
DEFAULT_NAME = "Samsung TV Remote"
DEFAULT_PORT = 8080
DEFAULT_TIMEOUT = 2
DEFAULT_KEY_POWER_OFF = "KEY_POWEROFF"
DEFAULT_KEY_PRESS_DELAY_MS = 500
MIN_KEY_PRESS_DELAY_MS = 200
MAX_KEY_PRESS_DELAY_MS = 2000
MAX_KEY_CHAIN_DELAY_MS = 20000
KNOWN_DEVICES_KEY = "samsungtv_known_devices"
# SOURCES = {"TV": "KEY_TV", "HDMI": "KEY_HDMI"}
# CONF_SOURCELIST = "sourcelist"
# CONF_APPLIST = "applist"
CONF_TOKEN = "token"
CONF_SESSIONID = "sessionid"
CONF_KEY_POWER_OFF = "key_power_off"
CONF_TURN_ON_ACTION = "turn_on_action"
CONF_TURN_OFF_ACTION = "turn_off_action"
CONF_KEY_PRESS_DELAY_MS = "key_press_delay_ms"
KEY_CHAIN_SEPARATOR = "+"


def _local_xml_name(tag):
    """Return the local XML tag name without namespace."""
    return tag.rsplit("}", 1)[-1].lower()


def _xml_payload(response_xml):
    """Strip HTTP headers before parsing the XML payload."""
    xml_start = response_xml.find("<")
    if xml_start < 0:
        return response_xml
    return response_xml[xml_start:]


def _xml_root(response_xml):
    """Parse XML with the stdlib parser."""
    return ET.fromstring(_xml_payload(response_xml))


def _xml_text_values(response_xml, tag_name):
    """Find text values by XML local name, case-insensitively."""
    root = _xml_root(response_xml)
    values = _xml_values_from_root(root, tag_name)
    if values:
        return values

    values = []
    for element in root.iter():
        if not element.text:
            continue
        fragment = html.unescape(element.text)
        if "<" not in fragment:
            continue
        try:
            # ponytail: Samsung embeds escaped XML here; a full SOAP model can replace this if more nested payloads appear.
            values.extend(_xml_values_from_root(_xml_fragment_root(fragment), tag_name))
        except ET.ParseError:
            continue
    return values


def _xml_fragment_root(fragment):
    """Parse an XML fragment, including fragments with an XML declaration."""
    try:
        return ET.fromstring(fragment)
    except ET.ParseError:
        return ET.fromstring(f"<root>{fragment}</root>")


def _xml_values_from_root(root, tag_name):
    """Find text values by XML local name from a parsed XML root."""
    target = tag_name.lower()
    return [
        element.text.strip()
        for element in root.iter()
        if _local_xml_name(element.tag) == target and element.text is not None
    ]


def _xml_child_text(element, tag_name):
    """Return the first direct child text matching a local XML name."""
    target = tag_name.lower()
    for child in element:
        if _local_xml_name(child.tag) == target:
            return child.text
    return None


def _key_chain_delay_ms(key):
    """Return delay milliseconds for numeric key chain tokens."""
    if key.isdigit() or (key.startswith("-") and key[1:].isdigit()):
        return int(key)
    return None


def _as_list(value):
    """Return SOAP values as a list."""
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


MIN_TIME_BETWEEN_FORCED_SCANS = timedelta(seconds=2)
MIN_TIME_BETWEEN_SCANS = timedelta(seconds=10)

SUPPORT_SAMSUNGTV = (
    SUPPORT_PAUSE
    | SUPPORT_VOLUME_STEP
    | SUPPORT_VOLUME_MUTE
    | SUPPORT_VOLUME_SET
    | SUPPORT_PREVIOUS_TRACK
    | SUPPORT_SELECT_SOURCE
    | SUPPORT_NEXT_TRACK
    | SUPPORT_TURN_OFF
    | SUPPORT_PLAY
    | SUPPORT_PLAY_MEDIA
)

PLATFORM_SCHEMA = PLATFORM_SCHEMA.extend(
    {
        vol.Required(CONF_HOST): cv.string,
        vol.Optional(CONF_NAME, default=DEFAULT_NAME): cv.string,
        vol.Optional(CONF_PORT, default=DEFAULT_PORT): cv.port,
        vol.Optional(CONF_MAC): cv.string,
        vol.Optional(CONF_TIMEOUT, default=DEFAULT_TIMEOUT): cv.positive_int,
        # vol.Optional(CONF_SOURCELIST): cv.string,
        # vol.Optional(CONF_APPLIST): cv.string,
        vol.Optional(CONF_TOKEN): cv.string,
        vol.Optional(CONF_SESSIONID): cv.string,
        vol.Optional(CONF_KEY_POWER_OFF, default=DEFAULT_KEY_POWER_OFF): cv.string,
        vol.Optional(
            CONF_KEY_PRESS_DELAY_MS, default=DEFAULT_KEY_PRESS_DELAY_MS
        ): vol.All(
            vol.Coerce(int),
            vol.Range(min=MIN_KEY_PRESS_DELAY_MS, max=MAX_KEY_PRESS_DELAY_MS),
        ),
        vol.Optional(CONF_TURN_ON_ACTION, default=None): cv.SCRIPT_SCHEMA,
        vol.Optional(CONF_TURN_OFF_ACTION, default=None): cv.SCRIPT_SCHEMA,
    }
)


async def _async_create_script(hass, actions, name):
    """Validate an action sequence and create the script that runs it."""
    try:
        actions = await async_validate_actions_config(hass, actions)
    except (vol.Invalid, HomeAssistantError) as err:
        _LOGGER.error("Invalid action for %s: %s", name, err)
        return None
    return Script(hass, actions, name, "media_player")


def setup_platform(hass, config, add_entities, discovery_info=None):
    """Set up the Samsung TV platform."""
    _LOGGER.debug("function setup_platform")
    known_devices = hass.data.get(KNOWN_DEVICES_KEY)
    if known_devices is None:
        known_devices = set()
        hass.data[KNOWN_DEVICES_KEY] = known_devices

    uuid = None
    
    # if config.get(CONF_SOURCELIST) is not None:
    #     sourcelist = json.loads(config.get(CONF_SOURCELIST))
    # else:
    #     sourcelist = SOURCES
    # 
    # if config.get(CONF_APPLIST) is not None:
    #     applist = config.get(CONF_APPLIST).split(", ")
    # else:
    #     applist = []

    # Is this a manual configuration?
    if config.get(CONF_HOST) is not None:
        host = config.get(CONF_HOST)
        port = config.get(CONF_PORT)
        name = config.get(CONF_NAME)
        mac = config.get(CONF_MAC)
        timeout = config.get(CONF_TIMEOUT)
        token = config.get(CONF_TOKEN)
        sessionid = config.get(CONF_SESSIONID)
        key_power_off = config.get(CONF_KEY_POWER_OFF)
        key_press_delay_ms = config.get(CONF_KEY_PRESS_DELAY_MS)
        turn_on_action = config.get(CONF_TURN_ON_ACTION)
        turn_off_action = config.get(CONF_TURN_OFF_ACTION)
        if turn_on_action:
            turn_on_action = asyncio.run_coroutine_threadsafe(
                _async_create_script(hass, turn_on_action, name), hass.loop
            ).result()
        if turn_off_action:
            turn_off_action = asyncio.run_coroutine_threadsafe(
                _async_create_script(hass, turn_off_action, name), hass.loop
            ).result()
    elif discovery_info is not None:
        tv_name = discovery_info.get("name")
        model = discovery_info.get("model_name")
        host = discovery_info.get("host")
        name = f"{tv_name} ({model})"
        port = DEFAULT_PORT
        timeout = DEFAULT_TIMEOUT
        token = "0"
        sessionid = "0"
        key_power_off = DEFAULT_KEY_POWER_OFF
        key_press_delay_ms = DEFAULT_KEY_PRESS_DELAY_MS
        mac = None
        turn_on_action = None
        turn_off_action = None
        udn = discovery_info.get("udn")
        if udn and udn.startswith("uuid:"):
            uuid = udn[len("uuid:") :]
    else:
        _LOGGER.warning("Cannot determine device")
        return

    try:
        ipaddress.ip_address(host)
    except:
        host = socket.gethostbyname(host)
    # Only add a device once, so discovered devices do not override manual config.
    if host not in known_devices:
        # known_devices.add(ip_addr)
        add_entities([SamsungTVDevice(host, port, name, timeout, mac, uuid, token, sessionid, key_power_off,
                                      key_press_delay_ms, turn_on_action, turn_off_action)])
        _LOGGER.info("Samsung TV %s:%d added as '%s'", host, port, name)
    else:
        _LOGGER.info("Ignoring duplicate Samsung TV %s:%d", host, port)


async def async_setup_entry(hass, entry, async_add_entities):
    """Set up the Samsung TV platform from a config entry."""
    data = {**entry.data, **entry.options}
    host = data[CONF_HOST]
    port = data.get(CONF_PORT, DEFAULT_PORT)
    name = data.get(CONF_NAME, DEFAULT_NAME)
    mac = data.get(CONF_MAC)
    token = data.get(CONF_TOKEN)
    sessionid = data.get(CONF_SESSIONID)
    key_power_off = data.get(CONF_KEY_POWER_OFF, DEFAULT_KEY_POWER_OFF)
    key_press_delay_ms = data.get(CONF_KEY_PRESS_DELAY_MS, DEFAULT_KEY_PRESS_DELAY_MS)
    turn_on_action_config = data.get(CONF_TURN_ON_ACTION)
    turn_on_action = None
    if turn_on_action_config:
        try:
            turn_on_action_config = cv.SCRIPT_SCHEMA(turn_on_action_config)
        except vol.Invalid as err:
            _LOGGER.error("Invalid action for %s: %s", name, err)
        else:
            turn_on_action = await _async_create_script(hass, turn_on_action_config, name)

    try:
        ipaddress.ip_address(host)
    except ValueError:
        host = await hass.async_add_executor_job(socket.gethostbyname, host)

    async_add_entities([
        SamsungTVDevice(
            host,
            port,
            name,
            DEFAULT_TIMEOUT,
            mac,
            entry.unique_id,
            token,
            sessionid,
            key_power_off,
            key_press_delay_ms,
            turn_on_action,
            None,
        )
    ])
    _LOGGER.info("Samsung TV %s:%d added as '%s' from config entry", host, port, name)


class SamsungTVDevice(MediaPlayerEntity):
    """Representation of a Samsung TV."""

    def __init__(self, host, port, name, timeout, mac, uuid, token, sessionid, key_power_off,
                 key_press_delay_ms, turn_on_action, turn_off_action):
        """Initialize the Samsung device."""
        _LOGGER.debug("function __init__")
        # Save a reference to the imported classes
        self._host = host
        self._port = port
        self._token = token
        self._sessionid = sessionid
        self._key_power_off = key_power_off
        self._key_press_delay = key_press_delay_ms / 1000
        self._remote_class = PySmartCrypto
        self._name = name
        self._mac = mac
        self._uuid = uuid
        self._wol = wakeonlan
        # Assume that the TV is not muted
        self._muted = False
        self._volume = 0
        # Assume that the TV is in Play mode
        self._playing = True
        self._state = None
        self._remote = None
        # Mark the end of a shutdown command (need to wait 15 seconds before
        # sending the next command to avoid turning the TV back ON).
        self._end_of_power_off = None
        self._turn_on_action = turn_on_action
        self._turn_off_action = turn_off_action
        # Generate a configuration for the Samsung library
        self._config = {
            "name": "HomeAssistant",
            "description": name,
            "id": "ha.component.samsung",
            "port": port,
            "host": host,
            "timeout": timeout,
            "turn_on_action": turn_on_action,
        }
        self._sourcelist = {}
        self._selected_source = None
        self._urns = ('urn:schemas-upnp-org:service:RenderingControl:1', 'urn:samsung.com:service:MainTVAgent2:1')
        self._upnp_paths = None  # a tuple with upnp paths ('/_smp17_', '/_smp4_')
        self._upnp_ports = None  # a tuple with upnp ports (7676, 7676)

    def update(self):
        """Update state of device."""
        _LOGGER.debug("function update")
        self.send_key("KEY")
        if self._state == STATE_ON:
            if not self._upnp_paths:
                self._upnp_ports, self._upnp_paths = self.discoverSSDP(timeout=2)
            if self._upnp_paths:
                current_volume = self.SendSOAP(self._upnp_ports[0], self._upnp_paths[0], self._urns[0], 'GetVolume',
                                              '<InstanceID>0</InstanceID><Channel>Master</Channel>', 'currentvolume')
                if current_volume:
                    self._volume = int(current_volume) / 100
                if not bool(self._sourcelist):
                    self._sourcelist = self.getSourceList()
                if bool(self._sourcelist):
                    selected_source = self.SendSOAP(self._upnp_ports[1], self._upnp_paths[1], self._urns[1],
                                                    'GetCurrentExternalSource', '', 'currentexternalsource')
                    if selected_source:
                        self._selected_source = selected_source

    def pingTV(self):
        """ping TV"""
        _LOGGER.debug("function pingTV")
        cmd = ['ping', '-c1', '-W2', self._host]
        response = subprocess.Popen(cmd, stdout=subprocess.PIPE)
        stdout, stderr = response.communicate()
        if response.returncode == 0:
            return True
        else:
            return False

    def get_remote(self):
        """Create or return a remote control instance."""
        _LOGGER.debug("function get_remote")
        if self._remote is None:
            # We need to create a new instance to reconnect.
            self._remote = self._remote_class(self._host, self._port, self._token, self._sessionid)

        return self._remote

    def send_key(self, key):
        """Send a key to the tv and handles exceptions."""
        _LOGGER.debug("function send_key")
        if self._power_off_in_progress() and key not in ("KEY_POWER", "KEY_POWEROFF"):
            _LOGGER.info("TV is powering off, not sending command: %s", key)
            return
        # first try pinging the TV
        if not self.pingTV():
            self._set_state_off()
            return
        try:
            # recreate connection if connection was dead
            retry_count = 1
            for _ in range(retry_count + 1):
                try:
                    self.get_remote().control(key)
                    break
                except:
                    # BrokenPipe can occur when the commands is sent to fast
                    # WebSocketException can occur when timed out
                    self._remote = None
            self._state = STATE_ON
        except:
            # We got a response so it's on.
            self._state = STATE_ON
            self._remote = None
            _LOGGER.debug("Failed sending command %s", key, exc_info=True)
            return
        if self._power_off_in_progress():
            self._set_state_off()

    def _power_off_in_progress(self):
        _LOGGER.debug("function _power_off_in_progress")
        return (
            self._end_of_power_off is not None
            and self._end_of_power_off > dt_util.utcnow()
        )

    def _set_state_off(self):
        _LOGGER.debug("function _set_state_off")
        self._state = STATE_OFF
        self._sourcelist = {}
        self._selected_source = None
        self._upnp_paths = None
        self._upnp_ports = None
        self._remote = None

    @property
    def device_class(self):
        """Set the device class to TV."""
        return DEVICE_CLASS_TV

    @property
    def is_volume_muted(self):
        """Boolean if volume is currently muted."""
        return self._muted

    @property
    def name(self):
        """Return the name of the device."""
        return self._name

    @property
    def source(self):
        """Return the current input source."""
        return self._selected_source

    @property
    def source_list(self):
        """List of available input sources."""
        return list(self._sourcelist.keys())

    @property
    def state(self):
        """Return the state of the device."""
        return self._state

    @property
    def supported_features(self):
        """Flag media player features that are supported."""
        if self._mac or self._turn_on_action:
            return SUPPORT_SAMSUNGTV | SUPPORT_TURN_ON
        return SUPPORT_SAMSUNGTV

    @property
    def unique_id(self) -> str:
        """Return the unique ID of the device."""
        return self._uuid

    @property
    def volume_level(self):
        """Volume level of the media player (0..1)."""
        return self._volume

    def volume_up(self):
        """Volume up the media player."""
        _LOGGER.debug("function volume_up")
        self.send_key("KEY_VOLUP")

    def volume_down(self):
        """Volume down media player."""
        _LOGGER.debug("function volume_down")
        self.send_key("KEY_VOLDOWN")

    def mute_volume(self, mute):
        """Send mute command."""
        _LOGGER.debug("function mute_volume")
        self.send_key("KEY_MUTE")

    def media_play_pause(self):
        """Simulate play pause media player."""
        _LOGGER.debug("function media_play_pause")
        if self._playing:
            self.media_pause()
        else:
            self.media_play()

    def media_play(self):
        """Send play command."""
        _LOGGER.debug("function media_play")
        self._playing = True
        self.send_key("KEY_PLAY")

    def media_pause(self):
        """Send media pause command to media player."""
        _LOGGER.debug("function media_pause")
        self._playing = False
        self.send_key("KEY_PAUSE")

    def media_next_track(self):
        """Send next track command."""
        _LOGGER.debug("function media_next_track")
        self.send_key("KEY_FF")

    def media_previous_track(self):
        """Send the previous track command."""
        _LOGGER.debug("function media_previous_track")
        self.send_key("KEY_REWIND")

    def select_source(self, source):
        """Select input source."""
        _LOGGER.debug("function select_source")
        if source not in self._sourcelist:
            _LOGGER.error("Unsupported source: {}".format(source))
            return

        self.SendSOAP(self._upnp_ports[1], self._upnp_paths[1], self._urns[1], 'SetMainTVSource',
                      '<Source>'+source+'</Source><ID>' + self._sourcelist[source] + '</ID><UiID>0</UiID>','')

    def set_volume_level(self, volume):
        """Volume up the media player."""
        _LOGGER.debug("function set_volume_level")
        if self._upnp_paths:
            volset = str(round(volume * 100))

            self.SendSOAP(self._upnp_ports[0], self._upnp_paths[0], self._urns[0], 'SetVolume',
                          '<InstanceID>0</InstanceID><Channel>Master</Channel><DesiredVolume>' + volset +
                          '</DesiredVolume>', '')

    async def async_play_media(self, media_type, media_id, **kwargs):
        """Support changing a channel."""
        _LOGGER.debug("function async_play_media")
        if media_type == MEDIA_TYPE_CHANNEL:
        # media_id should only be a channel number
            try:
                cv.positive_int(media_id)
            except vol.Invalid:
                _LOGGER.error("Media ID must be positive integer")
                return

            for digit in media_id:
                await self.hass.async_add_executor_job(self.send_key, "KEY_" + digit)
                await asyncio.sleep(self._key_press_delay)
            await self.hass.async_add_executor_job(self.send_key, "KEY_ENTER")
        elif media_type == MEDIA_TYPE_KEY:
            keys = [
                key.strip()
                for key in str(media_id).split(KEY_CHAIN_SEPARATOR)
                if key.strip()
            ]
            if not keys:
                _LOGGER.error("Media ID must contain at least one key")
                return
            if len(keys) > 1:
                _LOGGER.debug("Sending Samsung TV key chain: %s", keys)
            for index, key in enumerate(keys):
                delay_ms = _key_chain_delay_ms(key)
                if delay_ms is not None:
                    if delay_ms < 0 or delay_ms > MAX_KEY_CHAIN_DELAY_MS:
                        _LOGGER.error(
                            "Key chain delay must be between 0 and %d ms",
                            MAX_KEY_CHAIN_DELAY_MS,
                        )
                        return
                    await asyncio.sleep(delay_ms / 1000)
                    continue
                await self.hass.async_add_executor_job(self.send_key, key)
                if (
                    index < len(keys) - 1
                    and _key_chain_delay_ms(keys[index + 1]) is None
                ):
                    await asyncio.sleep(self._key_press_delay)
        else:
            _LOGGER.error("Unsupported media type")
            return

    def turn_off(self):
        """Turn off media player."""
        _LOGGER.debug("function turn_off")
        self._end_of_power_off = dt_util.utcnow() + timedelta(seconds=15)

        if self._turn_off_action:
            self._turn_off_action.run(context=self._context)
        else:
            self.send_key(self._key_power_off)
        # Force closing of remote session to provide instant UI feedback
        try:
            self.get_remote().close()
            self._remote = None
        except OSError:
            _LOGGER.debug("Could not establish connection.")

    async def async_turn_on(self):
        """Turn the media player on."""
        _LOGGER.debug("function async_turn_on")
        if self._state == STATE_ON:
            _LOGGER.info("Samsung TV is already on; skipping power-on command")
            return

        if await self.hass.async_add_executor_job(self.pingTV):
            _LOGGER.info(
                "Samsung TV responded immediately before power-on; skipping command"
            )
            self._state = STATE_ON
            self.async_write_ha_state()
            return

        if self._turn_on_action:
            _LOGGER.info("Samsung TV is offline; running configured power-on action")
            await self._turn_on_action.async_run(context=self._context)
        elif self._mac:
            _LOGGER.info("Samsung TV is offline; sending Wake-on-LAN packet")
            await self.hass.async_add_executor_job(
                wakeonlan.send_magic_packet, self._mac
            )
        else:
            _LOGGER.info("Samsung TV is offline; sending encrypted power-on key")
            await self.hass.async_add_executor_job(self.send_key, "KEY_POWERON")

    async def async_select_source(self, source):
        """Select input source."""
        _LOGGER.debug("function async_select_source")
        if not self._sourcelist:
            await self.hass.async_add_executor_job(self.update)

        await self.hass.async_add_executor_job(self.select_source, source)

    def SendSOAP(self, port, path, urn, service, body, XMLTag):
        _LOGGER.debug("function SendSOAP")
        CRLF = "\r\n"
        xmlBody = '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" s:encodingStyle="http://schemas.' \
                   'xmlsoap.org/soap/encoding/">'
        xmlBody += '<s:Body>'
        xmlBody += '<u:{service} xmlns:u="{urn}">{body}</u:{service}>'
        xmlBody += '</s:Body>'
        xmlBody += '</s:Envelope>'
        xmlBody = xmlBody.format(urn=urn, service=service, body=body)

        soapRequest = "POST {path} HTTP/1.0%s" % (CRLF)
        soapRequest += "HOST: {host}:{port}%s" % (CRLF)
        soapRequest += "CONTENT-TYPE: text/xml;charset=\"utf-8\"%s" % (CRLF)
        soapRequest += "CONTENT-LENGTH: {cont_len}%s" % (CRLF)
        soapRequest += "SOAPACTION: \"{urn}#{service}\"%s" % (CRLF)
        soapRequest += "%s" % (CRLF)
        soapRequest += "{xml}%s" % (CRLF)
        soapRequest = soapRequest.format(host=self._config['host'], port=port, xml=xmlBody, path=path,
                                         urn=urn, service=service, cont_len=len(xmlBody))

        client = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        client.settimeout(2)
        client.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        response_data = bytearray()
        _LOGGER.debug("Samsung TV sending: %s", soapRequest)

        try:
            client.connect((self._config['host'], port))
            client.send(bytes(soapRequest, 'utf-8'))
            while True:
                data_buffer = client.recv(4096)
                if not data_buffer: break
                response_data.extend(data_buffer)
        except socket.error as error:
            _LOGGER.debug('Error sending upnp soap request. Got {}'.format(error))
            return
        finally:
            client.close()

        response_xml = self.xmlBytesToStr(bytes(response_data))
        _LOGGER.debug("Samsung TV received: %s", response_xml)
        if XMLTag:
            try:
                xml_values = _xml_text_values(response_xml, XMLTag)
            except ET.ParseError as error:
                _LOGGER.debug("Could not parse Samsung TV SOAP response XML. Got %s", error)
                return
            if len(xml_values) == 1:
                return xml_values[0]
            return xml_values
        else:
            return _xml_payload(response_xml)

    def xmlBytesToStr(self, xml_bytes):
        _LOGGER.debug("function xmlBytesToStr")
        return xml_bytes.decode(encoding="utf-8", errors="replace")

    def discoverSSDP(self, timeout=5):
        _LOGGER.debug("function discoverSSDP")
        upnp_ports = [None] * len(self._urns)
        upnp_paths = [None] * len(self._urns)
        for entry in scan(timeout):
            if entry.location is None:
                continue
            if entry.location.startswith('http://{}'.format(self._config['host'])):
                for i in range(len(self._urns)):
                    if entry.st == self._urns[i]:
                        upnp_ports[i] = int(entry.location.split(':')[2].split('/')[0])
                        upnp_paths[i] = self.getPathFromUrlSsdp(entry.location, i)
                if None not in upnp_paths:
                    for i in range(len(self._urns)):
                        _LOGGER.info('{} uPNP service detected in http://{}{}'
                                     .format(self._urns[i].split(':')[3], entry.location.split('/')[2], upnp_paths[i]))
                    return tuple(upnp_ports), tuple(upnp_paths)
        return None, None

    def getPathFromUrlSsdp(self, url, i, timeout=2):
        _LOGGER.debug("function getPathFromUrlSsdp")
        try:
            file = urllib.request.urlopen(url, timeout=timeout)
            data = file.read()
            file.close()
            response_xml = self.xmlBytesToStr(data)
            root = _xml_root(response_xml)
            services = [
                element for element in root.iter()
                if _local_xml_name(element.tag) == "service"
            ]
            for service in services:
                upnp_service = _xml_child_text(service, "serviceType")
                if upnp_service == self._urns[i]:
                    return _xml_child_text(service, "controlURL")
        except (urllib.error.HTTPError, urllib.error.URLError) as error:
            _LOGGER.debug('Could not access at {}. Got {}'.format(url, error))
        except socket.timeout:
            _LOGGER.debug('Timeout accesing at {}'.format(url))
        except ET.ParseError as error:
            _LOGGER.debug('Could not parse SSDP device description at {}. Got {}'.format(url, error))
        return None

    def getSourceList(self):
        _LOGGER.debug("function getSourceList")
        sources = {}
        source_names = _as_list(
            self.SendSOAP(
                self._upnp_ports[1],
                self._upnp_paths[1],
                self._urns[1],
                'GetSourceList',
                '',
                'sourcetype',
            )
        )
        if source_names:
            source_ids = _as_list(
                self.SendSOAP(
                    self._upnp_ports[1],
                    self._upnp_paths[1],
                    self._urns[1],
                    'GetSourceList',
                    '',
                    'id',
                )
            )
            if source_ids:
                sources_connected = _as_list(
                    self.SendSOAP(
                        self._upnp_ports[1],
                        self._upnp_paths[1],
                        self._urns[1],
                        'GetSourceList',
                        '',
                        'connected',
                    )
                )
                if sources_connected:
                    source_ids = source_ids[1:]
                    if not (
                        len(source_names) == len(source_ids) == len(sources_connected)
                    ):
                        _LOGGER.debug(
                            "Samsung TV source list length mismatch: names=%s ids=%s connected=%s",
                            len(source_names),
                            len(source_ids),
                            len(sources_connected),
                        )
                    sources = {
                        source_name: source_id
                        for source_name, source_id, connected in zip(
                            source_names, source_ids, sources_connected
                        )
                        if connected.lower() == 'yes'
                    }
        _LOGGER.debug('Sourcelist available is {}'.format(sources))
        return sources
