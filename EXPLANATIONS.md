# SCPI Keithley DAQ6510 Oscilloscope

---

## Contents

- [SCPI Keithley DAQ6510 Oscilloscope](#scpi-keithley-daq6510-oscilloscope)
  - [Contents](#contents)
  - [1. Discover and configure channels](#1-discover-and-configure-channels)
  - [2. Watch and record current](#2-watch-and-record-current)
  - [3. Find peaks and review the data](#3-find-peaks-and-review-the-data)
  - [4. Save a reusable setup](#4-save-a-reusable-setup)

## 1. Discover and configure channels

1. Open **Channels**, then choose **Read HW**. Leave the VISA address blank for automatic discovery, or enter an explicit resource address.
2. Select an input by address or label. You can label an unnamed input and choose a measurement function supported by its scanner card.
   - **Voltage or current**: DC or AC, depending on the input. Direct current measurement requires a current-capable channel. [Module capability queries, section 6-4](https://download.tek.com/manual/DAQ6510-901-01_A_April_2018_Ref_DAQ6510-901-01A.pdf#page=204)
   - **Direct DC-current ranges**: 10 uA, 100 uA, 1 mA, 10 mA, 100 mA, 1 A, and 3 A. [DC current specification, page 4](https://download.tek.com/document/SPEC-DAQ6510B_May_2023.pdf#page=4)
   - **Direct AC-current ranges**: 100 uA, 1 mA, 10 mA, 100 mA, 1 A, and 3 A. Keithley specifies the 100 uA AC range for the front-panel inputs only. [AC current specification, page 8](https://download.tek.com/document/SPEC-DAQ6510B_May_2023.pdf#page=8)
   - **Scanner card limits**: Check the card model for its available input types, switching limits, and cold-junction compensation support. [DAQ6510 switch card comparison, page 2](https://download.tek.com/document/1KW-73894-0_Switch_Card_Selector_Guide_060822.pdf#page=2)
   - **Resistance**: two-wire or four-wire.
   - **Temperature**: thermocouple, two-wire RTD, three-wire RTD, four-wire RTD, or thermistor.
   - **Thermocouple type**: B, E, J, K, N, R, S, or T. Each letter corresponds to a different voltage-to-temperature relationship. *Match the type printed on the probe or listed in its datasheet.* For example, choose **K** for a Type K probe. [Keithley reference manual, Temperature transducer types](https://download.tek.com/manual/DAQ6510-901-01_A_April_2018_Ref_DAQ6510-901-01A.pdf#page=159)
3. Choose a manual range or set autorange to **On**, **Off**, or **Keep hardware setting**. For integrating measurements, enter the NPLC value. AC channels show detector bandwidth.
4. Choose **Review channel changes** to preview the edits. After applying them, check the settings read back from the instrument.
5. To set up a scan, open **Scan** and enter the channel addresses or ranges in the order you want. Use a positive scan count for a fixed number of passes or `0` for continuous scanning.
   - **Temperature scan**: Set the selected inputs to **Temperature**, choose the matching sensor and thermocouple type, and check the instrument's reference junction setting. Keithley walks through a Type K scan on a 7700 module with internal cold-junction compensation. [Temperature scan walkthrough, section 5-3](https://download.tek.com/manual/DAQ6510-900-01B_Aug_2019_User.pdf#page=59), [SCPI temperature scan example, section 5-5](https://download.tek.com/manual/DAQ6510-900-01B_Aug_2019_User.pdf#page=61)

## 2. Watch and record current

1. Select the DC-voltage input connected across the shunt and enter the measured shunt resistance in ohms.
2. Choose the settings for the capture.
   - **DC voltage range**: 0.1, 1, 10, 100, or 1,000 V. For shunt measurements, divide the selected voltage range by the measured shunt resistance to get the nominal current span. For example, 0.1 V across 0.1 ohm gives a nominal full scale of 1 A. [DC voltage specification, page 2](https://download.tek.com/document/SPEC-DAQ6510B_May_2023.pdf#page=2)
   - **Acquisition mode**: **DurationLoop** stops after a set time. **SimpleLoop** stops after a set number of readings.
   - **Sample rate**: enter a positive rate in readings per second.
   - **Integration (NPLC)**: 0.0005 to 15 power-line cycles at 60 Hz, or 0.0005 to 12 at 50 or 400 Hz. At 50 Hz, 0.1 NPLC integrates for 2 ms. The integration time helps determine how quickly the instrument can take readings. [NPLC command and limits, section 13-111](https://download.tek.com/manual/DAQ6510-901-01_A_April_2018_Ref_DAQ6510-901-01A.pdf#page=473)
   - **Line frequency preview**: 50, 60, or 400 Hz. The instrument reports the actual frequency when the capture starts.
   - **Autozero and autorange**: each can be turned on or off in the local channel profile.
3. Start the capture. Use **Record** to save readings to CSV.
   - **Time window**: 1, 2, 5, 10, 30, or 60 seconds.
   - **Statistics**: choose **Visible window** or **Full acquisition** for current, minimum, average, and maximum.
   - **Pause** freezes the display while acquisition continues. **Stop** ends the run.
4. For repeat captures, use the CLI.
   - Select an address or label with `--channel`. Override timing with `--rate` and `--nplc`.
   - Use `--duration` or `--count` to end the capture. When both are given, count takes precedence.
   - Use `--resource` for an explicit VISA address, `--debug` for detailed logs, or `--help` for the full options.

## 3. Find peaks and review the data

1. :mag: Look for red circles on the waveform. The footer shows how many peaks are visible and how many were found in the full capture.
   - A reading counts as a peak when it exceeds both neighbors. Invalid readings and gaps break that comparison.
2. Export a CSV to inspect elapsed time, voltage, and current. Peak rows have a leading `*` in `peak_current_ma`.
   - Use the timestamps to check whether the sample spacing was fast enough to characterize a short pulse.
3. Use **Save PNG** to export the GUI view or the CLI plot to zoom into the capture.
   - Use `--no-show` to save the CLI plot without opening it, or `--no-plot` to export CSV only.

## 4. Save a reusable setup

1. Choose **Save INI snapshot** to save discovered inputs, channel settings, and scan information.
2. Add local channel labels and wiring notes. Write short notes in the INI or link to a Markdown file.
3. See the [example snapshot](src/daq_keithley/config/chs_config_daq6510.example.ini) for fictional DC-voltage, AC-voltage, and thermocouple setups.
