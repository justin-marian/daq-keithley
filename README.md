# Keithley DAQ6510 Current Oscilloscope

[![GitHub repository](https://img.shields.io/badge/GitHub-daq--keithley-181717?style=flat&logo=github&logoColor=white)](https://github.com/justin-marian/daq-keithley) [![Keithley DAQ6510](https://img.shields.io/badge/Keithley-DAQ6510-A52637?style=flat)](https://www.tek.com/en/products/keithley/digital-multimeter/keithley-daq6510) [![Safety warning](https://img.shields.io/badge/Safety-Warning-B45309?style=flat)](https://www.tek.com/en/manual/digital-multimeter/model-daq6510-data-acquisition-and-multimeter-system-quick-start-guide-keithley-daq6510)

Streams DC voltage across an external shunt, displays current in mA, and saves readings to CSV.

> [!WARNING]
> Before wiring, follow Keithley's safety precautions for the DAQ6510 and observe the ratings of the installed switching module. [DAQ6510 Quick Start Guide](https://www.tek.com/en/manual/digital-multimeter/model-daq6510-data-acquisition-and-multimeter-system-quick-start-guide-keithley-daq6510)

## Install on Windows

Use Python 3.12 or later and Git with SHA-256 support. Install a VISA backend for the instrument. [Keithley I/O Layer](https://www.tek.com/en/support/software/application/850c10)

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
uv run python . --ui
```

Select the mapped channel, confirm the shunt resistance, and choose **Start**.

For the standalone GUI, run `uv run python main/SMU_Keithley_DAQ6510.py --ui`.

## CLI

This example records 10 seconds on `CL30` at a requested rate of 100 readings/s.

```powershell
uv run python . --cli -ch CL30 -d 10 -s 100 -n 0.1 --no-show
```

For the standalone CLI, run `uv run python main/SMU_Keithley_DAQ6510.py --cli -ch CL30 -d 10 -s 100 -n 0.1 --no-show`.

| Option | Accepted values and defaults |
| --- | --- |
| `-ch`, `--channel` | `BUB` or `CL30` (default `CL30`). |
| `-d`, `--duration` | `0.0000005` to `100000` seconds (default `600`). |
| `-c`, `--count` | At least one reading. Overrides `--duration`. |
| `-s`, `--rate` | Positive requested readings per second (default `100`). |
| `-n`, `--nplc` | Required integration time in power-line cycles. `0.0005`-`15` at 60 Hz or `0.0005`-`12` at 50/400 Hz. |
| `--bub`, `--cl30` | Override the DAQ channel numbers (defaults `101` and `102`). |
| `--resource` | Explicit VISA address. By default, the instrument is discovered over USB. |
| `--no-plot` | Write CSV only. |
| `--no-show` | Save plot output without opening it. |
| `--debug` | Enable detailed SCPI and VISA logs. |
| `-h`, `--help` | Show CLI help. |

The GUI also accepts `--resource`.

## Official Keithley documentation

- [DAQ6510 Quick Start Guide](https://www.tek.com/en/manual/digital-multimeter/model-daq6510-data-acquisition-and-multimeter-system-quick-start-guide-keithley-daq6510)
- [DAQ6510 User's Manual](https://www.tek.com/en/keithley-switching-and-data-acquisition-systems/keithley-daq6510-manual/model-daq6510-data-8)
- [DAQ6510 Reference Manual](https://www.tek.com/en/sitewide-content/manuals/m/o/d/model-daq6510-data-acquisition-and-multimeter-system-reference-manual)
