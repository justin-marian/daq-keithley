"""
Measure off-supply current with a Keithley DAQ6510.

Setup and entry points
  Run ``uv sync`` from the project directory with Python 3.12 or later.
  The instrument also needs an available VISA backend such as NI-VISA.

  GUI: ``uv run python -m daq_keithley --gui``
  CLI: ``uv run python -m daq_keithley -ch 101 -d 600 -s 100 -n 0.1``
  Single file: ``uv run python src/daq_keithley/main/SMU_Keithley_DAQ6510.py --gui``

Acquisition and display
  The DAQ6510 measures DC voltage across a shunt. The software converts that
  voltage to milliamps. SimpleLoop acquires a fixed reading count and
  DurationLoop acquires for a configured time. Both use the instrument clock
  and record elapsed time with each voltage sample in defbuffer1.

  A worker polls the trigger state and the buffer write position, copies
  completed readings in binary blocks, and flushes each block to CSV. Reading
  a block leaves the instrument buffer intact. The GUI draws a bounded time
  window from worker snapshots and can display statistics for the window or
  the entire run. Pausing the display does not pause acquisition.

Timing (read this if the rate is not what you expect):
  Requested interval = 1 / rate
  Aperture           = NPLC / line frequency      (50 Hz mains: 1 NPLC = 20 ms, 0.1 NPLC = 2 ms)
  Trigger delay      = max(0, interval - aperture)

  A reading cannot be shorter than its aperture. On a 50 Hz line NPLC 1 therefore limits the
  instrument to 50 readings/s no matter what -s says. For 100 readings/s use NPLC <= 0.5
  (0.1 is a good compromise). The script checks this after connecting and tells you.
  Instrument overhead adds a few tens of microseconds per reading, so the achieved rate is
  slightly below the request; the final summary reports the real rate from the instrument's own
  timestamps and suggests a corrected -s value if you need to hit the rate exactly.

Default measurement settings:
  Voltage range : 0.1 V (the DAQ6510 smallest DCV range; 0.01 was silently rounded up to this)
                  0.1 V on a 0.1 Ohm shunt = 1 A full scale (+20 % out-of-range)
  Shunt resistor: 0.1 Ohm
  Autozero      : OFF  (autozero doubles the conversion time)
  Auto delay    : OFF

Buffer behaviour:
  defbuffer1 is made as large as the instrument allows (up to ~6 million readings, about 16 hours
  at 100 Hz) and runs in continuous (circular) mode. Slots are numbered 1..capacity.
  The stream thread tracks the instrument write head (TRACe:ACTual:END?) and its own read pointer.
  The streamer reports overwritten readings it can identify from successive write positions.
  Timestamp gaps help flag loss the position alone cannot resolve. A logical reading number
  maps to its physical slot using slot = ((seq - 1) mod capacity) + 1.

Connection (VI_ERROR_RSRC_NFOUND):
  One single VISA ResourceManager is used for discovery and for opening (the old script closed
  the manager after discovery and created a second one). Discovery is retried, a pyvisa-py
  fallback is tried, and --resource lets you give the exact VISA string. On failure a checklist
  of the usual causes is printed together with every resource that VISA could see.

Output:
  The CSV contains elapsed_s, voltage_V, and current_ma. Elapsed time is the
  instrument's relative timestamp. Invalid or out-of-range current is stored
  as nan. The CLI plot can reduce the displayed point count while retaining
  extrema. The GUI can export the current waveform view directly as a PNG.

References:
  Keithley Instruments, DAQ6510 Data Acquisition and Multimeter System Reference Manual,
  DAQ6510-901-01 Rev. C, June 2024.
    2-16...2-17     USB communication and VISA resource string
    12-57...12-58   FORMat:BORDer (default SWAPped = little endian), FORMat[:DATA] REAL (#0 block)
    12-143          NPLC limits; 1 PLC = 20 ms at 50 Hz / 400 Hz, 16.67 ms at 60 Hz
    12-149          RANGe[:UPPer]; DCV ranges are 100 mV, 1 V, 10 V, 100 V, 1000 V
    12-224          SYSTem:LFRequency?
    12-229...12-231 TRACe:ACTual?, TRACe:ACTual:END?
    12-237...12-239 TRACe:DATA? (READing, RELative elements)
    12-240          TRACe:FILL:MODE
    12-248          TRACe:POINts (0 = largest possible)
    12-323          TRIGger:LOAD "DurationLoop"
    12-334          TRIGger:STATe? (instrument refreshes the state every 100 ms)

  Tektronix / Keithley, DAQ6510 Datasheet 1KW-61317-3.
    p.21  Typical rates: 0.1 NPLC ~ 490 readings/s into buffer at 50 Hz, 1 NPLC ~ 48 readings/s
    p.22  USB binary transfer 272,000 readings/s with relative timestamp
"""
