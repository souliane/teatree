# The dashboard

The dashboard is where people meet the factory: you answer its questions, tell the coordinator what to do, and see what
is running.

![The inbox: two questions, each with its reason, what is known, and a recommended answer](pictures/inbox.png)

- **Inbox** holds the questions that wait for you. Each says why it is asked and what is known, and offers its answers as
  buttons, the recommended one first. You can answer in your own words instead. Below them, an admin writes to the
  coordinator.
- **Board** shows the pull requests and the tickets, each in the column of its state.
- **Live** shows which agents are working now, what waits and what finished.
- **Health** shows what is broken and what the last deploys did.
- **More** holds the loops, their schedule, the sessions, the settings and your own secrets, among others.

Not everybody sees everything: a colleague's inbox has only the questions about tickets they asked for.

`/admin/` is the other half, for looking a record up. It is the Django admin with every `teatree.core` model;
`src/teatree/core/admin.py` registers a new model read-only by itself, so adding one needs no admin edit.

## Components

Every `/dash/` page is built from the ac-ui tags (the `ac_ui` package) and the object components in `src/teatree/dash/templates/dash/components/`; each kind of object has one template, composed of ac-ui tags, and one home page. A second page shows a compact variant or a link to the home.

| Object | Component | Home |
| --- | --- | --- |
| Loop | `loop_row` | Loops |
| Ticket | `ticket` | Board lifecycle |
| Attempt or queued task | `attempt_row` | Live |
| Session | `session_row` | Sessions |
| Finding | `finding_row` | Health |
| Preset | `preset_row` | Schedule |
| Setting | `setting_row` | Settings |
| Skill | `skill_row` | Skills |
| Merge request | `mr` | Board |
| Admin card | `admin_card` | Requests |
| Mode | `mode` | Loops |

Layout comes from ac-ui: `ac_app_shell`, `ac_page_head`, `ac_section`, `ac_badge`, `ac_table` and `ac_cell`, `ac_board`, `ac_dialog`, `ac_tabs`, `ac_walker`, `ac_poll` and the rest. Forms are `ac_form`, and a button that posts one choice is `ac_button post=` with its `hidden_<name>=` fields. The Schedule page's preset matrix is the one table drawn from rows: `teatree.dash.loop_matrix_rows` builds a row per loop or colleague action for `ac_table rows=`, so its thousands of toggles render in one pass. teatree keeps two stylesheets of its own, `layout.css` and `brand.css` ([below](#how-a-page-is-built)). The registry is `teatree.dash.components.COMPONENTS`, and the component pin, the `ac-ui-check` hook and the `dash-e2e` layout job are described in [the configuration appendix](blueprint/configuration.md#detail-9ca1728e22da).

The Inbox page lists the owner cards the signed-in person may answer, oldest first, each with its earlier answers and reopenings, and takes the answer as a choice or in words. It lists through the same function as the MCP `question_inbox` tool (`card_authority.answerable_cards`) and settles a card through the same answer path as a chat reply: typed words through `owner_card_answer.answer_card_as_person`, as the MCP `question_answer` tool does, and a button through `owner_card_answer.choose_card_option_as_person`, which counts as the person's own tap. A colleague sees only the cards of tickets they asked for and an admin sees every card, action cards included, which take only a button. The inbox needs no chat: a chat transport, when one is set up, only mirrors the card.

Below the cards an admin also talks to the coordinator (`/dash/conversations/`). A message written there is an inbound message of the dashboard channel, so the answer cycle routes it to the coordinator as it routes a chat message, and the coordinator's answer comes back in the same thread. It works with no chat connector configured: `messaging_for_channel` (`core/owner_dm/dashboard_channel.py`) gives the dashboard channel its own backend, which keeps what the factory says as `DashboardPost` rows.

The Sessions page and the "Working now" list on Live show a warning when a session read fails. What waits and what finished on Live
continue to render when their reads succeed.

The dashboard has no Terminal panel: the top-bar button that launched a browser terminal was removed, and nothing in the dashboard opens a shell.

The Health page lists each connector an overlay checks before its loops run, with the refusal its last check recorded, and each forge repository and event type that reached the factory within the replay window (`REPLAY_WINDOW`), marked webhook when a delivery of that type proved the webhook and polling otherwise.
It also lists the last five deploys that drained a generation: how many minutes that generation took no new work, from the drain request to its retirement (or until now while it drains), and how many runs the drain cut, counted from the attempts parked with the deploy checkpoint reason.

## How a page is built

- **Frame.** A page extends `dash/base.html`. The top bar holds five places (Inbox, Board, Live, Health, More), on a phone
  as a bar at the bottom; a page joins one in `NAV_PLACES` (`src/teatree/dash/views/base.py`), and the pages of a place are
  listed under the bar.
- **Head.** `ac_page_head` with the finding as its title: "4 agents are working", "2 things need attention". A title that
  changes stands inside the polled part. A page has one `h1`.
- **Parts.** `ac_section` for each part, `ac_poll` around what renews itself, `ac_board` for columns, `ac_table` only for
  figures that are compared. Everything else is a list of rows.
- **Rows.** `<ul class="dash-list" data-ui-local="row-list">` with one `<li>` per thing: `dash-list-main` holds its title in
  bold and one `dash-note` line, the badge or button stands on the right. On a phone they stand under each other.
- **On demand.** `<details class="dash-details">` holds what a person rarely needs: forms, names from the code, models,
  tokens. A loop's row is itself the fold (`dash-loop`). An open fold and what is typed in it survive the poll.
- **Settings.** `setting_row.html` draws every setting: its words and what TeaTree ships on the left, its field on the right,
  under each other on a phone. Leaving the field saves it, and the answer is that one row again.
- **Conversations.** `dash-bubble` holds what a person or an agent said, in the inbox and on the page of a session.
- **Layout.** `src/teatree/dash/static/dash/css/layout.css` says where things sit: `dash-stack` (under each other), `dash-row`
  (beside each other, wrapping), `dash-flow`, `dash-facts` (label over value). It holds no colour and restyles no ac-ui class.
  A part ac-ui has no component for is marked `data-ui-local` in the template and `ac-ui-local` in the stylesheet.
- **Colours and fonts.** Only in `src/teatree/dash/static/dash/css/brand.css`: teal for what can be pressed, leaf green for
  what is open or counted, both from the logo, one hue per state, always beside its word, and IBM Plex for the text.
  `/admin/` loads the same file after ac-ui's admin skin, so both look alike. The mark and the icons are cut from
  `docs/logo.jpg`.
- **Written text.** What a person or an agent wrote goes through the `written_text` filter, which draws links, code, lists and
  bold words and escapes the rest. Times go through `when`, `ago` and `due`.

Words:

- Say what a person needs to know and what to do next, in sentence case. A button says what happens.
- A name from the code stands behind a fold. Its words have one home: `teatree.loops.plain_words` for loops and presets,
  `teatree.core.modelkit.phase_words` for what an agent does, `ticket_state_label` for a ticket's state.
- "On" and "Off", never "enabled"; "waits", never "pending"; a state that is off says who or what switched it off.
- An empty part says what will stand there, or is left out. No row of dashes.

Look at the page with made-up shop data before it is done: `e2e/dash/serve.py` serves `e2e/dash/showcase.py`. The browser
tests in `e2e/dash/` measure every page at 375 and 1440 pixels.

## Labels and board columns

The forge labels the factory reads or writes, and the board columns a ticket is drawn in. A write with a label outside the shipped allowlist (`src/teatree/seam_default/overlay_settings.py::FORGE_WRITE_LABEL_ALLOWLIST`) is refused; an instance may list more. Two labels come from settings, shown here with their shipped default: `standing_start_label` and `umbrella_issue_labels`. `tests/conformance/test_labels_and_board_page.py` fails when the code names, compares or writes a label this section does not list, when a label marked written is outside the allowlist, or when a column is missing.

| Label | Written | What it means |
| --- | --- | --- |
| `needs-triage` | yes | An issue the factory filed on its own judgement; it waits for an admin's triage and is not started. |
| `needs-info` | yes | Triage asked the reporter for more; the issue waits for an answer. |
| `nit` | yes | A small finding; it sorts after other work. |
| `enforcement-gap` | yes | A rule that was broken with no gate to catch it. |
| `dream-automation-gap` | no | Names, in a promoted lesson's brief, a recurring ask that could be automated. |
| `t3-human-only` | no | A person keeps this issue; intake never starts it. |
| `Factory::POC candidate` | no | The `standing_start_label` default: an admin's standing yes starts the issue with no start card. Only an admin adds it. |
| `epic`, `umbrella`, `tracking` | no | The `umbrella_issue_labels` default: an umbrella or epic parent that intake never claims. |
| `factory::<name>` | yes | The instance that works on the item, on a forge several instances share. Never written in stealth. |
| `factory::parked` | yes | A started ticket the instance set aside until an admin releases it. |
| `factory-smoke` | yes | The smoke ticket of a deploy. |

The board groups its columns, in lifecycle order:

| Group | Columns (ticket state) |
| --- | --- |
| Backlog | `not_started`, `scoped` |
| Building | `work_started`, `plan_recorded`, `coded`, `tested` |
| Reviewing | `self_reviewed`, `pr_opened`, `review_requested` |
| Landed | `merged`, `retro_recorded`, `delivered` |
| Hidden behind the board's toggle | `on_hold`, `ignored`, `review_delivered` |

A ticket with a live merge request is drawn in the column the forge shows, which may be later than its recorded state.

## Dashboard test plan

Choose the lowest level that can observe the failure. A change to the board can affect which tickets the server selects, which fields a viewer receives, or what happens to keyboard focus when a poll arrives. Each has a different test.

| What changes | Where to test it | What the test observes |
| --- | --- | --- |
| Data selection or query cost | Django tests in [the dashboard suite](https://github.com/souliane/teatree/tree/main/tests/teatree_dash) | Seed tickets in different states and assert column membership and pagination. For a query regression, grow the fixture and check the query count. |
| A page, partial, or write action | Django test client in [view tests](https://github.com/souliane/teatree/tree/main/tests/teatree_dash/views) and [role tests](https://github.com/souliane/teatree/blob/main/tests/teatree_dash/test_dashboard_roles.py) | Request the actual URL as the affected role. Check the response or fragment and the resulting database state, including a refused write. |
| Shared markup or styling | [Component ownership](https://github.com/souliane/teatree/blob/main/tests/teatree_dash/test_one_component_per_object.py) and the `ac-ui-check` hook (ac-ui's own, pinned in `.pre-commit-config.yaml`) | Check the templates and stylesheets across pages. Use a rendered page for questions about geometry or interaction. |
| Interaction, accessibility, or responsive layout | [Playwright dashboard suite](https://github.com/souliane/teatree/tree/main/e2e/dash) against Django’s live server | Drive the control in Chromium and assert the user-visible result. Existing cases cover focus while polling, a keyboard skip link, and overflow or overlapping text at phone and laptop widths. |

The tests under `tests/teatree_dash/` run in the core pytest shards. During development, run the file that covers the change against a disposable test database. The browser suite lives outside pytest’s default `tests/` collection. On every run but the daily one, the `dash-e2e` job starts PostgreSQL, installs Chromium and runs the browser tests serially. To reproduce an interaction in a prepared test environment, use the job’s invocation with the relevant file, for example `uv run pytest e2e/dash/test_cadence_typing.py --ds=e2e.dash.settings -n0 -p no:randomly -p no:cacheprovider`. The [CI workflow](https://github.com/souliane/teatree/blob/main/.github/workflows/ci.yml) supplies the environment and full-suite command.

## Signing in to the admin and dashboard

Every page of `/admin/` needs a signed-in staff user, and every page of `/dash/` one or a person holding a
dashboard role, including a request that arrives from loopback through a tunnel.

- On a deployed instance, `t3 teatree operators sign-in-link [<handle>]` in the admin pod prints the path of a
  two-minute single-use link; a person runs it from their own terminal.
- From a checkout, `t3 admin` (or `t3 dashboard`) opens such a link when one superuser
  exists. With several superusers, it opens `/login/` so the operator chooses an account.
  The site root `/` redirects to the dashboard, and a sign-in that names no page lands there.
- On `/login/`, choose the configured forge to sign in. An administrator registers the
  person's forge identity and grants the appropriate dashboard role before they sign in.
  An admin connects GitHub on `/dash/settings/github/`, which makes the app and stores its
  secret ([connecting GitHub](blueprint/operators.md#connecting-github)).
  Forge sign-in uses an app in `operator_oauth_apps`. The app's callback is
  `/login/oauth/<forge>/callback/` and its client secret comes from `client_secret_pass_key`.

To authorize GitLab approvals, sign in and open `/login/oauth/gitlab/approvals/`.
The secret writer stores the grant tokens under the signed-in person's account.
For GitHub approvals, save your GitHub token on `/dash/me/secrets/`. Each approval
requires consent for its request. See [the operators appendix](blueprint/operators.md)
for the approval routes and grant revocation.

## Skills control plane

`/dash/skills/` answers three different questions without conflating them:

1. **What the factory loads into prompts.** One row for each `skills/*/SKILL.md` says
   when its skill is read. Its Details hold the direct and transitive `requires`, the
   agents that declare it directly or as a companion, and the agents and phases whose
   prompt it is actually embedded in. Missing references and dependency
   cycles are reported above the rows.
2. **What the factory independently requires.** Third-party skills named by
   `apm.yml`, unresolved skill references, and active overlay runtime demands are
   listed as read-only requirements. `apm.yml` remains the source declaration;
   the dashboard intentionally does not edit it.
3. **What each interactive harness has installed.** Claude Code gets its
   own inventory. Each row shows the skill-manager source, the harness
   front door, whether that front door is a copy, symlink, broken link, or
   plugin-owned path, and any cached git provenance.

The normal `GET` path is deliberately pure: it reads the factory declarations, DB
configuration, and the last inventory receipt, but starts no subprocess and
makes no network request. **Look again** is an explicit authenticated
`POST`. It runs the installed, exactly pinned `skills` CLI and, for linked git
checkouts, fetches the origin default branch once per repository. The resulting
receipt records the local branch (or detached state), full local and default
branch SHAs, ahead/behind counts, and whether a newer default-branch revision is
available. Failures and timeouts read **Version not known**, with the reason in Details, rather than a
plausible stale answer. A front door that resolves into the running image
generation's own source tree reads **Built into this TeaTree** with that
generation's commit and no fetch: the image has no origin remote to compare
against.

A harness-installed skill whose manifest name equals a first-party `t3` skill is
a collision even when the qualified namespaces differ. Both rows and the Skills
navigation badge turn red because agents can still select the wrong prose.
