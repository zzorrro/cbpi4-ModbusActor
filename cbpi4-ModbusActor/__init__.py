import asyncio
import logging
import threading
import time
from cbpi.api import CBPiActor, Property, parameters, action

logger = logging.getLogger(__name__)

try:
    from pymodbus.client import ModbusSerialClient
except ImportError:
    logger.error("pymodbus not installed. Run: pipx runpip cbpi4 install pymodbus pyserial")
    ModbusSerialClient = None

TIMEOUT = 0.5        # секунд ожидания ответа
RETRIES = 0          # повторы запроса отключены
RETRY_PAUSE = 5.0    # пауза между попытками периодической записи при потере связи
REFRESH_SEC = 2      # период повторной записи нужного значения

_buses = {}          # порт -> общий клиент


class _Bus:
    """Один клиент на serial-порт, все записи по очереди."""

    def __init__(self, port, baudrate):
        self.port = port
        self.baudrate = baudrate
        self.lock = threading.Lock()
        self.client = None
        self.users = 0
        self.retry_after = 0.0
        self.online = None

    def _open(self):
        if self.client is not None:
            try:
                self.client.close()
            except Exception:
                pass
        self.client = ModbusSerialClient(
            port=self.port, baudrate=self.baudrate, bytesize=8,
            parity='N', stopbits=1, timeout=TIMEOUT, retries=RETRIES
        )
        if not self.client.connect():
            raise ConnectionError(f"cannot open {self.port}")

    def write(self, slave_id, register, value_fn, force):
        """Синхронная запись, вызывается в потоке. value_fn вычисляется под блокировкой."""
        with self.lock:
            if not force and time.monotonic() < self.retry_after:
                return False
            value = value_fn()
            try:
                if self.client is None or not self.client.connected:
                    self._open()
                resp = self.client.write_register(register, value, device_id=slave_id)
                if resp is None or resp.isError():
                    raise IOError(f"bad response: {resp}")
            except Exception as e:
                self.retry_after = time.monotonic() + RETRY_PAUSE
                if self.online is not False:
                    logger.warning(f"Modbus {self.port}: no link ({e}). Normal if hardware is unplugged")
                self.online = False
                return False
            if self.online is False:
                logger.warning(f"Modbus {self.port}: link restored")
            self.online = True
            return True

    def close(self):
        with self.lock:
            if self.client is not None:
                try:
                    self.client.close()
                except Exception:
                    pass
                self.client = None


def _get_bus(port, baudrate):
    bus = _buses.get(port)
    if bus is None:
        bus = _Bus(port, baudrate)
        _buses[port] = bus
    elif bus.baudrate != baudrate:
        logger.warning(f"Modbus {port}: different baudrate {baudrate} ignored, using {bus.baudrate}")
    bus.users += 1
    return bus


def _release_bus(bus):
    bus.users -= 1
    if bus.users <= 0:
        bus.close()
        if _buses.get(bus.port) is bus:
            del _buses[bus.port]


@parameters([
    Property.Text(label="Serial Port", configurable=True, default_value="/dev/ttyUSB0", description="Serial port (e.g., /dev/ttyUSB0)"),
    Property.Number(label="Baudrate", configurable=True, default_value=4800, description="Baudrate (4800, 9600, 19200, etc.)"),
    Property.Number(label="Slave ID", configurable=True, default_value=1, description="Modbus Slave ID (1-254)"),
    Property.Number(label="Register Address", configurable=True, default_value=0, description="Register address to write to"),
    Property.Number(label="Max Value", configurable=True, default_value=4095, description="Max value for 100% power (e.g., 4095 for 12-bit)"),
])
class ModbusActor(CBPiActor):

    def __init__(self, cbpi, id, props):
        super(ModbusActor, self).__init__(cbpi, id, props)
        self.bus = None
        self.power = 100
        self.state = False
        self._dirty = asyncio.Event()

    async def on_start(self):
        try:
            self.serial_port = self.props.get("Serial Port", "/dev/ttyUSB0")
            self.baudrate = int(self.props.get("Baudrate", 4800))
            self.slave_id = int(self.props.get("Slave ID", 1))
            self.register = int(self.props.get("Register Address", 0))
            self.max_value = int(self.props.get("Max Value", 4095))

            if ModbusSerialClient is None:
                logger.error("Cannot initialize Modbus: pymodbus library is missing")
                return

            self.bus = _get_bus(self.serial_port, self.baudrate)
            logger.info(f"ModbusActor {self.id}: port {self.serial_port}, slave {self.slave_id}, register {self.register}")
            self._dirty.set()
        except Exception as e:
            logger.error(f"Error initializing ModbusActor {self.id}: {e}")

    @staticmethod
    def _clamp(power):
        value = int(power)
        if value < 0:
            return 0
        if value > 100:
            return 100
        return value

    def _current_value(self):
        output_power = self.power if self.state else 0
        return int((output_power / 100.0) * self.max_value)

    async def _apply_output(self, force=True):
        if self.bus is None:
            return False
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            None, self.bus.write, self.slave_id, self.register, self._current_value, force
        )

    async def on(self, power=None):
        if power is not None:
            self.power = self._clamp(power)
        self.state = True
        await self.cbpi.actor.actor_update(self.id, self.power)
        self._dirty.set()

    async def off(self):
        self.state = False
        await self.cbpi.actor.actor_update(self.id, self.power)
        self._dirty.set()

    async def set_power(self, power):
        self.power = self._clamp(power)
        await self.cbpi.actor.actor_update(self.id, self.power)
        self._dirty.set()

    @action(key="Set Power", parameters=[Property.Number(label="Power", configurable=True, description="Power Setting [0-100]")])
    async def setpower(self, Power=100, **kwargs):
        await self.set_power(Power)

    def get_state(self):
        return self.state

    async def run(self):
        while self.running:
            try:
                await asyncio.wait_for(self._dirty.wait(), timeout=REFRESH_SEC)
                self._dirty.clear()
                force = True
            except asyncio.TimeoutError:
                force = False
            try:
                await self._apply_output(force=force)
            except Exception as e:
                logger.warning(f"ModbusActor {self.id}: write error: {e}")

    async def on_stop(self):
        self.state = False
        if self.bus is not None:
            try:
                loop = asyncio.get_running_loop()
                await loop.run_in_executor(None, self.bus.write, self.slave_id, self.register, (lambda: 0), True)
                logger.info(f"ModbusActor {self.id}: output forced to 0 on stop")
            except Exception as e:
                logger.warning(f"Failed to write 0 on stop: {e}")
            _release_bus(self.bus)
            self.bus = None
            logger.info(f"ModbusActor {self.id} stopped")


def setup(cbpi):
    cbpi.plugin.register("ModbusActor", ModbusActor)
    logger.info("ModbusActor plugin loaded")
