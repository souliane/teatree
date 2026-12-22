"""Pure rules shared across loops — extracted so one implementation serves many.

The directive loop's signal guards, score read, and the anti-Goodhart
:func:`~teatree.loops.shared.regression.no_collateral_regression` fold live here, so every
caller gates and measures a change the same way.
"""
