from collections.abc import Iterable
from dataclasses import dataclass
import time

from gpiozero import DigitalInputDevice, DigitalOutputDevice
import spidev


# SPI opcodes
_SPI_WRITE = 0x02
_SPI_READ = 0x03

# LTC2983 memory map addresses
_REG_COMMAND = 0x000
_REG_RESULT_BASE = 0x010      # 4 bytes per channel (CH1..CH20)
_REG_GLOBAL_CONFIG = 0x0F0    # 1 byte: units + line-frequency rejection
_REG_MULTI_CONV_MASK = 0x0F4  # 4 bytes: bit (ch - 1) selects channel
_REG_MUX_DELAY = 0x0FF        # 1 byte: extra mux settling delay (100 us/LSB)
_REG_CONFIG_BASE = 0x200      # 4 bytes per channel (CH1..CH20)

# Command register values
_CMD_STARTUP_DONE = 0x40
_CMD_START_MULTI = 0x80       # Channel 0 = convert all masked channels

# Global configuration register values (Celsius, bit 2 = 0)
_REJECTION_MAP = {
    "50/60": 0x00,  # ~164 ms/ch (default)
    "60": 0x01,     # ~132 ms/ch (~20% faster)
    "50": 0x02,     # ~160 ms/ch
}

_RTD_TYPE_MAP = {
    "PT-10": 0b01010,
    "PT-50": 0b01011,
    "PT-100": 0b01100,
    "PT-200": 0b01101,
    "PT-500": 0b01110,
    "PT-1000": 0b01111,
    "1000": 0b10000,
    "NI-120": 0b10001,
    "CUSTOM": 0b10010,
}

# Excitation current in microamps
_RTD_EXCITATION_MAP = {
    5: 0b0001,
    10: 0b0010,
    25: 0b0011,
    50: 0b0100,
    100: 0b0101,
    250: 0b0110,
    500: 0b0111,
    1000: 0b1000,
}

_RTD_CURVE_MAP = {
    "european": 0b00,
    "american": 0b01,
    "japanese": 0b10,
    "its-90": 0b11,
}

_STATUS_VALID_ONLY = 0x01
_STATUS_FAULTS = (
    (0x80, "sensor hard failure"),
    (0x40, "ADC hard failure"),
    (0x20, "cold junction hard failure"),
    (0x10, "cold junction soft failure"),
    (0x08, "sensor above range"),
    (0x04, "sensor below range"),
    (0x02, "ADC out of range"),
)


@dataclass(frozen=True)
class ConversionResult:
    """Decoded result from an LTC2983 channel conversion register."""

    temperature_c: float
    status: int

    @property
    def valid(self) -> bool:
        """True only when the valid bit is set and no fault bits are active."""
        return self.status == _STATUS_VALID_ONLY

    def fault_summary(self) -> str:
        """Human-readable description of status faults."""
        if self.valid:
            return "ok"
        flags = [label for bit, label in _STATUS_FAULTS if self.status & bit]
        if not (self.status & _STATUS_VALID_ONLY):
            flags.append("result invalid")
        return ", ".join(flags) or f"unknown status 0x{self.status:02x}"


class LTC2983:
    """SPI driver for the LTC2983 temperature measurement system."""

    def __init__(
        self,
        bus_num: int,
        cs: int,
        reset_pin: int,
        interrupt_pin: int,
        *,
        spi_speed_hz: int = 500_000,
        rejection: str = "60",
        mux_delay_100us: int = 0,
    ):
        if rejection not in _REJECTION_MAP:
            raise ValueError(f"Invalid rejection mode {rejection!r}; use {list(_REJECTION_MAP)}")
        if not (0 <= mux_delay_100us <= 255):
            raise ValueError("mux_delay_100us must be in [0, 255]")

        self._rejection_byte = _REJECTION_MAP[rejection]
        self._mux_delay_100us = mux_delay_100us
        self._channel_configs: dict[int, bytes] = {}
        self._masked_channels: list[int] = []

        # Keep the SPI file descriptor open for the lifetime of the device
        self._spi = spidev.SpiDev()
        self._spi.open(bus_num, cs)
        self._spi.max_speed_hz = spi_speed_hz
        self._spi.mode = 0

        # Active-low RESET: initial_value=False drives the pin HIGH (not in reset)
        self._reset = DigitalOutputDevice(reset_pin, active_high=False, initial_value=False)
        # Push-pull INTERRUPT: no internal pull resistor; HIGH means idle/ready
        self._interrupt = DigitalInputDevice(interrupt_pin, pull_up=None, active_state=True)

        self.reset()

    def __enter__(self) -> "LTC2983":
        return self

    def __exit__(self, *_) -> None:
        self.close()

    def close(self) -> None:
        """Release SPI device and GPIO pins owned by this driver."""
        self._spi.close()
        self._reset.close()
        self._interrupt.close()

    def _read_bytes(self, address: int, length: int) -> list[int]:
        header = [_SPI_READ, (address >> 8) & 0xFF, address & 0xFF]
        response = self._spi.xfer2(header + [0x00] * length)
        return response[3:]

    def _write_bytes(self, address: int, payload: Iterable[int]) -> None:
        header = [_SPI_WRITE, (address >> 8) & 0xFF, address & 0xFF]
        self._spi.writebytes(header + list(payload))

    @property
    def ready(self) -> bool:
        """True when INTERRUPT is high (idle / startup or conversion complete)."""
        return self._interrupt.is_active

    def _wait_ready(self, timeout_s: float) -> None:
        """Block until INTERRUPT goes low (busy) and returns high (ready)."""
        # Ensure gpiozero's event thread processes the falling edge before waiting for rising
        self._interrupt.wait_for_inactive(timeout=0.05)
        if not self._interrupt.wait_for_active(timeout=timeout_s):
            raise TimeoutError(f"LTC2983 did not complete within {timeout_s:.2f} s")

    def reset(self) -> None:
        """Hardware-reset the LTC2983 and reapply global and channel configs."""
        self._reset.on()   # Pull active-low RESET pin LOW
        time.sleep(0.001)  # Ensure clean reset pulse
        self._reset.off()  # Release RESET pin HIGH

        self._wait_ready(timeout_s=1.0)
        if self._read_bytes(_REG_COMMAND, 1)[0] != _CMD_STARTUP_DONE:
            raise RuntimeError("LTC2983 startup status did not report ready (0x40)")

        self._write_bytes(_REG_GLOBAL_CONFIG, [self._rejection_byte])
        if self._mux_delay_100us:
            self._write_bytes(_REG_MUX_DELAY, [self._mux_delay_100us])

        # Reapply any previously registered channels and scan mask (useful for recovery)
        for ch, config_bytes in self._channel_configs.items():
            self._write_bytes(_REG_CONFIG_BASE + (ch - 1) * 4, config_bytes)
        if self._masked_channels:
            self.set_conversion_mask(self._masked_channels)

    def configure_sense_resistor(self, channel: int, resistance_ohms: float) -> None:
        """Configure a sense resistor channel (supports fractional ohms via 1/1024 LSB)."""
        if channel not in range(2, 21):
            raise ValueError(f"Sense resistor channel must be in [2, 20], got {channel}")
        if not (0 < resistance_ohms < 131072):
            raise ValueError(f"Resistance out of 27-bit range: {resistance_ohms}")

        raw = (0b11101 << 27) | round(resistance_ohms * 1024)
        config_bytes = raw.to_bytes(4, "big")
        self._channel_configs[channel] = config_bytes
        self._write_bytes(_REG_CONFIG_BASE + (channel - 1) * 4, config_bytes)

    def configure_rtd(
        self,
        channel: int,
        rtd_type: str,
        sense_channel: int,
        excitation_ua: int,
        curve: str = "european",
    ) -> None:
        """Configure a 2-wire internal-ground RTD channel."""
        curve_key = curve.lower()
        if channel not in range(2, 21):
            raise ValueError(f"RTD channel must be in [2, 20], got {channel}")
        if sense_channel not in range(2, 21):
            raise ValueError(f"Sense resistor channel must be in [2, 20], got {sense_channel}")
        if rtd_type not in _RTD_TYPE_MAP:
            raise ValueError(f"Unsupported RTD type {rtd_type!r}; use {list(_RTD_TYPE_MAP)}")
        if excitation_ua not in _RTD_EXCITATION_MAP:
            raise ValueError(
                f"Unsupported excitation current {excitation_ua} uA; use {list(_RTD_EXCITATION_MAP)}"
            )
        if curve_key not in _RTD_CURVE_MAP:
            raise ValueError(f"Unsupported RTD curve {curve!r}; use {list(_RTD_CURVE_MAP)}")

        raw = (
            (_RTD_TYPE_MAP[rtd_type] << 27)
            | (sense_channel << 22)
            | (0b0001 << 18)  # 2-wire RTD, internal ground, no current rotation
            | (_RTD_EXCITATION_MAP[excitation_ua] << 14)
            | (_RTD_CURVE_MAP[curve_key] << 12)
        )
        config_bytes = raw.to_bytes(4, "big")
        self._channel_configs[channel] = config_bytes
        self._write_bytes(_REG_CONFIG_BASE + (channel - 1) * 4, config_bytes)

    def set_conversion_mask(self, channels: Iterable[int]) -> None:
        """Program the multi-channel conversion mask register (0x0F4..0x0F7)."""
        ch_list = sorted(set(channels))
        for ch in ch_list:
            if ch not in self._channel_configs:
                raise ValueError(f"Channel {ch} must be configured before adding to mask")

        mask = 0
        for ch in ch_list:
            mask |= 1 << (ch - 1)

        self._masked_channels = ch_list
        self._write_bytes(_REG_MULTI_CONV_MASK, mask.to_bytes(4, "big"))

    def measure_masked(self) -> dict[int, ConversionResult]:
        """Run one back-to-back conversion across all masked channels and block-read results.

        No SPI traffic occurs while the ADC conversions are running.
        """
        if not self._masked_channels:
            raise RuntimeError("No channels enabled in conversion mask")

        # Start multi-channel sweep and wait once for all channels to finish
        self._write_bytes(_REG_COMMAND, [_CMD_START_MULTI])
        self._wait_ready(timeout_s=max(1.0, len(self._masked_channels) * 0.3))

        # Single contiguous SPI read spanning lowest to highest masked channel
        first_ch = self._masked_channels[0]
        last_ch = self._masked_channels[-1]
        block = self._read_bytes(
            _REG_RESULT_BASE + (first_ch - 1) * 4,
            (last_ch - first_ch + 1) * 4,
        )

        results: dict[int, ConversionResult] = {}
        for ch in self._masked_channels:
            offset = (ch - first_ch) * 4
            status = block[offset]
            raw_temp = int.from_bytes(block[offset + 1 : offset + 4], "big", signed=True)
            results[ch] = ConversionResult(temperature_c=raw_temp / 1024.0, status=status)

        return results