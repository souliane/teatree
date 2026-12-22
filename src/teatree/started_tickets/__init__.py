"""Every started ticket is either working, waiting with a reason, or chased.

The sweep replaces core's ``redispatch_stuck_tickets`` in the recovery chain: an idle ticket gets
its next phase, a halted phase goes back to coding on its plan twice with its failure as input and then is put to the
owner with a default and a deadline, and intake holds while any started ticket has no reason.
"""
