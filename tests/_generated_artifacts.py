"""The recorded shard durations, which a literal token scan must not read as a source reference.

The file records every test file of the suite, so it necessarily spells every token a
whole-tree scan hunts for, including the ones those very tests assert are retired and the
anchors whose prose they peg. A re-recording therefore reds the detectors against their
own recording.

Exactly this one machine-generated file is exempt. The rest of ``ci/`` and ``dev/`` stays
scanned: a detector that stops reading a directory because one file in it is noisy is a
worse detector.
"""

from teatree.quality.durations_file import DURATIONS_PATH

#: The canonical path, spelled the way the scans spell theirs. Derived rather than
#: repeated so a move of the cassette cannot silently un-exempt it.
DURATIONS_CASSETTE = DURATIONS_PATH.as_posix()
