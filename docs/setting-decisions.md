# Settings without a shipped value

Every setting and its default is in `src/teatree/config/defaults.toml`, except the ones below. Their value is an
identifier, a pointer to a credential or a choice each instance makes, so an instance stores it in its own database.
Identifiers never enter the source: `scripts/hooks/check_no_overlay_leak.py` refuses them.

In the dashboard, **Settings → Behaviour settings** shows each setting with the value in force and where it comes from.

## Settings the defaults file does not carry

Their default in the code is empty, and an export of an instance that never set them leaves them out. A test holds this
list equal to the settings registry minus the defaults file.

| Setting | Why it is not in the file |
|---|---|
| `agent_honesty_model` | model routing: names a model the installation can reach |
| `agent_model_context_windows` | model routing: context sizes of the models in use |
| `agent_pydantic_ai_tier_models` | model routing: names the models of one lane |
| `agent_skill_models` | model routing: names the route per skill |
| `agent_stage_models` | model routing: names the model and harness per stage |
| `agent_tier_effort` | model routing: effort of the models in use |
| `agent_tier_models` | model routing: names the model per tier |
| `cost_model_prices` | model routing: prices of the models in use |
| `decision_model_name` | model routing: names a model of that endpoint |
| `decision_model_url` | model routing: names an endpoint |
| `openai_compatible_base_url` | model routing: names an endpoint |
| `openai_compatible_extra_headers` | model routing: headers for that endpoint |
| `openai_compatible_model` | model routing: names a model of that endpoint |
| `anthropic_api_key_pass_paths` | credential pointer |
| `anthropic_oauth_pass_paths` | credential pointer |
| `openai_compatible_credential_entry` | credential pointer |
| `operator_oauth_apps` | credential pointers and app ids |
| `admin_card_channel` | identifier |
| `e2e_repos` | per-installation registry |
| `overlays` | per-installation registry |
| `repos` | per-installation registry |
