import asyncio
import builtins
import inspect
import logging
import math
import os
import threading
import time
from cbpi.api import CBPiActor, Property, parameters, action

logger = logging.getLogger(__name__)
try:
    from pymodbus.client import ModbusSerialClient
except ImportError:
    ModbusSerialClient = None

TIMEOUT = 0.5
RETRIES = 0
RETRY_PAUSE = 5.0
REFRESH_SEC = 2.0
_buses = builtins.__dict__.setdefault("_zz_modbus_buses", {})
_registry_lock = builtins.__dict__.setdefault("_zz_modbus_registry_lock", threading.RLock())

class _Bus:
    def __init__(self, port, baudrate):
        self.port = port
        self.baudrate = baudrate
        self.lock = threading.Lock()
        self.client = None
        self.users = 0
        self.retry_after = 0.0
        self.online = None

    def _disconnect(self):
        if self.client is not None:
            try:
                self.client.close()
            except Exception:
                logger.exception("Modbus close failed: %s", self.port)
            self.client = None

    def _open(self):
        self._disconnect()
        self.client = ModbusSerialClient(
            port=self.port, baudrate=self.baudrate, bytesize=8,
            parity="N", stopbits=1, timeout=TIMEOUT, retries=RETRIES)
        if not self.client.connect():
            raise ConnectionError("cannot open " + self.port)

    def write(self, slave_id, register, value_fn, force):
        with self.lock:
            if not force and time.monotonic() < self.retry_after:
                return False
            try:
                value = value_fn()
                if value is None:
                    return False
                if self.client is None or not self.client.connected:
                    self._open()
                params = inspect.signature(self.client.write_register).parameters
                if "device_id" in params:
                    key = "device_id"
                elif "slave" in params:
                    key = "slave"
                elif "unit" in params:
                    key = "unit"
                else:
                    raise RuntimeError("Unsupported pymodbus write_register signature")
                response = self.client.write_register(register, value, **{key: slave_id})
                if response is None or response.isError():
                    raise IOError("bad response: " + str(response))
            except Exception as exc:
                self.retry_after = time.monotonic() + RETRY_PAUSE
                if self.online is not False:
                    logger.warning("Modbus %s: write failed: %s", self.port, exc)
                self.online = False
                self._disconnect()
                return False
            if self.online is not True:
                logger.warning("Modbus %s: communication OK", self.port)
            self.online = True
            self.retry_after = 0.0
            return True

    def close(self):
        with self.lock:
            self._disconnect()

def _get_bus(port, baudrate):
    port = os.path.realpath(os.path.expanduser(str(port).strip()))
    with _registry_lock:
        bus = _buses.get(port)
        if bus is None:
            bus = _Bus(port, baudrate)
            _buses[port] = bus
        elif bus.baudrate != baudrate:
            raise ValueError("Conflicting baudrates for " + port)
        bus.users += 1
        return bus

def _release_bus(bus):
    with _registry_lock:
        bus.users -= 1
        if bus.users <= 0:
            bus.close()
            if _buses.get(bus.port) is bus:
                del _buses[bus.port]

def _clamp_power(value):
    value = float(value)
    if not math.isfinite(value):
        raise ValueError("Power must be finite")
    return max(0, min(100, int(value)))

@parameters([
    Property.Text(label="Serial Port", configurable=True, default_value="/dev/ttyUSB0", description="Serial device"),
    Property.Number(label="Baudrate", configurable=True, default_value=4800, description="Serial baudrate, 8N1"),
    Property.Number(label="Slave ID", configurable=True, default_value=1, description="Modbus address"),
    Property.Number(label="Register Address", configurable=True, default_value=0, description="Zero-based register address"),
    Property.Number(label="Max Value", configurable=True, default_value=4095, description="Register value at 100 percent"),
])
class ModbusActor(CBPiActor):
    def __init__(self, cbpi, id, props):
        super().__init__(cbpi, id, props)
        self.bus = None
        self.power = 100
        self.state = False
        self._stopping = False
        self._dirty = asyncio.Event()
        self._io_lock = asyncio.Lock()
        self._generation = 0
        self._starting = False
        self.gpio = None

    def _configure(self):
        self.serial_port = self.props.get("Serial Port", "/dev/ttyUSB0")
        self.baudrate = int(self.props.get("Baudrate", 4800))
        self.slave_id = int(self.props.get("Slave ID", 1))
        self.register = int(self.props.get("Register Address", 0))
        self.max_value = int(self.props.get("Max Value", 4095))
        if not 1 <= self.slave_id <= 247:
            raise ValueError("Slave ID must be 1..247")
        if not 0 <= self.register <= 65535:
            raise ValueError("Register Address must be 0..65535")
        if not 1 <= self.max_value <= 65535:
            raise ValueError("Max Value must be 1..65535")
        if ModbusSerialClient is None:
            raise RuntimeError("pymodbus is not installed")
        self.bus = _get_bus(self.serial_port, self.baudrate)

    def _current_value(self):
        enabled = (self.state or self._starting) and not self._stopping
        return int(self.power * self.max_value / 100) if enabled else 0

    async def _apply_output(self, force=True, value_fn=None):
        async with self._io_lock:
            bus = self.bus
            if bus is None:
                return False
            return await asyncio.get_running_loop().run_in_executor(
                None, bus.write, self.slave_id, self.register,
                value_fn if value_fn is not None else self._current_value, force)

    async def _update(self):
        try:
            await self.cbpi.actor.actor_update(self.id, self.power)
        except Exception:
            logger.exception("Actor %s: UI update failed", self.id)

    async def set_power(self, power):
        self.power = _clamp_power(power)
        self._persist_power()
        self._dirty.set()
        await self._update()

    def get_state(self):
        return self.state

    @action(key="Set Power", parameters=[Property.Number(label="Power", configurable=True, description="Power [0-100]")])
    async def setpower(self, Power=0, **kwargs):
        await self.set_power(Power)

    async def run(self):
        while self.running and not self._stopping:
            try:
                await asyncio.wait_for(self._dirty.wait(), timeout=REFRESH_SEC)
                self._dirty.clear()
                force = True
            except asyncio.TimeoutError:
                force = False
            if self._stopping:
                break
            try:
                await self._apply_output(force=force)
            except Exception:
                logger.exception("Actor %s: background write failed", self.id)

    async def _shutdown_bus(self):
        async with self._io_lock:
            bus = self.bus
            self.bus = None
            if bus is None:
                return
            try:
                ok = await asyncio.get_running_loop().run_in_executor(
                    None, bus.write, self.slave_id, self.register, lambda: 0, True)
                if not ok:
                    logger.error("Actor %s: shutdown zero NOT confirmed", self.id)
            finally:
                await asyncio.get_running_loop().run_in_executor(None, _release_bus, bus)

    def _persist_power(self):
        pass

    async def on_start(self):
        try:
            self._configure()
            self._dirty.set()
        except Exception:
            logger.exception("ModbusActor %s: initialization failed", self.id)

    async def on(self, power=None):
        if self._stopping or self.bus is None:
            logger.error("ModbusActor %s: cannot switch on", self.id)
            return
        if power is not None:
            self.power = _clamp_power(power)
        self.state = True
        self._dirty.set()
        await self._update()

    async def off(self):
        self.state = False
        self._dirty.set()
        await self._update()

    async def on_stop(self):
        self._stopping = True
        self.state = False
        self._dirty.set()
        await self._shutdown_bus()


def setup(cbpi):
    cbpi.plugin.register("ModbusActor", ModbusActor)
