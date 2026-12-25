"""Connect approved handoffs to the worker who reads them and to what later landed.

`reader` gives a fresh worker the approved records. `corrections` turns a landed or reversed
outcome into one more handoff for the same approval. `report` says what was really used.
None of them approves, merges or decides about a build. The demonstration plays the operator.
"""
