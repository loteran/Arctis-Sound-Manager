"""Passive observers for the ASM behaviour oracle.

Nothing in this package starts, stops, restarts or changes anything: it only
reads (``pw-dump --monitor``, /proc, inotify or mtime scans, log tails,
``dbus-monitor``). It never assumes it runs inside the bench: everything it needs
to know about the system under observation comes from a :class:`Target`.
Anything that acts on the system lives in ``oracle/bench/``.
"""
