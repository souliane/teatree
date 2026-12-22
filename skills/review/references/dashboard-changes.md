# Dashboard changes — the checklist

The dashboard is one object-component library under `src/teatree/dash/templates/dash/components/`, composed of the ac-ui tags, held by two pins, one prek hook and one browser lane. A dashboard change passes review only when each row below holds; a failing row is a blocking finding that names the file and line.

| Row | What to read | Fails when |
| --- | --- | --- |
| One component per object | `dash/components.py` (`COMPONENTS`) and `tests/teatree_dash/test_one_component_per_object.py` | A page or section reads a field of a loop, ticket, attempt, session, finding, preset, setting, skill, MR, admin card or mode outside that object's component, or a second template declares `data-object` for it. The one exception is the Schedule page's preset matrix, whose rows `dash/loop_matrix_rows.py` builds for `ac_table rows=` |
| Shared markup from ac-ui | the same pin (`ac_ui.testing.raw_component_markup`) | A template writes `class="btn`, `class="badge`, `<table`, `<dialog` or other markup an ac-ui tag owns; a generic piece is written into the page instead of being asked of ac-ui; a status is shown with no word |
| One home per object | `ObjectComponent.home` and `tests/teatree_dash/views/test_object_homes.py` | A variant listed in `full` is drawn on a page other than the home |
| Brand only | the `ac-ui-check` hook (ac-ui's own, pinned in `.pre-commit-config.yaml`) | A colour literal outside `dash/css/brand.css`, or a rule re-styling an ac-ui class; a `data-ui-local` element it reports is not yet asked of ac-ui |
| No red outside the severity rule | ac-ui's tone words (`ac_ui.components.tone_of`, each component's `tone=`) | A new tone word, or a status painted danger by a template instead of through the badge's tone |
| Long labels never break a layout | `e2e/dash/test_layout.py`, the `dash-e2e` job | The job is red, was skipped, or a new field is missing from `seed_layout` with a 200-character title, a 120-character branch or an 80-character unbroken identifier |
| Query budgets unchanged | `tests/teatree_dash/views/test_page_query_pins.py` | A pin was raised to make the page green |

Run the browser lane locally with `uv run pytest e2e/dash --ds=e2e.dash.settings -n0 -p no:randomly -p no:cacheprovider`; set `E2E_CHROMIUM_EXECUTABLE` where Playwright has no browser build for the host.
