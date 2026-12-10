# How These Fit Together

Nothing downstream hard-codes a range, a timeout, or a channel, so tuning a capture means editing this file only.

## Wiring

- The channel map says which physical point each label means.
- Every other layer reads it - the Qt form and the CLI both build their channel choices from it - so a wiring change only edits this one dict.

## Measurement

- The voltage range is the smallest DCV range the instrument offers, chosen so a 0.1 ohm shunt yields a 1 A full scale that matches the expected load.
- The shunt is the physical resistor on the power rail; every current in the app is voltage / shunt, so changing it rescales the whole capture.
- Autozero is off on purpose: it adds a second conversion per reading and roughly halves the achievable sample rate.

## Buffer and Streaming

- The buffer names the instrument-side ring the trigger model writes into; the streamer never reads it directly, only asks for the positions it has not saved yet.
- Bytes-per-reading is one float64 reading plus one float64 relative timestamp; multiplied by the fetch cap it bounds how much SCPI response fits in one call.
- The fetch cap is the largest block per `TRACe:DATA?` call, about 320 kB; larger blocks reduce round trips but raise peak memory and the risk of hitting the SCPI response cap.
- Poll sleep controls the pause between polls; the streamer only sleeps when it has drained everything available, so a burst of new readings is copied without pausing between them.
- Start grace exists because the instrument refreshes its trigger state about every 100 ms, so an IDLE seen right after INIT is stale; 0.5 s gives five refresh intervals of margin before that state is trusted.
- Progress cadence sets the log rate: long enough not to flood the console, short enough to notice a stalled run.
- The overflow level is the DAQ6510's out-of-range marker; any voltage at or beyond it (the instrument emits 9.9e37) is stored as NaN rather than converted, so a range overrun stays visible in the CSV instead of silently producing a bogus current.

## Connection

- Connect attempts and the retry delay govern the discovery and open loop: five tries per backend with a two-second pause gives roughly ten seconds of patience for a device that is enumerating or rebooting.
- The retry pause matters because a USB device that just plugged in often takes a second to appear, so an immediate retry would miss it.
- The open timeout bounds the open call itself, so a device that is busy or missing fails fast instead of hanging the UI or CLI.
- The measurement timeout bounds any single SCPI exchange after the session is open, and must be large enough to cover one full fetch at the fetch cap.

## Acquisition Defaults

- These six values seed the form on first launch; they are chosen to be safe on a bench setup, not necessarily fastest.
- The default channel is the load that matters when nothing has been configured yet.
- The default duration is ten minutes: long enough to see thermal drift, short enough not to surprise a new user.
- The default rate is 100 readings/s, safe at NPLC 0.1 on 50 Hz mains; higher would need a shorter integration and lose rejection of mains noise.
- The default NPLC is 0.1, leaving margin under the default rate; pushing to 1 NPLC would cap the rate near 50 Hz on 50 Hz mains.
- The default count is 1 000, a short smoke-test length when count mode is selected.
- The default line frequency is a preview only; the driver replaces it with the real measured value as soon as the session opens.

## Limits

- These are the ranges the DAQ6510 accepts; the settings validator reads them, so a value outside them is rejected before a session opens.
- The mains frequencies are what NPLC can be referenced to; the NPLC cap depends on which one the instrument reports.
- The voltage ranges are the DCV ranges the instrument exposes, with the default range as the smallest member.
- Duration bounds are 500 ns to 100 000 s (about 27.8 hours); outside this span the firmware rejects the configuration.
- NPLC bounds are 0.0005 s at the fast end (below which the instrument rounds up) and 15 s at 60 Hz - 12 s at 50/400 Hz, so validation checks both bounds.
- Trigger delay bounds are 167 ns at the firmware's 1/6 MHz timing base up to 10 000 s, beyond which the delay is refused.

## Display

- The windows, default window, and refresh rate govern only the live plot; they never affect what the instrument does or what lands in the CSV.
- The streamer retains the widest window so any narrower view is a slice, not a re-read.
- The default window is five seconds, about one screen of readings at the default rate.
- The redraw cap keeps UI cost off the acquisition path; faster would burn CPU for motion the eye cannot follow.

## Coupling to Watch When Editing

- The range and shunt are chosen together; the pair defines the full-scale current, and changing one without the other rescales every reading in the CSV and in the summary.
- The default rate and NPLC are a pair; a shorter integration allows a higher rate but rejects mains noise less well, and the defaults are the compromise that holds at 50 Hz.
- The NPLC cap depends on the mains frequency: the cap is 15 at 60 Hz and 12 at 50/400 Hz, so validation must check both together.
- Connect attempts and the retry delay multiply; their product is the real patience window for a device that is still enumerating.
- The fetch cap and the measurement timeout are linked: a fetch at the cap has to complete inside one exchange timeout, or a slow link turns a normal poll into a failure.
