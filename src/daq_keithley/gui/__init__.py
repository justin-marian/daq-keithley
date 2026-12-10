"""
Qt FrontEnd that renders live captures with DAQ6510 eqipement as a rolling trace.

The window is the second of two entry points to the acquisition pipeline:
  *  both UI and CLI build the same validated settings and hand them to the same worker,
  *  so the measurement behavior is identical regardless of how a capture was launched.

! The window only ever reads snapshots of the display state, never the instrument itself, 
! so the event loop stays responsive while a capture is streaming.
"""
