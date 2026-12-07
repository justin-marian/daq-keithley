# Keithley DAQ6510 Current Oscilloscope

The oscilloscope plots DC current measured across a shunt on a mapped DAQ6510 channel. The GUI and command line share the instrument driver, acquisition setup, buffer streamer, and current conversion.

## Run on Windows

From the project directory, use uv with Python 3.12 or later to install the dependencies and start the GUI. The DAQ6510 also needs a VISA backend such as NI-VISA or the Keithley I/O Layer.

```powershell
uv sync
uv run python . --ui
```

USB auto-detection is the default. To specify a known VISA address, pass `--resource` after `--ui`.

```powershell
uv run python . --ui --resource "TCPIP0::<instrument-ip>::inst0::INSTR"
```

The single-file version in `main/SMU_Keithley_DAQ6510.py` includes the GUI and CLI. It uses the same Python dependencies and can run from a separate directory.

```powershell
uv run python main/SMU_Keithley_DAQ6510.py --ui
uv run python main/SMU_Keithley_DAQ6510.py -ch CL30 -d 10 -s 100 -n 0.1 --no-show
```

## Acquire a measurement

1. Select the mapped channel and open **Show settings** to review the requested rate, NPLC, physical shunt resistance, and DC voltage range. The line frequency selector drives the idle timing preview. During acquisition, the driver reads the line frequency and aperture from the instrument.
2. Choose **DurationLoop** for a time limit or **SimpleLoop** for a reading count. With a fixed count, the requested duration is the count divided by the requested sample rate. The measured duration can differ because of the instrument's integration time and overhead.
3. Use **Start** to acquire to a temporary CSV. Use **Record** before the run to stream directly to a chosen CSV. If you select **Record** during a run started with **Start**, the application saves the entire run to that destination when acquisition ends.
4. **Pause** freezes the display and statistics while the instrument and CSV writer continue. **Resume** shows the newest readings. **Stop** ends acquisition and lets the streamer save data already in the instrument buffer.
5. **Export CSV** saves the capture after it ends. **Save PNG** saves the displayed waveform, including its selected time window.

The waveform, nominal current range, and statistics show milliamps. In the waveform, time zero is the newest instrument timestamp. **Visible window** uses readings in the plotted time span. **Full acquisition** uses all valid readings in the capture. Invalid and over-range readings are flagged and excluded from current statistics. The CSV keeps `elapsed_s`, `voltage_V`, and `current_ma` in the instrument's relative time, using `nan` for invalid current.

## Source layout

| File | Responsibility |
| --- | --- |
| `constants.py` | Channel mapping, acquisition defaults and display intervals |
| `connection.py`, `instrument.py` | VISA lifecycle, instrument configuration and timing helpers |
| `streamer.py`, `plotting.py` | Buffer draining, CSV output, shared statistics and plotting |
| `ui/settings.py`, `ui/config.py` | Read the active form controls and validate a typed Pydantic settings model for preview and acquisition |
| `ui/acquisition.py`, `ui/controller.py` | Run VISA off the Qt thread, publish snapshots and handle recording and controls |
| `ui/window.py`, `ui/metrics.py`, `ui/waveform.py` | Compose the window, show calculations and draw current samples |
| `ui/theme.py`, `ui/widgets.py` | Set the console colors and style the native Qt controls |

Edit the modular files first and keep the corresponding sections of the standalone script in sync.

Qt validates whether each visible numeric editor contains a usable value. The Pydantic model validates the resulting settings together and freezes them before they reach the worker. The preview can use the DAQ6510's reported line frequency during a run while the worker keeps the original form settings. [Pydantic model documentation](https://docs.pydantic.dev/latest/concepts/models/)

The main window contains a scroll area and one page widget. The outer layout makes the scroll area fill the window. The inner page layout owns the margins and organizes the configuration, waveform, actions, and metrics into a vertical stack. The controller connects those widgets only after the window has created them.

The warm gray console and red accents draw on Keithley's instrument and branding. The oscilloscope uses amber for the waveform. [DAQ6510 Quick Start Guide](https://download.tek.com/manual/DAQ6510-903-01A_QSG.pdf#page=1)
