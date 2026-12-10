from pathlib import Path


#######################################################################################
SCANNER_SLOTS: tuple[int, ...] = (1, 2)
SCANNER_SLOT_WIDTH = 100
#######################################################################################
CONFIG_TIMEOUT_MS = 5_000  # ms
CHANNEL_CONFIG_PATH = Path(__file__).resolve().parent / "config" / "chs_config_daq6510.ini"
MAX_CHANNEL_LABEL_LENGTH = 19
#######################################################################################
IDLE_TRIGGER_STATES: tuple[str, ...] = ("IDLE", "EMPTY", "ABORTED", "FAILED")
VOLTAGE_FUNCTIONS: tuple[str, ...] = ("VOLT:DC", "VOLT:AC", "RES", "FRES", "TEMP")
CURRENT_FUNCTIONS: tuple[str, ...] = ("CURR:DC", "CURR:AC")
AC_FUNCTIONS: tuple[str, ...] = ("VOLT:AC", "CURR:AC")
#######################################################################################
TEMPERATURE_SENSORS: tuple[str, ...] = ("TC", "RTD", "TRTD", "FRTD", "THER")
THERMOCOUPLE_TYPES: tuple[str, ...] = ("B", "E", "J", "K", "N", "R", "S", "T")
#######################################################################################
MAX_SCAN_COUNT = 100_000_000
NO_SCANNER_CARD_ERROR = 1151
#######################################################################################
RANGE_V   = 0.1    # V
SHUNT_OHM = 0.1    # ohm
AUTOZERO  = False  # on/off, no unit
#######################################################################################
BUFFER = "defbuffer1"  # instrument buffer name, no unit
#######################################################################################
BYTES_PER_READING  = 16      # bytes
MAX_FETCH_READINGS = 20_000  # readings
#######################################################################################
POLL_SLEEP_S     = 0.01  # s
START_GRACE_S    = 0.5   # s
PROGRESS_EVERY_S = 10.0  # s
#######################################################################################
OVERFLOW_LEVEL = 9.0e37  # V
#######################################################################################
CONNECT_ATTEMPTS       = 5       # tries
CONNECT_RETRY_S        = 2.0     # s
OPEN_TIMEOUT_MS        = 5_000   # ms
MEASUREMENT_TIMEOUT_MS = 30_000  # ms
#######################################################################################
DURATION_S = 600  # s
RATE_HZ    = 100  # Hz (readings/s)
#######################################################################################
NPLC    = 0.1    # PLC (power line cycles, unitless ratio)
COUNT   = 1_000  # readings
LINE_HZ = 50     # Hz
#######################################################################################
LINE_FREQUENCIES_HZ: tuple[int, ...] = (50, 60, 400)                        # Hz
VOLTAGE_RANGES_V: tuple[float, ...] = (0.1, 1.0, 10.0, 100.0, 1_000.0)      # V
#######################################################################################
MIN_DURATION_S = 500e-9     # s
MAX_DURATION_S = 100_000.0  # s
#######################################################################################
MIN_NPLC = 0.0005  # PLC
MAX_NPLC = 15.0    # PLC
#######################################################################################
MIN_TRIGGER_DELAY_S = 167e-9    # s
MAX_TRIGGER_DELAY_S = 10_000.0  # s
#######################################################################################
TIME_WINDOWS_S: tuple[int, ...] = (1, 2, 5, 10, 30, 60)  # s
TIME_WINDOW_S = 5                                        # s
DISPLAY_REFRESH_MS = 200                                 # ms
#######################################################################################
