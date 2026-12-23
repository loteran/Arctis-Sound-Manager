"""The explorer: random user-like actions on the bench, judged by G1 and G6.

``plan``     deterministic action generator (seed -> list of actions)
``model``    what ASM's settings say the graph should be
``g1``       graph integrity (pure, works on a ``pw-dump`` document)
``g6``       real sound: reference tone, level analysis, expectation (pure)
``audio``    the tone/record I/O (bench only)
``runner``   executes the actions, settles, judges, builds findings
"""
