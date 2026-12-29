"""yt_research — modular research engine (Phase A).

The original single-file Streamlit app (preserved as app_legacy.py) was
split into this package without changing its scoring behaviour:
api (YouTube Data API access), scoring (verbatim formulas), research
(pipeline), duration (format classification), profiles (channel
profiles), db (SQLite persistence), quota (daily quota guard).
"""

__version__ = "1.0.0-phase-a"
