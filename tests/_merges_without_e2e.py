"""An instance that merges without the e2e judgement, for a test whose subject is another merge or ship gate."""

import os
from contextlib import AbstractContextManager
from unittest.mock import patch

from teatree.deployment_mode import ALL_LISTED, parse_listed
from teatree.personal_actions import PERSONAL_ACTIONS_SETTING, RiskyAction


def merging_without_e2e() -> AbstractContextManager[dict[str, str]]:
    active = parse_listed(PERSONAL_ACTIONS_SETTING, RiskyAction)
    allowed = ALL_LISTED if active is None else ",".join(sorted(active | {RiskyAction.MERGE_WITHOUT_E2E}))
    return patch.dict(os.environ, {PERSONAL_ACTIONS_SETTING: allowed})
