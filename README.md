# Keithley DAQ6510 Current Oscilloscope

[![GitHub repository](https://img.shields.io/badge/GitHub-daq--keithley-181717?style=flat&logo=github&logoColor=white)](https://github.com/justin-marian/daq-keithley) [![Keithley DAQ6510](https://img.shields.io/badge/Keithley-DAQ6510-A52637?style=flat)](https://www.tek.com/en/products/keithley/digital-multimeter/keithley-daq6510) [![Safety warning](https://img.shields.io/badge/Safety-Warning-B45309?style=flat)](https://www.tek.com/en/manual/digital-multimeter/model-daq6510-data-acquisition-and-multimeter-system-quick-start-guide-keithley-daq6510) [![Python](https://img.shields.io/badge/Python-3.12+-3776AB?style=flat&logo=python&logoColor=white)](https://www.python.org/) [![PyVISA](https://img.shields.io/badge/〰_PyVISA-Instrument_Control-0077B6?style=flat&labelColor=20232A)](https://pyvisa.readthedocs.io/)

Streams DC voltage across an external shunt, displays current in mA, and saves readings to CSV.

> [!WARNING]
> Before wiring, follow Keithley's safety precautions for the DAQ6510 and observe the ratings of the installed switching module. [DAQ6510 Quick Start Guide](https://www.tek.com/en/manual/digital-multimeter/model-daq6510-data-acquisition-and-multimeter-system-quick-start-guide-keithley-daq6510)

## Install on Windows

Use **Python $\gt$ 3.12** and Git with SHA-256 support. Install a VISA backend for the instrument. [Keithley I/O Layer](https://www.tek.com/en/support/software/application/850c10)

If `uv` is missing, install it with WinGet and reopen PowerShell.

```powershell
winget install --id=astral-sh.uv -e
```

```powershell
git clone https://github.com/justin-marian/daq-keithley.git
cd daq-keithley
uv sync
```

## GUI

```powershell
uv run python -m daq_keithley --gui
```

| Task | Steps |
| :-: | --- |
| Discover and configure channels | <ul><li>Open **Channels → Read HW** to discover inputs on the installed scanner cards.</li><li>Select an input to read its label, measurement function, range, NPLC, and applicable sensor settings.</li><li>Use **Review channel changes** to preview and confirm edits.</li><li>Use the **Scan** tab to replace the ordered scan list or change the scan count.</li></ul> |
| Start acquisition | <ul><li>Choose **Use for acquisition**.</li><li>Set the DAQ6510 to **REAR** terminals, confirm the shunt resistance, and choose **Start**.</li><li>The GUI applies its 1-channel DC settings and loads its timed trigger model. It preserves channel labels and other channels' measurement settings.</li></ul> |
| Save an `.ini` snapshot | <ul><li>Choose **Save INI snapshot** to export discovered inputs, scan metadata, and settings read for each visited input.</li><li>The default path is `src/daq_keithley/config/chs_config_daq6510.ini`. [Channel configuration](src/daq_keithley/config/chs_config_daq6510.ini)</li></ul> |
| Add channel notes | <ul><li>For inline notes, write between the triple quotes in `about_ch`. Indent each line, including the closing quotes.</li><li>For longer notes with left-aligned text, equations, or tables, point `details_ch` to a Markdown or LaTeX file.</li><li>Use a path relative to the INI or an absolute path.</li><li>Refreshing the INI preserves the notes and the linked file reference.</li></ul> |

For the standalone GUI, run `uv run python src/daq_keithley/main/SMU_Keithley_DAQ6510.py --gui`.

## CLI

This example records 10 seconds on scanner input 102 at a requested rate of 100 readings/s. Use your actual input address or its stored hardware label.

```powershell
uv run python -m daq_keithley --cli -ch 102 -d 10 -s 100 -n 0.1 --no-show
```

For the standalone CLI, run `uv run python src/daq_keithley/main/SMU_Keithley_DAQ6510.py --cli -ch 102 -d 10 -s 100 -n 0.1 --no-show`.

| Option | Accepted values and defaults |
| --- | --- |
| `-ch`, `--channel` | Required scanner input address or label from the INI or instrument. |
| `-d`, `--duration` | `0.0000005` to `100000` seconds (default `600`). |
| `-c`, `--count` | At least one reading. Overrides `--duration`. |
| `-s`, `--rate` | Positive requested readings per second (default `100`). |
| `-n`, `--nplc` | Override the channel integration time in power-line cycles. `0.0005`–`15` at 60 Hz or `0.0005`–`12` at 50/400 Hz. |
| `--resource` | Explicit VISA address. By default, the instrument is discovered over USB. |
| `--no-plot` | Write CSV only. |
| `--no-show` | Save plot output without opening it. |
| `--debug` | Enable detailed SCPI and VISA logs. |
| `-h`, `--help` | Show CLI help. |

The GUI also accepts `--resource`.

## Channel startup settings and peaks

Both modes read `src/daq_keithley/config/chs_config_daq6510.ini`. Select an INI channel in the GUI or pass its address or label to the CLI. The instrument still verifies the physical input before a run. Edit `range_value`, `nplc`, `autozero`, `autorange`, `shunt_ohm`, `rate_hz`, and `duration_s` for each DC-voltage channel. Set `samples_count` to capture a fixed number of readings. Missing fields use the application defaults in `constants.py`. Explicit CLI timing options take precedence. Instrument identity, relay state, scan and buffer metadata remain readback information.

The CSV keeps numeric readings in `current_ma` and marks detected peaks in `peak_current_ma` with a leading `*`, such as `*120.000000`. A peak is a reading strictly higher than both adjacent valid readings. Gaps and out-of-order timestamps break the comparison. Red circles mark peaks on the plots, with counts below the trace.

## Official Keithley documentation

- [DAQ6510 Quick Start Guide](https://www.tek.com/en/manual/digital-multimeter/model-daq6510-data-acquisition-and-multimeter-system-quick-start-guide-keithley-daq6510)
- [DAQ6510 User's Manual](https://www.tek.com/en/keithley-switching-and-data-acquisition-systems/keithley-daq6510-manual/model-daq6510-data-8)
- [DAQ6510 Reference Manual](https://www.tek.com/en/sitewide-content/manuals/m/o/d/model-daq6510-data-acquisition-and-multimeter-system-reference-manual)
